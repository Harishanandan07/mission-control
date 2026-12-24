// Mission Control — the page logic. Plain JavaScript, no framework, no build step.
//
// How it works in one paragraph:
//   The server turns PatchPilot's files into JSON. This script polls it:
//   - /api/runs/<id>?since=N every second  -> new events of the selected run
//   - /api/runs every 3 seconds            -> run history (and new runs to follow)
//   - /api/bench every 15 seconds          -> benchmark board
//   Every event goes through applyEvent(), which updates the feed, the file list
//   and the pipeline stages. The stage cards only get CSS classes; style.css
//   decides what "active", "passed" and "failed" look like.
//
// Security note: all text from the event files is put on the page with
// textContent, never innerHTML, so a file name like "<script>" is shown, not run.

"use strict";

const STAGES = ["issue", "agent", "edit", "tests", "result"];
const TOOL_STAGES = new Set(["list_files", "read_file", "search_code", "edit_file"]);
const POLL_MS = 1000;
const RUNS_MS = 3000;
const BENCH_MS = 15000;
const REPLAY_MS = 320;           // gap between events when replaying an old run
const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

// Everything the page knows lives in this one object.
const state = {
  runs: [],               // rows for the run history
  bench: null,            // latest benchmark result
  runId: null,            // selected run
  since: 0,               // how many event lines we already have for it
  done: false,            // saw the run's `finish` event
  follow: true,           // jump to new runs automatically
  queue: [],              // events waiting to be shown (replay mode)
  replayTimer: null,
  loadToken: 0,           // bumps on every run switch, so old fetches are ignored
  loading: false,         // selectRun() is fetching; the poll loop must wait
  stages: {},             // pipeline stage -> idle | active | passed | failed
  counts: null,           // tool calls, edits, test runs of the selected run
  files: new Map(),       // path -> {reads, edits, bad, ranges}
  lastTests: null,        // "ok" / "fail" of the latest test run in Kage
  tries: 1,
  inBench: false,
  online: true,
};

const $ = (sel) => document.querySelector(sel);

// ------------------------------------------------------------------ helpers

