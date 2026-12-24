"""Mission Control server.

A tiny web server built only from the Python standard library. It does two jobs:

1. Serves the dashboard page from static/ (index.html, style.css, app.js).
2. Answers a small JSON API by *reading files* that PatchPilot writes:
     events/<run_id>.jsonl      one JSON event per line, appended while a run happens
     results/bench-*.json       one benchmark summary per `patchpilot bench`

Mission Control never talks to PatchPilot directly. Files are the interface:
PatchPilot does not need to know the dashboard exists, and the dashboard keeps
working (on old runs) when PatchPilot is not running at all.

Run:   python3 server.py                 -> http://127.0.0.1:8080
       python3 server.py --demo          replays sample runs as if live (no API key needed)
"""

import argparse
import json
import random
import re
import shutil
import signal
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
STATIC_DIR = HERE / "static"
SAMPLE_EVENTS = HERE / "sample-data" / "events"
SAMPLE_RESULTS = HERE / "sample-data" / "results"

# Run ids become file names, so only allow letters, digits, '-' and '_'.
# No '.' and no '/' means "../../etc/passwd" can never match: path traversal
# is impossible by construction, before we ever touch the file system.
RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")

# Older event files used a "gem" field with different names instead of "component".
# They are translated on read, so old runs keep working.
LEGACY_COMPONENT = {"shadow": "kage", "swarm": "batch", "mind": "agent",
                    "trial": "bugforge", "sight": "dashboard"}

# A run with no `finish` event whose file has not changed for this long is
# probably dead (PatchPilot crashed or was stopped), not still running.
STALE_SECONDS = 300


# ---------------------------------------------------------------- reading files

def read_events(path, since=0):
    """Return (events after line `since`, number of complete lines).

    PatchPilot appends one line per event. If we read while it is in the middle
    of writing, the last line may be cut off (no trailing newline yet). We only
    count lines that end with '\\n', so a half-written line is simply picked up
    on the next poll instead of crashing the JSON parser.
    """
    data = Path(path).read_bytes()
    complete = data.split(b"\n")[:-1]   # the piece after the last '\n' is unfinished (or empty)
    events = []
    for line in complete[since:]:
        try:
            e = json.loads(line)
            if not isinstance(e, dict):
                raise ValueError("not an object")
        except ValueError:
            # A broken line still counts as a line, so the `since` numbers stay
            # stable; we just show it as an error event instead of dropping it.
            events.append({"component": "dashboard", "stage": "error", "status": "fail",
                           "detail": "unreadable event line", "ts": ""})
            continue
        events.append(normalize_event(e))
    return events, len(complete)


def normalize_event(e):
    """Old files: {"gem": "mind"} -> {"component": "agent"} (same key position)."""
    if "component" in e or "gem" not in e:
        return e
    return {("component" if k == "gem" else k):
            (LEGACY_COMPONENT.get(v, v) if k == "gem" else v) for k, v in e.items()}


def summarize_run(path):
    """One row for the run list, worked out from the run's events."""
    events, _ = read_events(path)
    first = events[0] if events else {}
    last = events[-1] if events else {}
    finish = next((e for e in reversed(events) if e.get("stage") == "finish"), None)
    if finish:
        status = "fixed" if finish.get("status") == "ok" else "failed"
    elif time.time() - Path(path).stat().st_mtime > STALE_SECONDS:
        status = "incomplete"
    else:
        status = "running"
    # Steps = tool calls the model made + caged test runs. (Not exactly PatchPilot's
    # "tool_calls": the events do not say which test runs the model asked for.)
    tool_stages = {"list_files", "read_file", "search_code", "edit_file"}
    steps = sum(1 for e in events if e.get("stage") in tool_stages)
    steps += sum(1 for e in events if e.get("stage") == "run_tests" and e.get("status") == "start")
    return {
        "id": Path(path).stem,
        "bug": first.get("bug_id", "?"),
        "status": status,
        "started": first.get("ts", ""),
        "last": last.get("ts", ""),
        "duration_s": seconds_between(first.get("ts"), last.get("ts")),
        "tries": 1 + sum(1 for e in events if e.get("stage") == "retry"),
        "steps": steps,
        "events": len(events),
        "error": any(e.get("stage") == "error" for e in events),
    }


def parse_ts(ts):
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S.%fZ")
    except (TypeError, ValueError):
        return None


def seconds_between(a, b):
    ta, tb = parse_ts(a), parse_ts(b)
    return round((tb - ta).total_seconds(), 2) if ta and tb else None


