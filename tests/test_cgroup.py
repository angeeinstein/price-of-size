import os

from pos_worker import cgroup

GiB = cgroup.GiB


def _v2(root, cpu_max="max 100000", mem_max="max", mem_cur="104857600"):
    root.mkdir(parents=True, exist_ok=True)
    (root / "cpu.max").write_text(cpu_max + "\n")
    (root / "memory.max").write_text(mem_max + "\n")
    (root / "memory.current").write_text(mem_cur + "\n")
    return root


def test_reads_cgroup_v2_limits(tmp_path):
    root = _v2(tmp_path / "cg", cpu_max="200000 100000", mem_max=str(4 * GiB))
    lim = cgroup.read_limits(root)
    assert lim.cpu == min(2.0, float(os.cpu_count()))  # never more than the host has
    assert lim.mem_limit is not None and lim.mem_limit <= 4 * GiB
    assert lim.mem_used == 104857600


def test_unlimited_v2_falls_back_to_host(tmp_path):
    lim = cgroup.read_limits(_v2(tmp_path / "cg"))
    assert lim.mem_limit is None
    assert lim.effective_mem == lim.host_mem_total


def test_reads_cgroup_v1(tmp_path):
    root = tmp_path / "cg"
    (root / "cpu").mkdir(parents=True)
    (root / "memory").mkdir()
    (root / "cpu" / "cpu.cfs_quota_us").write_text("50000")
    (root / "cpu" / "cpu.cfs_period_us").write_text("100000")
    (root / "memory" / "memory.limit_in_bytes").write_text(str(2 * GiB))
    (root / "memory" / "memory.usage_in_bytes").write_text("1000")
    lim = cgroup.read_limits(root)
    assert lim.cpu == 0.5
    assert lim.mem_used == 1000


def _limits(cpu, mem_gib):
    return cgroup.Limits(cpu=cpu, mem_limit=int(mem_gib * GiB), mem_used=0, host_mem_total=None)


def test_browser_slots_follow_ram_and_cpu():
    assert cgroup.compute_slots(_limits(4, 8), browser_capable=True).browser == 4  # cpu-bound
    assert cgroup.compute_slots(_limits(4, 3), browser_capable=True).browser == 2  # ram-bound
    # RAM reduced live (Proxmox): browser slots are shed first
    assert cgroup.compute_slots(_limits(4, 1.5), browser_capable=True).browser == 0
    assert cgroup.compute_slots(_limits(4, 1.5), browser_capable=True).http == 32
    assert cgroup.compute_slots(_limits(4, 8), browser_capable=False).browser == 0


def test_local_limits_win_over_remote():
    s = cgroup.compute_slots(_limits(4, 8), local_max_http=3, remote_max_http=10)
    assert s.http == 3
    s = cgroup.compute_slots(_limits(4, 8), local_max_http=10, remote_max_http=5)
    assert s.http == 5  # the stricter cap applies; the coordinator can never raise a local cap


def test_the_machines_limits_cap_what_the_container_sees(tmp_path, monkeypatch):
    # Docker inside a Proxmox LXC: the container's own cgroup has no limits, so it
    # would see the whole host; install.sh passes the LXC's CPUs and RAM as caps
    # (used when nothing live is known: no agent report, no visible CPU set)
    monkeypatch.setattr(cgroup, "_usable_cpus", lambda: (float(os.cpu_count()), False))
    root = _v2(tmp_path / "cg")
    lim = cgroup.read_limits(root, cpu_cap=2, mem_cap=2 * GiB)
    assert lim.cpu == min(2.0, float(os.cpu_count()))
    assert lim.mem_limit == 2 * GiB and lim.effective_mem == 2 * GiB
    slots = cgroup.compute_slots(lim)
    assert slots.embed_batch == 32  # sized for 2 GiB, not for the host
    # a container limit smaller than the cap still wins
    root = _v2(tmp_path / "cg2", cpu_max="50000 100000", mem_max=str(GiB))
    lim = cgroup.read_limits(root, cpu_cap=2, mem_cap=2 * GiB)
    assert lim.cpu == 0.5 and lim.mem_limit == GiB


def test_the_worker_reads_its_caps_from_the_environment(monkeypatch):
    from pos_worker.config import WorkerSettings

    monkeypatch.setenv("POS_WORKER_CPU_LIMIT", "2")
    monkeypatch.setenv("POS_WORKER_MEMORY_LIMIT_MB", "2048")
    s = WorkerSettings()
    assert s.cpu_limit == 2 and s.memory_limit_mb == 2048


def test_live_limits_beat_the_install_time_snapshot(tmp_path, monkeypatch):
    """The LXC was resized from 2 to 4 cores after install.sh wrote 2: the worker
    follows the agent's report, or its own CPU set, without a reinstall."""
    root = _v2(tmp_path / "cg")
    monkeypatch.setattr(cgroup, "_usable_cpus", lambda: (16.0, False))
    lim = cgroup.read_limits(
        root, cpu_cap=2, mem_cap=2 * GiB, machine={"cpus": 4, "mem_bytes": 4 * GiB}
    )
    assert lim.cpu == 4 and lim.mem_limit == 4 * GiB
    assert cgroup.compute_slots(lim).http == 32
    # no agent (simple mode), but Proxmox's CPU set is visible: it wins over the env
    monkeypatch.setattr(cgroup, "_usable_cpus", lambda: (4.0, True))
    lim = cgroup.read_limits(root, cpu_cap=2, mem_cap=2 * GiB)
    assert lim.cpu == 4 and lim.mem_limit == 2 * GiB
    # ... and over the agent's count, which dockerd took at its start (before a resize)
    lim = cgroup.read_limits(root, cpu_cap=4, machine={"cpus": 2, "mem_bytes": 4 * GiB})
    assert lim.cpu == 4 and cgroup.compute_slots(lim).http == 32
    # a container quota still wins over everything
    root = _v2(tmp_path / "cg2", cpu_max="150000 100000")
    lim = cgroup.read_limits(root, machine={"cpus": 4, "mem_bytes": 4 * GiB})
    assert lim.cpu == 1.5
    # nonsense in the report is ignored
    monkeypatch.setattr(cgroup, "_usable_cpus", lambda: (16.0, False))
    lim = cgroup.read_limits(_v2(tmp_path / "cg3"), cpu_cap=2, machine={"cpus": "lots"})
    assert lim.cpu == 2


def test_the_worker_ignores_an_old_machine_report(tmp_path):
    import time

    from pos_shared import exchange
    from pos_worker.runtime import MACHINE_MAX_AGE_S, Worker

    w = Worker.__new__(Worker)
    w.agent_dir = tmp_path
    path = tmp_path / exchange.MACHINE
    exchange.write_json(path, {"cpus": 4, "mem_bytes": GiB, "at": time.time()})
    assert w._machine()["cpus"] == 4
    exchange.write_json(
        tmp_path / exchange.MACHINE,
        {"cpus": 4, "mem_bytes": GiB, "at": time.time() - MACHINE_MAX_AGE_S - 1},
    )
    assert w._machine() is None