async function api(path) {
  const res = await fetch(path, { cache: "no-store" });
  if (!res.ok) throw new Error(`${path}: HTTP ${res.status}`);
  return res.json();
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function fmtTime(ts, withMs) {
  const d = new Date(ts);
  if (isNaN(d)) return "";
  const hms = d.toLocaleTimeString([], { hour12: false });
  return withMs ? `${hms}.${String(d.getMilliseconds()).padStart(3, "0")}` : hms;
}

function fmtDate(ts) {
  const d = new Date(ts);
  if (isNaN(d)) return "";
  return d.toLocaleDateString([], { month: "short", day: "numeric" }) + " " + fmtTime(ts);
}

function fmtSecs(s) {
  if (s === null || s === undefined) return "–";
  return s < 10 ? s.toFixed(2) + " s" : s.toFixed(1) + " s";
}

function setConn(kind, text) {
  const c = $("#conn");
  c.className = "conn conn-" + kind;
  $("#conn-text").textContent = text;
}

// ------------------------------------------------------------------ pipeline stages

// Which part of the pipeline wrote the event (the server already maps older files).
function component(e) {
  return e.component || "?";
}

function freshCounts() {
  return { tools: 0, edits: 0, refused: 0, testRuns: 0, testFails: 0 };
}

function setStage(key, value, detail) {
  state.stages[key] = value;
  const card = document.querySelector(`.step[data-step="${key}"]`);
  card.classList.remove("idle", "active", "passed", "failed");
  card.classList.add(value);
  card.querySelector(".state-text").textContent = value;
  if (detail !== undefined) card.querySelector(".stage-detail").textContent = detail;
  // The arrow into a stage lights up once the run has reached that stage.
  const arrow = document.querySelector(`.arrow[data-to="${key}"]`);
  if (arrow) {
    arrow.classList.toggle("on", value === "active" || value === "passed");
    arrow.classList.toggle("bad", value === "failed");
  }
}

const IDLE_TEXT = {
  issue: "waiting for a bug",
  agent: "not started",
  edit: "no edits yet",
  tests: "not run yet",
  result: "waiting for the run to finish",
};

function resetStages() {
  state.counts = freshCounts();
  STAGES.forEach((k) => setStage(k, "idle", IDLE_TEXT[k]));
  renderCounts();
  resetBanner();
}

function plural(n, one, many) { return `${n} ${n === 1 ? one : many}`; }

function renderCounts() {
  const c = state.counts;
  const put = (key, text) => { document.querySelector(`.step[data-step="${key}"] .stage-count`).textContent = text; };
  put("issue", state.runId ? ((state.runs.find((r) => r.id === state.runId) || {}).bug || "") : "");
  put("agent", c.tools ? `${plural(c.tools, "tool call", "tool calls")} · try ${state.tries}` : "");
  put("edit", c.edits || c.refused ? [c.edits ? plural(c.edits, "edit", "edits") : "", c.refused ? `${c.refused} refused` : ""].filter(Boolean).join(" · ") : "");
  put("tests", c.testRuns ? `${plural(c.testRuns, "run", "runs")}${c.testFails ? ` · ${c.testFails} failed` : ""}` : "");
  put("result", "");
}

// The rules that turn one event into stage states (see README "Pipeline rules").
function updateStages(e) {
  const { stage, status } = e;
  const detail = e.detail || "";
  const c = state.counts;
  if (stage === "start" && component(e) === "agent") {
    setStage("issue", "passed", detail || "bug report loaded");
    setStage("agent", "active", "exploring the code");
  } else if (stage === "edit_file") {
    c.tools++;
    setStage("agent", "active", `edit_file · ${detail.split(/\s+/)[0] || ""}`);
    if (status === "fail") { c.refused++; setStage("edit", "failed", detail); }
    else { c.edits++; setStage("edit", "passed", detail); }
  } else if (TOOL_STAGES.has(stage)) {
    c.tools++;
    setStage("agent", "active", detail ? `${stage} · ${detail}` : stage);
  } else if (stage === "run_tests") {
    if (status === "start") { c.testRuns++; setStage("tests", "active", "running in the sandbox…"); }
    else {
      if (status === "fail") c.testFails++;
      setStage("tests", status === "ok" ? "passed" : "failed", detail);
      state.lastTests = status;
    }
  } else if (stage === "retry") {
    // Edit and Tests keep showing their last real result until the new attempt changes them.
    setStage("agent", "active", detail || "trying again");
  } else if (stage === "error") {
    setStage("agent", "failed", detail || "error");
    setStage("result", "failed", "the run stopped with an error");
  } else if (stage === "pr" && status === "ok") {
    setStage("result", state.stages.result === "idle" ? "passed" : state.stages.result, "pull request opened");
  } else if (stage === "finish") {
    const approved = status === "ok" && state.lastTests === "ok";
    setStage("agent", status === "ok" ? "passed" : "failed", status === "ok" ? "agent finished" : "agent gave up");
    setStage("result", approved ? "passed" : "failed", approved ? "tests pass after the fix" : "bug not fixed");
    showBanner(approved, e);
  }
  renderCounts();
}

function resetBanner() {
  const b = $("#banner");
  b.className = "banner banner-idle";
  $("#banner-text").textContent = state.runId ? "IN PROGRESS" : "AWAITING RESULT";
  $("#banner-sub").textContent = "the verdict appears when the run finishes";
}

function showBanner(approved, e) {
  const b = $("#banner");
  b.className = "banner " + (approved ? "ok" : "bad");
  $("#banner-text").textContent = approved ? "FIX APPROVED" : "FIX FAILED";
  $("#banner-sub").textContent = approved
    ? `tests passed in Kage · try ${state.tries}`
    : `not fixed after ${state.tries} ${state.tries === 1 ? "try" : "tries"}`;
  if (approved && e.detail && e.detail !== "tests pass") {   // the model's own explanation of its fix
    $("#summary-text").textContent = e.detail;
    $("#summary-box").hidden = false;
  }
}

// ------------------------------------------------------------------ feed

function feedIsAtBottom() {
  const f = $("#feed");
  return f.scrollHeight - f.scrollTop - f.clientHeight < 40;
}

function addFeedRow(e, animate) {
  const feed = $("#feed");
  const stick = feedIsAtBottom();   // decide BEFORE adding, or the new row changes the answer
  const li = el("li");
  li.dataset.component = component(e);
  if (animate && !reduceMotion) li.classList.add("new");
  if (e.status === "fail") li.classList.add("fail");
  if (e.stage === "finish" || e.stage === "start") li.classList.add("milestone");
  if (e.stage === "retry") li.classList.add("retry-row");

  const icon = e.status === "ok" ? "✓" : e.status === "fail" ? "✗" : "▸";
  li.append(
    el("span", "t", fmtTime(e.ts, true)),
    el("span", "tag", "[" + String(component(e)).toUpperCase() + "]"),
    el("span", "stage", e.stage || ""),
    el("span", "ic " + (e.status || ""), icon),
    el("span", "d", e.detail || ""),
  );
  li.querySelector(".ic").setAttribute("aria-label", e.status || "");
  feed.append(li);
  $("#feed-empty").hidden = true;

  // Auto-scroll, unless the reader scrolled up to look at something.
  if (stick) feed.scrollTop = feed.scrollHeight;
  else $("#jump-btn").hidden = false;
}

// ------------------------------------------------------------------ files

// PatchPilot details look like "mathkit/stats.py lines 1-40" (read_file)
// or "mathkit/stats.py" / "mathkit/stats.py -> ERROR: ..." (edit_file).
function trackFile(e) {
  if (e.stage !== "read_file" && e.stage !== "edit_file") return;
  const detail = e.detail || "";
  const path = detail.split(/\s+/)[0];
  if (!path) return;
  const f = state.files.get(path) || { reads: 0, edits: 0, bad: 0, ranges: [] };
  if (e.status === "fail") f.bad++;
  else if (e.stage === "read_file") {
    f.reads++;
    const m = detail.match(/lines\s+(\S+)/);
    if (m && !f.ranges.includes(m[1])) f.ranges.push(m[1]);
  } else f.edits++;
  state.files.set(path, f);
  renderFiles();
}

function renderFiles() {
  const ul = $("#files");
  ul.replaceChildren();
  for (const [path, f] of state.files) {
    const li = el("li", f.edits ? "edited" : "");
    li.append(el("div", "path", path));
    const meta = el("div", "meta");
    if (f.reads) meta.append(el("span", "chip read", `read ×${f.reads}`));
    if (f.edits) meta.append(el("span", "chip edit", `edited ×${f.edits}`));
    if (f.bad) meta.append(el("span", "chip bad", `refused ×${f.bad}`));
    li.append(meta);
    if (f.ranges.length) li.append(el("div", "ranges", "lines " + f.ranges.join(", ")));
    ul.append(li);
  }
  $("#files-empty").hidden = state.files.size > 0;
  $("#files-count").textContent = state.files.size ? `${state.files.size} file${state.files.size > 1 ? "s" : ""}` : "";
}

// ------------------------------------------------------------------ one event

function applyEvent(e, animate) {
  if (e.stage === "retry") {
    const m = (e.detail || "").match(/attempt (\d+)/);
    state.tries = m ? Number(m[1]) : state.tries + 1;
  }
  if (e.stage === "finish") state.done = true;
  addFeedRow(e, animate);
  trackFile(e);
  updateStages(e);
  updateRunHeader();
}

function updateRunHeader() {
  const run = state.runs.find((r) => r.id === state.runId);
  $("#run-bug").textContent = run ? run.bug : state.runId ? "…" : "—";
  $("#run-id").textContent = state.runId || "waiting for a run";
  $("#run-try").textContent = state.runId ? `try ${state.tries}` : "";
  const pill = $("#run-status");
  let status = "idle", text = "no run";
  if (state.runId) {
    if (!state.done || state.queue.length) { status = "running"; text = state.queue.length ? "replay" : "running"; }
    else if (state.stages.result === "passed") { status = "fixed"; text = "fixed"; }
    else { status = "failed"; text = "failed"; }
    if (!state.done && run && run.status === "incomplete") { status = "incomplete"; text = "incomplete"; }
  }
  pill.className = "pill pill-" + status;
  pill.textContent = text;
  $("#bench-chip").hidden = !(state.runId && state.inBench);
  if (state.runId && !state.done && $("#banner").classList.contains("banner-idle")) {
    $("#banner-text").textContent = "IN PROGRESS";
  }
}

// ------------------------------------------------------------------ selecting / replaying a run

function stopReplay() {
  clearTimeout(state.replayTimer);
  state.replayTimer = null;
  state.queue = [];
  $("#replay-note").hidden = true;
  $("#skip-btn").hidden = true;
}

async function selectRun(runId, { replay = false } = {}) {
  stopReplay();
  const token = ++state.loadToken;
  // Without this flag the 1-second poll could fetch the same events at the same
  // time and every event would show up twice.
  state.loading = true;
  Object.assign(state, { runId, since: 0, done: false, files: new Map(), lastTests: null, tries: 1 });
  state.inBench = !!(state.bench && state.bench.runs || []).find(
    (r) => r.bug_id === (state.runs.find((x) => x.id === runId) || {}).bug);
  $("#feed").replaceChildren();
  $("#feed-empty").hidden = false;
  $("#jump-btn").hidden = true;
  $("#summary-box").hidden = true;
  renderFiles();
  resetStages();
  updateRunHeader();
  renderHistory();

  let data;
  try {
    data = await api(`/api/runs/${encodeURIComponent(runId)}?since=0`);
  } catch (err) {
    if (token === state.loadToken) state.loading = false;
    return goOffline(err);
  }
  if (token !== state.loadToken) return;     // the user clicked another run meanwhile
  state.loading = false;
  state.since = data.next;
  if (replay && !reduceMotion && data.events.length > 1) {
    // Drip-feed the stored events so the pipeline animates like a live run.
    state.queue = data.events.slice();
    $("#replay-note").hidden = false;
    $("#skip-btn").hidden = false;
    replayStep(token);
  } else {
    data.events.forEach((e) => applyEvent(e, false));
  }
  updateRunHeader();
}

function replayStep(token) {
  if (token !== state.loadToken) return;
  const e = state.queue.shift();
  if (e) applyEvent(e, true);
  if (state.queue.length) {
    // Pause a bit longer on test runs and retries, like the real thing.
    const slow = e && (e.stage === "run_tests" || e.stage === "retry") ? 1.8 : 1;
    state.replayTimer = setTimeout(() => replayStep(token), REPLAY_MS * slow);
  } else {
    stopReplay();
    updateRunHeader();
  }
}

function skipReplay() {
  const rest = state.queue;
  stopReplay();
  rest.forEach((e) => applyEvent(e, false));
  updateRunHeader();
}

// ------------------------------------------------------------------ polling loops

function goOffline(err) {
  console.warn(err);
  state.online = false;
  setConn("off", "offline");
}

function goOnline() {
  if (!state.online) state.online = true;
  const live = state.runId && !state.done;
  setConn(live ? "live" : "idle", live ? "live" : "watching");
}

// New events of the selected run. Asking "since=N" means each poll only
// carries the new lines, so a 500-event run costs the same per second as a 5-event one.
async function pollRun() {
  if (state.runId && !state.done && !state.loading && state.queue.length === 0) {
    const token = state.loadToken;
    try {
      const data = await api(`/api/runs/${encodeURIComponent(state.runId)}?since=${state.since}`);
      if (token === state.loadToken) {
        state.since = data.next;
        data.events.forEach((e) => applyEvent(e, true));
        goOnline();
      }
    } catch (err) {
      goOffline(err);
    }
  }
  setTimeout(pollRun, POLL_MS);
}

async function pollRuns() {
  try {
    const data = await api("/api/runs");
    const known = new Set(state.runs.map((r) => r.id));
    state.runs = data.runs;
    renderHistory();
    goOnline();
    const newest = state.runs[0];
    const firstLoad = state.runId === null;
    if (newest && state.follow && (firstLoad || (!known.has(newest.id) && newest.id !== state.runId))) {
      // A new run started: watch it live. On first load, replay the newest run
      // (unless it is still running, then just catch up and keep polling).
      selectRun(newest.id, { replay: firstLoad && newest.status !== "running" });
    }
    updateRunHeader();
  } catch (err) {
    goOffline(err);
  }
  setTimeout(pollRuns, RUNS_MS);
}

async function pollBench() {
  try {
    state.bench = await api("/api/bench");
    renderBench();
  } catch (err) {
    // 404 = no benchmark yet; that is not "offline".
    if (String(err).includes("404")) {
      $("#bench-empty").hidden = false;
      $("#bench-grid").hidden = true;
    }
  }
  setTimeout(pollBench, BENCH_MS);
}

// ------------------------------------------------------------------ run history table

function renderHistory() {
  const tbody = $("#history tbody");
  tbody.replaceChildren();
  for (const r of state.runs) {
    const tr = el("tr");
    tr.tabIndex = 0;
    tr.setAttribute("aria-label", `Replay run ${r.id} for ${r.bug}, ${r.status}`);
    if (r.id === state.runId) tr.classList.add("selected");
    const st = el("td");
    st.append(el("span", "pill pill-" + r.status, r.status));
    tr.append(st, el("td", "", r.bug), el("td", "mono", r.id), el("td", "", fmtDate(r.started)),
              el("td", "num", String(r.tries)), el("td", "num", String(r.steps)),
              el("td", "num", fmtSecs(r.duration_s)));
    const open = () => {
      setFollow(false);
      selectRun(r.id, { replay: r.status !== "running" });
    };
    tr.addEventListener("click", open);
    tr.addEventListener("keydown", (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); open(); } });
    tbody.append(tr);
  }
}

