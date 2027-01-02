"""Exercise independent loopback MCP sessions against a disposable 723-item snapshot.

Use a fresh copy under .runtime/isolated-root and create .disposable-load-test
inside that copy. Never link a live data directory. Run with --output RUN1
and the optional --source path/to/src. Only timings and outcomes go to
.runtime/RUN1.jsonl. Each invocation adds synthetic events to the copy.
"""
from __future__ import annotations

import argparse
import collections
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import http.client
import json
import logging
import math
import os
from pathlib import Path
import socket
import sqlite3
import statistics
import sys
import threading
import time
from unittest.mock import patch
from uuid import uuid4

HERE = Path(__file__).resolve().parents[2]
DATA = HERE / ".runtime" / "isolated-root"
TOOLS = ("resolve_task", "search_capabilities", "get_capability_card")
ARGS = ({"task_text": "请使用 humanizer 技能润色这份文稿"},
        {"query": "润色", "limit": 3}, {"capability_id": "humanizer", "capability_type": "skill"})
LEVELS = (1, 3, 5, 10)


class Client:
    def __init__(self, port):
        self.port = port
        self.headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        info, session = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                                "clientInfo": {"name": "ach-test", "version": "1"}})
        self.headers.update({"Mcp-Session-Id": session, "MCP-Protocol-Version": info["protocolVersion"]})
        self.rpc("notifications/initialized", {}, notify=True)

    def rpc(self, method, params, *, notify=False, drop=False, slow=False, timeout=90):
        request = dict(jsonrpc="2.0", method=method, params=params)
        if not notify:
            request["id"] = uuid4().hex
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request("POST", "/mcp", json.dumps(request).encode(), self.headers)
            if drop:
                time.sleep(.06)
                return None
            response = conn.getresponse()
            assert response.status in (200, 202)
            mime = response.getheader("Content-Type", "")
            if slow:
                assert mime.startswith("text/event-stream")
                parts = []
                while chunk := response.read(2048):
                    parts.append(chunk)
                    time.sleep(.02)
                raw = b"".join(parts)
            else:
                raw = response.read()
            if notify:
                return None
            if mime.startswith("text/event-stream"):
                raw = b"\n".join(line[5:].strip() for line in raw.splitlines() if line.startswith(b"data:"))
            msg = json.loads(raw)
            assert msg["id"] == request["id"] and "error" not in msg
            return msg["result"], response.getheader("Mcp-Session-Id")
        finally:
            conn.close()

    def call(self, name, args, **options):
        reply = self.rpc("tools/call", dict(name=name, arguments=args), **options)
        if reply is None:
            return "disconnected", {}
        data = reply[0]
        if data.get("isError"):
            msg = str(data.get("content"))
            if "changed during" in msg:
                return "invalidated", {}
            return ("locked" if "database is locked" in msg else "tool_error"), {}
        value = data.get("structuredContent") or json.loads(data["content"][0]["text"])
        if value.get("ok") is False:
            return ("locked" if "locked" in str(value) else "refused"), {}
        return "ok", value

    def close(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=8)
        try:
            conn.request("DELETE", "/mcp", headers=self.headers)
            conn.getresponse().read()
        finally:
            conn.close()


