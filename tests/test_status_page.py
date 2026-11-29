"""The node's local status page: read-only, no secrets, never takes the worker down."""

import asyncio
import json
import time
import uuid
from types import SimpleNamespace

from pos_worker import statuspage
from pos_worker.cgroup import Limits, Slots


def _worker(connected=True):
    job = SimpleNamespace(job=SimpleNamespace(type="fetch_http"))
    return SimpleNamespace(
        settings=SimpleNamespace(
            name="node-1",
            coordinator_url="https://pos.example.org",
            enrollment_code="SECRET-CODE",
            quiet_hours=None,
        ),
        quiet_until=lambda: None,
        identity=SimpleNamespace(node_id=uuid.uuid4()),
        state=SimpleNamespace(value="running"),
        compatible=True,
        started_at=time.time() - 3600,
        heartbeat_interval=15.0,
        last_heartbeat_ok=time.time() - 5 if connected else None,
        last_heartbeat_error=None if connected else "connect timeout <script>",
        active={uuid.uuid4(): job, uuid.uuid4(): job},
        jobs_finished=1234,
        spool=SimpleNamespace(result_count=lambda: 7),
        limits=Limits(
            cpu=4.0,
            mem_limit=4 * 2**30,
            mem_used=2**30,
            host_mem_total=None,
            load=1.5,
            disk_free=10 * 2**30,
        ),
        slots=Slots(http=32, browser=0, embed_batch=64),
        log_buffer=SimpleNamespace(lines=["INFO a", "WARNING b"]),
    )


def test_the_page_says_what_matters_and_nothing_secret():
    snap = statuspage.snapshot(_worker())
    assert snap["connected"] and snap["jobs_active_by_type"] == {"fetch_http": 2}
    page = statuspage.render(snap)
    assert "running" in page and "32 HTTP" in page and "1,234 finished" in page
    assert "SECRET-CODE" not in page and "SECRET-CODE" not in json.dumps(snap)
    down = statuspage.render(statuspage.snapshot(_worker(connected=False)))
    assert "not connected to the coordinator" in down
    assert "<script>" not in down and "&lt;script&gt;" in down  # escaped


async def test_it_serves_html_and_json_and_refuses_junk():
    server = await statuspage.serve(_worker(), port=0)
    assert server is None  # port 0 means off
    server = await asyncio.start_server(
        lambda r, w: statuspage._handle(_worker(), r, w), "127.0.0.1", 0
    )
    port = server.sockets[0].getsockname()[1]

    async def ask(raw: bytes) -> bytes:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(raw)
        await writer.drain()
        data = await reader.read()
        writer.close()
        return data

    try:
        html = await ask(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        assert html.startswith(b"HTTP/1.1 200") and b"text/html" in html
        js = await ask(b"GET /status.json HTTP/1.1\r\nHost: x\r\n\r\n")
        assert json.loads(js.split(b"\r\n\r\n", 1)[1])["slots"]["http"] == 32
        assert (await ask(b"GET /nope HTTP/1.1\r\n\r\n")).startswith(b"HTTP/1.1 404")
        assert (await ask(b"POST / HTTP/1.1\r\n\r\n")).startswith(b"HTTP/1.1 400")
        assert (await ask(b"garbage\r\n\r\n")).startswith(b"HTTP/1.1 400")
    finally:
        server.close()
        await server.wait_closed()