function setFollow(on) {
  state.follow = on;
  $("#follow-btn").setAttribute("aria-pressed", String(on));
}

// ------------------------------------------------------------------ benchmark board

function renderBench() {
  const b = state.bench;
  if (!b) return;
  $("#bench-empty").hidden = true;
  $("#bench-grid").hidden = false;
  $("#b-rate").textContent = Math.round((b.success_rate || 0) * 100) + "%";
  $("#b-fixed").textContent = `${b.fixed} of ${b.total} bugs fixed`;
  $("#b-model").textContent = b.model || "?";
  const fixed = (b.runs || []).filter((r) => r.fixed);
  const avg = (key) => fixed.length ? fixed.reduce((s, r) => s + (r[key] || 0), 0) / fixed.length : null;
  $("#b-tries").textContent = fixed.length ? avg("tries").toFixed(2) : "–";
  $("#b-calls").textContent = fixed.length ? avg("tool_calls").toFixed(1) : "–";
  $("#b-secs").textContent = fixed.length ? avg("duration_s").toFixed(1) : "–";
  $("#bench-source").textContent = [b.source, b.finished ? fmtDate(b.finished) : ""].filter(Boolean).join(" · ");
  $("#b-note").hidden = !b.note;
  $("#b-note").textContent = b.note || "";

  barChart($("#chart-op"), b.by_operator || {}, "operator");
  barChart($("#chart-seed"), b.by_seed || {}, "seed");

  const tbody = $("#bench-table tbody");
  tbody.replaceChildren();
  for (const r of b.runs || []) {
    const tr = el("tr");
    tr.tabIndex = 0;
    const fixedCell = el("td", r.fixed ? "yes" : "no", r.fixed ? "✓" : "✗");
    fixedCell.setAttribute("aria-label", r.fixed ? "fixed" : "not fixed");
    if (r.error) fixedCell.title = r.error;
    tr.append(el("td", "mono", r.bug_id), fixedCell, el("td", "num", String(r.tries)),
              el("td", "num", String(r.tool_calls)), el("td", "num", fmtSecs(r.duration_s)));
    const open = () => {
      const run = state.runs.find((x) => x.bug === r.bug_id);   // runs are newest first
      if (run) { setFollow(false); selectRun(run.id, { replay: true }); window.scrollTo({ top: 0, behavior: reduceMotion ? "auto" : "smooth" }); }
    };
    tr.addEventListener("click", open);
    tr.addEventListener("keydown", (ev) => { if (ev.key === "Enter") open(); });
    tbody.append(tr);
  }
  // The selected run may only now be known to be part of the batch.
  if (state.runId && !state.inBench) {
    const run = state.runs.find((x) => x.id === state.runId);
    state.inBench = !!(run && (b.runs || []).find((r) => r.bug_id === run.bug));
  }
}

