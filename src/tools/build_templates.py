#!/usr/bin/env python3
"""
Generate the Anki card templates for the deck's note type.

Three card types share one JavaScript core (sentence choice, furigana on press, gap / highlight,
grammar card):

  1 Recall  : English sentence  ->  say it in Japanese
  2 Cloze   : Japanese sentence with the grammar form blanked + English  ->  fill the gap
  3 Read    : Japanese sentence  ->  understand it (English + grammar on the back)

Fields: Sentence<n>_JP / Sentence<n>_EN (n = 1..3) hold one sentence each - the Japanese as furigana
HTML with the grammar form in <b>…</b>, the English with the key words in <b>…</b>. Holiday<n>_JP / _EN
hold travel sentences in the same format (English prefixed with a "[situation]" caption); a filled
Holiday field replaces the regular sentence of the same slot.

Settings live in ONE place, the Styling section (CSS variables on .card, see CSS below), so a change
applies to all six templates at once:
  --sentence slot|first|random, --slot-recall/-cloze/-read, --holiday on|off, --furigana tap|shown,
  --original-example off|on.

Run `python src/tools/build_templates.py`; it writes output/templates/*.html and output/templates/styling.css.
"""
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent.parent / "output" / "templates"
N_SLOTS = 3

# ---------------------------------------------------------------------------
# Hidden field sources (same block on every side)
# ---------------------------------------------------------------------------
FIELDS = "<!-- hidden field sources -->\n" + "".join(
    f'<div id="f-s{i}-jp" hidden>{{{{Sentence{i}_JP}}}}</div><div id="f-s{i}-en" hidden>{{{{Sentence{i}_EN}}}}</div>\n'
    for i in range(1, N_SLOTS + 1)) + "".join(
    f'<div id="f-h{i}-jp" hidden>{{{{Holiday{i}_JP}}}}</div><div id="f-h{i}-en" hidden>{{{{Holiday{i}_EN}}}}</div>\n'
    for i in range(1, N_SLOTS + 1)) + """<div id="f-orig" hidden>{{Examples_English}}</div>
<div id="f-search" hidden>{{SearchKey}}</div>
"""