def list_runs(events_dir):
    runs = []
    for p in Path(events_dir).glob("*.jsonl"):
        if not RUN_ID_RE.match(p.stem):
            continue  # a file we could not serve anyway
        try:
            runs.append(summarize_run(p))
        except OSError:
            continue  # deleted between glob() and read: skip it
    # Newest first. Ids start with the time (r-YYYYMMDD-HHMMSS-...), but the
    # first event's timestamp is the more reliable sort key.
    runs.sort(key=lambda r: (r["started"], r["id"]), reverse=True)
    return runs


def latest_bench(results_dir):
    """The newest bench-*.json (names contain the timestamp, so sorting by name
    sorts by time). Fall back to sample-bench.json so a fresh clone shows something."""
    results_dir = Path(results_dir)
    files = sorted(results_dir.glob("bench-*.json"))
    if not files and (results_dir / "sample-bench.json").is_file():
        files = [results_dir / "sample-bench.json"]
    for f in reversed(files):           # newest first; skip a file that is half-written
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        data["source"] = f.name
        return data
    return None


# ---------------------------------------------------------------- HTTP handler

class Handler(SimpleHTTPRequestHandler):
    """Static files come from SimpleHTTPRequestHandler (it already refuses paths
    outside its directory). Anything under /api/ is answered by us."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(STATIC_DIR), **kwargs)

    def log_message(self, fmt, *args):
        # The page polls every second; logging every poll would flood the terminal.
        if not self.path.startswith("/api/"):
            super().log_message(fmt, *args)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path.startswith("/api/"):
            try:
                self.handle_api(url)
            except Exception as e:  # never let one bad request kill the page
                self.send_json({"error": f"server error: {e}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        super().do_GET()

    def handle_api(self, url):
        cfg = self.server.cfg
        parts = url.path.strip("/").split("/")      # ["api", "runs", "<id>"]
        if parts == ["api", "health"]:
            self.send_json({"ok": True, "demo": cfg["demo"],
                            "events_dir": str(cfg["events_dir"]),
                            "results_dir": str(cfg["results_dir"])})
        elif parts == ["api", "runs"]:
            self.send_json({"runs": list_runs(cfg["events_dir"])})
        elif len(parts) == 3 and parts[:2] == ["api", "runs"]:
            self.send_run(parts[2], parse_qs(url.query))
        elif parts == ["api", "bench"]:
            bench = latest_bench(cfg["results_dir"])
            if bench is None:
                self.send_json({"error": "no benchmark results yet"}, HTTPStatus.NOT_FOUND)
            else:
                self.send_json(bench)
        else:
            self.send_json({"error": "unknown endpoint"}, HTTPStatus.NOT_FOUND)

    def send_run(self, run_id, query):
        if not RUN_ID_RE.match(run_id):
            self.send_json({"error": "bad run id"}, HTTPStatus.BAD_REQUEST)
            return
        try:
            since = int(query.get("since", ["0"])[0])
        except ValueError:
            since = -1
        if since < 0:
            self.send_json({"error": "since must be a whole number >= 0"}, HTTPStatus.BAD_REQUEST)
            return
        path = Path(self.server.cfg["events_dir"]) / f"{run_id}.jsonl"
        if not path.is_file():
            self.send_json({"error": "run not found"}, HTTPStatus.NOT_FOUND)
            return
        events, total = read_events(path, since)
        done = any(e.get("stage") == "finish" for e in events)
        # `next` is what the page sends as ?since= on its next poll.
        self.send_json({"run_id": run_id, "since": since, "next": max(total, since),
                        "events": events, "done": done})

    def send_json(self, obj, status=HTTPStatus.OK):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        # Live data: the browser must ask us every time, never reuse an old answer.
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


def make_server(events_dir, results_dir, host="127.0.0.1", port=8080, demo=False):
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True     # Ctrl+C should not wait for open connections
    server.cfg = {"events_dir": Path(events_dir), "results_dir": Path(results_dir), "demo": demo}
    return server


# ---------------------------------------------------------------- demo mode

# How long (seconds) each kind of step "takes" in the replay. Roughly what a real
# model run feels like: thinking before each tool call, tests take a moment.
DEMO_DELAY = {"start": 0.8, "list_files": 1.2, "search_code": 1.4, "read_file": 1.6,
              "edit_file": 2.2, "run_tests": 1.0, "retry": 1.2, "finish": 1.4, "error": 1.5, "pr": 1.0}
# Runs to replay, in order: retry-then-fixed, failed, first-try, three tries.
DEMO_BUGS = ["mathkit-002", "strkit-001", "listkit-004", "textstats-002"]


def now_iso():
    t = datetime.now(timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


class DemoReplayer(threading.Thread):
    """Pretends to be PatchPilot: copies sample runs into a fresh events file,
    one line at a time, with pauses. The dashboard reads that file exactly as
    it would read a real run, so the demo tests the real code path."""

    def __init__(self, events_dir, sources, pause_between=8.0, speed=1.0):
        super().__init__(daemon=True)
        self.events_dir = Path(events_dir)
        self.sources = sources
        self.pause_between = pause_between
        self.speed = speed
        self.stop_flag = threading.Event()

    def run(self):
        i = 0
        while not self.stop_flag.is_set() and self.sources:
            self.replay(self.sources[i % len(self.sources)])
            i += 1
            self.stop_flag.wait(self.pause_between)

    def replay(self, source):
        events, _ = read_events(source)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        run_id = f"r-{stamp}-{random.randrange(16**4):04x}"
        out = self.events_dir / f"{run_id}.jsonl"
        for e in events:
            delay = DEMO_DELAY.get(e.get("stage"), 1.0)
            if e.get("stage") == "run_tests" and e.get("status") == "start":
                delay = 0.6   # tests start right after the edit; the result takes longer
            if self.stop_flag.wait(delay / self.speed):
                return
            e = dict(e, ts=now_iso(), run_id=run_id)
            with open(out, "a", encoding="utf-8") as f:
                f.write(json.dumps(e, separators=(",", ":")) + "\n")


def pick_dir(preferred, fallback, pattern):
    """Use PatchPilot's folder if it exists and has data, else our sample data."""
    if preferred.is_dir() and any(preferred.glob(pattern)):
        return preferred
    return fallback