// A horizontal bar chart drawn by hand as SVG: one row per key,
// a grey track for "total" and a green bar for "fixed". No chart library.
function barChart(container, groups, what) {
  const NS = "http://www.w3.org/2000/svg";
  const rows = Object.entries(groups)
    .map(([label, v]) => ({ label, total: v.total || 0, fixed: v.fixed || 0 }))
    .sort((a, b) => b.total - a.total || b.fixed / b.total - a.fixed / a.total || a.label.localeCompare(b.label));
  const width = Math.max(260, container.clientWidth || 360);
  const rowH = 40, labelW = 118, valueW = 64, barH = 18, top = 6;
  const barW = width - labelW - valueW;
  const maxTotal = Math.max(1, ...rows.map((r) => r.total));
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("viewBox", `0 0 ${width} ${rows.length * rowH + top + 2}`);
  svg.setAttribute("aria-hidden", "true");   // the text summary below is what screen readers get

  const add = (tag, attrs, text) => {
    const n = document.createElementNS(NS, tag);
    for (const k in attrs) n.setAttribute(k, attrs[k]);
    if (text !== undefined) n.textContent = text;
    svg.append(n);
    return n;
  };
  rows.forEach((r, i) => {
    const y = top + i * rowH;
    const tw = (r.total / maxTotal) * barW;       // bar length = number of bugs of this kind
    const fw = (r.fixed / maxTotal) * barW;       // green part = how many were fixed
    add("text", { x: 0, y: y + barH - 4, class: "lbl" }, r.label);
    add("rect", { x: labelW, y, width: barW, height: barH, rx: 3, class: "track" });
    add("rect", { x: labelW, y, width: Math.max(tw, 2), height: barH, rx: 3, class: "miss" });
    if (r.fixed) add("rect", { x: labelW, y, width: fw, height: barH, rx: 3, class: "fill" });
    add("text", { x: width, y: y + barH - 4, class: "val", "text-anchor": "end" },
        `${r.fixed}/${r.total}`);
  });

  container.replaceChildren(svg);
  const key = el("div", "chart-key");
  const k1 = el("span"); const i1 = el("i"); i1.style.background = "var(--ok)"; k1.append(i1, "fixed");
  const k2 = el("span"); const i2 = el("i"); i2.style.background = "var(--fail)"; i2.style.opacity = ".55"; k2.append(i2, "not fixed");
  key.append(k1, k2);
  container.append(key);
  container.setAttribute("aria-label", `Bugs fixed by ${what}: ` +
    rows.map((r) => `${r.label} ${r.fixed} of ${r.total}`).join(", "));
}

// ------------------------------------------------------------------ start

function init() {
  resetStages();
  $("#follow-btn").addEventListener("click", () => {
    setFollow(!state.follow);
    if (state.follow && state.runs[0] && state.runs[0].id !== state.runId) {
      selectRun(state.runs[0].id, { replay: state.runs[0].status !== "running" });
    }
  });
  $("#skip-btn").addEventListener("click", skipReplay);
  $("#jump-btn").addEventListener("click", () => {
    const f = $("#feed");
    f.scrollTop = f.scrollHeight;
    $("#jump-btn").hidden = true;
  });
  $("#feed").addEventListener("scroll", () => { if (feedIsAtBottom()) $("#jump-btn").hidden = true; });

  let resizeTimer;
  window.addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(renderBench, 150);   // bar widths depend on the card width
  });

  api("/api/health").then((h) => { $("#demo-badge").hidden = !h.demo; }).catch(() => {});
  // Bench first (so we know which bugs were part of a batch), then the loops.
  pollBench().finally(() => { pollRuns(); pollRun(); });
}

init();