# ---------------------------------------------------------------------------
# Shared JavaScript core
# ---------------------------------------------------------------------------
CORE_JS = r"""
(function () {
  "use strict";
  var TYPE = "__TYPE__", SIDE = "__SIDE__", N = __N__;
  var DEFAULT_SLOT = { recall: 1, cloze: 2, read: 3 };

  // ---- helpers ------------------------------------------------------------
  function $(id) { return document.getElementById(id); }
  function raw(id) { var el = $(id); return el ? el.innerHTML.trim() : ""; }
  function lines(h) { return h.split(/<br\s*\/?>/i).map(function (s) { return s.trim(); }).filter(Boolean); }
  function escHtml(s) { return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;"); }
  function escRe(s) { return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"); }
  function hash(str) {
    var h = 2166136261;
    for (var i = 0; i < str.length; i++) { h ^= str.charCodeAt(i); h = (h * 16777619) >>> 0; }
    return h;
  }
  function stripRt(root) {
    var rts = root.querySelectorAll("rt, rp");
    for (var i = rts.length - 1; i >= 0; i--) rts[i].parentNode.removeChild(rts[i]);
    return root;
  }
  function textOf(html) { var d = document.createElement("div"); d.innerHTML = html; return stripRt(d).textContent; }
  function unwrap(el) {
    var parent = el.parentNode;
    while (el.firstChild) parent.insertBefore(el.firstChild, el);
    parent.removeChild(el);
  }

  // ---- settings: CSS variables on .card (Styling section), with defaults ----
  function setting(name, dflt) {
    var els = [document.querySelector(".card"), document.body, document.documentElement], v = "";
    for (var i = 0; i < els.length && !v; i++) {
      if (!els[i]) continue;
      try { v = (window.getComputedStyle(els[i]).getPropertyValue(name) || "").trim(); } catch (e) { v = ""; }
    }
    v = v.replace(/^["']|["']$/g, "").toLowerCase();
    return v || dflt;
  }
  var MODE = setting("--sentence", "slot");                       // slot | first | random
  var SLOT = parseInt(setting("--slot-" + TYPE, String(DEFAULT_SLOT[TYPE])), 10) || DEFAULT_SLOT[TYPE];
  var HOLIDAY = setting("--holiday", "on") !== "off";
  var FURIGANA = setting("--furigana", "tap");                    // tap | shown
  var ORIGINAL = setting("--original-example", "off") === "on";

  // ---- the SearchKey forms (used to highlight the guide's example, which carries no <b>) ----
  var pointsCache = null;
  function searchPoints() {
    if (pointsCache) return pointsCache;
    var txt = ($("f-search") || {}).textContent || "";
    pointsCache = (txt.match(/「([^」]+)」/g) || [])
      .map(function (m) { return m.replace(/[「」]/g, "").replace(/\([^)]*\)/g, "").replace(/\s+/g, ""); })
      .filter(Boolean)
      .sort(function (a, b) { return b.length - a.length; });
    return pointsCache;
  }
  // Wrap the matches of the search points in <b>, walking the text nodes (readings are skipped).
  function markPoints(root, firstOnly) {
    var points = searchPoints();
    if (!points.length) return false;
    var re = new RegExp(points.map(escRe).join("|"), "g");
    var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode: function (node) {
        for (var p = node.parentNode; p && p !== root; p = p.parentNode) {
          var tag = p.nodeName.toLowerCase();
          if (tag === "rt" || tag === "rp" || tag === "b") return NodeFilter.FILTER_REJECT;
        }
        return NodeFilter.FILTER_ACCEPT;
      }
    }, false);
    var nodes = [], text = "", node;
    while ((node = walker.nextNode())) { nodes.push({ node: node, start: text.length }); text += node.nodeValue; }
    var hits = [], m;
    while ((m = re.exec(text)) !== null) {
      if (!m[0]) { re.lastIndex++; continue; }
      hits.push({ start: m.index, end: m.index + m[0].length });
      if (firstOnly) break;
    }
    if (!hits.length) return false;
    nodes.forEach(function (info) {
      var t = info.node.nodeValue, base = info.start, local = [];
      hits.forEach(function (h) {
        var s = Math.max(h.start, base) - base, e = Math.min(h.end, base + t.length) - base;
        if (s < e) local.push({ start: s, end: e });
      });
      if (!local.length) return;
      var frag = document.createDocumentFragment(), last = 0;
      local.forEach(function (r) {
        if (r.start > last) frag.appendChild(document.createTextNode(t.slice(last, r.start)));
        var b = document.createElement("b");
        b.textContent = t.slice(r.start, r.end);
        frag.appendChild(b);
        last = r.end;
      });
      if (last < t.length) frag.appendChild(document.createTextNode(t.slice(last)));
      info.node.parentNode.replaceChild(frag, info.node);
    });
    return true;
  }

  // ---- furigana: visible while the Japanese is pressed (CSS :active), a quick tap keeps it on ----
  function furigana(el) {
    if (FURIGANA === "shown") el.classList.add("furi-shown");
    el.setAttribute("ontouchstart", "");           // some mobile browsers apply :active to a touched element only with a touch handler
    var downAt = 0;
    el.addEventListener("touchstart", function () { downAt = Date.now(); }, true);
    el.addEventListener("click", function () {
      if (downAt && Date.now() - downAt > 350) return;   // press-and-hold only peeks; the readings hide again on release
      el.classList.toggle("furi-shown");
    });
  }

  // ---- render one Japanese sentence: mode "plain" (no highlight), "mark" (form highlighted), "blank" (gap) ----
  function renderJp(el, e, mode) {
    el.innerHTML = e.jp;
    if (!el.getElementsByTagName("b").length) markPoints(el, mode === "blank");
    if (mode === "blank") {
      var bs = el.getElementsByTagName("b");
      if (bs.length) {
        var blank = document.createElement("span");
        blank.className = "blank";
        blank.setAttribute("aria-label", "gap");
        bs[0].parentNode.replaceChild(blank, bs[0]);
        while (el.getElementsByTagName("b").length) {           // a form that was split over several text nodes
          var rest = el.getElementsByTagName("b")[0];
          rest.parentNode.removeChild(rest);
        }
      }
    }
    el.classList.toggle("plain", mode === "plain");
    furigana(el);
  }
  function renderEn(el, e, bold) {
    el.innerHTML = e.en;
    el.classList.toggle("plain", !bold);
  }

  // ---- the sentences ----------------------------------------------------------
  // entry: { jp: furigana HTML (form in <b>), en: English HTML (key in <b>), caption, travel, form }
  function entry(jp, en, travel) {
    if (!jp) return null;
    var caption = "", m = /^\s*\[([^\]]*)\]\s*/.exec(en);          // Holiday: "[situation] English"
    if (m) { caption = m[1].trim(); en = en.slice(m[0].length); }
    var d = document.createElement("div");
    d.innerHTML = jp;
    var b = d.getElementsByTagName("b")[0];
    return { jp: jp, en: en, caption: caption, travel: travel, form: b ? stripRt(b.cloneNode(true)).textContent : "" };
  }
  var slots = [], travel = [], i;
  for (i = 1; i <= N; i++) {
    slots.push(entry(raw("f-s" + i + "-jp"), raw("f-s" + i + "-en"), false));
    travel.push(entry(raw("f-h" + i + "-jp"), raw("f-h" + i + "-en"), true));
  }
  function slotEntry(k) { return (HOLIDAY && travel[k]) || slots[k] || null; }    // what slot k (0-based) shows
  var orig = lines(raw("f-orig")), origPairs = [];                                // the guide's example: ruby lines, then English lines
  if (orig.length >= 2 && orig.length % 2 === 0) {
    for (i = 0; i < orig.length / 2; i++) {
      origPairs.push({ jp: orig[i], en: escHtml(textOf(orig[orig.length / 2 + i])), caption: "", travel: false, form: "", orig: true });
    }
  }
  function hasPoint(e) {
    if (e.form) return true;
    var pts = searchPoints(), t = textOf(e.jp);
    for (var k = 0; k < pts.length; k++) if (t.indexOf(pts[k]) >= 0) return true;
    return false;
  }
  function usable(e) { return !!e && (TYPE !== "cloze" || hasPoint(e)); }

  // ---- choose the sentence of this review ---------------------------------------
  var pick = null;
  if (MODE === "random") {
    var pool = [];
    for (i = 0; i < N; i++) if (slotEntry(i)) pool.push(slotEntry(i));
    if (ORIGINAL || !pool.length) pool = pool.concat(origPairs);
    pool = pool.filter(usable);
    // the back shows the same sentence as the front: the pick is kept in sessionStorage (and a window global)
    var key = "ankifield|" + TYPE + "|" + hash(pool.map(function (e) { return e.jp; }).join("|"));
    function store(v) {
      try { window.sessionStorage.setItem(key, String(v)); } catch (e) {}
      try { window.__ankifieldPick = window.__ankifieldPick || {}; window.__ankifieldPick[key] = v; } catch (e) {}
    }
    function load() {
      var v = null;
      try { v = window.sessionStorage.getItem(key); } catch (e) {}
      if (v === null) { try { if (window.__ankifieldPick && key in window.__ankifieldPick) v = window.__ankifieldPick[key]; } catch (e) {} }
      v = parseInt(v, 10);
      return isNaN(v) ? null : v;
    }
    if (pool.length) {
      var idx;
      if (SIDE === "front") { idx = Math.floor(Math.random() * pool.length); store(idx); }
      else {
        idx = load();
        if (idx === null || idx < 0 || idx >= pool.length) {
          var d = new Date();
          idx = hash(key + "|" + d.getFullYear() + "-" + d.getMonth() + "-" + d.getDate()) % pool.length;
        }
      }
      pick = pool[idx];
    }
  } else {
    var first = MODE === "first" ? 0 : Math.min(Math.max(SLOT, 1), N) - 1;
    var order = [first];
    for (i = 0; i < N; i++) if (i !== first) order.push(i);
    for (i = 0; i < order.length && !pick; i++) if (usable(slotEntry(order[i]))) pick = slotEntry(order[i]);
    for (i = 0; i < origPairs.length && !pick; i++) if (usable(origPairs[i])) pick = origPairs[i];
  }

  // ---- render the sentence area -----------------------------------------------
  var outJp = $("out-jp"), outEn = $("out-en"), outWhere = $("out-where"), empty = $("out-empty");
  if (!pick) {
    if (empty) empty.hidden = false;
  } else {
    if (outWhere && pick.caption) { outWhere.textContent = pick.caption; outWhere.hidden = false; }
    if (outJp) renderJp(outJp, pick, SIDE === "front" ? (TYPE === "cloze" ? "blank" : "plain") : "mark");
    if (outEn) renderEn(outEn, pick, !(TYPE === "recall" && SIDE === "front"));
    if (pick.travel) document.body.classList.add("travel");
  }

  // ---- grammar card (back only) ---------------------------------------------
  if (SIDE !== "back") return;
  var pills = $("g-forms");
  if (pills) {
    var fs = (pills.textContent.match(/「([^」]+)」/g) || []).map(function (m) { return m.replace(/[「」]/g, ""); });
    pills.innerHTML = fs.map(function (f) { return '<span class="pill">' + escHtml(f) + "</span>"; }).join("");
  }
  var pat = $("g-pattern");
  if (pat) pat.innerHTML = lines(pat.innerHTML).map(function (l) { return '<div class="pat">' + l + "</div>"; }).join("");
  var usage = $("g-usage");
  if (usage) {
    usage.innerHTML = lines(usage.innerHTML).map(function (l) {
      var cls = /^[✗×✘]/.test(l) ? ' class="mistake"' : "";
      return "<li" + cls + ">" + l.replace(/^([✗×✘])/, '<span class="x">$1</span>').replace(/(✓)/, '<span class="ok">$1</span>') + "</li>";
    }).join("");
  }
  var con = $("g-contrast");
  if (con) {
    con.innerHTML = lines(con.innerHTML).map(function (l) {
      var see = "", p = l.indexOf("→ see:");
      if (p >= 0) { see = '<span class="see">' + l.slice(p + 1).trim() + "</span>"; l = l.slice(0, p).trim(); }
      var q = l.indexOf(" — ");
      var form = q >= 0 ? l.slice(0, q) : l, rest = q >= 0 ? l.slice(q + 3) : "";
      return "<li><b>" + form + "</b>" + (rest ? " — " + rest : "") + " " + see + "</li>";
    }).join("");
  }
  // all sentences of the note: travel sentences, regular sentences, the guide's example (with audio)
  function item(e, label) {
    var li = document.createElement("li");
    if (e === pick) li.className = "current";
    if (e.orig) li.className += " orig";
    if (label) { var h = document.createElement("div"); h.className = "label"; h.textContent = label; li.appendChild(h); }
    if (e.caption) { var w = document.createElement("div"); w.className = "where small"; w.textContent = e.caption; li.appendChild(w); }
    var s = document.createElement("div");
    s.className = "jp small";
    renderJp(s, e, "mark");
    li.appendChild(s);
    var en = document.createElement("div");
    en.className = "en dim small";
    renderEn(en, e, true);
    li.appendChild(en);
    if (e.orig) {
      var a = $("g-audio");
      if (a && a.innerHTML.trim()) { var au = document.createElement("div"); au.className = "audio"; au.innerHTML = a.innerHTML; li.appendChild(au); }
    }
    return li;
  }
  var all = $("g-examples");
  if (all) {
    all.innerHTML = "";
    var tr = travel.filter(Boolean), reg = slots.filter(Boolean);
    tr.forEach(function (e, k) { all.appendChild(item(e, k === 0 ? "Travel sentences" : "")); });
    reg.forEach(function (e, k) { all.appendChild(item(e, k === 0 && tr.length ? "Sentences" : "")); });
    origPairs.forEach(function (e, k) { all.appendChild(item(e, k === 0 ? "Original example" : "")); });
  }
})();
"""


