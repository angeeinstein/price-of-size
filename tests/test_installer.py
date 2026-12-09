"""install.sh, piece by piece: functions run in bash against fake system files."""

import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "install.sh"

UBUNTU = """PRETTY_NAME="Ubuntu 24.04.5 LTS"
NAME="Ubuntu"
VERSION_ID="24.04"
VERSION="24.04.5 LTS (Noble Numbat)"
VERSION_CODENAME=noble
ID=ubuntu
ID_LIKE=debian
"""
MINIMAL = """NAME="Some Debian derivative"
VERSION="1.0"
ID=debian
"""
DEBIAN = """PRETTY_NAME="Debian GNU/Linux 12 (bookworm)"
NAME="Debian GNU/Linux"
VERSION_ID="12"
VERSION="12 (bookworm)"
VERSION_CODENAME=bookworm
ID=debian
"""


def _function(name: str) -> str:
    """The text of one shell function of install.sh."""
    lines = INSTALL.read_text().splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(f"{name}() {{"))
    end = next(i for i in range(start, len(lines)) if lines[i] == "}")
    return "\n".join(lines[start : end + 1])


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize(
    ("os_release", "expected"),
    [
        (UBUNTU, "ubuntu|debian|noble"),
        (DEBIAN, "debian||bookworm"),
        (MINIMAL, "debian||"),  # no ID_LIKE, no codename: empty, not an abort
    ],
)
def test_detecting_the_system_keeps_the_release_to_install(tmp_path, os_release, expected):
    # os-release defines VERSION too; sourcing it into the script made the installer
    # look for a release named "v24.04.5 LTS (Noble Numbat)"
    (tmp_path / "os-release").write_text(os_release)
    script = "\n".join(
        [
            "set -Eeuo pipefail",
            'die() { echo "error: $*" >&2; exit 1; }',
            _function("detect_os"),
            "VERSION=0.1.0 NAME=keep",
            f"POS_OS_RELEASE={tmp_path / 'os-release'}",
            "detect_os",
            'echo "$VERSION|$NAME|$OS_ID|$OS_LIKE|$OS_CODENAME"',
        ]
    )
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == f"0.1.0|keep|{expected}"


def _run(body: str, tty: bool = False) -> subprocess.CompletedProcess:
    """`body` in bash with install.sh's strict mode, ERR trap and `progress`."""
    script = "\n".join(
        [
            "set -Eeuo pipefail",
            'die() { echo "error: $*" >&2; exit 1; }',
            "trap 'die \"failed at line $LINENO\"' ERR",
            _function("progress"),
            body,
        ]
    )
    if tty:  # stderr on a terminal: the elapsed-time line
        return subprocess.run(
            ["script", "-qec", f"bash -c {shlex.quote(script)}", "/dev/null"],
            capture_output=True,
            text=True,
        )
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True)


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_progress_says_what_runs_and_shows_output_only_on_failure():
    r = _run('progress "copying" sh -c "echo noise; sleep 1"; echo after')
    assert r.returncode == 0 and r.stdout == "after\n"
    assert "copying ..." in r.stderr and "noise" not in r.stderr
    r = _run('progress "breaking" sh -c "echo why it broke >&2; exit 3" || echo "rc=$?"')
    assert r.stdout == "rc=3\n"  # the command's own status; no trap fired inside
    assert "why it broke" in r.stderr and "failed at line" not in r.stderr


@pytest.mark.skipif(shutil.which("script") is None, reason="needs script(1)")
def test_progress_on_a_terminal_counts_the_seconds():
    r = _run('progress "waiting" sleep 2; echo done', tty=True)
    assert r.returncode == 0
    assert "waiting ... 1s" in r.stdout and "done" in r.stdout  # script(1) merges the streams
    r = _run('progress "breaking" sh -c "echo why >&2; exit 3" || echo "rc=$?"', tty=True)
    assert "rc=3" in r.stdout and "why" in r.stdout and "failed at line" not in r.stdout


# --- install.sh --update: the coordinator's update API, followed in the terminal ------


