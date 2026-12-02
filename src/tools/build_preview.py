#!/usr/bin/env python3
"""
Build output/preview/Grammar_Deck.html - a single-file, interactive preview of the improved deck:
every note rendered with the real card templates (Recall / Fill the gap / Read, front and back) under
the card settings of your choice, the complete changelog with word-level diffs, and the study guide +
import steps.

    python src/tools/build_preview.py      # reads output/notes.import.txt, output/changelog.json, output/templates/
"""
from __future__ import annotations

import csv
import io
import json
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent      # src/tools/
ROOT = HERE.parent.parent                   # the repository root
sys.path.insert(0, str(HERE.parent))
from ankifield import BASE_FIELDS, N_COLS, N_SLOTS, NEW_FIELDS, search_key_points, strip_html  # noqa: E402

IMPORT_FILE = ROOT / "output" / "notes.import.txt"
CHANGELOG = ROOT / "output" / "changelog.json"
TDIR = ROOT / "output" / "templates"
OUT = ROOT / "output" / "preview" / "Grammar_Deck.html"

FIELD_NAMES = BASE_FIELDS + NEW_FIELDS


def preview_safe(name: str, v: str) -> str:
    """Media that is not available in the preview gets a visible placeholder."""
    v = re.sub(r"\[sound:([^\]]+)\]", r'<span class="snd">[audio] \1</span>', v)
    if name in ("Notes", "Notes_Examples"):
        v = re.sub(r"<img[^>]*src=\"?([^\" >]+)\"?[^>]*>", r'<span class="img-ph">[image \1]</span>', v)
    return v


def load_notes() -> list[dict]:
    csv.field_size_limit(10**9)
    body = [line for line in IMPORT_FILE.open(encoding="utf-8") if not line.startswith("#")]
    rows = [r for r in csv.reader(io.StringIO("".join(body)), delimiter="\t", quotechar='"') if r]
    notes = []
    for i, r in enumerate(rows, 1):
        assert len(r) == N_COLS + len(NEW_FIELDS), len(r)
        fields = {name: preview_safe(name, r[3 + k]) for k, name in enumerate(FIELD_NAMES)}
        tags = r[-1]
        jp = [strip_html(fields[f"Sentence{k}_JP"]) for k in range(1, N_SLOTS + 1)]
        travel = [strip_html(fields[f"Holiday{k}_JP"]) for k in range(1, N_SLOTS + 1)]
        notes.append({
            "guid": r[0], "no": i, "f": fields, "tags": tags,
            "q": strip_html(fields["Question"]), "chapter": tags.replace("marked", "").strip(),
            "level": strip_html(fields["AI_Level"]), "forms": search_key_points(fields["SearchKey_Short"]),
            "jp": [x for x in jp + travel if x], "travel": sum(1 for x in travel if x),
        })
    return notes


def main() -> None:
    for f in (IMPORT_FILE, TDIR / "styling.css"):
        if not f.exists():
            sys.exit(f"{f} not found - run `python src/ankifield.py build` and `python src/tools/build_templates.py` first")
    notes = load_notes()
    changelog = json.loads(CHANGELOG.read_text(encoding="utf-8")) if CHANGELOG.exists() else {"stats": {}, "duplicates": {}, "notes": []}
    by_guid = {c["guid"]: c for c in changelog["notes"]}
    for n in notes:
        c = by_guid.get(n["guid"], {})
        n["changes"] = c.get("changes", [])
        n["final"] = c.get("final")
        n["dup"] = c.get("duplicate_of", "")
        n["off"] = bool(c.get("example_off_target"))
        n["retired"] = c.get("retired", "")
    templates = {}
    for i, t in enumerate(("recall", "cloze", "read"), 1):
        templates[t] = {"front": (TDIR / f"{i}_{t}_front.html").read_text(encoding="utf-8"),
                        "back": (TDIR / f"{i}_{t}_back.html").read_text(encoding="utf-8")}
    data = {
        "built": time.strftime("%Y-%m-%d %H:%M"),
        "notes": notes,
        "templates": templates,
        "css": (TDIR / "styling.css").read_text(encoding="utf-8"),
        "duplicates": changelog.get("duplicates", {}),
        "decisions": changelog.get("decisions", {"retired": [], "audio": []}),
        "fields": FIELD_NAMES,
    }
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    renderer = (HERE / "anki_render.js").read_text(encoding="utf-8")
    html = PAGE.replace("__GUIDE__", GUIDE).replace("__DATA__", payload).replace("__RENDERER__", renderer)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(html, encoding="utf-8")
    print(f"wrote {OUT} ({OUT.stat().st_size / 1e6:.1f} MB, {len(notes)} notes, {sum(n['travel'] for n in notes)} travel sentences)")