@contextmanager
def listener(server, stream):
    import uvicorn
    server.settings.json_response = not stream
    server.settings.streamable_http_path = "/mcp"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        assert port > 10000
        sock.listen(64)
        runner = uvicorn.Server(uvicorn.Config(server.streamable_http_app(), log_level="error", access_log=False))
        thread = threading.Thread(target=runner.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 15
            while not runner.started and time.monotonic() < deadline:
                time.sleep(.01)
            assert runner.started
            yield port
        finally:
            runner.should_exit = True
            thread.join(30)
            assert not thread.is_alive()


def summary(rows):
    times = sorted(row["ms"] for row in rows)

    def pct(n):
        return times[math.ceil(n * len(times)) - 1]

    return dict(n=len(rows), p50=round(statistics.median(times), 2), p95=pct(.95), p99=pct(.99),
                over2s=sum(ms > 2000 for ms in times), outcomes=dict(collections.Counter(r["status"] for r in rows)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=HERE / "src")
    parser.add_argument("--output", required=True)
    parser.add_argument("--scenario", choices=["all", "warm", "invalidate", "entry", "change", "drop", "usage", "slow", "deadline"],
                        default="all")
    opt = parser.parse_args()
    catalog = DATA / ".review-choice-library"
    if not __debug__ or not opt.output.isalnum():
        parser.error("enable assertions and use an alphanumeric run label")
    if (catalog.resolve() != catalog or not (DATA / ".disposable-load-test").is_file()
            or any(path.is_symlink() for path in DATA.rglob("*"))
            or len(list((catalog / "entries").glob("*/*/entry.json"))) != 723):
        parser.error("expected a marked, disposable copy with 723 entries and no symlinks")
    sys.path.insert(0, str(opt.source.resolve()))
    from ach.review_choice_library import ReviewChoiceLibrary
    from ach.server.mcp_server import create_server
    from ach import __file__ as code
    assert Path(code).resolve().parent == opt.source.resolve() / "ach"

    def loopback_only(event, args):
        if event == "socket.connect" and not (args[1][0] == "127.0.0.1" and args[1][1] > 10000):
            raise RuntimeError("only ephemeral loopback connections are allowed")

    sys.addaudithook(loopback_only)
    logging.disable(logging.WARNING)
    log = (HERE / ".runtime" / (opt.output + ".jsonl")).open("x", encoding="utf-8")
    marker = catalog / (".load-" + uuid4().hex)
    original = ReviewChoiceLibrary.search
    guard = threading.Lock()
    target = catalog / "entries/skills/humanizer/entry.json"
    verify = ReviewChoiceLibrary._verify_complete
    scans = checks = 0
    inject = False

    def counted(library, *args, **kwargs):
        nonlocal scans
        with guard:
            scans += 1
        return original(library, *args, **kwargs)

    def change_entry():
        # Change the disposable receipt's metadata. Never replace its contents.
        st = target.stat()
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000), follow_symlinks=False)

    def verified(library, item_id, *args, **kwargs):
        nonlocal checks, inject
        with guard:
            checks += 1
            if inject and item_id == "skills/humanizer":
                change_entry()
                inject = False
        return verify(library, item_id, *args, **kwargs)

    def batch(clients, name, event=None, binding=None):
        barrier = threading.Barrier(len(clients))
        previous, previous_checks = scans, checks

        def one(i):
            idx = i % 3
            tool, args = TOOLS[idx], ARGS[idx]
            if name == "deadline":
                tool, args = TOOLS[0], ARGS[0]
            elif name == "change":
                idx = i % 2
                tool, args = TOOLS[idx], ARGS[idx]
            elif name == "usage":
                tool = "report_usage"
                args = dict(capability_type="skill", capability_id="humanizer", read_binding=binding,
                            event_id=event, usage_mode="pilot", outcome="success", agent="load-fixture")
            elif name in ("slow", "drop"):
                tool = "search_capabilities"
                args = {"query": "", "detail": "full", "limit": 20}
            barrier.wait(timeout=15)
            start = time.perf_counter()
            try:
                status, result = clients[i].call(tool, args, slow=name == "slow", drop=name == "drop",
                                                 timeout=2 if name == "deadline" else 90)
                if status == "ok":
                    if name == "usage":
                        assert result["event_id"] == event
                        status = result["status"]
                    elif tool == "resolve_task":
                        assert [c["id"] for c in result["selected"]] == ["humanizer"]
                    elif tool == "search_capabilities":
                        assert result["items"] and (name == "slow" or any(c["id"] == "humanizer" for c in result["items"]))
                    else:
                        assert result["id"] == "humanizer" and "body" not in result
            except Exception as error:
                status = type(error).__name__
            return dict(tool=tool, status=status, ms=round((time.perf_counter() - start) * 1000, 2))

        with ThreadPoolExecutor(max_workers=len(clients)) as pool:
            rows = list(pool.map(one, range(len(clients))))
        info = dict(scenario=name, clients=len(clients), scans=scans - previous,
                    checks=checks - previous_checks, **summary(rows))
        print(json.dumps({**info, "calls": rows}), file=log, flush=True)
        print(name, len(clients), info["scans"], info["p95"], info["outcomes"], flush=True)
        outcomes = info["outcomes"]
        if name == "usage":
            assert outcomes.get("recorded") == 1 and outcomes.get("duplicate", 0) == len(rows) - 1
        elif name == "deadline":
            assert set(outcomes) <= {"ok", "TimeoutError"}, info
        elif name == "change":
            assert outcomes.get("invalidated") and set(outcomes) <= {"ok", "invalidated"}
        else:
            expected = "disconnected" if name == "drop" else "ok"
            assert outcomes == {expected: len(rows)}, info

    try:
        with (patch.object(ReviewChoiceLibrary, "search", counted),
              patch.object(ReviewChoiceLibrary, "_verify_complete", verified)):
            for stream in (False, True):
                scenarios = ("slow",) if stream else ("warm", "invalidate", "entry", "drop", "usage", "change", "deadline")
                if opt.scenario != "all" and opt.scenario not in scenarios:
                    continue
                app = create_server(DATA)
                with listener(app, stream) as port:
                    probe = Client(port)
                    status, plan = probe.call(TOOLS[0], ARGS[0])
                    assert status == "ok"
                    binding = plan["selected"][0]["read_binding"]
                    for name in scenarios:
                        if opt.scenario not in ("all", name):
                            continue
                        for level in ((3,) if name == "deadline" else LEVELS):
                            clients = [Client(port) for _ in range(level)]
                            if name == "invalidate":
                                marker.write_text(uuid4().hex)
                            if name in ("entry", "change", "deadline"):
                                change_entry()
                                inject = name == "change"
                            event = str(uuid4())
                            batch(clients, name, event, binding)
                            if name == "change":
                                assert not inject
                                assert probe.call(TOOLS[0], ARGS[0])[0] == "ok"
                            if name in ("drop", "slow", "deadline"):
                                batch([probe], "recover-" + name)
                            if name == "usage":
                                from ach.feedback import usage_database_path
                                uri = usage_database_path(DATA).as_uri() + "?mode=ro"
                                with closing(sqlite3.connect(uri, uri=True)) as db:
                                    sql = "SELECT COUNT(*) FROM usage_events WHERE event_id=?"
                                    assert db.execute(sql, (event,)).fetchone() == (1,)
                            for client in clients:
                                client.close()
                    probe.close()
    finally:
        marker.unlink(missing_ok=True)
        log.close()


if __name__ == "__main__":
    main()