def _assignment(name: str) -> str:
    """A multi-line NAME='...' assignment of install.sh."""
    text = INSTALL.read_text()
    start = text.index(f"\n{name}='") + 1
    end = text.index("'\n", start + len(name) + 2) + 1
    return text[start:end]


class _FakeCoordinator:
    """The admin update API, answering GET /api/admin/updates from a script."""

    def __init__(self, polls, start_status=200, start_detail="", legacy=False, check_error=None):
        import http.server
        import json
        import threading

        self.requests = []
        self.upgraded = not legacy  # a legacy coordinator has no update API until updated
        polls = list(polls)
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _record(self):
                n = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(n).decode() if n else ""
                fake.requests.append(
                    (self.command, self.path, self.headers.get("authorization"), body)
                )

            def do_GET(self):
                self._record()
                if self.path == "/healthz":
                    return self._send(
                        200, {"ok": True, "version": "0.2.0" if fake.upgraded else "0.1.0"}
                    )
                state = polls.pop(0) if len(polls) > 1 else polls[0]
                if state is None:
                    return self._send(502, {"detail": "bad gateway"})
                return self._send(200, state)

            def do_PUT(self):
                self._record()
                if self.path == "/api/admin/settings/coordinator.target_version":
                    fake.upgraded = True  # the agent switches it
                    return self._send(200, {"value": "0.2.0"})
                self._send(404, {"detail": "Not Found"})

            def do_POST(self):
                self._record()
                if self.path == "/api/admin/releases":
                    return self._send(201, {"manifest": {}})
                if not fake.upgraded:
                    # like the real one: the panel's catch-all GET route matches the path
                    return self._send(405, {"detail": "Method Not Allowed"})
                if self.path == "/api/admin/updates/check":
                    ov = _overview(available=not check_error)
                    if check_error:
                        ov["check"] = {"error": check_error, "latest": None}
                    return self._send(200, ov)
                if self.path == "/api/admin/updates/start":
                    if start_status != 200:
                        return self._send(start_status, {"detail": start_detail})
                    return self._send(200, _overview("coordinator", available=True))
                self._send(404, {"detail": "no"})

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()


def _overview(status=None, *, available=False, agent_state=None, a="0.1.0", b="0.1.0", error=None):
    nodes = [
        {"id": "n-a", "name": "node-a", "managed": True, "online": True, "version": a,
         "running_version": a,
         "update_state": "draining" if status == "canary" and a == "0.1.0" else "idle"},
        {"id": "n-b", "name": "node-b", "managed": True, "online": True, "version": b,
         "running_version": b,
         "update_state": "idle"},
    ]  # fmt: skip
    return {
        "current": "0.1.0",
        "update_available": available,
        "check": {"error": None, "latest": {"version": "0.2.0"}},
        "coordinator_agent": {"update_state": agent_state, "update_target": "0.2.0"},
        "rollouts": []
        if status is None
        else [
            {
                "id": "r1",
                "version": "0.2.0",
                "status": status,
                "canary_node_id": "n-a",
                "error": error,
            }
        ],  # fmt: skip
        "nodes": nodes,
    }


