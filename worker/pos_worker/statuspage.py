"""A small local status page of a node: http://<node>:8099/ (and /status.json).

For the person next to the machine: is it running, connected to the coordinator,
working, and on what? Read-only, no secrets (no tokens, no enrollment code), no
controls: pausing, draining and updates stay in the control panel. Standard library
only; a malformed request gets a 400 and the connection is closed. Port setting:
POS_WORKER_STATUS_PORT (0 = off).
"""

import asyncio
import html
import json
import logging
import time
from typing import TYPE_CHECKING, Any

from pos_shared import memory
from pos_shared.version import __version__

if TYPE_CHECKING:
    from pos_worker.runtime import Worker

log = logging.getLogger(__name__)
MAX_REQUEST_BYTES = 8192


def snapshot(w: "Worker") -> dict[str, Any]:
    now = time.time()
    lim, slots = w.limits, w.slots
    by_type: dict[str, int] = {}
    for a in w.active.values():
        by_type[a.job.type] = by_type.get(a.job.type, 0) + 1
    hb = w.last_heartbeat_ok
    return {
        "version": __version__,
        "name": w.settings.name,
        "node_id": str(w.identity.node_id) if w.identity.node_id else None,
        "coordinator": w.settings.coordinator_url,
        "state": w.state.value,
        "quiet_until": w.quiet_until(),
        "quiet_hours": w.settings.quiet_hours,
        "compatible": w.compatible,
        "uptime_s": round(now - w.started_at),
        "connected": hb is not None and now - hb < 3 * w.heartbeat_interval + 15,
        "last_heartbeat_ago_s": round(now - hb) if hb else None,
        "last_heartbeat_error": w.last_heartbeat_error,
        "jobs_active": len(w.active),
        "jobs_active_by_type": by_type,
        "jobs_finished": w.jobs_finished,
        "results_waiting": w.spool.result_count(),
        "slots": {"http": slots.http, "browser": slots.browser},
        "resources": {
            "cpus": lim.cpu,
            "mem_limit_mb": round(lim.effective_mem / 2**20) if lim.effective_mem else None,
            "mem_used_mb": round(lim.mem_used / 2**20) if lim.mem_used else None,
            "load": lim.load,
            "disk_free_gb": round(lim.disk_free / 2**30, 1) if lim.disk_free else None,
            "worker_mb": round(rss / 2**20) if (rss := memory.rss_bytes()) else None,
        },
        "recent_log": list(w.log_buffer.lines)[-15:] if w.log_buffer else [],
    }


def _ago(s: int | None) -> str:
    if s is None:
        return "never"
    if s < 90:
        return f"{s} s ago"
    if s < 5400:
        return f"{s // 60} min ago"
    return f"{s // 3600} h ago"


CSS = """
:root{color-scheme:light dark;--bg:#f8fafc;--fg:#0f172a;--muted:#64748b;
  --line:#e2e8f0;--panel:#fff}
@media (prefers-color-scheme:dark){:root{--bg:#0b1120;--fg:#e2e8f0;
  --muted:#94a3b8;--line:#1e293b;--panel:#111827}}
body{margin:0;font:14px/1.5 system-ui,sans-serif;background:var(--bg);color:var(--fg)}
main{max-width:760px;margin:0 auto;padding:24px 16px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;
  padding:4px 16px;margin-top:16px}
h1{font-size:18px;margin:0}
.dot{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:8px}
table{width:100%;border-collapse:collapse}
th,td{text-align:left;padding:8px 0;border-bottom:1px solid var(--line);vertical-align:top}
tr:last-child th,tr:last-child td{border-bottom:0}
th{width:9rem;color:var(--muted);font-weight:500}
.m{color:var(--muted);font-size:12px} .w{color:#d97706}
pre{white-space:pre-wrap;font-size:12px;color:var(--muted)}
"""