def core(ctype: str, side: str) -> str:
    return "<script>" + CORE_JS.replace("__TYPE__", ctype).replace("__SIDE__", side).replace("__N__", str(N_SLOTS)) + "</script>\n"


# ---------------------------------------------------------------------------
# Visible parts
# ---------------------------------------------------------------------------
LABELS = {"recall": "Recall · say it in Japanese", "cloze": "Fill the gap", "read": "Read · what does it mean?"}

GRAMMAR_CARD = """
<section class="gcard">
  <header class="gcard-head">
    {{#AI_Level}}<span class="level">{{AI_Level}}</span>{{/AI_Level}}
    <h2 class="title">{{Question}}</h2>
    <div class="forms" id="g-forms">{{SearchKey_Short}}</div>
  </header>
  {{#AI_Meaning}}<p class="meaning">{{AI_Meaning}}</p>{{/AI_Meaning}}
  {{#AI_Pattern}}<div class="block"><h3>Pattern</h3><div class="pattern" id="g-pattern">{{AI_Pattern}}</div></div>{{/AI_Pattern}}
  <div class="block"><h3>Rule</h3><div class="rule">{{Answer}}</div></div>
  {{#AI_Usage}}<div class="block"><h3>Usage</h3><ul class="usage" id="g-usage">{{AI_Usage}}</ul></div>{{/AI_Usage}}
  {{#AI_Contrast}}<div class="block"><h3>Compare with</h3><ul class="contrast" id="g-contrast">{{AI_Contrast}}</ul></div>{{/AI_Contrast}}
  <details class="block"><summary>All example sentences</summary><ul class="examples" id="g-examples"></ul></details>
  <div id="g-audio" hidden>{{Audio}}</div>
  {{#Notes}}<details class="block"><summary>Guide notes</summary>
    <div class="notes">{{Notes}}</div>
    {{#Notes_Examples}}<div class="notes notes-examples">{{Notes_Examples}}</div>{{/Notes_Examples}}
  </details>{{/Notes}}
  <div class="tags">{{Tags}}</div>
</section>
"""