PAGE = r"""<title>Grammar Deck</title>
<style>
/* Layout: sticky top bar with three views. Cards = note rail + card stage (front/back iframes using the real Anki templates);
   Changes = summary tiles + per-note diffs; Guide = one reading column. */
:root {
  --bg: #f4f5f8;
  --surface: #ffffff;
  --fg: #1c2230;
  --muted: #5f6b7d;
  --line: #d9dee8;
  --ink: #244a86;        /* 藍 indigo: page accent */
  --ink-soft: #e4ecf9;
  --shu: #c62f52;        /* 朱 vermilion: grammar point, mirrors the card highlight */
  --shu-soft: #fbe9ee;
  --travel: #1971c2;
  --travel-soft: #e3f0fc;
  --ok: #2b8a3e;
  --warn: #9a6b11;
  --font-display: system-ui, sans-serif;
  --font-body: system-ui, sans-serif;
  --font-mono: ui-monospace, monospace;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    --bg: #13161c; --surface: #1b2029; --fg: #e7eaf0; --muted: #98a3b5; --line: #2c3340;
    --ink: #9fbcf0; --ink-soft: #1f2d45; --shu: #ff7a95; --shu-soft: #3a1f29; --travel: #74c0fc; --travel-soft: #1b2e45; --ok: #6ddf84; --warn: #f1b85a;
    color-scheme: dark;
  }
}
:root[data-theme="dark"] {
  --bg: #13161c; --surface: #1b2029; --fg: #e7eaf0; --muted: #98a3b5; --line: #2c3340;
  --ink: #9fbcf0; --ink-soft: #1f2d45; --shu: #ff7a95; --shu-soft: #3a1f29; --travel: #74c0fc; --travel-soft: #1b2e45; --ok: #6ddf84; --warn: #f1b85a;
  color-scheme: dark;
}
* { box-sizing: border-box; }
body { background: var(--bg); color: var(--fg); font-family: var(--font-body); font-size: 16px; line-height: 1.5; margin: 0; }
body::before { content: ""; position: fixed; inset: 0 0 auto; height: env(safe-area-inset-top, 0px); z-index: 10; background: var(--surface); }
h1, h2, h3, .display { font-family: var(--font-display); text-wrap: balance; }
a { color: var(--ink); }
button, select, input { font: inherit; color: inherit; }
button { cursor: pointer; }
:focus-visible { outline: 2px solid var(--ink); outline-offset: 2px; }
.mono { font-family: var(--font-mono); font-size: 0.85em; }

.top {
  position: sticky; top: env(safe-area-inset-top, 0px); z-index: 5;
  background: var(--surface); border-bottom: 1px solid var(--line);
  padding-block: 10px; padding-left: max(16px, env(safe-area-inset-left, 0px)); padding-right: max(16px, env(safe-area-inset-right, 0px));
  display: flex; flex-wrap: wrap; align-items: center; gap: 10px 20px;
}
.brand { display: flex; align-items: center; gap: 12px; min-width: 0; }
.brand .kanji { font-family: var(--font-display); font-weight: 700; font-size: 1.5rem; color: var(--shu); letter-spacing: 0.05em; }
.brand h1 { font-size: 1.15rem; margin: 0; font-weight: 700; }
.brand .sub { color: var(--muted); font-size: 0.85rem; }
.tabs { display: flex; gap: 4px; margin-left: auto; }
.tabs a { text-decoration: none; padding: 6px 12px; border-radius: 8px; color: var(--muted); font-weight: 600; }
.tabs a.active { background: var(--ink-soft); color: var(--ink); }

main { padding-block: 18px 40px; padding-left: max(16px, env(safe-area-inset-left, 0px)); padding-right: max(16px, env(safe-area-inset-right, 0px)); }

/* ---- cards view ---- */
.cards { display: grid; grid-template-columns: 330px minmax(0, 1fr); gap: 18px; align-items: start; }
.rail { background: var(--surface); border: 1px solid var(--line); border-radius: 12px; padding: 12px; position: sticky; top: calc(env(safe-area-inset-top, 0px) + 66px); max-height: calc(100vh - 90px); display: flex; flex-direction: column; min-width: 0; }
.rail input, .rail select { width: 100%; padding: 8px 10px; border: 1px solid var(--line); border-radius: 8px; background: var(--bg); margin-bottom: 8px; }
.rail .count { color: var(--muted); font-size: 0.8rem; margin: 2px 0 6px; }
.list { list-style: none; margin: 0; padding: 0; overflow-y: auto; flex: 1 1 auto; min-height: 0; }
.list li { padding: 7px 8px; border-radius: 8px; cursor: pointer; display: grid; grid-template-columns: auto 1fr auto; gap: 4px 8px; align-items: baseline; }
.list li:hover { background: var(--bg); }
.list li.active { background: var(--ink-soft); }
.list .no { color: var(--muted); font-family: var(--font-mono); font-size: 0.72rem; }
.list .lq { font-size: 0.9rem; line-height: 1.3; min-width: 0; }
.list .lc { grid-column: 2; color: var(--muted); font-size: 0.72rem; }
.badge { font-size: 0.68rem; font-weight: 700; padding: 1px 6px; border-radius: 999px; background: var(--shu-soft); color: var(--shu); white-space: nowrap; }
.badge.lvl { background: var(--ink-soft); color: var(--ink); }
.badge.trv { background: var(--travel-soft); color: var(--travel); }

.stage { min-width: 0; }
.note-head { display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px 12px; margin-bottom: 10px; }
.note-head h2 { font-size: 1.25rem; margin: 0; flex: 1 1 100%; }
.note-head .meta { color: var(--muted); font-size: 0.85rem; }
.controls { display: flex; flex-wrap: wrap; gap: 8px 14px; align-items: center; margin-bottom: 12px; }
.seg { display: inline-flex; border: 1px solid var(--line); border-radius: 10px; overflow: hidden; background: var(--surface); }
.seg button { border: 0; background: transparent; padding: 7px 14px; font-weight: 600; color: var(--muted); }
.seg button.active { background: var(--ink); color: #fff; }
.btn { border: 1px solid var(--line); background: var(--surface); padding: 7px 14px; border-radius: 10px; font-weight: 600; }
.btn:hover { border-color: var(--ink); color: var(--ink); }
.controls label { color: var(--muted); font-size: 0.85rem; display: inline-flex; gap: 6px; align-items: center; }
.controls select { padding: 5px 8px; border-radius: 8px; border: 1px solid var(--line); background: var(--surface); }
.settings { display: flex; flex-wrap: wrap; gap: 8px 14px; align-items: center; margin: -4px 0 12px; padding: 8px 12px; border: 1px dashed var(--line); border-radius: 10px; }
.settings .lbl { font-size: 0.75rem; letter-spacing: 0.1em; text-transform: uppercase; color: var(--muted); font-weight: 700; }
.sides { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 380px), 1fr)); gap: 14px; }
.side { background: var(--surface); border: 1px solid var(--line); border-radius: 12px; overflow: hidden; min-width: 0; }
.side-label { font-size: 0.7rem; letter-spacing: 0.12em; text-transform: uppercase; color: var(--muted); padding: 8px 12px; border-bottom: 1px solid var(--line); display: flex; justify-content: space-between; }
.side iframe { display: block; width: 100%; border: 0; min-height: 160px; background: #fff; }
.static { background: var(--surface); border: 1px solid var(--line); border-radius: 12px; padding: 14px 16px; }
.static .s-jp { font-family: var(--font-display); font-size: 1.5rem; }
.static .s-en { color: var(--muted); margin-bottom: 8px; }
.side.night iframe { background: #121214; }
.tip { color: var(--muted); font-size: 0.85rem; margin: 10px 0 0; }
details.raw { margin-top: 14px; }
details.raw summary { cursor: pointer; color: var(--muted); font-weight: 600; }
.raw table { width: 100%; border-collapse: collapse; font-size: 0.85rem; margin-top: 8px; table-layout: fixed; }
.raw th { text-align: left; width: 180px; color: var(--muted); font-weight: 600; vertical-align: top; padding: 5px 8px 5px 0; }
.raw td { padding: 5px 0; border-top: 1px solid var(--line); vertical-align: top; overflow-wrap: anywhere; }
.raw td .mono { white-space: pre-wrap; }

/* ---- changes view ---- */
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px; margin-bottom: 16px; }
.tile { background: var(--surface); border: 1px solid var(--line); border-radius: 12px; padding: 12px 14px; cursor: pointer; }
.tile.active { border-color: var(--ink); box-shadow: inset 0 0 0 1px var(--ink); }
.tile .n { font-family: var(--font-display); font-size: 1.7rem; font-weight: 700; font-variant-numeric: tabular-nums; line-height: 1.1; }
.tile .l { color: var(--muted); font-size: 0.8rem; }
.filters { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 14px; }
.filters input { flex: 1 1 240px; padding: 8px 10px; border: 1px solid var(--line); border-radius: 8px; background: var(--surface); }
.chg-note { background: var(--surface); border: 1px solid var(--line); border-radius: 12px; padding: 12px 14px; margin-bottom: 10px; }
.chg-note h3 { font-size: 1rem; margin: 0 0 8px; display: flex; flex-wrap: wrap; gap: 8px; align-items: baseline; cursor: pointer; }
.chg-note h3 .no { color: var(--muted); font-family: var(--font-mono); font-size: 0.75rem; }
.chg { display: grid; grid-template-columns: 120px minmax(0, 1fr); gap: 4px 12px; padding: 8px 0; border-top: 1px solid var(--line); font-size: 0.92rem; }
.chg .f { color: var(--muted); font-weight: 600; font-size: 0.8rem; }
.chg .src { display: block; font-weight: 400; font-size: 0.72rem; }
.chg .d { min-width: 0; overflow-wrap: anywhere; }
.chg .before, .chg .after { display: block; }
.chg .before { color: var(--muted); }
.chg del { background: var(--shu-soft); color: var(--shu); text-decoration: line-through; padding: 0 1px; border-radius: 2px; }
.chg ins { background: var(--ink-soft); color: var(--ink); text-decoration: none; font-weight: 600; padding: 0 1px; border-radius: 2px; }
.chg .why { color: var(--muted); font-size: 0.82rem; margin-top: 2px; }
.chg .issue { color: var(--warn); }
.empty { color: var(--muted); padding: 30px; text-align: center; }
.more { text-align: center; margin: 14px 0; }

/* ---- guide view ---- */
.guide { max-width: 72ch; margin: 0 auto; }
.guide h2 { font-size: 1.5rem; margin: 28px 0 10px; }
.guide h3 { font-size: 1.05rem; margin: 20px 0 6px; }
.guide p, .guide li { font-size: 1.02rem; }
.guide ol, .guide ul { padding-left: 1.3em; }
.guide li { margin: 4px 0; }
.guide .card-types { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 12px; margin: 12px 0; }
.guide .ct { background: var(--surface); border: 1px solid var(--line); border-radius: 12px; padding: 12px 14px; }
.guide .ct b { font-family: var(--font-display); display: block; font-size: 1.05rem; margin-bottom: 4px; }
.guide .ct .ex { font-family: var(--font-display); font-size: 1.1rem; margin: 6px 0 2px; }
.guide .ct .ex .gp { color: var(--shu); font-weight: 700; }
.guide .ct .gap { display: inline-block; width: 2.4em; border-bottom: 2px solid var(--shu); vertical-align: -0.2em; }
.guide .ct .where { color: var(--travel); font-size: 0.85rem; }
.guide table { width: 100%; border-collapse: collapse; font-size: 0.92rem; }
.guide th, .guide td { text-align: left; padding: 6px 8px; border-top: 1px solid var(--line); vertical-align: top; }
.guide th { color: var(--muted); font-weight: 600; }
.guide code { font-family: var(--font-mono); font-size: 0.85em; background: var(--surface); border: 1px solid var(--line); padding: 1px 5px; border-radius: 5px; }
.guide pre { background: var(--surface); border: 1px solid var(--line); border-radius: 10px; padding: 10px 12px; overflow-x: auto; font-family: var(--font-mono); font-size: 0.85rem; }
.guide .note { border-left: 3px solid var(--shu); padding: 6px 12px; background: var(--surface); border-radius: 0 8px 8px 0; }

@media (max-width: 900px) {
  .cards { grid-template-columns: 1fr; }
  .rail { position: static; max-height: 300px; }
  .tabs { margin-left: 0; }
}
@media (prefers-reduced-motion: no-preference) { .list li, .tile, .btn { transition: background 0.12s, border-color 0.12s; } }
</style>

<header class="top">
  <div class="brand"><span class="kanji">文法</span><div><h1>Grammar Deck</h1><div class="sub" id="sub"></div></div></div>
  <nav class="tabs"><a href="#cards" data-view="cards">Cards</a><a href="#changes" data-view="changes">Changes</a><a href="#guide" data-view="guide">Guide</a></nav>
</header>
<main>
  <section id="view-cards" class="cards">
    <aside class="rail">
      <input id="q" type="search" placeholder="Search title, form, sentence…" aria-label="Search notes">
      <select id="chapter" aria-label="Chapter"></select>
      <div class="count" id="count"></div>
      <ol class="list" id="list"></ol>
    </aside>
    <div class="stage">
      <div class="note-head">
        <h2 id="nh-q"></h2>
        <span class="meta" id="nh-meta"></span>
      </div>
      <div class="controls">
        <div class="seg" id="ctype" role="tablist">
          <button data-t="recall" class="active" role="tab">Recall</button><button data-t="cloze" role="tab">Fill the gap</button><button data-t="read" role="tab">Read</button>
        </div>
        <button class="btn" id="reroll" title="Render the card again (a new random pick in random mode)">Render again</button>
        <label>Card theme <select id="ctheme"><option value="auto">follow page</option><option value="light">light</option><option value="night">night</option></select></label>
      </div>
      <div class="settings" title="These are the settings at the top of the card Styling (CSS variables on .card)">
        <span class="lbl">Card settings</span>
        <label>Sentence <select id="s-mode"><option value="slot">slot: each card type its own sentence</option><option value="first">first: every card type sentence 1</option><option value="random">random: a random sentence per review</option></select></label>
        <label>Holiday <select id="s-holiday"><option value="on">on: travel sentences replace their slot</option><option value="off">off: regular sentences only</option></select></label>
        <label>Furigana <select id="s-furi"><option value="tap">tap: shown while pressing</option><option value="shown">shown: always visible</option></select></label>
      </div>
      <div class="sides">
        <div class="side" id="side-front"><div class="side-label"><span>Front</span><span id="front-info"></span></div><iframe id="front" title="Card front"></iframe></div>
        <div class="side" id="side-back"><div class="side-label"><span>Back</span><span>press the Japanese to show the readings</span></div><iframe id="back" title="Card back"></iframe></div>
      </div>
      <p class="tip">Rendered with the exact templates and styling from <span class="mono">output/templates/</span>. In Anki the same settings sit at the top of the Styling section and apply to all three card types at once.</p>
      <details class="raw"><summary>All fields of this note</summary><table id="raw"></table></details>
    </div>
  </section>

  <section id="view-changes" hidden>
    <div class="tiles" id="tiles"></div>
    <div class="filters"><input id="cq" type="search" placeholder="Filter changes…" aria-label="Filter changes"><span class="tip" id="ccount"></span></div>
    <div id="changes"></div>
    <div class="more" id="more"></div>
  </section>

  <section id="view-guide" hidden>
    <div class="guide" id="guide">__GUIDE__</div>
  </section>
</main>

<script id="data" type="application/json">__DATA__</script>
<script>__RENDERER__</script>
<script>
(function () {
  "use strict";
  var DATA = JSON.parse(document.getElementById("data").textContent);
  var NOTES = DATA.notes;
  var render = window.AnkiRender.render;
  var $ = function (id) { return document.getElementById(id); };
  function esc(s) { return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;"); }
  var state = { note: 0, type: "recall", theme: "auto", q: "", chapter: "", cfilter: "all", cq: "", shown: 60, mode: "slot", holiday: "on", furi: "tap" };
  try {
    var saved = JSON.parse(localStorage.getItem("ankifield-preview") || "{}");
    if (saved.note < NOTES.length) state.note = saved.note || 0;
    if (saved.type) state.type = saved.type;
    if (saved.mode) state.mode = saved.mode; if (saved.holiday) state.holiday = saved.holiday; if (saved.furi) state.furi = saved.furi;
  } catch (e) {}
  function persist() { try { localStorage.setItem("ankifield-preview", JSON.stringify({ note: state.note, type: state.type, mode: state.mode, holiday: state.holiday, furi: state.furi })); } catch (e) {} }

  // ---- stats -------------------------------------------------------------
  var totalChanges = 0, flagged = 0, travel = 0;
  function isFlagged(n) { return !!(n.final && (n.final.open.length || n.final.sentence_issues.length)); }
  var DECIDED = { duplicates: 1, offtarget: 1, notes: 1, disputed: 1, tighten: 1, audio: 1 };
  function isDecided(n) { return !!n.retired || n.changes.some(function (c) { return DECIDED[c.source]; }); }
  NOTES.forEach(function (n) { totalChanges += n.changes.length; if (isFlagged(n)) flagged++; travel += n.travel; });
  $("sub").textContent = NOTES.length + " notes · 3 card types · " + travel + " travel sentences · " + totalChanges + " field changes · built " + DATA.built;

  // ---- routing -----------------------------------------------------------
  function route() {
    var h = (location.hash || "#cards").slice(1);
    if (["cards", "changes", "guide"].indexOf(h) < 0) h = "cards";
    ["cards", "changes", "guide"].forEach(function (v) { $("view-" + v).hidden = v !== h; });
    document.querySelectorAll(".tabs a").forEach(function (a) { a.classList.toggle("active", a.dataset.view === h); });
    if (h === "changes") renderChanges();
  }
  window.addEventListener("hashchange", route);

  // ---- note list -----------------------------------------------------------
  var chapters = {};
  NOTES.forEach(function (n) { var c = n.chapter || "(no chapter)"; chapters[c] = (chapters[c] || 0) + 1; });
  var sel = $("chapter");
  sel.innerHTML = '<option value="">All chapters (' + NOTES.length + ')</option>' + Object.keys(chapters).sort().map(function (c) {
    return '<option value="' + esc(c) + '">' + esc(c.replace(/_/g, " ")) + " (" + chapters[c] + ")</option>";
  }).join("");
  function visibleNotes() {
    var q = state.q.trim().toLowerCase();
    return NOTES.filter(function (n) {
      if (state.chapter && (n.chapter || "(no chapter)") !== state.chapter) return false;
      if (!q) return true;
      return (n.q + " " + n.forms.join(" ") + " " + n.jp.join(" ") + " N" + n.no + " " + n.chapter).toLowerCase().indexOf(q) >= 0;
    });
  }
  function renderList() {
    var vis = visibleNotes();
    $("count").textContent = vis.length + " of " + NOTES.length + " notes";
    $("list").innerHTML = vis.map(function (n) {
      var ch = n.changes.length ? '<span class="badge" title="' + n.changes.length + ' changes">' + n.changes.length + "</span>" : "";
      var tr = n.travel ? '<span class="badge trv" title="' + n.travel + ' travel sentences">' + n.travel + " travel</span>" : "";
      return '<li data-i="' + (n.no - 1) + '"' + (n.no - 1 === state.note ? ' class="active"' : "") + '><span class="no">N' + n.no + '</span><span class="lq">' + esc(n.q) + "</span>" +
        (n.level ? '<span class="badge lvl">' + esc(n.level) + "</span>" : "<span></span>") +
        '<span class="lc">' + esc((n.chapter || "no chapter").replace(/_/g, " ")) + ((ch || tr) ? " · " : "") + "</span><span>" + tr + " " + ch + "</span></li>";
    }).join("");
    var act = $("list").querySelector("li.active");
    if (act && act.scrollIntoView) act.scrollIntoView({ block: "nearest" });
  }
  $("list").addEventListener("click", function (e) {
    var li = e.target.closest("li"); if (!li) return;
    state.note = +li.dataset.i; persist(); renderList(); renderStage();
  });
  $("q").addEventListener("input", function () { state.q = this.value; renderList(); });
  sel.addEventListener("change", function () { state.chapter = this.value; renderList(); });

  // ---- card stage ----------------------------------------------------------
  function nightMode() {
    if (state.theme === "light") return false;
    if (state.theme === "night") return true;
    var t = document.documentElement.getAttribute("data-theme");
    if (t === "dark") return true;
    if (t === "light") return false;
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
  }
  function settingsCss() {
    return ".card{--sentence:" + state.mode + ";--holiday:" + state.holiday + ";--furigana:" + state.furi + "}";
  }
  function cardDoc(n, side) {
    var tpl = DATA.templates[state.type][side];
    var names = { recall: "Recall", cloze: "Cloze", read: "Read" };
    var html = render(tpl, n.f, { Card: names[state.type], Tags: n.tags, Deck: "Grammar", FrontSide: "" });
    var night = nightMode();
    return "<style>" + DATA.css + settingsCss() + " html,body{margin:0;background:" + (night ? "#121214" : "#fff") + "} .snd{font-size:.7em;color:#888;border:1px solid #ccc;border-radius:6px;padding:1px 6px} .img-ph{color:#888;font-size:.8em}</style>" +
      '<div class="card' + (night ? " nightMode" : "") + '">' + html + "</div>" +
      "<script>(function(){function post(){parent.postMessage({kind:'ankifield-height',side:'" + side + "',h:document.documentElement.scrollHeight},'*')}window.addEventListener('load',post);document.addEventListener('click',function(){setTimeout(post,60)});if(window.ResizeObserver){new ResizeObserver(post).observe(document.body)}})();<\/script>";
  }
  window.addEventListener("message", function (e) {
    var d = e.data || {};
    if (d.kind === "ankifield-height" && (d.side === "front" || d.side === "back")) $(d.side).style.height = Math.max(160, d.h + 4) + "px";
  });
  // Write a card side into a same-origin frame (about:blank). Scripts in the written HTML run
  // synchronously, so the front's sentence pick (random mode) is stored before the back is written.
  function paint(frame, html) {
    var doc = null;
    try { doc = frame.contentDocument; } catch (e) { doc = null; }
    if (!doc) return false;
    doc.open(); doc.write(html); doc.close();
    try { frame.style.height = Math.max(160, doc.documentElement.scrollHeight + 4) + "px"; } catch (e) {}
    return true;
  }
  // Fallback when frames are not available in this viewer: a plain rendering of the note.
  function staticCard(n) {
    var out = '<div class="static"><p class="tip">Card frames are not available in this viewer, so the note is shown without the card scripts.</p>';
    for (var i = 1; i <= 3; i++) {
      if (n.f["Holiday" + i + "_JP"]) out += '<div class="s-jp">' + n.f["Holiday" + i + "_JP"] + '</div><div class="s-en">Travel: ' + n.f["Holiday" + i + "_EN"] + "</div>";
      if (n.f["Sentence" + i + "_JP"]) out += '<div class="s-jp">' + n.f["Sentence" + i + "_JP"] + '</div><div class="s-en">' + n.f["Sentence" + i + "_EN"] + "</div>";
    }
    out += "<h3>" + n.f.Question + "</h3><p>" + n.f.AI_Meaning + "</p><p><b>Pattern</b><br>" + n.f.AI_Pattern + "</p><p><b>Rule</b><br>" + n.f.Answer + "</p><p><b>Usage</b><br>" + n.f.AI_Usage + "</p><p><b>Compare</b><br>" + n.f.AI_Contrast + "</p></div>";
    return out;
  }
  function renderStage() {
    var n = NOTES[state.note];
    $("nh-q").innerHTML = n.f.Question;
    $("nh-meta").textContent = "N" + n.no + " · " + (n.chapter || "no chapter").replace(/_/g, " ") + (n.level ? " · " + n.level : "") + (n.travel ? " · " + n.travel + " travel sentence" + (n.travel > 1 ? "s" : "") : "") + " · guid " + n.guid;
    $("front-info").textContent = state.mode === "slot" ? ({ recall: "sentence 1", cloze: "sentence 2", read: "sentence 3" })[state.type] + (n.travel ? " (travel sentence when filled)" : "") : state.mode === "first" ? "sentence 1" : "random";
    var night = nightMode();
    $("side-front").classList.toggle("night", night); $("side-back").classList.toggle("night", night);
    var front = $("front"), back = $("back");
    if (!paint(front, cardDoc(n, "front")) || !paint(back, cardDoc(n, "back"))) {
      var holder = $("fallback");
      if (!holder) { holder = document.createElement("div"); holder.id = "fallback"; $("side-back").parentNode.appendChild(holder); }
      holder.innerHTML = staticCard(n);
      front.hidden = true; back.hidden = true;
    }
    $("raw").innerHTML = DATA.fields.concat(["Tags"]).map(function (f) {
      var v = f === "Tags" ? n.tags : n.f[f];
      return "<tr><th>" + esc(f) + '</th><td><span class="mono">' + esc(v.length > 1500 ? v.slice(0, 1500) + " … (" + v.length + " chars)" : v) + "</span></td></tr>";
    }).join("");
  }
  $("ctype").addEventListener("click", function (e) {
    var b = e.target.closest("button"); if (!b) return;
    state.type = b.dataset.t; persist();
    this.querySelectorAll("button").forEach(function (x) { x.classList.toggle("active", x === b); });
    renderStage();
  });
  $("ctype").querySelectorAll("button").forEach(function (x) { x.classList.toggle("active", x.dataset.t === state.type); });
  $("reroll").addEventListener("click", renderStage);
  $("ctheme").addEventListener("change", function () { state.theme = this.value; renderStage(); });
  [["s-mode", "mode"], ["s-holiday", "holiday"], ["s-furi", "furi"]].forEach(function (p) {
    $(p[0]).value = state[p[1]];
    $(p[0]).addEventListener("change", function () { state[p[1]] = this.value; persist(); renderStage(); });
  });
  if (window.matchMedia) window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", function () { if (state.theme === "auto") renderStage(); });

  // ---- changes ---------------------------------------------------------------
  function kind(c) {
    if (c.field === "Question") return "question";
    if (c.field === "Answer") return "answer";
    if (c.field === "Examples") return "example";
    if (c.field === "SearchKey_Short") return "forms";
    if (c.field.indexOf("Sentence") === 0) return "sentence";
    if (c.field.indexOf("Holiday") === 0) return "holiday";
    if (c.field === "Tags") return "tags";
    if (c.field === "Notes" || c.field === "Notes_Examples" || c.field === "Examples_English") return "notes";
    if (c.field === "Audio") return "example";
    return "summary";
  }
  var KINDS = [["all", "All changes"], ["question", "Question titles"], ["answer", "Answer rules"], ["example", "Guide examples"], ["forms", "Core forms"], ["sentence", "Generated sentences"], ["holiday", "Travel sentences (review)"], ["tags", "Chapter tags"], ["notes", "Guide notes"], ["summary", "Summary fields (final check)"], ["decided", "Decisions"], ["flagged", "Still open after the final check"]];
  function tokens(s) { return String(s).match(/[A-Za-z0-9'’]+|\s+|[぀-ヿ㐀-鿿]|./g) || []; }
  function diff(a, b) {
    var A = tokens(a), B = tokens(b), n = A.length, m = B.length;
    if (n * m > 160000) return null;
    var L = [], i, j;
    for (i = 0; i <= n; i++) L.push(new Uint16Array(m + 1));
    for (i = n - 1; i >= 0; i--) for (j = m - 1; j >= 0; j--) L[i][j] = A[i] === B[j] ? L[i + 1][j + 1] + 1 : Math.max(L[i + 1][j], L[i][j + 1]);
    var out = []; i = 0; j = 0;
    while (i < n && j < m) {
      if (A[i] === B[j]) { out.push(["eq", A[i]]); i++; j++; }
      else if (L[i + 1][j] >= L[i][j + 1]) { out.push(["del", A[i]]); i++; }
      else { out.push(["ins", B[j]]); j++; }
    }
    while (i < n) out.push(["del", A[i++]]);
    while (j < m) out.push(["ins", B[j++]]);
    return out;
  }
  function diffHtml(a, b) {
    var d = diff(a, b);
    if (!d) return '<span class="before"><del>' + esc(a) + '</del></span><span class="after"><ins>' + esc(b) + "</ins></span>";
    var before = "", after = "";
    d.forEach(function (t) {
      if (t[0] === "eq") { before += esc(t[1]); after += esc(t[1]); }
      else if (t[0] === "del") before += "<del>" + esc(t[1]) + "</del>";
      else after += "<ins>" + esc(t[1]) + "</ins>";
    });
    return '<span class="before">' + before.replace(/\n/g, "<br>") + '</span><span class="after">' + after.replace(/\n/g, "<br>") + "</span>";
  }
  var counts = {};
  KINDS.forEach(function (k) { counts[k[0]] = 0; });
  NOTES.forEach(function (n) {
    n.changes.forEach(function (c) { counts[kind(c)]++; counts.all++; });
    if (isFlagged(n)) counts.flagged++;
    if (isDecided(n)) counts.decided++;
  });
  $("tiles").innerHTML = KINDS.map(function (k) {
    return '<div class="tile' + (k[0] === state.cfilter ? " active" : "") + '" data-k="' + k[0] + '"><div class="n">' + counts[k[0]] + '</div><div class="l">' + esc(k[1]) + "</div></div>";
  }).join("");
  $("tiles").addEventListener("click", function (e) {
    var t = e.target.closest(".tile"); if (!t) return;
    state.cfilter = t.dataset.k; state.shown = 60;
    this.querySelectorAll(".tile").forEach(function (x) { x.classList.toggle("active", x === t); });
    renderChanges();
  });
  $("cq").addEventListener("input", function () { state.cq = this.value; state.shown = 60; renderChanges(); });
  $("more").addEventListener("click", function (e) { if (e.target.tagName === "BUTTON") { state.shown += 100; renderChanges(); } });
  function renderChanges() {
    var q = state.cq.trim().toLowerCase(), items = [];
    NOTES.forEach(function (n) {
      var ch = n.changes.filter(function (c) { return state.cfilter === "all" || state.cfilter === "flagged" || (state.cfilter === "decided" ? DECIDED[c.source] : kind(c) === state.cfilter); });
      var fl = isFlagged(n);
      if (state.cfilter === "flagged" && !fl) return;
      if (state.cfilter === "decided" && !isDecided(n)) return;
      if (!ch.length && !(state.cfilter === "flagged" || (state.cfilter === "all" && (fl || n.retired)) || (state.cfilter === "decided" && n.retired))) return;
      if (q && (n.q + " " + JSON.stringify(ch)).toLowerCase().indexOf(q) < 0) return;
      items.push({ n: n, ch: ch, flagged: fl });
    });
    $("ccount").textContent = items.length + " notes";
    var html = items.slice(0, state.shown).map(function (it) {
      var n = it.n;
      var rows = it.ch.map(function (c) {
        return '<div class="chg"><span class="f">' + esc(c.field) + '<span class="src">' + esc(c.source) + "</span></span><div class=\"d\">" + diffHtml(c.old, c.new) +
          (c.reason ? '<div class="why">' + esc(c.reason) + "</div>" : "") + "</div></div>";
      }).join("");
      if (it.flagged && n.final) {
        rows += n.final.open.map(function (i) { return '<div class="chg"><span class="f">still open</span><div class="d issue">' + esc(i.field) + ": " + esc(i.issue) + "</div></div>"; }).join("");
        rows += n.final.sentence_issues.map(function (i) { return '<div class="chg"><span class="f">still open</span><div class="d issue">sentence ' + i.index + ": " + esc(i.issue) + "</div></div>"; }).join("");
      }
      if (n.final && n.final.resolved && n.final.resolved.length) {
        rows += n.final.resolved.map(function (i) { return '<div class="chg"><span class="f">accepted</span><div class="d issue">' + esc(i.field) + ": " + esc(i.issue) + (i.reason ? '<div class="why">' + esc(i.reason) + "</div>" : "") + "</div></div>"; }).join("");
      }
      return '<div class="chg-note"><h3 data-i="' + (n.no - 1) + '" title="Open this note in the Cards view"><span class="no">N' + n.no + "</span>" + esc(n.q) +
        (n.retired ? ' <span class="badge">duplicate of ' + esc(n.retired) + " — retired, delete it in Anki</span>" : (n.dup ? ' <span class="badge">possible duplicate of ' + esc(n.dup) + "</span>" : "")) + (n.off ? ' <span class="badge">example off-target</span>' : "") + "</h3>" + rows + "</div>";
    }).join("");
    $("changes").innerHTML = html || '<div class="empty">No changes match.</div>';
    $("more").innerHTML = items.length > state.shown ? '<button class="btn">Show ' + Math.min(100, items.length - state.shown) + " more</button>" : "";
  }
  $("changes").addEventListener("click", function (e) {
    var h = e.target.closest("h3"); if (!h) return;
    state.note = +h.dataset.i; persist(); renderList(); renderStage(); location.hash = "#cards";
  });

  renderList(); renderStage(); route();
})();
</script>
"""