def render(snap: dict[str, Any]) -> str:
    e = html.escape
    ok = snap["connected"] and snap["state"] == "running" and snap["compatible"]
    tone = "#16a34a" if ok else "#d97706"
    if not snap["compatible"]:
        headline = "coordinator too new or too old for this version"
    elif not snap["connected"]:
        headline = "not connected to the coordinator"
    elif snap["quiet_until"]:
        headline = f"quiet hours until {snap['quiet_until']}"
    else:
        headline = snap["state"]
    res, slots = snap["resources"], snap["slots"]
    node = f"{e(snap['name'] or '–')} <span class=m>{e(snap['node_id'] or 'not enrolled')}</span>"
    beat = _ago(snap["last_heartbeat_ago_s"])
    if snap["last_heartbeat_error"]:
        beat += f" <span class=w>{e(snap['last_heartbeat_error'])}</span>"
    running = "".join(f", {n} {e(t)}" for t, n in sorted(snap["jobs_active_by_type"].items()))
    jobs = (
        f"{snap['jobs_active']} running{running}; {snap['jobs_finished']:,} finished since "
        f"start; {snap['results_waiting']:,} results waiting to be sent"
    )
    load = res["load"] if res["load"] is not None else "?"
    machine = (
        f"{res['cpus']:g} CPUs, {res['mem_used_mb'] or '?'} of {res['mem_limit_mb'] or '?'} "
        f"MB RAM (the worker itself {res.get('worker_mb') or '?'} MB), load {load}, "
        f"{res['disk_free_gb'] or '?'} GB free"
    )
    rows = [
        ("Node", node),
        ("Version", e(snap["version"])),
        ("Coordinator", e(snap["coordinator"])),
        ("Last heartbeat", beat),
        ("Up for", _ago(snap["uptime_s"]).removesuffix(" ago")),
        ("Quiet hours", e(snap["quiet_hours"] or "none (set POS_WORKER_QUIET_HOURS)")),
        ("Jobs", jobs),
        ("Slots", f"{slots['http']} HTTP, {slots['browser']} browser"),
        ("Machine", machine),
    ]
    table = "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in rows)
    logs = "\n".join(e(line) for line in snap["recent_log"]) or "(nothing logged yet)"
    links = '<a href="/status.json">status.json</a> · controls are in the control panel'
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta http-equiv="refresh" content="10">'
        f"<title>Price of Size node: {e(headline)}</title><style>{CSS}</style></head>"
        "<body><main>"
        f'<h1><span class="dot" style="background:{tone}"></span>'
        f"The Price of Size node: {e(headline)}</h1>"
        f'<div class="m">refreshes every 10 s · {links}</div>'
        f'<div class="card"><table>{table}</table></div>'
        f'<div class="card"><pre>{logs}</pre></div>'
        "</main></body></html>"
    )


async def _handle(w: "Worker", reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
        if len(head) > MAX_REQUEST_BYTES:
            raise ValueError("request too large")
        parts = head.split(b"\r\n", 1)[0].split()
        if len(parts) != 3 or parts[0] not in (b"GET", b"HEAD"):
            raise ValueError("bad request")
        path = parts[1].split(b"?", 1)[0]
        if path == b"/status.json":
            body, ctype, code = json.dumps(snapshot(w)).encode(), "application/json", "200 OK"
        elif path in (b"/", b"/index.html"):
            body, ctype, code = render(snapshot(w)).encode(), "text/html; charset=utf-8", "200 OK"
        else:
            body, ctype, code = b"not found\n", "text/plain", "404 Not Found"
        writer.write(
            f"HTTP/1.1 {code}\r\nContent-Type: {ctype}\r\nContent-Length: {len(body)}\r\n"
            "Cache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\n"
            "Connection: close\r\n\r\n".encode()
        )
        if parts[0] == b"GET":
            writer.write(body)
    except (ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
        writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
    except Exception:  # the page must never take the worker down
        log.exception("status page request failed")
    finally:
        try:
            await writer.drain()
            writer.close()
            await writer.wait_closed()
        except Exception:  # noqa: BLE001 - the client went away
            pass


async def serve(w: "Worker", port: int, host: str = "0.0.0.0") -> asyncio.Server | None:
    if port <= 0:
        return None
    try:
        server = await asyncio.start_server(
            lambda r, wr: _handle(w, r, wr), host, port, limit=MAX_REQUEST_BYTES
        )
    except OSError as e:  # port taken: the worker runs on without its page
        log.warning("status page not started on port %d: %s", port, e)
        return None
    log.info("status page on port %d", port)
    return server