WHERE = '<div class="where" id="out-where" hidden></div>\n'
EMPTY = '<div class="empty" id="out-empty" hidden>No example sentence on this note yet.</div>\n'
JP = '<div class="jp" id="out-jp" title="Press to show the readings, tap to keep them"></div>\n'


def front(ctype: str) -> str:
    body = f'<div class="card-type">{LABELS[ctype]}</div>\n' + WHERE
    if ctype == "recall":
        body += '<div class="en big" id="out-en"></div>\n'
    elif ctype == "cloze":
        body += JP + '<div class="en" id="out-en"></div>\n'
    else:
        body += JP
    body += EMPTY
    wrap = ctype != "recall"           # Cloze / Read cards exist only for notes that have sentences
    head = "{{#Sentence1_JP}}\n" if wrap else ""
    tail = "{{/Sentence1_JP}}\n" if wrap else ""
    return head + FIELDS + "\n" + body + "\n" + core(ctype, "front") + tail


def back(ctype: str) -> str:
    body = (f'<div class="card-type">{LABELS[ctype]}</div>\n' + WHERE + JP
            + f'<div class="en{" dim" if ctype != "read" else ""}" id="out-en"></div>\n' + EMPTY)
    return FIELDS + "\n" + body + GRAMMAR_CARD + "\n" + core(ctype, "back")