def _run_update(url: str, etc: Path | None = None, explicit: bool = False):
    script = "\n".join(
        [
            "set -Eeuo pipefail",
            'info() { echo "==> $*"; }',
            'ok() { echo "ok  $*"; }',
            'warn() { echo "warning: $*" >&2; }',
            'die() { echo "error: $*" >&2; exit 1; }',
            "sleep() { :; }",
            f"local_url() {{ echo {shlex.quote(url)}; }}",
            f"ETC={shlex.quote(str(etc or '/nonexistent'))} COORD_ADMIN_TOKEN=secret-token"
            " COORD_API_ERROR='' COORD_API_CODE=''"
            f" EXPLICIT_RELEASE={int(explicit)}",
            "docker() { :; }",
            _function("env_get"),
            _function("coord_api"),
            _assignment("ROLLOUT_LINE"),
            _function("follow_update"),
            _function("legacy_coordinator_update"),
            _function("update_installation"),
            "update_installation",
        ]
    )
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60)


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
def test_update_from_the_terminal_follows_every_step():
    fake = _FakeCoordinator(
        [
            _overview("coordinator", agent_state="backing_up"),
            _overview("coordinator", agent_state="migrating"),
            None,  # switching versions: not answering for a moment
            _overview("canary"),
            _overview("nodes", a="0.2.0"),
            _overview("done", a="0.2.0", b="0.2.0"),
        ]
    )
    try:
        r = _run_update(fake.url)
    finally:
        fake.close()
    assert r.returncode == 0, r.stderr
    progress = r.stderr
    for line in (
        "coordinator: backing up the database",
        "coordinator: migrating the database",
        "coordinator: switching versions",
        "first node node-a: stopping the old version",
        "other nodes: 1 of 2 on 0.2.0",
    ):
        assert line in progress, progress
    assert "ok  updated to 0.2.0" in r.stdout
    start = next(q for q in fake.requests if q[1] == "/api/admin/updates/start")
    assert start[2] == "Bearer secret-token" and '"version": "0.2.0"' in start[3]


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
def test_a_failed_update_says_why():
    fake = _FakeCoordinator([_overview("failed", error="coordinator: migrate exited with 1")])
    try:
        r = _run_update(fake.url)
    finally:
        fake.close()
    assert r.returncode == 1
    assert "failed: coordinator: migrate exited with 1" in r.stderr


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
def test_up_to_date_is_not_an_error():
    fake = _FakeCoordinator(
        [_overview()], start_status=409, start_detail="everything already runs 0.2.0"
    )
    try:
        r = _run_update(fake.url)
    finally:
        fake.close()
    assert r.returncode == 0, r.stderr
    assert "up to date: everything runs 0.2.0" in r.stdout


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
def test_an_older_coordinator_is_moved_first_then_the_nodes_follow(tmp_path):
    """A coordinator from before the update API: registered and switched the earlier
    way, then the nodes are updated through the new API."""
    import json

    (tmp_path / "release.json").write_text(
        json.dumps({"version": "0.2.0", "images": {"coordinator": "c@sha256:" + "1" * 64}})
    )
    fake = _FakeCoordinator(
        [_overview("canary"), _overview("done", a="0.2.0", b="0.2.0")], legacy=True
    )
    try:
        r = _run_update(fake.url, etc=tmp_path)
    finally:
        fake.close()
    assert r.returncode == 0, r.stderr
    assert "predates one-click updates: moving it to 0.2.0" in r.stdout
    assert "ok  coordinator runs 0.2.0" in r.stdout
    assert "ok  updated to 0.2.0" in r.stdout
    calls = [(m, p) for m, p, _, _ in fake.requests if p != "/healthz"]
    assert calls[:4] == [
        ("POST", "/api/admin/updates/check"),  # 405: no update API yet
        ("POST", "/api/admin/releases"),
        ("PUT", "/api/admin/settings/coordinator.target_version"),
        ("POST", "/api/admin/updates/check"),
    ]
    register = next(b for m, p, _, b in fake.requests if p == "/api/admin/releases")
    assert json.loads(register)["version"] == "0.2.0"


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
@pytest.mark.parametrize("check_error", [None, "GitHub answered 403 for owner/repo"])
def test_an_explicit_release_is_the_one_rolled_out(tmp_path, check_error):
    """--version / --release-file: that release, registered first, not GitHub's latest
    (which need not even be known: GitHub down or checks off does not matter)."""
    import json

    (tmp_path / "release.json").write_text(
        json.dumps({"version": "0.1.5", "images": {"coordinator": "c@sha256:" + "1" * 64}})
    )
    fake = _FakeCoordinator([_overview("done", a="0.2.0", b="0.2.0")], check_error=check_error)
    try:
        r = _run_update(fake.url, etc=tmp_path, explicit=True)
    finally:
        fake.close()
    posts = [(p, json.loads(b) if b else None) for m, p, _, b in fake.requests if m == "POST"]
    assert (
        "/api/admin/releases",
        {"version": "0.1.5", "images": {"coordinator": "c@sha256:" + "1" * 64}},
    ) in posts
    start = next(b for p, b in posts if p == "/api/admin/updates/start")
    assert start == {"version": "0.1.5"}, r.stderr  # not the latest (0.2.0)
    assert r.returncode == 0, r.stderr


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
def test_a_failed_check_stops_an_update_to_the_latest():
    fake = _FakeCoordinator([_overview()], check_error="GitHub not reachable: ConnectError")
    try:
        r = _run_update(fake.url)
    finally:
        fake.close()
    assert r.returncode == 1 and "update check: GitHub not reachable" in r.stderr
    assert not [q for q in fake.requests if q[1] == "/api/admin/updates/start"]