def _raise_keyboard_interrupt(signum, frame):
    raise KeyboardInterrupt


def main(argv=None):
    ap = argparse.ArgumentParser(description="Mission Control: live dashboard for PatchPilot runs")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--host", default="127.0.0.1",
                    help="default 127.0.0.1 = only this computer can open the page")
    ap.add_argument("--events", help="folder with <run_id>.jsonl files (default ../patchpilot/events)")
    ap.add_argument("--results", help="folder with bench-*.json files (default ../patchpilot/results)")
    ap.add_argument("--demo", action="store_true",
                    help="replay the sample runs as if they were happening live")
    ap.add_argument("--demo-speed", type=float, default=1.0, help="2 = replay twice as fast")
    args = ap.parse_args(argv)

    replayer, tmp = None, None
    if args.demo:
        # Demo works on a throw-away copy so the sample files are never changed.
        tmp = Path(tempfile.mkdtemp(prefix="mission-control-demo-"))
        src = Path(args.events) if args.events else SAMPLE_EVENTS
        for f in src.glob("*.jsonl"):
            shutil.copy(f, tmp / f.name)
        events_dir = tmp
        results_dir = Path(args.results) if args.results else SAMPLE_RESULTS
        by_bug = {}
        for f in sorted(src.glob("*.jsonl")):
            evs, _ = read_events(f)
            if evs:
                by_bug.setdefault(evs[0].get("bug_id"), f)
        sources = [by_bug[b] for b in DEMO_BUGS if b in by_bug] or sorted(src.glob("*.jsonl"))
        replayer = DemoReplayer(events_dir, sources, speed=max(0.1, args.demo_speed))
    else:
        events_dir = Path(args.events) if args.events else pick_dir(
            HERE.parent / "patchpilot" / "events", SAMPLE_EVENTS, "*.jsonl")
        results_dir = Path(args.results) if args.results else pick_dir(
            HERE.parent / "patchpilot" / "results", SAMPLE_RESULTS, "*.json")

    if not Path(events_dir).is_dir():
        print(f"[DASHBOARD] events folder not found: {events_dir}", file=sys.stderr)
        return 1
    server = make_server(events_dir, results_dir, args.host, args.port, demo=args.demo)
    print(f"[DASHBOARD] events  : {events_dir}")
    print(f"[DASHBOARD] results : {results_dir}")
    if replayer:
        print("[DASHBOARD] demo mode: replaying sample runs as if live")
        replayer.start()
    print(f"[DASHBOARD] Mission Control on http://{args.host}:{args.port}  (Ctrl+C to stop)")
    # `kill` (SIGTERM) should clean up like Ctrl+C does, so the demo's temp folder is removed.
    signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[DASHBOARD] bye")
    finally:
        if replayer:
            replayer.stop_flag.set()
        server.server_close()
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