# ---------------------------------------------------------------------------
# Styling (shared by all card types) - the settings block at the top is read by the card scripts
# ---------------------------------------------------------------------------
CSS = """/* Styling shared by the Recall, Fill-the-gap and Read cards */

/* ====== Settings - one place for all card types; edit the values, keep the names ======
   --sentence: slot    each card type always shows its own sentence: Recall → sentence --slot-recall,
                       Fill the gap → --slot-cloze, Read → --slot-read (1, 2 or 3)
               first   every card type shows sentence 1
               random  a random sentence per review (the back shows the same one as the front)
   --holiday:  on      a filled Holiday field replaces the regular sentence of its slot (Holiday 1 for slot 1, …)
               off     the Holiday fields are ignored
   --furigana: tap     readings appear while you press the Japanese; a quick tap keeps them on
               shown   readings always visible
   --original-example: off | on   on: the guide's own example joins the pool in random mode               */
.card {
  --sentence: slot;
  --slot-recall: 1;
  --slot-cloze: 2;
  --slot-read: 3;
  --holiday: on;
  --furigana: tap;
  --original-example: off;
}

/* ====== Colours and type ====== */
.card {
  --bg: #ffffff;
  --fg: #1c1c1e;
  --muted: #6e6e73;
  --accent: #d6336c;          /* grammar point */
  --accent-soft: #fdf0f4;
  --travel: #1971c2;          /* travel sentences */
  --surface: #f6f6f8;
  --border: #e3e3e8;
  --ok: #2f9e44;
  font-family: system-ui, sans-serif;
  font-size: 20px;
  line-height: 1.5;
  text-align: center;
  color: var(--fg);
  background-color: var(--bg);
  padding: 8px 12px 24px;
  -webkit-tap-highlight-color: transparent;
}
.card.nightMode, .card.night_mode, .nightMode .card, .night_mode .card {
  --bg: #121214;
  --fg: #ececf1;
  --muted: #9a9aa3;
  --accent: #ff6b9d;
  --accent-soft: #2a1a21;
  --travel: #74c0fc;
  --surface: #1c1c21;
  --border: #2e2e36;
  --ok: #69db7c;
}

/* ---- sentence area ---- */
.card-type {
  font-size: 0.6em;
  letter-spacing: 0.14em;
  text-transform: uppercase;
  color: var(--muted);
  margin: 2px 0 14px;
}
.where {                                   /* situation caption of a travel sentence */
  font-size: 0.8em;
  color: var(--travel);
  margin: -6px 0 8px;
}
.jp {
  font-size: 2.1em;
  line-height: 1.75;
  cursor: pointer;
  touch-action: manipulation;
  transition: transform 0.08s ease;
  outline: none;
  -webkit-tap-highlight-color: transparent;   /* press-and-hold shows the readings: no grey flash, no callout, no selection */
  -webkit-touch-callout: none;
  -webkit-user-select: none;
  user-select: none;
}
.jp:active { transform: scale(0.985); }
.jp ruby { ruby-align: center; }          /* a wide reading does not pull the kanji of its word apart */
.jp rt {
  font-size: 0.42em;
  color: var(--muted);
  visibility: hidden;                     /* readings reserve their space, so nothing jumps when they appear */
  font-feature-settings: "palt" 1;        /* proportional kana: readings take less room */
  letter-spacing: -0.02em;
}
.jp:active rt, .jp.furi-shown rt { visibility: visible; }
@media (hover: hover) and (pointer: fine) {
  .jp:hover rt { visibility: visible; }     /* mouse: hovering shows the readings */
}
.jp b { color: var(--accent); font-weight: 700; }        /* the grammar form */
.jp.plain b { color: inherit; font-weight: inherit; }    /* front of the Read card: no hint */
.jp .blank {
  display: inline-block;
  width: 3.2em;
  height: 0.9em;
  margin: 0 0.12em;
  vertical-align: -0.1em;
  border-bottom: 3px solid var(--accent);
  background: var(--accent-soft);
  border-radius: 4px 4px 0 0;
}
.jp.small { font-size: 1.35em; line-height: 1.7; }
.en { font-size: 1.3em; margin-top: 12px; }
.en.big { font-size: 1.7em; line-height: 1.45; margin-top: 10px; }
.en.dim { color: var(--muted); font-size: 1.1em; }
.en.small { font-size: 0.95em; margin-top: 0; }
.en b { color: var(--accent); font-weight: 700; }        /* the English key words */
.en.plain b { color: inherit; font-weight: inherit; }    /* front of the Recall card: no hint */
.empty { color: var(--muted); font-style: italic; }

/* ---- grammar card (back) ---- */
.gcard {
  text-align: left;
  max-width: 720px;
  margin: 26px auto 0;
  padding: 16px 20px 14px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 16px;
}
.gcard-head { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 10px; }
.gcard .title { font-size: 1.12em; font-weight: 700; margin: 0; flex: 1 1 100%; line-height: 1.35; }
.gcard .title b { font-weight: 700; }
.level {
  order: -1;
  font-size: 0.65em;
  font-weight: 700;
  letter-spacing: 0.06em;
  padding: 2px 8px;
  border-radius: 999px;
  color: var(--accent);
  border: 1.5px solid var(--accent);
}
.forms { display: flex; flex-wrap: wrap; gap: 6px; }
.pill {
  font-size: 1.05em;
  padding: 2px 10px;
  border-radius: 999px;
  background: var(--accent-soft);
  color: var(--accent);
  font-weight: 700;
}
.meaning { font-size: 0.98em; margin: 12px 0 0; }
.block { margin-top: 14px; }
.block h3, .block summary {
  font-size: 0.68em;
  letter-spacing: 0.12em;
  text-transform: uppercase;
  color: var(--muted);
  font-weight: 700;
  margin: 0 0 6px;
}
.block summary { cursor: pointer; list-style: none; }
.block summary::before { content: "▸ "; }
details.block[open] > summary::before { content: "▾ "; }
.pattern .pat {
  display: inline-block;
  font-size: 0.98em;
  padding: 3px 10px;
  margin: 3px 6px 3px 0;
  border-radius: 8px;
  background: var(--bg);
  border: 1px solid var(--border);
}
.rule { font-size: 0.95em; }
.usage, .contrast, .examples { margin: 0; padding-left: 1.2em; font-size: 0.92em; }
.usage li, .contrast li { margin: 4px 0; }
.usage li.mistake { list-style: none; margin-left: -1.2em; padding: 6px 10px; border-radius: 8px; background: var(--bg); border: 1px solid var(--border); }
.usage .x { color: var(--accent); font-weight: 700; }
.usage .ok { color: var(--ok); font-weight: 700; }
.contrast li b { color: var(--accent); }
.contrast .see { display: block; font-size: 0.85em; color: var(--muted); }
.examples { list-style: none; padding-left: 0; }
.examples li { margin: 10px 0; padding: 8px 10px; border-radius: 10px; background: var(--bg); border: 1px solid var(--border); }
.examples li.current { border-color: var(--accent); }
.examples li.orig { border-style: dashed; }
.examples .label { font-size: 0.7em; letter-spacing: 0.1em; text-transform: uppercase; color: var(--muted); margin-bottom: 4px; }
.examples .where { margin: 0 0 2px; font-size: 0.8em; }
.examples .audio { margin-top: 4px; }
.notes { font-size: 0.9em; color: var(--muted); }
.notes img { max-width: 100%; height: auto; }
.notes-examples { margin-top: 10px; }
.tags { font-size: 0.72em; color: var(--muted); margin-top: 14px; font-style: italic; }

@media (max-width: 480px) {
  .card { font-size: 18px; padding: 4px 8px 20px; }
  .jp { font-size: 1.9em; }
  .en.big { font-size: 1.5em; }
  .gcard { padding: 14px 14px 12px; border-radius: 12px; }
}
"""

if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    for i, ctype in enumerate(("recall", "cloze", "read"), 1):
        (OUT / f"{i}_{ctype}_front.html").write_text(front(ctype), encoding="utf-8")
        (OUT / f"{i}_{ctype}_back.html").write_text(back(ctype), encoding="utf-8")
    (OUT / "styling.css").write_text(CSS, encoding="utf-8")
    print("wrote", sorted(p.name for p in OUT.iterdir()))