# --- the menu on a machine where it is installed ------------------------------------


def _menu(role: str, keys: str, mode: str = "agent", local_node: str = ""):
    script = "\n".join(
        [
            "set -Eeuo pipefail",
            'die() { echo "error: $*"; exit 1; }',
            f"ROLE={role} MODE={mode} LOCAL_NODE='{local_node}' INSTALLED_VERSION=0.1.3",
            "ACTION=install NONINTERACTIVE=0 PURGE=0 ASSUME_YES=0 ETC=/etc/pos",
            _function("installed_menu"),
            "installed_menu",
            'echo "RESULT action=$ACTION nonint=$NONINTERACTIVE local=$LOCAL_NODE purge=$PURGE"',
        ]
    )
    # the menu reads the terminal (as under `curl ... | sudo bash`)
    return subprocess.run(
        ["script", "-qec", f"bash -c {shlex.quote(script)}", "/dev/null"],
        input=keys,
        capture_output=True,
        text=True,
        timeout=30,
    )


needs_script = pytest.mark.skipif(shutil.which("script") is None, reason="needs script(1)")


@needs_script
def test_the_coordinator_menu_offers_update_repair_a_local_node_and_uninstall():
    r = _menu("coordinator", "\n")
    out = r.stdout
    assert "installed here: coordinator, release 0.1.3" in out
    for option in (
        "1) Update",
        "2) Repair",
        "3) Add a node",
        "4) Uninstall",
        "5) Delete",
        "6) Cancel",
    ):
        assert option in out, out
    assert "RESULT action=update" in out  # Enter: the first, Update
    assert "RESULT action=install nonint=1 local=1" in _menu("coordinator", "3\n").stdout


@needs_script
def test_a_node_in_agent_mode_is_updated_by_its_coordinator():
    out = _menu("node", "\n").stdout
    assert "Update" not in out.split("Choice")[0].split("release 0.1.3.")[1].split("(this node")[0]
    assert "updated by its coordinator" in out
    assert "RESULT action=install nonint=1 local= purge=0" in out  # Enter: Repair
    assert "1) Update" in _menu("node", "4\n", mode="simple").stdout  # simple mode updates itself


@needs_script
def test_deleting_needs_the_word_and_cancel_does_nothing():
    out = _menu("coordinator", "4\ndelete\n", local_node="1").stdout
    assert "RESULT action=uninstall nonint=0 local=1 purge=1" in out
    assert "database, raw store and backups are kept" in out
    out = _menu("coordinator", "4\nyes\n", local_node="1").stdout
    assert "not confirmed; nothing deleted" in out and "RESULT" not in out
    out = _menu("coordinator", "5\n", local_node="1").stdout
    assert "RESULT" not in out and "error" not in out
    assert "unknown choice 9" in _menu("node", "9\n").stdout