GUIDE = r"""
<h2>How to study this deck</h2>
<p>Every note is one grammar point from the grammar guide the deck follows. Each note carries three short native example sentences, up to three <b>travel sentences</b> for a visit to Japan, a learner summary (meaning, pattern, usage notes with a typical mistake, contrasts with confusable grammar, JLPT level) and three card types. Each card type always shows <i>its own</i> sentence: the Recall card sentence 1, the Fill-the-gap card sentence 2, the Read card sentence 3. While a note's Holiday fields are filled, the travel sentence of that slot is shown instead.</p>
<div class="card-types">
  <div class="ct"><b>1 · Recall</b>English on the front. Say the Japanese out loud before flipping. Grade yourself on the grammar form, not on matching every word.<div class="ex where">Telling a friend about the hotel</div><div class="ex">The hotel wasn't quiet.</div><div class="ex">ホテル、静か<span class="gp">じゃなかった</span>。</div></div>
  <div class="ct"><b>2 · Fill the gap</b>The sentence with the grammar form blanked out plus the English with the decisive words in bold. Produce exactly the form, then flip.<div class="ex">朝の温泉、全然にぎやか<span class="gap"></span>よ。</div><div class="ex">The onsen <span class="gp">wasn't</span> busy at all in the morning.</div></div>
  <div class="ct"><b>3 · Read</b>Japanese only, readings hidden - for travel sentences often something you would <i>hear</i> or <i>read</i>. Read it, press to check the furigana, flip for the meaning.<div class="ex where">A Japanese friend says while sightseeing</div><div class="ex">昔はこの辺、こんなに有名じゃなかったよ。</div></div>
</div>
<h3>A review, step by step</h3>
<ol>
  <li>Answer out loud (Recall, Fill the gap) or read silently (Read). Then flip.</li>
  <li>Check the highlighted form first, then the pattern line. If you were wrong, read the usage bullet marked ✗ → ✓ and say the correct sentence once.</li>
  <li>Readings: <b>press and hold</b> the Japanese to see the furigana; a quick tap keeps them on, another tap hides them. With a mouse, hovering shows them.</li>
  <li>Open "Compare with" when you confused this point with a neighbour; it names the other card. "All example sentences" lists the travel sentences, the regular sentences and the guide's example with audio.</li>
  <li>Open the guide's notes only when the summary does not settle it. They are collapsed on purpose.</li>
</ol>
<h3>Card settings - one place for all card types</h3>
<p>The first lines of the card <b>Styling</b> (Tools ▸ Manage Note Types ▸ Cards ▸ Styling) are the settings. Change a value there and all six templates follow:</p>
<pre>.card {
  --sentence: slot;        /* slot: each card type its own sentence · first: every card type sentence 1 · random */
  --slot-recall: 1;        /* which sentence the Recall card shows in slot mode */
  --slot-cloze: 2;
  --slot-read: 3;
  --holiday: on;           /* on: a filled Holiday field replaces the sentence of its slot · off: ignore them */
  --furigana: tap;         /* tap: readings while pressing · shown: always visible */
  --original-example: off; /* on: the guide's own example joins the pool in random mode */
}</pre>
<p>Try them live above ("Card settings"). Set <code>--holiday: off</code> to show only the regular sentences; the travel sentences stay in the note.</p>
<h3>Anki settings</h3>
<ul>
  <li>Enable "Bury new siblings" and "Bury review siblings" (Deck options) so the three cards of one note do not appear on the same day.</li>
  <li>If three cards per note is too much at first, suspend the Read cards (Browse ▸ search <code>card:3</code> ▸ select all ▸ Toggle suspend) and unsuspend them later.</li>
</ul>

<h2>Importing into Anki</h2>
<div class="note">Back up first: File ▸ Create Backup. The import updates notes in place by their guid, so review history is kept. Anki maps the columns of the file to the fields of the note type <b>by position</b>, so the field list has to match the order below exactly.</div>
<h3>The short way (Anki closed)</h3>
<p><code>python src/tools/apply_to_collection.py</code> does everything below directly in your collection: it adds the new fields in the right order, installs the templates and styling, imports the notes and copies the media. Run it with <code>--dry-run</code> first; it refuses to run while Anki is open and writes an Anki backup before changing anything.</p>
<h3>By hand</h3>
<h4>1 · Fields</h4>
<p>Tools ▸ Manage Note Types ▸ <code>your note type</code> ▸ Fields. Add these seventeen fields after the nine original fields, in exactly this order:</p>
<pre>AI_Meaning
AI_Pattern
AI_Usage
AI_Contrast
AI_Level
Sentence1_JP
Sentence1_EN
Sentence2_JP
Sentence2_EN
Sentence3_JP
Sentence3_EN
Holiday1_JP
Holiday1_EN
Holiday2_JP
Holiday2_EN
Holiday3_JP
Holiday3_EN</pre>
<h4>2 · Card types and styling</h4>
<p>Tools ▸ Manage Note Types ▸ <code>your note type</code> ▸ Cards. Paste the files from <code>output/templates/</code> into the three existing card types (they keep their names and review history):</p>
<table>
  <tr><th>Card type</th><th>Front template</th><th>Back template</th></tr>
  <tr><td>Card 1 (Recall)</td><td><code>1_recall_front.html</code></td><td><code>1_recall_back.html</code></td></tr>
  <tr><td>Card 2 (Fill the gap)</td><td><code>2_cloze_front.html</code></td><td><code>2_cloze_back.html</code></td></tr>
  <tr><td>Card 3 (Read)</td><td><code>3_read_front.html</code></td><td><code>3_read_back.html</code></td></tr>
  <tr><td>Styling (shared)</td><td colspan="2"><code>styling.css</code> - the settings are its first lines</td></tr>
</table>
<h4>3 · Notes</h4>
<p>File ▸ Import ▸ <code>output/notes.import.txt</code>. Check that the columns map to the fields in order (column 30 is Tags) and set "Existing notes" to <b>Update</b>.</p>
<h4>4 · Media and retired duplicates</h4>
<p>Copy <code>output/media/*.wav</code> into the profile's <code>collection.media</code> folder (re-recorded examples). Then Browse ▸ search <code>tag:duplicate_of_*</code> ▸ select all ▸ Notes ▸ Delete.</p>
<h3>Field reference</h3>
<table>
  <tr><th>Field</th><th>Content</th></tr>
  <tr><td>Sentence1_JP … Sentence3_JP</td><td>One generated sentence each, with furigana; the grammar form is wrapped in <code>&lt;b&gt;</code> (highlight on the back, gap on the Fill-the-gap card).</td></tr>
  <tr><td>Sentence1_EN … Sentence3_EN</td><td>The English of that sentence; the words that express the point are wrapped in <code>&lt;b&gt;</code>.</td></tr>
  <tr><td>Holiday1_JP … Holiday3_EN</td><td>Travel sentences in the same format; the English starts with the situation in square brackets, e.g. <code>[At the ticket counter] …</code>. Empty when the point has no natural travel use.</td></tr>
  <tr><td>AI_Meaning</td><td>One or two sentences on what the grammar expresses.</td></tr>
  <tr><td>AI_Pattern</td><td>Formation, one variant per line.</td></tr>
  <tr><td>AI_Usage</td><td>Two to four bullets; one is a typical mistake marked ✗ → ✓.</td></tr>
  <tr><td>AI_Contrast</td><td>Similar grammar with the difference and, where it exists, the card that teaches it.</td></tr>
  <tr><td>AI_Level</td><td>Approximate JLPT level.</td></tr>
</table>
<h3>Regenerating</h3>
<pre>python src/ankifield.py holiday                  # travel sentences: resumes, only missing notes are generated
python src/ankifield.py run holiday --guid GUID --force
python src/ankifield.py build &amp;&amp; python src/tools/build_templates.py &amp;&amp; python src/tools/build_preview.py</pre>
"""

if __name__ == "__main__":
    main()
