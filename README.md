# Mission Control — live dashboard for PatchPilot

> Live view of PatchPilot runs and benchmark results: every step the AI agent takes, every test run in Kage, every benchmark number.

![Demo: a run that fails its tests, retries and gets FIX APPROVED](docs/demo.gif)

*Replaying `r-20261224-082916-d698` from `sample-data/`, slowed down: a recorded PatchPilot run with the scripted model and tests in Kage.*

Mission Control is the dashboard of a four-project AI bug-fixing pipeline, built from scratch:

| Project | What it does |
|---|---|
| [Kage](https://github.com/Harishanandan07/kage) | container runtime in C (`kage run`, `kage batch`); the only thing that runs untrusted code |
| [PatchPilot](https://github.com/Harishanandan07/patchpilot) | LLM agent that reads a bug, edits code, proves the fix with tests |
| [BugForge](https://github.com/Harishanandan07/bugforge) | generates the bugs (mutation testing) |
| **Mission Control** | this dashboard |

- **Plain HTML, CSS and JavaScript.** No framework, no build step, no npm, no CDN. Open the files and read them.
- **Python 3.10+ standard library only** for the server (`http.server`). Nothing to install.
- **Reads files, never talks to PatchPilot.** It shows whatever is in `events/*.jsonl` and `results/bench-*.json`.

---

## What the page shows

| Section | Where the data comes from |
|---|---|
| **Pipeline** — five stage cards joined by arrows: **Issue → Agent (PatchPilot) → Edit → Tests in Kage → Result**. Each card is *idle* (dim), *active* (pulsing blue), *passed* (solid green) or *failed* (red), with the latest detail and counters (tool calls, edits, test runs). A **FIX APPROVED** / **FIX FAILED** verdict appears at the top right when the run ends. | events of the selected run |
| **Live run feed** — every event with time, component tag (`[AGENT]`, `[KAGE]`, …), stage and detail. Auto-scrolls unless you scrolled up. | `GET /api/runs/<id>?since=N` every second |
| **Files the agent touched** — each file read or edited, how often, which line ranges, refused edits, and the agent's summary of its fix. | `read_file` / `edit_file` events |
| **Benchmark board** — success rate, results by mutation operator and by seed (hand-drawn SVG bars), averages for fixed bugs. | `GET /api/bench` |
| **Benchmark runs** + **Run history** — click a row to replay that run step by step. | `GET /api/runs` |

### Pipeline rules

| Stage | active when | passed when | failed when |
|---|---|---|---|
| Issue | — | the run's `start` event arrives (shows the bug title) | — |
| Agent | the agent is working (tool calls, retries) | `finish` ok | `finish` fail or an `error` event |
| Edit | — | an `edit_file` succeeded | an `edit_file` was refused |
| Tests in Kage | `run_tests` started | the latest test run passed | the latest test run failed |
| Result | — | the run finished **and** its tests passed | the fix did not survive the tests, or the run hit an error |

The arrow into a stage lights up green once the run has reached it (red if that stage failed). A **benchmark run**
chip shows when the bug is part of the latest benchmark file.

**FIX APPROVED** = `finish` ok **and** the last test run in Kage passed. Anything else at the end is **FIX FAILED**.

| Live run (first test run failed, agent retrying, tests running again) | Failed run |
|---|---|
| ![live](docs/screenshots/01-live-run.png) | ![failed](docs/screenshots/03-fix-failed.png) |

![Benchmark board](docs/screenshots/04-benchmark-board.png)

---

## Run it

### Demo (no API key, no PatchPilot needed)

```bash
git clone https://github.com/Harishanandan07/mission-control
cd mission-control
python3 server.py --demo            # open http://127.0.0.1:8080
```

`--demo` copies `sample-data/events/` into a temp folder and then *plays PatchPilot*: it appends the events of
four sample runs to new `.jsonl` files, one line at a time with realistic pauses, forever. The page reads them
exactly like a real run. `--demo-speed 2` plays twice as fast.

### Alongside PatchPilot (the real thing)

Clone the repos next to each other:

```
~/kage   ~/patchpilot   ~/mission-control
```

```bash
cd ~/mission-control && python3 server.py           # terminal 1: dashboard
cd ~/patchpilot && PP_PROVIDER=scripted python3 -m patchpilot bench examples/bugs --workers 2   # terminal 2
```

By default the server reads `../patchpilot/events` and `../patchpilot/results`. If those folders don't exist or
are empty it falls back to `sample-data/`. Point it anywhere with flags:

```
python3 server.py [--port 8080] [--host 127.0.0.1] [--events DIR] [--results DIR] [--demo] [--demo-speed X]
```

It binds to **127.0.0.1** by default, so only your own computer can open it.

### Tests

```bash
python3 -m unittest discover -s tests -t .      # 24 tests, standard library only
```

They start a real server on a free port with temporary folders and check: every endpoint, `since=N` paging,
lines appended between polls, a **half-written last line**, a broken line in the middle, run-id **path traversal**
(`..%2F`, raw `../` request lines, static `/../server.py`), bad `since` values, older event files, stale runs, the bench file choice
(newest `bench-*.json`, half-written file skipped, `sample-bench.json` fallback), the sample data's format, and the demo replayer.

---

## How it works

```
 PatchPilot                                 Mission Control
 ──────────                                 ───────────────
 EventLog.emit() ──append──► events/r-…jsonl ──read──► server.py ──JSON──► app.js ──► page
 bench           ──write───► results/bench-…json ─┘    (http.server)       polls every 1 s
```

| File | Job |
|---|---|
| `server.py` | Serves `static/` and the API. Reads JSONL safely, summarises runs, picks the latest bench file, runs the demo replayer. |
| `static/index.html` | Page layout, including the pipeline stage cards (`<li class="step" data-step="…">`). |
| `static/style.css` | Dark theme, stage state looks (dim / pulse / solid green / red), responsive layout, reduced-motion support. |
| `static/app.js` | Polling loops, `applyEvent()` (feed + files + pipeline state machine), replay, hand-drawn SVG bar charts. |
| `sample-data/` | 9 sample runs and a sample benchmark (see below). |
| `tests/test_server.py` | Server tests. |

### API

All responses are JSON with `Cache-Control: no-store`.

| Endpoint | Returns |
|---|---|
| `GET /api/health` | `{"ok": true, "demo": false, "events_dir": "…", "results_dir": "…"}` |
| `GET /api/runs` | `{"runs": [{"id", "bug", "status", "started", "last", "duration_s", "tries", "steps", "events", "error"}]}`, newest first. `status` = `running` / `fixed` / `failed` / `incomplete` (no `finish` and the file is untouched for 5 minutes). |
| `GET /api/runs/<id>?since=N` | `{"run_id", "since", "next", "events": [...], "done"}`: the events after line N. Send `next` as `since` on the next poll. `400` for a bad id or `since`, `404` if the run doesn't exist. |
| `GET /api/bench` | The newest `results/bench-*.json` (format: PatchPilot's results file) plus `"source"` (file name). Falls back to `sample-bench.json`; `404` if there is nothing. |

Event line format (shared with PatchPilot):

```json
{"ts":"2026-12-24T08:29:17.005Z","run_id":"r-20261224-082916-d698","bug_id":"mathkit-002","component":"kage","stage":"run_tests","status":"fail","detail":"failed in 51 ms"}
```

| Field | Values |
|---|---|
| `component` | which part wrote the event: `kage`, `batch`, `agent`, `bugforge`, `dashboard` |
| `stage` | `start`, `list_files`, `read_file`, `search_code`, `edit_file`, `run_tests`, `retry`, `pr`, `finish`, `error` |
| `status` | `start`, `ok`, `fail` |
| `detail` | one line of text |

### Design decisions

- **Polling instead of WebSockets.** One small GET per second is nothing for a local tool, needs no extra protocol or
  library, and recovers by itself if the server restarts. `?since=N` keeps each poll small no matter how long the run is.
  For many viewers or sub-second updates I'd switch to Server-Sent Events (one-way server → browser is all we need).
- **Files are the interface.** PatchPilot writes JSONL because appending a line is cheap and crash-safe; the
  dashboard only reads. Neither knows the other's code, each can be tested alone, and `cat` is a debugger.
- **Half-written lines are not errors.** Only lines ending in `\n` count. A line PatchPilot is still writing is
  picked up on the next poll. A broken *complete* line becomes an error event so line numbers stay stable.
- **Safe paths by construction.** Run ids must match `^[A-Za-z0-9_-]{1,100}$` (no `.` or `/`) before any file is
  opened. Static files are served only from `static/`.
- **No HTML injection.** Event text is inserted with `textContent`, never `innerHTML`.
- **Logic vs. look.** `app.js` only sets a class (`idle/active/passed/failed`) on each stage card; CSS draws the state.
- **Accessible.** Each stage's state is also written as text with an icon (colour is never the only signal), ARIA
  labels on the pipeline, charts and tables, keyboard-selectable rows, a skip link, and `prefers-reduced-motion` turns off every animation
  and replays instantly.
- **No external requests.** System fonts, inline SVG, no CDN; the page works offline.

### Sample data (honest label)

- `r-20261224-*` (4 runs) come from a **real** run of `PP_PROVIDER=scripted python3 -m patchpilot bench examples/bugs --workers 2`
  on the build machine, with every test executed inside Kage (lite rootfs). Scripted = the model's moves are fixed in
  advance; these runs measure the pipeline, not a model.
- `r-20261223-*` (5 runs) are **handcrafted** in the same format to cover more cases: a first-try fix, a 3-try fix with a
  refused ambiguous edit, a 3-try failure, and a run that hit an API rate-limit error.
- `results/sample-bench.json` combines all 9 (6 fixed, 67%) and says so in its `note` field, which the board shows.

The real resume number comes from running PatchPilot's `bench` with a real model on BugForge's bugs; the board then
shows that file automatically.

---

## Limitations

- **One machine.** It reads local folders; there is no auth, so keep the default `127.0.0.1` binding.
- **Up to 1 s delay** (polling interval), and every open tab polls on its own.
- `/api/runs` re-reads every events file on each call (every 3 s). Fine for hundreds of runs; for thousands it should
  cache summaries by file modification time or move to a database.
- "Steps" in the run history is counted from events (tool calls + test runs in Kage), so it can differ slightly from
  PatchPilot's own `tool_calls` in the bench file.
- Batch mode has no events of its own in PatchPilot yet; the "benchmark run" chip is inferred from "this bug is in the benchmark file".
- Bench rows link to the latest run with the same bug id (the bench file has no run ids).
- Tested in headless Chrome at 1440×900 and 1280×800; not tested in Firefox or Safari.

## Interview concepts

- **Polling vs WebSockets vs SSE** and when to switch.
- **Append-only logs (JSON Lines)** as a simple, crash-safe interface between processes.
- **Incremental reads** with an offset (`since=N`) and handling a partially written record.
- **Path traversal** and allow-list validation.
- **XSS**: `textContent` vs `innerHTML`.
- **Race conditions in the browser**: two async fetches for the same data, solved with a loading flag and a request token.
- **SVG basics**: viewBox, paths, drawing a bar chart by hand.
- **Accessibility**: ARIA roles (`log`, `status`, `img`), not relying on colour alone, reduced motion.
- **State machines**: turning a stream of events into the state of each pipeline stage.

See `docs/INTERVIEW.md` for questions and answers, and `docs/NOTES.md` for the build diary.