def test_a_repair_keeps_the_database_networks(tmp_path):
    """Repair asks nothing: the networks allowed to the database come from
    install.conf, or for older installations from the installer's pg_hba block."""
    hba = tmp_path / "pg_hba.conf"
    hba.write_text(
        "local all postgres peer\n"
        "host all all 127.0.0.1/32 scram-sha-256\n"
        "# pos-install-begin\n"
        "host pos pos 10.1.0.0/16 scram-sha-256\n"
        "host pos pos 192.168.100.0/24 scram-sha-256\n"
        "# pos-install-end\n"
    )
    etc = tmp_path / "etc"
    script = "\n".join(
        [
            "set -Eeuo pipefail",
            _function("hba_networks"),
            _function("save_conf"),
            _function("load_conf"),
            f"ETC={shlex.quote(str(etc))} CONF={shlex.quote(str(etc / 'install.conf'))}",
            "ROLE=database MODE= VERSION=0.1.3 RAW_STORE= BACKUP_DIR=/b HTTP_PORT= LISTEN=",
            "TRUSTED_PROXY= LOCAL_NODE= INSTALLED_VERSION=",
            f"PG_ALLOW=$(hba_networks {shlex.quote(str(hba))})",
            'echo "from-hba=$PG_ALLOW"',
            "save_conf",
            "PG_ALLOW= ROLE=",
            "load_conf",
            'echo "from-conf=$PG_ALLOW role=$ROLE"',
            f'echo "missing=$(hba_networks {shlex.quote(str(tmp_path / "nope"))})"',
        ]
    )
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "from-hba=10.1.0.0/16,192.168.100.0/24" in r.stdout
    assert "from-conf=10.1.0.0/16,192.168.100.0/24 role=database" in r.stdout
    assert "missing=\n" in r.stdout


def test_rewriting_an_env_file_keeps_settings_added_by_hand(tmp_path):
    """A repair or update rewrites worker.env; lines the installer does not manage
    (POS_WORKER_QUIET_HOURS, a slot cap, comments) must survive it."""
    env = tmp_path / "worker.env"
    env.write_text(
        "POS_WORKER_NAME=old\n"
        "# evenings are for streaming\n"
        "POS_WORKER_QUIET_HOURS=18:00-23:00\n"
        "\n"
        "POS_WORKER_CF_ACCESS_CLIENT_ID=gone\n"
        "POS_WORKER_MAX_HTTP_SLOTS=16"
    )
    script = "\n".join(
        [
            "set -Eeuo pipefail",
            _function("write_env"),
            f"ETC={shlex.quote(str(tmp_path))}",
            f"F={shlex.quote(str(env))}",
            'write_env "$F" POS_WORKER_NAME=node-1 POS_WORKER_CF_ACCESS_CLIENT_ID=',
            'cp "$F" "$F.first"; touch -d @1577836800 "$F"',
            'write_env "$F" POS_WORKER_NAME=node-1 POS_WORKER_CF_ACCESS_CLIENT_ID=',
            'stat -c %Y "$F"',
        ]
    )
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert env.read_text() == (
        "POS_WORKER_NAME=node-1\n"
        "# evenings are for streaming\n"
        "POS_WORKER_QUIET_HOURS=18:00-23:00\n"
        "POS_WORKER_MAX_HTTP_SLOTS=16\n"
    )
    assert r.stdout.strip() == "1577836800"  # the second run changed nothing
    assert oct(env.stat().st_mode & 0o777) == "0o600"


# --- the database's nightly dump: it must never fill the database's disk -----------------

GiB = 1024**3
FAKES = {
    # the disk holds `cap` bytes; what is used is what the backup directory holds
    "df": """#!/bin/bash
for a; do case $a in --output=*) col=${a#--output=} ;; esac; done
used=$(du --apparent-size -sb "${@: -1}" | cut -f1)
echo "$col"
if [[ $col == size ]]; then echo "$FAKE_CAP"; else echo $(( FAKE_CAP - used )); fi
""",
    "psql": """#!/bin/bash
case "$*" in *data_directory*) echo "$FAKE_DATA" ;; *pg_database_size*) echo "$FAKE_DB" ;; esac
""",
    "pg_dump": """#!/bin/bash
for a; do case $a in --file=*) out=${a#--file=} ;; esac; done
[[ -z "${FAKE_DUMP_FAILS:-}" ]] || { truncate -s 1G "$out"; exit 1; }
truncate -s "$FAKE_DUMP" "$out"
""",
    # the database on another device than the backups: a share is mounted there
    "stat": """#!/bin/bash
if [[ -n "${FAKE_OTHER_DEVICE:-}" && "${@: -1}" == "$FAKE_DATA" ]]; then echo 4242; exit; fi
exec /usr/bin/stat "$@"
""",
}


