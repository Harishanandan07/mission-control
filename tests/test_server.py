"""Tests for server.py. Standard library only: python3 -m unittest discover -s tests -t .

Each test class starts a real server on a free port with temporary folders,
then talks to it over HTTP, the same way the page does.
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402

HERE = Path(__file__).resolve().parent.parent


def event(i, stage="read_file", status="ok", component="agent", run_id="r-test", bug="mathkit-001"):
    return {"ts": f"2026-12-24T10:00:{i:02d}.000Z", "run_id": run_id, "bug_id": bug,
            "component": component, "stage": stage, "status": status, "detail": f"step {i}"}


def write_run(folder, run_id, events, tail=""):
    path = Path(folder) / f"{run_id}.jsonl"
    with open(path, "w", encoding="utf-8") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")
        f.write(tail)          # e.g. a half-written last line
    return path


class ServerTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.events = self.tmp / "events"
        self.results = self.tmp / "results"
        self.events.mkdir()
        self.results.mkdir()
        self.srv = server.make_server(self.events, self.results, port=0)  # port 0 = any free port
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def get(self, path):
        """Return (status, headers, parsed JSON or raw bytes)."""
        url = f"http://127.0.0.1:{self.port}{path}"
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                body, status, headers = r.read(), r.status, r.headers
        except urllib.error.HTTPError as e:
            body, status, headers = e.read(), e.code, e.headers
        if headers.get("Content-Type", "").startswith("application/json"):
            return status, headers, json.loads(body)
        return status, headers, body


class TestHealthAndStatic(ServerTestCase):
    def test_health(self):
        status, headers, data = self.get("/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(headers["Cache-Control"], "no-store")

    def test_index_page_served(self):
        status, _, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn(b"Mission Control", body)

    def test_unknown_api(self):
        status, _, data = self.get("/api/nothing")
        self.assertEqual(status, 404)
        self.assertIn("error", data)


class TestRuns(ServerTestCase):
    def test_empty_list(self):
        status, _, data = self.get("/api/runs")
        self.assertEqual(status, 200)
        self.assertEqual(data["runs"], [])

    def test_list_and_status(self):
        write_run(self.events, "r-a", [event(1, "start", "start"), event(2), event(3, "finish", "ok")])
        write_run(self.events, "r-b", [event(5, "start", "start", bug="strkit-001"),
                                       event(6, "retry", "start"), event(7, "finish", "fail")])
        write_run(self.events, "r-c", [event(9, "start", "start", bug="listkit-002")])
        _, _, data = self.get("/api/runs")
        by_id = {r["id"]: r for r in data["runs"]}
        self.assertEqual(by_id["r-a"]["status"], "fixed")
        self.assertEqual(by_id["r-b"]["status"], "failed")
        self.assertEqual(by_id["r-b"]["tries"], 2)
        self.assertEqual(by_id["r-c"]["status"], "running")
        self.assertEqual(by_id["r-a"]["bug"], "mathkit-001")
        # newest first (by first event time)
        self.assertEqual([r["id"] for r in data["runs"]], ["r-c", "r-b", "r-a"])

    def test_old_unfinished_run_is_incomplete(self):
        p = write_run(self.events, "r-old", [event(1, "start", "start")])
        old = time.time() - server.STALE_SECONDS - 60
        os.utime(p, (old, old))
        _, _, data = self.get("/api/runs")
        self.assertEqual(data["runs"][0]["status"], "incomplete")

    def test_events_and_since_paging(self):
        write_run(self.events, "r-page", [event(i) for i in range(5)])
        _, _, d0 = self.get("/api/runs/r-page?since=0")
        self.assertEqual(len(d0["events"]), 5)
        self.assertEqual(d0["next"], 5)
        self.assertFalse(d0["done"])
        _, _, d3 = self.get("/api/runs/r-page?since=3")
        self.assertEqual([e["detail"] for e in d3["events"]], ["step 3", "step 4"])
        _, _, d5 = self.get("/api/runs/r-page?since=5")
        self.assertEqual(d5["events"], [])
        self.assertEqual(d5["next"], 5)
        # since beyond the end: no events, and next never goes backwards
        _, _, d9 = self.get("/api/runs/r-page?since=9")
        self.assertEqual(d9["events"], [])
        self.assertEqual(d9["next"], 9)

    def test_polling_sees_appended_lines(self):
        p = write_run(self.events, "r-live", [event(0), event(1)])
        _, _, d = self.get("/api/runs/r-live?since=0")
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(event(2, "finish", "ok")) + "\n")
        _, _, d2 = self.get(f"/api/runs/r-live?since={d['next']}")
        self.assertEqual(len(d2["events"]), 1)
        self.assertTrue(d2["done"])

    def test_half_written_last_line_is_ignored(self):
        write_run(self.events, "r-half", [event(0), event(1)], tail='{"ts":"2026-12-24T10:00:0')
        _, _, d = self.get("/api/runs/r-half?since=0")
        self.assertEqual(len(d["events"]), 2)
        self.assertEqual(d["next"], 2)          # the half line is not counted yet
        # PatchPilot finishes writing the line: the next poll gets it.
        with open(self.events / "r-half.jsonl", "a", encoding="utf-8") as f:
            f.write('2.000Z","component":"agent","stage":"edit_file","status":"ok","detail":"x"}\n')
        _, _, d2 = self.get("/api/runs/r-half?since=2")
        self.assertEqual(len(d2["events"]), 1)
        self.assertEqual(d2["events"][0]["stage"], "edit_file")

    def test_broken_complete_line_keeps_numbering(self):
        p = self.events / "r-bad.jsonl"
        p.write_text(json.dumps(event(0)) + "\nnot json\n" + json.dumps(event(2)) + "\n")
        _, _, d = self.get("/api/runs/r-bad?since=0")
        self.assertEqual(d["next"], 3)
        self.assertEqual(d["events"][1]["stage"], "error")
        self.assertEqual(d["events"][2]["detail"], "step 2")

    def test_legacy_gem_field_is_mapped(self):
        # Older event files used a "gem" field with different names; they must still load.
        old = {"ts": "2026-12-22T10:00:00.000Z", "run_id": "r-old", "bug_id": "mathkit-001",
               "gem": "shadow", "stage": "run_tests", "status": "ok", "detail": "passed"}
        (self.events / "r-old.jsonl").write_text(json.dumps(old) + "\n" +
                                                json.dumps(dict(old, gem="mind", stage="finish")) + "\n")
        _, _, d = self.get("/api/runs/r-old?since=0")
        self.assertEqual([e["component"] for e in d["events"]], ["kage", "agent"])
        self.assertNotIn("gem", d["events"][0])
        self.assertEqual(list(d["events"][0])[:4], ["ts", "run_id", "bug_id", "component"])

    def test_not_found(self):
        status, _, d = self.get("/api/runs/r-missing")
        self.assertEqual(status, 404)

    def test_bad_since(self):
        write_run(self.events, "r-x", [event(0)])
        for q in ("-1", "abc", "1.5"):
            status, _, _ = self.get(f"/api/runs/r-x?since={q}")
            self.assertEqual(status, 400, q)


class TestTraversal(ServerTestCase):
    def setUp(self):
        super().setUp()
        # A secret file next to the events folder that must never be served.
        (self.tmp / "secret.jsonl").write_text(json.dumps(event(0)) + "\n")

    def test_run_id_traversal_rejected(self):
        for bad in ("..%2Fsecret", "..", "a.b", "%2E%2E%2Fsecret", "x%00y"):
            status, _, data = self.get(f"/api/runs/{bad}")
            self.assertIn(status, (400, 404), bad)
            self.assertNotIn("events", data if isinstance(data, dict) else {}, bad)

    def test_raw_dotdot_path(self):
        # http.client would normalise "..", so send the raw request line ourselves.
        import socket
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            s.sendall(b"GET /api/runs/../../secret HTTP/1.0\r\n\r\n")
            reply = s.recv(4096)
        self.assertNotIn(b'"events"', reply)

    def test_static_traversal(self):
        import socket
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            s.sendall(b"GET /../server.py HTTP/1.0\r\n\r\n")
            reply = b""
            while chunk := s.recv(4096):
                reply += chunk
        self.assertNotIn(b"RUN_ID_RE", reply)

    def test_run_id_regex(self):
        self.assertTrue(server.RUN_ID_RE.match("r-20261224-082916-d698"))
        self.assertTrue(server.RUN_ID_RE.match("sample-mathkit-002"))
        for bad in ("../x", "a/b", "a.jsonl", "", "x" * 101, "a b"):
            self.assertFalse(server.RUN_ID_RE.match(bad), bad)


class TestBench(ServerTestCase):
    def test_no_bench(self):
        status, _, data = self.get("/api/bench")
        self.assertEqual(status, 404)

    def test_sample_fallback(self):
        (self.results / "sample-bench.json").write_text(json.dumps({"total": 4, "fixed": 3}))
        _, _, data = self.get("/api/bench")
        self.assertEqual(data["source"], "sample-bench.json")

    def test_latest_bench_wins(self):
        (self.results / "sample-bench.json").write_text(json.dumps({"total": 1}))
        (self.results / "bench-20261222-101010.json").write_text(json.dumps({"total": 2}))
        (self.results / "bench-20261224-090000.json").write_text(json.dumps({"total": 3}))
        _, _, data = self.get("/api/bench")
        self.assertEqual(data["total"], 3)
        self.assertEqual(data["source"], "bench-20261224-090000.json")

    def test_half_written_bench_skipped(self):
        (self.results / "bench-20261222-101010.json").write_text(json.dumps({"total": 2}))
        (self.results / "bench-20261224-090000.json").write_text('{"total": ')
        _, _, data = self.get("/api/bench")
        self.assertEqual(data["total"], 2)


class TestSampleData(unittest.TestCase):
    """The shipped sample data must follow the shared event format (README, "API")."""

    def test_sample_events_valid(self):
        files = sorted((HERE / "sample-data" / "events").glob("*.jsonl"))
        self.assertGreaterEqual(len(files), 6)
        outcomes = set()
        for f in files:
            events, n = server.read_events(f)
            self.assertEqual(len(events), n)
            for e in events:
                self.assertIn(e["component"], {"kage", "batch", "agent", "bugforge", "dashboard"})
                self.assertIn(e["stage"], {"start", "list_files", "read_file", "search_code", "edit_file",
                                           "run_tests", "retry", "pr", "finish", "error"})
                self.assertIn(e["status"], {"start", "ok", "fail"})
                self.assertEqual(e["run_id"], f.stem)
            s = server.summarize_run(f)
            outcomes.add((s["status"], s["tries"] > 1))
        # fixed first try, fixed after retry, failed
        self.assertIn(("fixed", False), outcomes)
        self.assertIn(("fixed", True), outcomes)
        self.assertIn("failed", {o[0] for o in outcomes})

    def test_sample_bench_consistent(self):
        b = json.loads((HERE / "sample-data" / "results" / "sample-bench.json").read_text())
        self.assertEqual(b["total"], len(b["runs"]))
        self.assertEqual(b["fixed"], sum(r["fixed"] for r in b["runs"]))
        self.assertEqual(sum(v["total"] for v in b["by_operator"].values()), b["total"])
        self.assertEqual(sum(v["total"] for v in b["by_seed"].values()), b["total"])


class TestDemoReplayer(unittest.TestCase):
    def test_replay_writes_a_new_run(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            src = write_run(tmp, "r-src", [event(0, "start", "start"), event(1), event(2, "finish", "ok")])
            out = tmp / "out"
            out.mkdir()
            # speed=1000 turns the ~1 s pauses into ~1 ms, so the test is instant.
            rep = server.DemoReplayer(out, [src], speed=1000)
            rep.replay(src)
            files = list(out.glob("*.jsonl"))
            self.assertEqual(len(files), 1)
            events, n = server.read_events(files[0])
            self.assertEqual(n, 3)
            self.assertEqual(events[0]["run_id"], files[0].stem)   # fresh id, matches file name
            self.assertTrue(server.RUN_ID_RE.match(files[0].stem))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