def _backup(tmp_path, dumps, cap, other_device=False, fails=False, partials=(), dump=2 * GiB):
    bin_dir, backups, data = tmp_path / "bin", tmp_path / "backups", tmp_path / "data"
    for d in (bin_dir, backups, data):
        d.mkdir(parents=True, exist_ok=True)
    for name, body in FAKES.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    for i, size in enumerate(dumps):  # oldest first, sparse files
        f = backups / f"pos-daily-202612{i + 1:02d}T031700Z.dump"
        with f.open("wb") as fh:
            fh.truncate(size)
        os.utime(f, (1_000_000 + i * 86400, 1_000_000 + i * 86400))
    for name in partials:
        with (backups / name).open("wb") as fh:
            fh.truncate(int(1.4 * GiB))
    script = tmp_path / "pos-db-backup"
    body = subprocess.run(
        ["bash", "-c", _function("db_backup_script") + "\ndb_backup_script"],
        capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    script.write_text(body)
    script.chmod(0o755)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "FAKE_CAP": str(cap), "FAKE_DATA": str(data), "FAKE_DB": str(6 * GiB),
        "FAKE_DUMP": str(dump),
        **({"FAKE_OTHER_DEVICE": "1"} if other_device else {}),
        **({"FAKE_DUMP_FAILS": "1"} if fails else {}),
    }  # fmt: skip
    r = subprocess.run(
        [str(script), str(backups)], capture_output=True, text=True, env=env, cwd=tmp_path
    )
    return r, sorted(p.name for p in backups.iterdir())


@pytest.mark.skipif(shutil.which("truncate") is None, reason="needs coreutils")
def test_a_dump_on_the_databases_disk_makes_room_and_keeps_a_reserve(tmp_path):
    """LXC 172: no share mounted, 9 dumps of 2 GB and two failed partial ones filled
    its 20 GB disk."""
    r, files = _backup(
        tmp_path, [2 * GiB] * 9, cap=20 * GiB,
        partials=["pos-daily-20261206T032208Z.dump.partial"],
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    assert "database's own disk" in r.stderr
    assert not any(f.endswith(".partial") for f in files)
    # 18 GB used: 2.4 GB for the dump and 2 GB (10%) free take the two oldest
    assert "pos-daily-20261201T031700Z.dump" not in files
    assert "pos-daily-20261202T031700Z.dump" not in files
    assert "pos-daily-20261203T031700Z.dump" in files and len(files) == 8


@pytest.mark.skipif(shutil.which("truncate") is None, reason="needs coreutils")
def test_a_dump_on_a_share_keeps_the_newest_14(tmp_path):
    r, files = _backup(tmp_path, [2 * GiB] * 14, cap=1000 * GiB, other_device=True)
    assert r.returncode == 0 and "own disk" not in r.stderr, r.stderr
    assert len(files) == 14 and "pos-daily-20261201T031700Z.dump" not in files


@pytest.mark.skipif(shutil.which("truncate") is None, reason="needs coreutils")
def test_a_dump_that_would_not_fit_is_not_started_and_the_last_one_stays(tmp_path):
    r, files = _backup(tmp_path, [2 * GiB], cap=5 * GiB)
    assert r.returncode == 1 and "backup FAILED" in r.stderr
    assert files == ["pos-daily-20261201T031700Z.dump"]


@pytest.mark.skipif(shutil.which("truncate") is None, reason="needs coreutils")
def test_a_failed_dump_leaves_no_partial_file(tmp_path):
    r, files = _backup(tmp_path, [2 * GiB], cap=100 * GiB, other_device=True, fails=True)
    assert r.returncode != 0
    assert files == ["pos-daily-20261201T031700Z.dump"]


@pytest.mark.skipif(shutil.which("truncate") is None, reason="needs coreutils")
def test_a_dump_larger_than_expected_stops_at_the_reserve(tmp_path):
    """Codex: the last dump was 0.1 GB, the database grew; the new one would need 2 GB
    of the 2.9 GB free, which leaves less than the 2 GB reserve."""
    r, files = _backup(tmp_path, [GiB // 10], cap=3 * GiB, dump=2 * GiB)
    assert r.returncode == 1 and "outgrew" in r.stderr, r.stderr
    assert files == ["pos-daily-20261201T031700Z.dump"]  # no partial left, the old one kept
    r, files = _backup(tmp_path / "fits", [GiB // 10], cap=3 * GiB, dump=GiB // 2)
    assert r.returncode == 0, r.stderr
    assert len(files) == 2


def _backup_dir(tmp_path, *, chmod_refused=False, existing=None, install_ok=False, blind=False):
    """db_backup_dir on a share that refuses chown: `install -o` fails; `su postgres`
    runs the command as this user."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    fakes = {
        # a local disk: install makes the directory; a share: it refuses
        "install": '#!/bin/bash\n[[ -n "${FAKE_INSTALL_OK:-}" ]] || exit 1\nmkdir -p "${@: -1}"\n',
        # postgres runs the command, or (blind) cannot reach anything
        "su": '#!/bin/bash\n[[ -z "${FAKE_BLIND:-}" ]] || exit 1\nexec bash -c "$3"\n',
        "chmod": '#!/bin/bash\n[[ -z "${FAKE_CHMOD_REFUSED:-}" ]] || exit 1\n'
        'exec /bin/chmod "$@"\n',
    }
    for name, body in fakes.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    share = tmp_path / "share"
    share.mkdir(mode=0o755)
    target = share / "database"
    if existing is not None:
        target.mkdir(mode=existing)
    script = "\n".join(
        [
            "set -Eeuo pipefail",
            'die() { echo "error: $*" >&2; exit 1; }',
            _function("db_backup_dir"),
            _function("pg_writes"),
            f"db_backup_dir {target}",
            "echo made",
        ]
    )
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        **({"FAKE_CHMOD_REFUSED": "1"} if chmod_refused else {}),
        **({"FAKE_INSTALL_OK": "1"} if install_ok else {}),
        **({"FAKE_BLIND": "1"} if blind else {}),
    }
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)
    return r, share, target


def test_a_share_that_refuses_chown_gets_a_directory_made_by_postgres(tmp_path):
    """LXC 172: the NAS refused `install -o postgres`; root's directory stayed 0700."""
    r, share, target = _backup_dir(tmp_path)
    assert r.returncode == 0 and r.stdout == "made\n", r.stderr
    assert target.is_dir() and oct(target.stat().st_mode & 0o777) == "0o750"
    assert oct(share.stat().st_mode & 0o777) == "0o755"  # the parent closed again


def test_a_writable_directory_on_such_a_share_is_kept(tmp_path):
    r, share, target = _backup_dir(tmp_path, existing=0o750)
    assert r.returncode == 0 and target.is_dir(), r.stderr
    assert oct(share.stat().st_mode & 0o777) == "0o755"  # nothing opened


def test_when_postgres_cannot_get_a_directory_the_installer_says_how(tmp_path):
    r, _, _ = _backup_dir(tmp_path, chmod_refused=True)
    assert r.returncode == 1 and "create it as postgres" in r.stderr


def test_a_directory_postgres_cannot_reach_is_an_error_not_a_silent_install(tmp_path):
    """Codex: on a local disk install makes the directory, but a parent of root's with
    0700 keeps postgres out; the nightly dump would fail every night."""
    r, _, _ = _backup_dir(tmp_path, install_ok=True, blind=True)
    assert r.returncode == 1 and "its parents must be open to postgres" in r.stderr
    r, _, target = _backup_dir(tmp_path / "local", install_ok=True)
    assert r.returncode == 0 and target.is_dir(), r.stderr


def test_a_directory_postgres_cannot_list_is_not_accepted(tmp_path):
    """Codex: write and pass through without read: the dumps cannot be listed, so none
    would be pruned and the restore test would find none."""
    if os.geteuid() == 0:
        pytest.skip("root reads any directory")
    r, _, _ = _backup_dir(tmp_path, existing=0o300, chmod_refused=True)
    assert r.returncode == 1 and "its parents must be open to postgres" in r.stderr
