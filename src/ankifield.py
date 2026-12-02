#!/usr/bin/env python3
"""
anki-field - AI pipeline for a Japanese grammar deck in Anki (one note per grammar point).

Input is an Anki "Notes in Plain Text" export (tab separated, HTML on, guid column on).
The pipeline runs several independent, resumable rounds. Every round makes one Claude call
per note and stores the result as one JSON line per note, so an interrupted run resumes
where it stopped and single notes can be redone with --guid --force.

Rounds (in the order `all` runs them)
  generate   three native example sentences per note                         -> results/ai_results.jsonl
  question   "Does the Question field describe the grammar point?"           -> results/ai_rounds/question.jsonl
  answer     "Is the Answer a correct, clear rule?"                           -> results/ai_rounds/answer.jsonl
  examples   normalise the guide's example (ruby, English, lines) + core forms -> results/ai_rounds/examples.jsonl
  enrich     new fields: meaning, pattern, usage, contrast, JLPT level, chapter -> results/ai_rounds/enrich.jsonl
  sentences  audit / replace generated sentences, english_key, deck-wide de-duplication -> results/ai_rounds/sentences.jsonl
  final      "Are all fields in accord?" holistic check, small patches, sentence flags -> results/ai_rounds/final.jsonl + patches.jsonl
  holiday    travel sentences for a visit to Japan (the Holiday fields)               -> results/ai_rounds/holiday.jsonl
  holiday_review  audit the travel sentences (keep / edit / replace / drop), deck-wide de-duplication -> results/ai_rounds/holiday_review.jsonl
  build      write output/<input stem>.import.txt (import file) + changelog.md / changelog.json (no API calls)

Decision layer (`resolve`): settles what the audit left open, results in results/ai_rounds/decisions.jsonl
  duplicates one call per flagged pair: same point (keep one, retire the other) or different scope (clearer titles)
  offtarget  guide examples that do not show the card's point: completed / replaced (audio re-recorded)
  notes      the guide's own notes with dangling references, cut-off or misplaced text: smallest repair
  disputed   one card re-decided from scratch at max effort (--guid), when review passes disagree
  tighten    the longest Answer rewrites: keep or shorten
  audio      re-record changed examples with a local VOICEVOX engine (same speaker as the old file when it can be recovered) -> output/media/

Usage
  python src/ankifield.py all                           # everything, resumable (includes the fix loop + build)
  python src/ankifield.py run question --limit 5        # try one round on five notes
  python src/ankifield.py run enrich --guid GUID --force # redo one note
  python src/ankifield.py run final --dry-run           # print the prompts for one note, no API call
  python src/ankifield.py build                         # rebuild the import file from the stored results
  python src/ankifield.py resolve                       # decision layer: duplicates, offtarget, notes, tighten, audio, final, build
  python src/ankifield.py --effort max run disputed --guid GUID --force
  python src/ankifield.py audio                         # (re-)record changed examples; needs VOICEVOX at --voicevox-url
  python src/ankifield.py holiday                       # travel sentences: holiday + holiday_review (+ de-duplication pass), build
"""

from __future__ import annotations

import argparse
import csv
import getpass
import html
import io
import json
import os
import re
import sys
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import anthropic

ROOT = Path(__file__).resolve().parent.parent   # the repository root (this file is src/ankifield.py)
INPUT_DIR = ROOT / "input"          # Anki exports (unchanged)
RESULTS_DIR = ROOT / "results"      # stored round results (resume cache, costs API calls to rebuild)
OUTPUT_DIR = ROOT / "output"        # everything that goes into Anki

# ---------------------------------------------------------------------------
# Deck layout (Anki export of the deck's note type)
# ---------------------------------------------------------------------------
COL = {"guid": 0, "notetype": 1, "deck": 2, "Question": 3, "Answer": 4, "SearchKey": 5, "SearchKey_Short": 6,
       "Example_JP": 7, "Examples_English": 8, "Notes": 9, "Notes_Examples": 10, "Audio": 11, "Tags": 12}
N_COLS = 13
BASE_FIELDS = ["Question", "Answer", "SearchKey", "SearchKey_Short", "Example_JP", "Examples_English",
               "Notes", "Notes_Examples", "Audio"]
# Fields the pipeline adds to the note type, in the order of the import file (after Audio):
#   AI_Meaning … AI_Level  learner summary
#   Sentence<n>_JP  furigana HTML of sentence n, the grammar form wrapped in <b>…</b>
#   Sentence<n>_EN  English of sentence n, the words that express the point wrapped in <b>…</b>
#   Holiday<n>_JP / _EN  travel sentence n in the same format, the English prefixed with a "[situation]"
#                   caption; while filled, the cards show it instead of the regular sentence of slot n
N_SLOTS = 3
SENTENCE_FIELDS = [f"Sentence{i}_{side}" for i in range(1, N_SLOTS + 1) for side in ("JP", "EN")]
HOLIDAY_FIELDS = [f"Holiday{i}_{side}" for i in range(1, N_SLOTS + 1) for side in ("JP", "EN")]
SUMMARY_FIELDS = ["AI_Meaning", "AI_Pattern", "AI_Usage", "AI_Contrast", "AI_Level"]
# Anki maps import columns to fields by position, so this order is the field order of the note type:
# the summary fields first, then the twelve sentence fields.
NEW_FIELDS = SUMMARY_FIELDS + SENTENCE_FIELDS + HOLIDAY_FIELDS
OUT_FIELDS = BASE_FIELDS + NEW_FIELDS
HOLIDAY_KEYS = ["japanese", "ruby", "english", "grammar_form", "english_key", "situation"]
PATCHABLE = ["Question", "Answer", "SearchKey_Short", "AI_Meaning", "AI_Pattern", "AI_Usage", "AI_Contrast", "AI_Level"]
LEVELS = ["N5", "N4", "N3", "N2", "N1"]

# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------
TAG_RE = re.compile(r"<[^>]+>")
BR_RE = re.compile(r"<br\s*/?>", re.I)
KANJI_RE = re.compile(r"[㐀-䶿一-鿿豈-﫿\U00020000-\U0002ffff々〆]")
KANA_RE = re.compile(r"^[぀-ゟ゠-ヿー・]+$")
RUBY_RE = re.compile(r"<ruby>(.*?)<rt>(.*?)</rt></ruby>", re.S)
JP_CHAR_RE = re.compile(r"[぀-ヿ㐀-鿿]")


def strip_html(s: str) -> str:
    s = BR_RE.sub("\n", s)
    s = re.sub(r"</(div|p|li|tr)>", "\n", s, flags=re.I)
    s = re.sub(r"<rt>.*?</rt>", "", s, flags=re.S)  # furigana readings are not part of the text
    s = TAG_RE.sub("", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t ]+", " ", s)
    s = re.sub(r" *\n *", "\n", s)
    s = re.sub(r"\n{2,}", "\n", s)
    return s.strip()


def esc(s: str) -> str:
    """HTML-escape plain text for an Anki field."""
    return html.escape(s, quote=False)


def plain_to_html(s: str) -> str:
    """Plain text with newlines -> escaped HTML with <br>."""
    return "<br>".join(esc(line) for line in s.split("\n"))


def truncate(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def search_key_points(searchkey: str) -> list[str]:
    """Same extraction as the card template's JavaScript: 「…」 minus "(label)" and whitespace."""
    pts = []
    for m in re.findall(r"「([^」]+)」", strip_html(searchkey)):
        p = re.sub(r"\([^)]*\)", "", m)
        p = re.sub(r"\s+", "", p)
        if p and p not in pts:
            pts.append(p)
    return pts


def ruby_to_plain(ruby: str) -> str:
    s = re.sub(r"<rt>.*?</rt>", "", ruby, flags=re.S)
    s = re.sub(r"</?ruby>", "", s)
    return html.unescape(s)


def validate_ruby(jp: str, ruby: str) -> list[str]:
    """Problems with a furigana rendering of the plain sentence `jp`."""
    problems: list[str] = []
    if jp and ruby_to_plain(ruby) != jp:
        problems.append(f"ruby with tags removed ({ruby_to_plain(ruby)!r}) does not equal japanese ({jp!r})")
    leftover = RUBY_RE.sub("", ruby)
    if TAG_RE.search(leftover):
        problems.append("ruby contains malformed or extra HTML tags (only <ruby>X<rt>Y</rt></ruby> allowed)")
    if KANJI_RE.search(leftover):
        problems.append(f"kanji outside <ruby> in ruby text: {''.join(KANJI_RE.findall(leftover))}")
    for base, reading in RUBY_RE.findall(ruby):
        if not base or not all(KANJI_RE.match(c) for c in base):
            problems.append(f"ruby base {base!r} must contain only kanji (move kana outside the tag)")
        if not KANA_RE.match(reading or ""):
            problems.append(f"reading {reading!r} for {base!r} must be kana only")
    return problems


def validate_sentence(s: dict[str, Any]) -> list[str]:
    """Return a list of problems with a generated sentence (empty when fine)."""
    problems: list[str] = []
    jp = (s.get("japanese") or "").strip()
    ruby = (s.get("ruby") or "").strip()
    en = (s.get("english") or "").strip()
    form = (s.get("grammar_form") or "").strip()
    key = (s.get("english_key") or "").strip()
    if not jp:
        problems.append("japanese is empty")
    if not en:
        problems.append("english is empty")
    if TAG_RE.search(jp):
        problems.append("japanese must not contain HTML tags")
    if not JP_CHAR_RE.search(jp):
        problems.append("japanese contains no Japanese characters")
    problems += validate_ruby(jp, ruby)
    if not form:
        problems.append("grammar_form is empty")
    elif form not in jp:
        problems.append(f"grammar_form {form!r} is not a substring of japanese")
    if key and key not in en:
        problems.append(f"english_key {key!r} is not a verbatim substring of english {en!r}")
    elif key and not re.search(r"(?<![A-Za-z'])" + re.escape(key) + r"(?![A-Za-z'])", en):
        problems.append(f"english_key {key!r} must consist of whole words of the English sentence")
    return problems


def balanced(s: str) -> list[str]:
    out = []
    for a, b in ("[]", "()", "「」"):
        if s.count(a) != s.count(b):
            out.append(f"unbalanced {a}{b}")
    return out


def norm_sentence(s: str) -> str:
    return re.sub(r"[\s。．.!！?？、,]", "", s)


# ---------------------------------------------------------------------------
# Reading and writing Anki tab-separated note files
# ---------------------------------------------------------------------------
@dataclass
class RawDeck:
    header: list[str]
    rows: list[list[str]]


def read_anki_tsv(path: Path) -> RawDeck:
    csv.field_size_limit(10**9)
    header, body = [], []
    with path.open(encoding="utf-8", newline="") as f:
        for line in f:
            if not body and line.startswith("#"):
                header.append(line.rstrip("\r\n"))
            else:
                body.append(line)
    rows = list(csv.reader(io.StringIO("".join(body)), delimiter="\t", quotechar='"'))
    rows = [r for r in rows if r]
    widths = {len(r) for r in rows}
    if widths != {N_COLS}:
        sys.exit(f"Unexpected column count(s) {sorted(widths)} - expected {N_COLS} (deck layout changed?)")
    return RawDeck(header, rows)


def note_type_of(path: Path) -> str:
    """The note type named in an Anki notes file (its "#notetype column:N" header)."""
    csv.field_size_limit(10**9)
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    header = [l for l in lines if l.startswith("#")]
    col = next((int(l.split(":", 1)[1]) - 1 for l in header if l.startswith("#notetype column:")), None)
    if col is None:
        sys.exit(f"{path}: no '#notetype column:' header - pass --note-type")
    body = "".join(lines[len(header):])
    names = {r[col] for r in csv.reader(io.StringIO(body), delimiter="\t", quotechar='"') if len(r) > col}
    if len(names) != 1:
        sys.exit(f"{path}: expected one note type, found {sorted(names)} - pass --note-type")
    return names.pop()


def anki_quote(field_text: str) -> str:
    if any(c in field_text for c in '\t\n\r"'):
        return '"' + field_text.replace('"', '""') + '"'
    return field_text


def write_anki_tsv(path: Path, header: list[str], rows: list[list[str]], tags_col_1based: int) -> None:
    out_header = []
    for h in header:
        if h.startswith("#tags column:"):
            h = f"#tags column:{tags_col_1based}"
        out_header.append(h)
    with path.open("w", encoding="utf-8", newline="") as f:
        for h in out_header:
            f.write(h + "\n")
        for r in rows:
            f.write("\t".join(anki_quote(x) for x in r) + "\n")


# ---------------------------------------------------------------------------
# JSONL stores (one line per note; last line for a guid wins)
# ---------------------------------------------------------------------------
class JsonlStore:
    def __init__(self, path: Path, cumulative: bool = False):
        self.path = path
        self.cumulative = cumulative          # True: keep every entry per guid (patches)
        self.lock = threading.Lock()
        self.data: dict[str, Any] = {}
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    d = json.loads(line)
                    if cumulative:
                        self.data.setdefault(d["guid"], []).append(d)
                    else:
                        self.data[d["guid"]] = d

    def __contains__(self, guid: str) -> bool:
        return guid in self.data

    def get(self, guid: str, default: Any = None) -> Any:
        return self.data.get(guid, default)

    def add(self, d: dict[str, Any]) -> None:
        d.setdefault("time", time.strftime("%Y-%m-%dT%H:%M:%S"))
        with self.lock:
            if self.cumulative:
                self.data.setdefault(d["guid"], []).append(d)
            else:
                self.data[d["guid"]] = d
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(d, ensure_ascii=False) + "\n")

    def rewrite(self, guid: str, keep: Callable[[dict[str, Any]], bool], new: list[dict[str, Any]]) -> None:
        """Cumulative stores: drop the entries of `guid` that `keep` rejects, append `new`, rewrite the file.
        Re-reads the file under a lock first, so that two rounds running in parallel do not lose each other's entries."""
        assert self.cumulative
        import fcntl
        for d in new:
            d.setdefault("time", time.strftime("%Y-%m-%dT%H:%M:%S"))
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a+", encoding="utf-8") as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                f.seek(0)
                data: dict[str, list[dict[str, Any]]] = {}
                for line in f.read().splitlines():
                    if line.strip():
                        d = json.loads(line)
                        data.setdefault(d["guid"], []).append(d)
                entries = [d for d in data.get(guid, []) if keep(d)] + list(new)
                if entries:
                    data[guid] = entries
                else:
                    data.pop(guid, None)
                f.seek(0)
                f.truncate()
                for lst in data.values():
                    for d in lst:
                        f.write(json.dumps(d, ensure_ascii=False) + "\n")
                f.flush()
                fcntl.flock(f, fcntl.LOCK_UN)
            self.data = data


# ---------------------------------------------------------------------------
# The current state of a note = original export + every stored round result
# ---------------------------------------------------------------------------
@dataclass
class Note:
    guid: str
    no: int                                  # deck position, 1-based (N<no> in prompts)
    raw: dict[str, str]                      # original export fields (HTML), incl. Tags
    question: str                            # plain text (no <b>)
    answer: str                              # plain text, "\n" line breaks
    core_forms: list[str]                    # SearchKey_Short without 「」
    examples: list[dict[str, str]]           # [{japanese, ruby, english}]
    examples_changed: bool
    tags: list[str]
    sentences: list[dict[str, Any]]          # [{japanese, ruby, english, grammar_form, english_key}]
    ai: dict[str, str]                       # AI_Meaning ... AI_Level, plain text, "\n" line breaks
    holiday: list[dict[str, Any]] = field(default_factory=list)   # travel sentences: sentence keys + situation
    changes: list[dict[str, Any]] = field(default_factory=list)
    retired: str = ""                        # "N<no>" of the note this one duplicates (decision: delete it in Anki)
    resolved: list[dict[str, Any]] = field(default_factory=list)   # final-check issues accepted by a decision

    @property
    def question_html(self) -> str:
        return "<b>" + esc(self.question) + "</b>"

    @property
    def chapter(self) -> str:
        return " ".join(self.tags)


def parse_examples_raw(ex_jp: str, ex_en: str) -> tuple[list[str], list[str], list[str], bool]:
    """-> (plain JP lines from Example_JP, ruby lines, English lines, structure_ok)"""
    jp_lines = [l for l in strip_html(ex_jp).split("\n") if l.strip()]
    lines = [l.strip() for l in BR_RE.split(ex_en) if strip_html(l).strip()]
    if lines and len(lines) % 2 == 0:
        mid = len(lines) // 2
        return jp_lines, lines[:mid], lines[mid:], True
    return jp_lines, lines, [], False


class Pipeline:
    def __init__(self, in_path: Path, results_path: Path, rounds_dir: Path):
        self.in_path = in_path
        self.deck = read_anki_tsv(in_path)
        self.rows = {r[COL["guid"]]: r for r in self.deck.rows}
        self.order = [r[COL["guid"]] for r in self.deck.rows]
        self.no = {g: i + 1 for i, g in enumerate(self.order)}
        self.rounds_dir = rounds_dir
        self.stores: dict[str, JsonlStore] = {
            "generate": JsonlStore(results_path),
            "question": JsonlStore(rounds_dir / "question.jsonl"),
            "answer": JsonlStore(rounds_dir / "answer.jsonl"),
            "examples": JsonlStore(rounds_dir / "examples.jsonl"),
            "enrich": JsonlStore(rounds_dir / "enrich.jsonl"),
            "sentences": JsonlStore(rounds_dir / "sentences.jsonl"),
            "final": JsonlStore(rounds_dir / "final.jsonl"),
            "patches": JsonlStore(rounds_dir / "patches.jsonl", cumulative=True),
            # decision layer (`resolve`): per-round results, and the decisions they produced (applied in view())
            "duplicates": JsonlStore(rounds_dir / "duplicates.jsonl"),
            "offtarget": JsonlStore(rounds_dir / "offtarget.jsonl"),
            "notes": JsonlStore(rounds_dir / "notes_fix.jsonl"),
            "disputed": JsonlStore(rounds_dir / "disputed.jsonl"),
            "tighten": JsonlStore(rounds_dir / "tighten.jsonl"),
            "decisions": JsonlStore(rounds_dir / "decisions.jsonl", cumulative=True),
            # travel sentences: generated, then audited
            "holiday": JsonlStore(rounds_dir / "holiday.jsonl"),
            "holiday_review": JsonlStore(rounds_dir / "holiday_review.jsonl"),
        }
        self.known_tags = self._known_tags()
        self.warned: set[str] = set()

    def _warn(self, msg: str) -> None:
        if msg not in self.warned:
            self.warned.add(msg)
            print(f"  warning: {msg}")

    def _known_tags(self) -> list[str]:
        c: Counter[str] = Counter()
        for r in self.deck.rows:
            for t in r[COL["Tags"]].split():
                c[t] += 1
        return [t for t, _ in c.most_common() if t != "marked"]

    def fixed_tags(self, guid: str) -> list[str]:
        return self.rows[guid][COL["Tags"]].split()

    # -- note view -----------------------------------------------------------
    def view(self, guid: str, exclude: tuple[str, ...] = ()) -> Note:
        """Current state of a note. `exclude`: decision sources left out (a round re-deciding its own result)."""
        row = self.rows[guid]
        raw = {name: row[COL[name]] for name in BASE_FIELDS + ["Tags"]}
        changes: list[dict[str, Any]] = []

        question = strip_html(raw["Question"])
        q = self.stores["question"].get(guid)
        if q and q.get("verdict") == "fix" and q["question"].strip() and q["question"].strip() != question:
            changes.append({"field": "Question", "old": question, "new": q["question"].strip(),
                            "source": "question", "reason": q.get("note") or "; ".join(q.get("issues", []))})
            question = q["question"].strip()

        answer = strip_html(raw["Answer"])
        a = self.stores["answer"].get(guid)
        if a and a.get("verdict") == "fix" and a["answer"].strip() and strip_html(a["answer"]) != answer:
            new = strip_html(a["answer"])
            changes.append({"field": "Answer", "old": answer, "new": new, "source": "answer",
                            "reason": a.get("note") or "; ".join(a.get("issues", []))})
            answer = new

        core_forms = search_key_points(raw["SearchKey_Short"])
        jp_lines, ruby_lines, en_lines, ok = parse_examples_raw(raw["Example_JP"], raw["Examples_English"])
        if ok:
            examples = [{"japanese": strip_html(ruby_to_plain(r)), "ruby": r, "english": strip_html(e)}
                        for r, e in zip(ruby_lines, en_lines)]
        else:
            examples = [{"japanese": j, "ruby": esc(j), "english": ""} for j in jp_lines] or \
                       [{"japanese": strip_html(ruby_to_plain(r)), "ruby": r, "english": ""} for r in ruby_lines]
        examples_changed = False
        ex = self.stores["examples"].get(guid)
        if ex:
            new_forms = [f for f in ex.get("searchkey_short", []) if f]
            if new_forms and new_forms != core_forms:
                changes.append({"field": "SearchKey_Short", "old": "".join(f"「{f}」" for f in core_forms),
                                "new": "".join(f"「{f}」" for f in new_forms), "source": "examples",
                                "reason": "; ".join(ex.get("issues", []))})
                core_forms = new_forms
            new_ex = [{k: e[k].strip() for k in ("japanese", "ruby", "english")} for e in ex["examples"]]
            old_sig = [(e["japanese"], e["ruby"], e["english"]) for e in examples]
            new_sig = [(e["japanese"], e["ruby"], e["english"]) for e in new_ex]
            if old_sig != new_sig or not ok:
                examples_changed = True
                changes.append({"field": "Examples", "old": self._examples_text(examples),
                                "new": self._examples_text(new_ex), "source": "examples",
                                "reason": "; ".join(ex.get("issues", [])) or "normalised",
                                "jp_text_changed": bool(ex.get("jp_text_changed"))})
                examples = new_ex

        tags = self.fixed_tags(guid)
        en = self.stores["enrich"].get(guid)
        ai: dict[str, str] = {}
        if en:
            ai["AI_Meaning"] = en["meaning"].strip()
            ai["AI_Pattern"] = "\n".join(l.strip() for l in en["pattern"] if l.strip())
            ai["AI_Usage"] = "\n".join(l.strip() for l in en["usage"] if l.strip())
            ai["AI_Contrast"] = "\n".join(self.contrast_line(c) for c in en.get("contrast", []) if c.get("form"))
            ai["AI_Level"] = en["level"]
            if not tags and en.get("chapter") in self.known_tags:
                tags = [en["chapter"]]
                changes.append({"field": "Tags", "old": raw["Tags"], "new": en["chapter"], "source": "enrich",
                                "reason": "note had no chapter tag"})

        sentences: list[dict[str, Any]] = []
        s = self.stores["sentences"].get(guid)
        g = self.stores["generate"].get(guid)
        if s:
            sentences = [dict(x) for x in s["sentences"]]
            if g:
                for i, (old, new) in enumerate(zip(g["sentences"], sentences)):
                    if any(old.get(k, "") != new.get(k, "") for k in ("japanese", "ruby", "english", "grammar_form")):
                        changes.append({"field": f"Sentence {i + 1}", "old": f'{old["japanese"]} / {old["english"]}',
                                        "new": f'{new["japanese"]} / {new["english"]}', "source": "sentences",
                                        "reason": "; ".join(new.get("issues", [])) or new.get("verdict", "")})
        elif g:
            sentences = [dict(x, english_key="") for x in g["sentences"]]

        # travel sentences: the audited version when there is one, else the generated one
        holiday: list[dict[str, Any]] = []
        h = self.stores["holiday"].get(guid)
        hr = self.stores["holiday_review"].get(guid)
        if hr:
            prev = hr.get("old") if hr.get("old") is not None else (h["sentences"] if h else [])
            for s in hr["sentences"]:
                i = s.get("index", 0)
                old = prev[i - 1] if 1 <= i <= len(prev) else None
                why = "; ".join(s.get("issues", [])) or s.get("verdict", "")
                if s.get("verdict") == "drop":
                    if old:
                        changes.append({"field": f"Holiday {i}", "old": f'{old["japanese"]} / {old["english"]}', "new": "",
                                        "source": "holiday_review", "reason": why or "dropped"})
                    continue
                if old and any(old.get(k, "") != s.get(k, "") for k in HOLIDAY_KEYS):
                    changes.append({"field": f"Holiday {i}", "old": f'{old["japanese"]} / {old["english"]}',
                                    "new": f'{s["japanese"]} / {s["english"]}', "source": "holiday_review", "reason": why})
                holiday.append(dict(s))
        elif h:
            holiday = [dict(x) for x in h["sentences"]]

        # patches of the final check and the decisions (duplicates / offtarget / notes / disputed / tighten / audio),
        # applied in the order they were made
        retired = ""
        resolved: list[dict[str, Any]] = []
        ops = [dict(pt, kind="patch", source="final") for pt in self.stores["patches"].get(guid, [])]
        ops += [d for d in self.stores["decisions"].get(guid, []) if d.get("source") not in exclude]
        ops.sort(key=lambda d: d.get("time", ""))
        for d in ops:
            kind, src, why = d.get("kind", "patch"), d.get("source", "final"), d.get("reason", "")
            if kind == "patch":
                fld, val = d["field"], d["value"].strip()
                if not val:
                    continue
                if fld == "Question" and val != question:
                    changes.append({"field": "Question", "old": question, "new": val, "source": src, "reason": why})
                    question = val
                elif fld == "Answer" and val != answer:
                    changes.append({"field": "Answer", "old": answer, "new": val, "source": src, "reason": why})
                    answer = val
                elif fld == "SearchKey_Short":
                    forms = [re.sub(r"[「」]", "", l).strip() for l in re.split(r"[\n,]|」\s*「", val) if l.strip()]
                    forms = [f for f in forms if f]
                    if forms and forms != core_forms:
                        changes.append({"field": "SearchKey_Short", "old": "".join(f"「{f}」" for f in core_forms),
                                        "new": "".join(f"「{f}」" for f in forms), "source": src, "reason": why})
                        core_forms = forms
                elif fld in ai and ai[fld] != val:
                    changes.append({"field": fld, "old": ai[fld], "new": val, "source": src, "reason": why})
                    ai[fld] = val
            elif kind == "raw":                       # the guide's own text (HTML): Notes / Notes_Examples
                fld, op = d["field"], d.get("op", "replace")
                if fld not in ("Notes", "Notes_Examples"):
                    continue
                old_html = raw[fld]
                if op == "set":
                    new_html = d["value"]
                elif op == "append":
                    new_html = (old_html.rstrip() + "<br>" + d["value"]) if old_html.strip() else d["value"]
                else:
                    if not d.get("old") or d["old"] not in old_html:
                        self._warn(f"decision for N{self.no[guid]} {fld} did not apply ({truncate(d.get('old', ''), 60)!r} not found)")
                        continue
                    new_html = old_html.replace(d["old"], d["value"], 1)
                if new_html != old_html:
                    changes.append({"field": fld, "old": strip_html(old_html), "new": strip_html(new_html),
                                    "source": src, "reason": why})
                    raw[fld] = new_html
            elif kind == "example":
                new_ex = [{k: e[k].strip() for k in ("japanese", "ruby", "english")} for e in d["examples"]]
                if [(e["japanese"], e["ruby"], e["english"]) for e in new_ex] != \
                        [(e["japanese"], e["ruby"], e["english"]) for e in examples]:
                    changes.append({"field": "Examples", "old": self._examples_text(examples),
                                    "new": self._examples_text(new_ex), "source": src, "reason": why,
                                    "jp_text_changed": [e["japanese"] for e in new_ex] != [e["japanese"] for e in examples]})
                    examples, examples_changed = new_ex, True
                forms = [f for f in d.get("searchkey_short", []) if f]
                if forms and forms != core_forms:
                    changes.append({"field": "SearchKey_Short", "old": "".join(f"「{f}」" for f in core_forms),
                                    "new": "".join(f"「{f}」" for f in forms), "source": src, "reason": why})
                    core_forms = forms
            elif kind == "audio":
                new_audio = f"[sound:{d['file']}]"
                if new_audio != raw["Audio"]:
                    changes.append({"field": "Audio", "old": raw["Audio"], "new": new_audio, "source": src, "reason": why})
                    raw["Audio"] = new_audio
            elif kind == "tags":
                new_tags = [t for t in tags if t not in d.get("remove", [])] + [t for t in d.get("add", []) if t not in tags]
                if new_tags != tags:
                    changes.append({"field": "Tags", "old": " ".join(tags), "new": " ".join(new_tags), "source": src, "reason": why})
                    tags = new_tags
            elif kind == "retire":
                retired = d["duplicate_of"]
                tag = f"duplicate_of_{retired}"
                if tag not in tags:
                    changes.append({"field": "Tags", "old": " ".join(tags), "new": " ".join(tags + [tag]),
                                    "source": src, "reason": why})
                    tags = tags + [tag]
            elif kind == "resolve":
                resolved.append({"fields": list(d.get("fields", [])), "sentences": list(d.get("sentences", [])), "reason": why})

        return Note(guid=guid, no=self.no[guid], raw=raw, question=question, answer=answer, core_forms=core_forms,
                    examples=examples, examples_changed=examples_changed, tags=tags, sentences=sentences, ai=ai,
                    holiday=holiday, changes=changes, retired=retired, resolved=resolved)

    @staticmethod
    def _examples_text(exs: list[dict[str, str]]) -> str:
        return "\n".join(f'{e["japanese"]} / {e["english"]}' for e in exs)

    def current_question(self, guid: str) -> str:
        """Question text with the question-round fix and final-round patches applied."""
        q = strip_html(self.rows[guid][COL["Question"]])
        fix = self.stores["question"].get(guid)
        if fix and fix.get("verdict") == "fix" and fix["question"].strip():
            q = fix["question"].strip()
        for p in self.stores["patches"].get(guid, []):
            if p["field"] == "Question" and p["value"].strip():
                q = p["value"].strip()
        return q

    def contrast_line(self, c: dict[str, Any]) -> str:
        form = c["form"].strip()
        diff = c.get("difference", "").strip()
        ref = ""
        n = c.get("card_no") or 0
        if isinstance(n, int) and 1 <= n <= len(self.order):
            ref = f" → see: {self.current_question(self.order[n - 1])}"
        return f"{form} — {diff}{ref}"

    # -- deck index for the system prompts ------------------------------------
    def index_text(self) -> str:
        lines = ["Deck index - every note as: N<no> <TAB> chapter <TAB> Question <TAB> core forms"]
        for guid in self.order:
            n = self.view(guid)
            lines.append(f"N{n.no}\t{n.chapter or '-'}\t{n.question}"
                         + (f" (retired: duplicate of {n.retired})" if n.retired else "")
                         + f"\t{''.join(f'「{f}」' for f in n.core_forms)}")
        return "\n".join(lines)

    def siblings_text(self, note: Note, limit: int = 40) -> str:
        if not note.tags:
            return ""
        out = []
        for guid in self.order:
            if guid == note.guid:
                continue
            if set(self.fixed_tags(guid)) & set(note.tags):
                out.append(f"N{self.no[guid]} {strip_html(self.rows[guid][COL['Question']])}")
        return "\n".join(out[:limit])


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------
DECK_PRIMER = """You are a native-level Japanese grammar expert, an experienced teacher of Japanese to adult self-learners (JLPT N5 to N1), and a meticulous editor. You work on a learner's Anki deck that follows a Japanese grammar guide: one note per grammar point. A note has these fields:

- Question: the title/description of the grammar point; it is shown as the heading of the answer side. House style: "What the grammar does; optional second phrasing [Qualifier]" - the bracketed qualifier distinguishes sibling cards (e.g. [RU-Verbs] / [U-Verbs], [Polite] / [Casual]).
- Answer: the rule - how the form is built or what is attached to what - or, when the Question is a real question, its direct answer.
- Core forms: the form(s) of the grammar point, e.g. 「じゃない」 (field SearchKey_Short).
- Listed forms: a long, partly machine-generated conjugation list used only to highlight the form in examples; it may contain nonsense forms - ignore it unless a task mentions it.
- Example: the guide's example sentence(s) with furigana and English (fields Example_JP / Examples_English). Audio was recorded from the plain Japanese.
- Notes: the guide's explanation (may be empty).
- Chapter: the note's tag.
- Generated sentences: three short, native, easy example sentences (Japanese, furigana version, English, grammar_form = the exact substring of the sentence that is the grammar point).
- Learner summary (generated): meaning, pattern, usage notes, contrast, JLPT level.

Conventions: Japanese forms are written inside 「」. Keep the guide's terminology (ru-verb, u-verb, state-of-being, te-form, i-adjective, na-adjective, stem, volitional, potential, causative, passive, polite/casual, honorific/humble). Notes are referred to as N<number> (their position in the deck). Write Japanese with kanji the way a native would; never romaji."""

RUBY_RULES = """Furigana (ruby) format - follow exactly
- Wrap every run of kanji in <ruby>KANJI<rt>READING</rt></ruby>. The ruby base contains only kanji (and 々); okurigana, kana, katakana, numbers and punctuation stay outside the tags.
  Correct:   <ruby>食<rt>た</rt></ruby>べる   <ruby>時間<rt>じかん</rt></ruby>   <ruby>役<rt>やく</rt></ruby>に<ruby>立<rt>た</rt></ruby>たない
  Incorrect: <ruby>食べる<rt>たべる</rt></ruby>   <ruby>役に立た<rt>やくにたた</rt></ruby>
- Readings are hiragana only (katakana only when the word itself is read as katakana) and must be the reading in context (今日 → きょう, 一人 → ひとり, 人々 → ひとびと).
- The ruby text with all <ruby>, <rt> and </rt></ruby> tags removed must equal the plain Japanese sentence character for character.
- No other HTML anywhere."""

SENTENCE_RULES = """What a good generated sentence looks like
- Native and natural: something a Japanese person would actually say or write in everyday life (conversation, messages, school, work, shopping, family, weather, hobbies). No textbook stiffness, no translated-from-English phrasing.
- Easy vocabulary: common, high-frequency words (roughly JLPT N5-N4). The only hard part should be the grammar point itself. No rare kanji compounds, literary words, idioms or proper nouns other than very common ones.
- Short: about 6 to 20 characters, one clause or two short clauses.
- The grammar point is present and clearly recognizable, in the register and scope the note teaches (polite note → polite sentence; u-verb note → u-verb; casual/slang note → casual).
- The sentences differ from each other and from the card's own example: vary situation, subject, verbs and nouns.
- English: a natural translation that keeps the nuance the grammar adds (e.g. "I guess", "has to", "ended up").
- grammar_form: the exact substring of the Japanese sentence that is the grammar point itself (the conjugated ending / particle / expression, not the whole word unless the whole word is the point), e.g. "じゃない", "と思った", "なければならない", "てしまった". It must occur verbatim in the sentence.
- english_key: the words of the English translation that express the grammar point (a verbatim substring of `english` made of whole words, e.g. "wasn't", "have to", "ended up", "I'm not" - never a fragment like "'m not"); "" when the nuance is not a contiguous phrase."""

TASK_GENERATE = """Task: write new example sentences for ONE note. You receive the note's fields; write the requested number of sentences for its grammar point, each with ruby, English, grammar_form and english_key.

""" + SENTENCE_RULES + "\n\n" + RUBY_RULES + "\n\nReturn only the JSON described by the schema."

TASK_QUESTION = """Task: check the Question field of ONE note. Decide whether it accurately and clearly describes the grammar point this note teaches, judged against the Answer, the core forms, the example and the guide's notes.

Fix it only when needed:
- accuracy: it describes something other than what the forms / example / notes teach, or it is misleading;
- clarity: a learner could not tell which point is meant; garbled grammar; duplicated words; text that is cut off;
- mechanics: typos, unbalanced brackets or 「」, a wrong or inconsistent qualifier (e.g. says U-Verbs but the note is about ru-verbs; sibling cards spell the same qualifier differently; "Pasive" → "Passive", "Conditonal" → "Conditional", "Volitonal" → "Volitional").
Keep: the deck's style "Description [Qualifier]", the original wording wherever it is fine (users have studied with these titles), the qualifier in square brackets, English only (Japanese forms in 「」 only when already present or indispensable). Do not add the answer (the form itself) to the Question when it is not already there. Do not make it longer than about 140 characters. No HTML. When the Question is a real question ("Is it possible to ...?") keep it a question.
duplicate_of: if another note in the index teaches exactly the same point with the same scope (not a sibling with a different qualifier), give its number as N<no>; else "".
Return: verdict "ok" (question = current text, unchanged) or "fix" (question = corrected text), issues (short and specific), severity, note (one line explaining the change, else "")."""

TASK_ANSWER = """Task: check the Answer field of ONE note. Does it give a correct, clear rule (formation / what is attached to what / how it is used) - or, if the Question is a real question, a correct direct answer? Judge against the guide's notes, the core forms and the example.

Fix it only when needed: factual errors; contradiction with the forms, the example or the Question; confusing or garbled wording; a missing essential step (e.g. "attach X" without saying to what form); typos; broken formatting. Keep the original wording and length where they are fine; keep 「」 notation and the guide's terminology; separate lines with a newline character; no HTML. Do not turn a short rule into an essay (stay under about 400 characters unless the current text is longer). A very short answer ("NO!") is fine when it answers the question - but you may add a few words that make it self-explanatory.
Return: verdict "ok" (answer = current text, unchanged) or "fix" (answer = corrected text), issues, severity, note."""

TASK_EXAMPLES = """Task: check and normalise the example of ONE note. You get Example_JP (plain text), the Japanese ruby lines and English lines parsed from Examples_English (they may be badly structured), and the core forms.

Produce `examples`: one entry {japanese, ruby, english} per Japanese sentence or dialogue line, in order.
- japanese: plain text, no HTML. Keep the original Japanese wording - audio was recorded from Example_JP - except when it is clearly broken: truncated text, furigana leaked into the text (e.g. 飲のまなかった → 飲まなかった), English glued onto the Japanese, stray spaces. Remove list numbers such as "3. "; keep speaker labels such as "太郎：" or "Ａ：" only if the plain Example_JP has them. Set jp_text_changed=true if you changed any Japanese wording beyond removing numbering / labels / spaces.
- ruby: the same sentence with furigana (format below). Correct wrong readings.
- english: the guide's translation. Keep its literal flavour; fix only errors, garbled text, wrong line assignment or a missing translation (then write one).
- example_demonstrates_point: true when the example really contains / illustrates this note's grammar point.
- searchkey_short: the core form(s) of this grammar point as a list of plain forms (no 「」), 1-4 entries. Return the current list unchanged when it is right; fix it when an entry is broken (e.g. "である)"), wrong, or the form the Answer and example actually use is missing.
- issues: what was wrong, short; empty when everything was fine.

""" + RUBY_RULES

TASK_ENRICH = """Task: write the learner summary fields for ONE note, in clear plain English for an adult self-learner. Be concrete and specific to THIS note's point and its qualifier / scope; do not repeat the Question; no filler, no "this grammar point is used to".
- meaning: 1-2 sentences: what the grammar expresses and when a Japanese speaker reaches for it.
- pattern: the formation, compact, one variant per array entry, e.g. "Noun / na-adjective + じゃない", "Verb (te-form) + しまう", "i-adjective: drop い + くない", "Verb (stem) + ましょう". Use the guide's names for forms; 「」 around resulting forms when helpful.
- usage: 2-4 bullet points (plain strings, no bullet characters): register (casual / polite / written), nuance, typical situations, restrictions. Exactly one bullet is a common learner mistake written as "✗ wrong Japanese → ✓ correct Japanese (short why)" with real example phrases.
- contrast: 1-3 entries of similar or easily confused grammar: form (plain Japanese, no 「」), difference (one line: how it differs from this note's point), card_no (the number of the deck note that teaches that form, from the index; 0 when none). Prefer forms that have their own card.
- level: the JLPT level (N5 … N1) at which this point is typically taught.
- chapter: the chapter tag for this note. If the note already has a tag, return exactly that tag. If it has none, choose the best fitting tag from the list of existing tags (the content and the neighbouring notes in the deck order are the strongest hints).
No HTML anywhere."""

TASK_SENTENCES = """Task: audit the generated example sentences of ONE note and fix what is wrong. You get the note (checked fields, meaning, pattern) and its sentences (japanese, ruby, english, grammar_form). Judge every sentence:
- natural, correct Japanese that a native speaker would say; easy vocabulary (N5-N4); 6-20 characters;
- it clearly uses THIS note's grammar point in the register and scope the note teaches (polite note → polite form; u-verb note → u-verb; casual note → casual);
- ruby: readings correct in context, format exact;
- english: natural and faithful, conveys the nuance of the point;
- grammar_form: the exact substring that is the grammar point itself.
verdict per sentence: "keep" (nothing to change), "edit" (a small correction - a reading, the English, the grammar_form - the sentence stays), "replace" (write a new sentence: wrong grammar, unnatural, off-target, too hard, too similar to another sentence of this note or to the card's example, or flagged below as used on another card).
Always return the FINAL version of every sentence, index 1..N in order, including english_key. Replacements must follow the rules below and must differ from every sentence listed under "do not use".

""" + SENTENCE_RULES + "\n\n" + RUBY_RULES

TASK_FINAL = """Task: final consistency check of ONE complete note - "are all fields in accord?". Read every field and verify that they all describe the SAME grammar point, with the same scope / qualifier and register, and that nothing contradicts anything else:
- Question, Answer, pattern, meaning and core forms: same point, same forms, same restrictions (e.g. a [U-Verbs] note whose pattern or sentences use ru-verbs is wrong);
- usage / contrast: true statements about this point; a contrast "see:" reference must be a genuinely different point;
- example and generated sentences: really use the point in the taught scope; each grammar_form matches the pattern; each english_key is the part of the English that expresses the point;
- level plausible, chapter fits, spelling consistent (terminology variants like "u-verb" / "U-Verbs" are fine; typos are not); text readable for a learner.
Report `issues` (field + what is wrong). When a fix is a small text change to Question, Answer, SearchKey_Short, AI_Meaning, AI_Pattern, AI_Usage, AI_Contrast or AI_Level, return it in `patches` with the COMPLETE new field value (plain text; AI_Pattern / AI_Usage / AI_Contrast / SearchKey_Short: one entry per line; AI_Contrast lines keep the form "form — difference → see: card title"). For a problem in a generated sentence return `sentence_issues` (index 1..N and what is wrong) - sentences are fixed by a separate step, do not patch sentence fields. consistent=true when there is nothing to fix. Do not nitpick style; report what would mislead or confuse a learner."""

# ---------------------------------------------------------------------------
# JSON schemas (structured outputs)
# ---------------------------------------------------------------------------
SENTENCE_ITEM = {
    "type": "object",
    "properties": {
        "japanese": {"type": "string", "description": "Plain Japanese sentence, no HTML."},
        "ruby": {"type": "string", "description": "Same sentence with <ruby>漢字<rt>かんじ</rt></ruby> around every kanji run."},
        "english": {"type": "string", "description": "Natural English translation."},
        "grammar_form": {"type": "string", "description": "Exact substring of `japanese` that is the grammar point."},
        "english_key": {"type": "string", "description": "Verbatim substring of `english` that expresses the grammar point, or empty."},
    },
    "required": ["japanese", "ruby", "english", "grammar_form", "english_key"],
    "additionalProperties": False,
}
SCHEMA_GENERATE = {
    "type": "object",
    "properties": {"sentences": {"type": "array", "items": SENTENCE_ITEM}},
    "required": ["sentences"], "additionalProperties": False,
}
SCHEMA_QUESTION = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["ok", "fix"]},
        "issues": {"type": "array", "items": {"type": "string"}},
        "severity": {"type": "string", "enum": ["none", "typo", "clarity", "accuracy"]},
        "question": {"type": "string", "description": "Final Question text, plain (no HTML). Identical to the current text when verdict is ok."},
        "duplicate_of": {"type": "string", "description": "N<no> of a note teaching exactly the same point with the same scope, else empty."},
        "note": {"type": "string", "description": "One line explaining the change, else empty."},
    },
    "required": ["verdict", "issues", "severity", "question", "duplicate_of", "note"], "additionalProperties": False,
}
SCHEMA_ANSWER = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["ok", "fix"]},
        "issues": {"type": "array", "items": {"type": "string"}},
        "severity": {"type": "string", "enum": ["none", "typo", "clarity", "accuracy"]},
        "answer": {"type": "string", "description": "Final Answer text, plain, newline for line breaks. Identical to the current text when verdict is ok."},
        "note": {"type": "string"},
    },
    "required": ["verdict", "issues", "severity", "answer", "note"], "additionalProperties": False,
}
SCHEMA_EXAMPLES = {
    "type": "object",
    "properties": {
        "examples": {"type": "array", "items": {
            "type": "object",
            "properties": {"japanese": {"type": "string"}, "ruby": {"type": "string"}, "english": {"type": "string"}},
            "required": ["japanese", "ruby", "english"], "additionalProperties": False}},
        "jp_text_changed": {"type": "boolean"},
        "example_demonstrates_point": {"type": "boolean"},
        "searchkey_short": {"type": "array", "items": {"type": "string"}},
        "issues": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["examples", "jp_text_changed", "example_demonstrates_point", "searchkey_short", "issues"],
    "additionalProperties": False,
}
SCHEMA_ENRICH = {
    "type": "object",
    "properties": {
        "meaning": {"type": "string"},
        "pattern": {"type": "array", "items": {"type": "string"}},
        "usage": {"type": "array", "items": {"type": "string"}},
        "contrast": {"type": "array", "items": {
            "type": "object",
            "properties": {"form": {"type": "string"}, "difference": {"type": "string"}, "card_no": {"type": "integer"}},
            "required": ["form", "difference", "card_no"], "additionalProperties": False}},
        "level": {"type": "string", "enum": LEVELS},
        "chapter": {"type": "string"},
    },
    "required": ["meaning", "pattern", "usage", "contrast", "level", "chapter"], "additionalProperties": False,
}
SCHEMA_SENTENCES = {
    "type": "object",
    "properties": {
        "sentences": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "index": {"type": "integer"},
                "verdict": {"type": "string", "enum": ["keep", "edit", "replace"]},
                "issues": {"type": "array", "items": {"type": "string"}},
                **SENTENCE_ITEM["properties"],
            },
            "required": ["index", "verdict", "issues"] + SENTENCE_ITEM["required"], "additionalProperties": False}},
    },
    "required": ["sentences"], "additionalProperties": False,
}
SCHEMA_FINAL = {
    "type": "object",
    "properties": {
        "consistent": {"type": "boolean"},
        "issues": {"type": "array", "items": {
            "type": "object", "properties": {"field": {"type": "string"}, "issue": {"type": "string"}},
            "required": ["field", "issue"], "additionalProperties": False}},
        "patches": {"type": "array", "items": {
            "type": "object",
            "properties": {"field": {"type": "string", "enum": PATCHABLE}, "value": {"type": "string"}, "reason": {"type": "string"}},
            "required": ["field", "value", "reason"], "additionalProperties": False}},
        "sentence_issues": {"type": "array", "items": {
            "type": "object", "properties": {"index": {"type": "integer"}, "issue": {"type": "string"}},
            "required": ["index", "issue"], "additionalProperties": False}},
    },
    "required": ["consistent", "issues", "patches", "sentence_issues"], "additionalProperties": False,
}


# ---------------------------------------------------------------------------
# Building the per-note prompt
# ---------------------------------------------------------------------------
def describe_note(p: Pipeline, n: Note, *, notes_chars: int = 2000, siblings: bool = True,
                  sentences: bool = False, summary: bool = False, holiday: bool = False) -> str:
    raw = n.raw
    parts = [f"=== Note N{n.no} ===",
             f"Chapter: {n.chapter or '(no tag)'}",
             f"Question: {n.question}",
             f"Answer: {n.answer}",
             f"Core forms (SearchKey_Short): {''.join(f'「{f}」' for f in n.core_forms) or '(empty)'}"]
    listed = truncate(strip_html(raw["SearchKey"]).replace("\n", " "), 400)
    if listed and search_key_points(raw["SearchKey"]) != n.core_forms:
        parts.append(f"Listed forms (excerpt, context only): {listed}")
    ex_lines = [f"  JP: {e['japanese']}" + (f"\n  EN: {e['english']}" if e["english"] else "") for e in n.examples]
    parts.append("Example (guide):\n" + ("\n".join(ex_lines) if ex_lines else "  (none)"))
    notes = truncate(strip_html(raw["Notes"]), notes_chars)
    if notes:
        parts.append(f"Guide notes:\n{notes}")
    notes_ex = truncate(strip_html(raw["Notes_Examples"]), 600)
    if notes_ex:
        parts.append(f"Further examples from the notes:\n{notes_ex}")
    if summary and n.ai:
        parts.append("Learner summary (generated):\n"
                     f"  meaning: {n.ai.get('AI_Meaning', '')}\n"
                     f"  pattern: {n.ai.get('AI_Pattern', '').replace(chr(10), ' | ')}\n"
                     f"  usage: {n.ai.get('AI_Usage', '').replace(chr(10), ' | ')}\n"
                     f"  contrast: {n.ai.get('AI_Contrast', '').replace(chr(10), ' | ')}\n"
                     f"  level: {n.ai.get('AI_Level', '')}")
    if sentences and n.sentences:
        lines = []
        for i, s in enumerate(n.sentences, 1):
            lines.append(f"  {i}. japanese: {s['japanese']}\n     ruby: {s['ruby']}\n     english: {s['english']}\n"
                         f"     grammar_form: {s['grammar_form']}\n     english_key: {s.get('english_key', '')}")
        parts.append("Generated sentences:\n" + "\n".join(lines))
    if holiday and n.holiday:
        lines = []
        for i, s in enumerate(n.holiday, 1):
            lines.append(f"  {i}. situation: {s.get('situation', '')}\n     japanese: {s['japanese']}\n     ruby: {s['ruby']}\n"
                         f"     english: {s['english']}\n     grammar_form: {s['grammar_form']}\n     english_key: {s.get('english_key', '')}")
        parts.append("Travel sentences (Holiday fields):\n" + "\n".join(lines))
    if siblings:
        sib = p.siblings_text(n)
        if sib:
            parts.append("Sibling cards in the same chapter:\n" + sib)
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Rounds
# ---------------------------------------------------------------------------
@dataclass
class Round:
    name: str
    task: str
    schema: dict[str, Any]
    user: Callable[["Pipeline", Note, dict[str, Any]], str]
    check: Callable[["Pipeline", Note, dict[str, Any], dict[str, Any]], list[str]]
    save: Callable[["Pipeline", Note, dict[str, Any], dict[str, Any]], None]
    with_index: bool = True
    prepare: Callable[["Pipeline", list[str]], dict[str, Any]] | None = None
    store: str = ""
    select: Callable[["Pipeline"], list[str]] | None = None      # default note selection (else: every note)
    exclude: tuple[str, ...] = ()                                 # decision sources hidden from this round's own view
    effort: str = ""                                              # effort override (else --effort)
    runner: Callable[["Pipeline", argparse.Namespace, Any], int] | None = None   # custom runner (e.g. per pair)


ROUNDS: dict[str, Round] = {}


def register(r: Round) -> Round:
    ROUNDS[r.name] = r
    return r


# -- generate ----------------------------------------------------------------
def user_generate(p: Pipeline, n: Note, ctx: dict[str, Any]) -> str:
    return describe_note(p, n, siblings=False) + (
        f"\n\nWrite {ctx['n_sentences']} new sentences for this grammar point (do NOT reuse the card's example), "
        "each with ruby, English translation, grammar_form and english_key.")


def check_sentences_list(sents: list[dict[str, Any]], n_required: int, avoid: list[str]) -> list[str]:
    problems: list[str] = []
    seen: set[str] = set()
    for i, s in enumerate(sents, 1):
        pr = validate_sentence(s)
        if pr:
            problems.append(f"sentence {i} ({s.get('japanese', '')!r}): " + "; ".join(pr))
        key = norm_sentence(s.get("japanese", ""))
        if key in seen:
            problems.append(f"sentence {i} duplicates another sentence of this note")
        seen.add(key)
        if key in avoid:
            problems.append(f"sentence {i} ({s.get('japanese', '')!r}) is one of the sentences you must not use")
    if len(sents) != n_required:
        problems.append(f"{len(sents)} sentences returned, exactly {n_required} required")
    return problems


def check_generate(p: Pipeline, n: Note, data: dict[str, Any], ctx: dict[str, Any]) -> list[str]:
    avoid = [norm_sentence(e["japanese"]) for e in n.examples]
    return check_sentences_list(data.get("sentences", []), ctx["n_sentences"], avoid)


def save_generate(p: Pipeline, n: Note, data: dict[str, Any], meta: dict[str, Any]) -> None:
    sents = [{k: str(s[k]).strip() for k in SENTENCE_ITEM["required"]} for s in data["sentences"]]
    points = search_key_points(n.raw["SearchKey"])
    missing = []
    for s in sents:
        if not any(pt in s["japanese"] for pt in points) and s["grammar_form"] not in missing:
            missing.append(s["grammar_form"])
    p.stores["generate"].add({"guid": n.guid, "sentences": sents, "appended_search_keys": missing, **meta})


register(Round("generate", TASK_GENERATE, SCHEMA_GENERATE, user_generate, check_generate, save_generate,
               with_index=False, store="generate"))


# -- question ------------------------------------------------------------------
def user_question(p: Pipeline, n: Note, ctx: dict[str, Any]) -> str:
    return describe_note(p, n) + "\n\nCheck the Question field of this note."


def check_question(p: Pipeline, n: Note, data: dict[str, Any], ctx: dict[str, Any]) -> list[str]:
    q = data.get("question", "").strip()
    problems = []
    if not q:
        problems.append("question is empty")
    if TAG_RE.search(q) or "<" in q:
        problems.append("question must not contain HTML")
    if len(q) > 220:
        problems.append("question is too long (max ~140 characters)")
    problems += balanced(q)
    d = data.get("duplicate_of", "").strip()
    if d and not re.fullmatch(r"N\d+", d):
        problems.append("duplicate_of must be N<number> or empty")
    return problems


def save_question(p: Pipeline, n: Note, data: dict[str, Any], meta: dict[str, Any]) -> None:
    q = data["question"].strip()
    verdict = "fix" if q != n.question else "ok"
    p.stores["question"].add({"guid": n.guid, "verdict": verdict, "question": q, "issues": data["issues"],
                              "severity": data["severity"], "duplicate_of": data["duplicate_of"].strip(),
                              "note": data["note"].strip(), "old": n.question, **meta})


register(Round("question", TASK_QUESTION, SCHEMA_QUESTION, user_question, check_question, save_question, store="question"))


# -- answer --------------------------------------------------------------------
def user_answer(p: Pipeline, n: Note, ctx: dict[str, Any]) -> str:
    return describe_note(p, n, notes_chars=3000) + "\n\nCheck the Answer field of this note."


def check_answer(p: Pipeline, n: Note, data: dict[str, Any], ctx: dict[str, Any]) -> list[str]:
    a = data.get("answer", "").strip()
    problems = []
    if not a:
        problems.append("answer is empty")
    if TAG_RE.search(a):
        problems.append("answer must not contain HTML (use newline characters for line breaks)")
    if len(a) > max(1500, len(n.answer) + 200):
        problems.append("answer is too long")
    return problems


def save_answer(p: Pipeline, n: Note, data: dict[str, Any], meta: dict[str, Any]) -> None:
    a = data["answer"].strip()
    verdict = "fix" if a != n.answer else "ok"
    p.stores["answer"].add({"guid": n.guid, "verdict": verdict, "answer": a, "issues": data["issues"],
                            "severity": data["severity"], "note": data["note"].strip(), "old": n.answer, **meta})


register(Round("answer", TASK_ANSWER, SCHEMA_ANSWER, user_answer, check_answer, save_answer, with_index=False, store="answer"))


# -- examples ------------------------------------------------------------------
def user_examples(p: Pipeline, n: Note, ctx: dict[str, Any]) -> str:
    raw = n.raw
    jp_lines, ruby_lines, en_lines, ok = parse_examples_raw(raw["Example_JP"], raw["Examples_English"])
    parts = [describe_note(p, n, notes_chars=1200, siblings=False),
             "Raw example fields:",
             "Example_JP (plain, audio source):\n" + ("\n".join(f"  {l}" for l in jp_lines) or "  (empty)"),
             "Examples_English - Japanese ruby lines:\n" + ("\n".join(f"  {l}" for l in ruby_lines) or "  (none)"),
             "Examples_English - English lines:\n" + ("\n".join(f"  {l}" for l in en_lines) or "  (none)")]
    if not ok:
        parts.append("Warning: Examples_English does not have an even number of lines (Japanese lines followed by "
                     "the same number of English lines); sort the lines out yourself.")
    parts.append("Check and normalise the example and the core forms of this note.")
    return "\n\n".join(parts)


def check_examples(p: Pipeline, n: Note, data: dict[str, Any], ctx: dict[str, Any]) -> list[str]:
    problems = []
    exs = data.get("examples", [])
    if not exs:
        problems.append("examples is empty")
    for i, e in enumerate(exs, 1):
        jp, ruby, en = e.get("japanese", "").strip(), e.get("ruby", "").strip(), e.get("english", "").strip()
        if not jp:
            problems.append(f"example {i}: japanese is empty")
        if TAG_RE.search(jp):
            problems.append(f"example {i}: japanese must not contain HTML")
        if not en:
            problems.append(f"example {i}: english is empty")
        for pr in validate_ruby(jp, ruby):
            problems.append(f"example {i}: {pr}")
    forms = [f.strip() for f in data.get("searchkey_short", [])]
    if not forms or not all(forms):
        problems.append("searchkey_short must list 1-4 non-empty forms")
    if any(("「" in f or "」" in f) for f in forms):
        problems.append("searchkey_short entries must not contain 「」")
    if len(forms) > 6:
        problems.append("searchkey_short has too many entries (max 4)")
    return problems


def save_examples(p: Pipeline, n: Note, data: dict[str, Any], meta: dict[str, Any]) -> None:
    exs = [{k: e[k].strip() for k in ("japanese", "ruby", "english")} for e in data["examples"]]
    p.stores["examples"].add({"guid": n.guid, "examples": exs, "jp_text_changed": bool(data["jp_text_changed"]),
                              "example_demonstrates_point": bool(data["example_demonstrates_point"]),
                              "searchkey_short": [f.strip() for f in data["searchkey_short"]],
                              "issues": data["issues"], **meta})


register(Round("examples", TASK_EXAMPLES, SCHEMA_EXAMPLES, user_examples, check_examples, save_examples,
               with_index=False, store="examples"))


# -- enrich --------------------------------------------------------------------
def prepare_enrich(p: Pipeline, guids: list[str]) -> dict[str, Any]:
    return {"tags": p.known_tags}


def user_enrich(p: Pipeline, n: Note, ctx: dict[str, Any]) -> str:
    parts = [describe_note(p, n, notes_chars=3000, sentences=True)]
    if not n.tags:
        i = n.no - 1
        neigh = []
        for j in range(max(0, i - 3), min(len(p.order), i + 4)):
            if j != i:
                g = p.order[j]
                neigh.append(f"N{j + 1} [{' '.join(p.fixed_tags(g)) or '-'}] {strip_html(p.rows[g][COL['Question']])}")
        parts.append("This note has NO chapter tag. Existing tags (most used first):\n" + ", ".join(ctx["tags"]) +
                     "\n\nNeighbouring notes in deck order:\n" + "\n".join(neigh))
    parts.append("Write the learner summary fields for this note.")
    return "\n\n".join(parts)


def check_enrich(p: Pipeline, n: Note, data: dict[str, Any], ctx: dict[str, Any]) -> list[str]:
    problems = []
    if not data.get("meaning", "").strip():
        problems.append("meaning is empty")
    pat = [l for l in data.get("pattern", []) if l.strip()]
    if not pat:
        problems.append("pattern is empty")
    usage = [l for l in data.get("usage", []) if l.strip()]
    if not 2 <= len(usage) <= 5:
        problems.append("usage must have 2-4 bullet points")
    if not any("✗" in u or "✓" in u for u in usage):
        problems.append('one usage bullet must be a common mistake in the form "✗ … → ✓ … (why)"')
    if len(data.get("contrast", [])) > 4:
        problems.append("contrast: at most 3 entries")
    for c in data.get("contrast", []):
        if not c.get("form", "").strip():
            problems.append("contrast entry without form")
        if c.get("card_no", 0) < 0 or c.get("card_no", 0) > len(p.order):
            problems.append(f"contrast card_no {c.get('card_no')} does not exist")
    if data.get("level") not in LEVELS:
        problems.append("level must be N5..N1")
    ch = data.get("chapter", "").strip()
    if n.tags and ch != n.tags[0] and ch not in n.tags:
        problems.append(f"chapter must be the note's existing tag {n.tags[0]!r}")
    if not n.tags and ch not in ctx["tags"]:
        problems.append("chapter must be one of the existing tags listed")
    for k in ("meaning", "pattern", "usage", "contrast"):
        if TAG_RE.search(json.dumps(data.get(k, ""), ensure_ascii=False)):
            problems.append(f"{k} must not contain HTML")
    return problems


def save_enrich(p: Pipeline, n: Note, data: dict[str, Any], meta: dict[str, Any]) -> None:
    p.stores["enrich"].add({"guid": n.guid, "meaning": data["meaning"].strip(),
                            "pattern": [l.strip() for l in data["pattern"] if l.strip()],
                            "usage": [l.strip() for l in data["usage"] if l.strip()],
                            "contrast": data["contrast"], "level": data["level"],
                            "chapter": data["chapter"].strip(), **meta})


register(Round("enrich", TASK_ENRICH, SCHEMA_ENRICH, user_enrich, check_enrich, save_enrich,
               prepare=prepare_enrich, store="enrich"))


# -- sentences ----------------------------------------------------------------
def prepare_sentences(p: Pipeline, guids: list[str]) -> dict[str, Any]:
    """Find sentences that are used by more than one note; every note but the first keeps nothing."""
    owners: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for guid in p.order:
        for i, s in enumerate(p.view(guid).sentences, 1):
            owners[norm_sentence(s["japanese"])].append((guid, i))
    dup: dict[str, dict[int, str]] = defaultdict(dict)      # guid -> {index: other note label}
    for key, lst in owners.items():
        if len(lst) > 1:
            first = lst[0][0]
            for guid, i in lst[1:]:
                dup[guid][i] = f"N{p.no[first]} ({strip_html(p.rows[first][COL['Question']])[:60]})"
    return {"dup": dup}


def user_sentences(p: Pipeline, n: Note, ctx: dict[str, Any]) -> str:
    parts = [describe_note(p, n, notes_chars=1500, siblings=False, sentences=True, summary=True)]
    flags = []
    for i, other in ctx["dup"].get(n.guid, {}).items():
        flags.append(f"  sentence {i} is also used on card {other} - replace it with a different sentence")
    fin = p.stores["final"].get(n.guid)
    if fin:
        for si in fin.get("sentence_issues", []):
            flags.append(f"  sentence {si['index']}: {si['issue']} (found by the consistency check)")
    if flags:
        parts.append("Flags:\n" + "\n".join(flags))
    avoid = [e["japanese"] for e in n.examples]
    parts.append("Do not use (card example / sentences of other cards):\n" + "\n".join(f"  {a}" for a in avoid))
    parts.append("Audit the generated sentences of this note and return the final version of all of them.")
    return "\n\n".join(parts)


def check_sentences(p: Pipeline, n: Note, data: dict[str, Any], ctx: dict[str, Any]) -> list[str]:
    sents = data.get("sentences", [])
    avoid = [norm_sentence(e["japanese"]) for e in n.examples]
    problems = check_sentences_list(sents, len(n.sentences), avoid)
    idx = [s.get("index") for s in sents]
    if idx != list(range(1, len(n.sentences) + 1)):
        problems.append(f"index must be 1..{len(n.sentences)} in order")
    flagged = ctx["dup"].get(n.guid, {})
    for s in sents:
        i = s.get("index")
        if i in flagged and i - 1 < len(n.sentences) and norm_sentence(s["japanese"]) == norm_sentence(n.sentences[i - 1]["japanese"]):
            problems.append(f"sentence {i} must be replaced (used on another card) but is unchanged")
    return problems


def save_sentences(p: Pipeline, n: Note, data: dict[str, Any], meta: dict[str, Any]) -> None:
    out = []
    for s in data["sentences"]:
        d = {k: str(s[k]).strip() for k in SENTENCE_ITEM["required"]}
        d["verdict"] = s["verdict"]
        d["issues"] = s["issues"]
        out.append(d)
    p.stores["sentences"].add({"guid": n.guid, "sentences": out, **meta})


register(Round("sentences", TASK_SENTENCES, SCHEMA_SENTENCES, user_sentences, check_sentences, save_sentences,
               with_index=False, prepare=prepare_sentences, store="sentences"))


# -- final ---------------------------------------------------------------------
def user_final(p: Pipeline, n: Note, ctx: dict[str, Any]) -> str:
    return describe_note(p, n, notes_chars=1500, sentences=True, summary=True) + \
        "\n\nCheck whether all fields of this note are in accord."


def check_final(p: Pipeline, n: Note, data: dict[str, Any], ctx: dict[str, Any]) -> list[str]:
    problems = []
    for pt in data.get("patches", []):
        if pt.get("field") not in PATCHABLE:
            problems.append(f"patch field {pt.get('field')!r} is not patchable")
        if not pt.get("value", "").strip():
            problems.append(f"patch for {pt.get('field')} has an empty value")
        if TAG_RE.search(pt.get("value", "")):
            problems.append(f"patch for {pt.get('field')} must not contain HTML")
        if pt.get("field") == "AI_Level" and pt.get("value", "").strip() not in LEVELS:
            problems.append("AI_Level patch must be N5..N1")
        if pt.get("field") == "Question":
            problems += balanced(pt.get("value", ""))
    for si in data.get("sentence_issues", []):
        if not 1 <= si.get("index", 0) <= len(n.sentences):
            problems.append(f"sentence_issues index {si.get('index')} does not exist")
    return problems


def save_final(p: Pipeline, n: Note, data: dict[str, Any], meta: dict[str, Any]) -> None:
    p.stores["final"].add({"guid": n.guid, "consistent": bool(data["consistent"]), "issues": data["issues"],
                           "patches": data["patches"], "sentence_issues": data["sentence_issues"], **meta})
    for pt in data["patches"]:
        p.stores["patches"].add({"guid": n.guid, "field": pt["field"], "value": pt["value"].strip(),
                                 "reason": pt["reason"]})


register(Round("final", TASK_FINAL, SCHEMA_FINAL, user_final, check_final, save_final, store="final"))


# -- holiday: travel sentences for a visit to Japan (fields Holiday1..3) ------------------------
TRAVEL_CONTEXT = """Travel context
The sentences are for an adult self-learner who visits Japan. Situations a visitor is in: airport and immigration; trains, IC cards, platforms, transfers, the shinkansen; buses and taxis; asking the way; hotel and ryokan (check-in, breakfast time, yukata, onsen etiquette); restaurants, izakaya, ramen shops with ticket machines, cafés (ordering, allergies, paying, receipts); convenience stores; shopping and tax-free counters; temples and shrines; sightseeing and photos; coin lockers and luggage forwarding; pharmacies and feeling ill; the weather; lost items; mobile data and internet access; small talk with people they meet (where they are from, how long they stay, what they like about Japan)."""

HOLIDAY_RULES = """What a good travel sentence looks like
- Realistic: something a visitor really says in that situation, or really hears from staff and announcements, or reads on signs, menus and tickets. Nothing contrived - the grammar point must sit naturally in the situation.
- Register and scope exactly as the note teaches: a polite note → polite speech to staff or strangers; a casual note → talking with a Japanese friend met while travelling, with a child, or to oneself; a written or formal note → a sign, menu, announcement or pamphlet; a [U-Verbs] note uses an u-verb, a [Nouns] note a noun, and so on. The form must be present and clearly recognizable.
- Easy vocabulary (JLPT N5-N4) plus the travel words a visitor needs anyway (駅, 切符, 改札, 乗り換え, 予約, 領収書, 両替, 荷物, 温泉, 薬, 免税 …). Kanji as a native writes them; never romaji.
- Short: 6-25 characters, one or two clauses.
- situation: an English caption of 2-7 words that sets the scene and makes the speaker clear; it is shown above the sentence: "At the ticket counter", "Asking a passer-by", "A clerk at the konbini asks", "Sign at the onsen", "To a friend at dinner".
- english: a natural translation that keeps the nuance of the grammar point.
- grammar_form: the exact substring of the Japanese sentence that is the grammar point itself (the conjugated ending / particle / expression, not the whole word unless the whole word is the point), e.g. "じゃない", "てもいいですか", "なければなりません". It must occur verbatim in the sentence.
- english_key: the words of the English translation that express the grammar point (a verbatim substring of `english` made of whole words, e.g. "May I", "have to", "don't"); "" when the nuance is not a contiguous phrase."""

TASK_HOLIDAY = """Task: write travel sentences for ONE note - sentences a learner can use when visiting Japan, each using THIS note's grammar point. They fill the note's Holiday fields; while these are filled (and the --holiday card setting is on), the cards show them instead of the regular sentences, on the same three cards: sentence 1 on the Recall card (English → say it in Japanese), sentence 2 on the Fill-the-gap card, sentence 3 on the Read card (Japanese → understand it).

Write 0 to 3 sentences:
- Sentences 1 and 2 are things the learner SAYS. Sentence 3 is preferably something they HEAR or READ (a clerk's question, an announcement, a sign, a line on a menu); when the point is not used by staff or in writing, sentence 3 is another sentence they say.
- Write fewer than three - or none - when the grammar point has no natural, realistic use when travelling in Japan (the card then keeps its regular sentences). Most points allow three; rare literary or archaic forms often allow none. Never force the grammar into a situation.
- Different from the note's regular sentences and from the guide's example, and from each other (vary place, partner and purpose).

""" + TRAVEL_CONTEXT + "\n\n" + HOLIDAY_RULES + "\n\n" + RUBY_RULES

HOLIDAY_ITEM = {
    "type": "object",
    "properties": {**SENTENCE_ITEM["properties"],
                   "situation": {"type": "string", "description": "English caption of 2-7 words: where, with whom, who speaks."}},
    "required": SENTENCE_ITEM["required"] + ["situation"],
    "additionalProperties": False,
}
SCHEMA_HOLIDAY = {
    "type": "object",
    "properties": {
        "sentences": {"type": "array", "items": HOLIDAY_ITEM},
        "note": {"type": "string", "description": "One line on why there are fewer than three sentences; else empty."},
    },
    "required": ["sentences", "note"], "additionalProperties": False,
}


def check_holiday_list(n: Note, sents: list[dict[str, Any]]) -> list[str]:
    """Problems with a list of travel sentences (entries with verdict "drop" are skipped)."""
    problems: list[str] = []
    live = [s for s in sents if s.get("verdict") != "drop"]
    if len(live) > N_SLOTS:
        problems.append(f"{len(live)} sentences returned, at most {N_SLOTS} allowed")
    avoid = {norm_sentence(e["japanese"]) for e in n.examples} | {norm_sentence(s["japanese"]) for s in n.sentences}
    seen: set[str] = set()
    for i, s in enumerate(sents, 1):
        if s.get("verdict") == "drop":
            continue
        pr = validate_sentence(s)
        jp = (s.get("japanese") or "").strip()
        if len(jp) > 32:
            pr.append("too long (6-25 characters)")
        sit = (s.get("situation") or "").strip()
        if not sit:
            pr.append("situation is empty")
        elif len(sit) > 60 or TAG_RE.search(sit) or "[" in sit or "]" in sit or JP_CHAR_RE.search(sit):
            pr.append("situation must be a short English caption without brackets, HTML or Japanese")
        key = norm_sentence(jp)
        if key in avoid:
            pr.append("repeats a regular sentence or the guide's example of this note - write a different travel sentence")
        if key in seen:
            pr.append("repeats another travel sentence of this note")
        seen.add(key)
        if pr:
            problems.append(f"sentence {s.get('index', i)} ({jp!r}): " + "; ".join(pr))
    return problems


def user_holiday(p: Pipeline, n: Note, ctx: dict[str, Any]) -> str:
    return describe_note(p, n, notes_chars=1500, siblings=False, sentences=True, summary=True) + \
        f"\n\nWrite up to {N_SLOTS} travel sentences for this note (fewer, or none, when the point has no natural travel use)."


def check_holiday(p: Pipeline, n: Note, data: dict[str, Any], ctx: dict[str, Any]) -> list[str]:
    return check_holiday_list(n, data.get("sentences", []))


def save_holiday(p: Pipeline, n: Note, data: dict[str, Any], meta: dict[str, Any]) -> None:
    sents = [{k: str(s[k]).strip() for k in HOLIDAY_KEYS} for s in data["sentences"]]
    p.stores["holiday"].add({"guid": n.guid, "sentences": sents, "note": data["note"].strip(), **meta})


register(Round("holiday", TASK_HOLIDAY, SCHEMA_HOLIDAY, user_holiday, check_holiday, save_holiday,
               with_index=False, store="holiday"))


# -- holiday_review: audit the travel sentences, deck-wide de-duplication -----------------------
TASK_HOLIDAY_REVIEW = """Task: audit the travel sentences of ONE note (its Holiday fields) and fix what is wrong. You get the note (checked fields, learner summary, regular sentences) and its travel sentences (situation, japanese, ruby, english, grammar_form, english_key). Judge every travel sentence:
- realistic: a visitor to Japan would really say it - or really hear or read it - in the captioned situation, and the caption fits (place, partner, who speaks);
- natural, correct Japanese in the register and scope THIS note teaches (polite note → polite; casual note → casual; u-verb note → u-verb …), clearly using this note's grammar point;
- easy enough (N5-N4 plus travel words), 6-25 characters;
- ruby readings correct in context, format exact; english natural and faithful; grammar_form the exact substring that is the point; english_key the words that express it.
verdict per sentence: "keep" (nothing to change), "edit" (a small correction - a reading, the caption, the English, the grammar_form - the sentence stays), "replace" (write a new travel sentence: wrong, unnatural, off-target, contrived, too hard, too similar to another sentence of this note, or flagged below as used on another card), "drop" (no realistic travel sentence for this grammar point exists for this slot - the card then shows its regular sentence; prefer replace whenever a natural sentence is possible). For drop return the sentence fields empty.
Always return every sentence with its original index, in order, in its FINAL version. Replacements follow the rules below and must differ from every sentence listed under "do not use".

""" + TRAVEL_CONTEXT + "\n\n" + HOLIDAY_RULES + "\n\n" + RUBY_RULES

SCHEMA_HOLIDAY_REVIEW = {
    "type": "object",
    "properties": {
        "sentences": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "index": {"type": "integer"},
                "verdict": {"type": "string", "enum": ["keep", "edit", "replace", "drop"]},
                "issues": {"type": "array", "items": {"type": "string"}},
                **HOLIDAY_ITEM["properties"],
            },
            "required": ["index", "verdict", "issues"] + HOLIDAY_ITEM["required"], "additionalProperties": False}},
    },
    "required": ["sentences"], "additionalProperties": False,
}


def holiday_duplicates(p: Pipeline) -> dict[str, dict[int, str]]:
    """Travel sentences used by more than one note: {guid: {index: "N<no> (title)"}} for every note but the first."""
    owners: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for guid in p.order:
        for i, s in enumerate(p.view(guid).holiday, 1):
            owners[norm_sentence(s["japanese"])].append((guid, i))
    dup: dict[str, dict[int, str]] = defaultdict(dict)
    for lst in owners.values():
        if len(lst) > 1:
            first = lst[0][0]
            for guid, i in lst[1:]:
                dup[guid][i] = f"N{p.no[first]} ({p.view(first).question[:60]})"
    return dup


def prepare_holiday_review(p: Pipeline, guids: list[str]) -> dict[str, Any]:
    """Duplicate flags, and every travel sentence in use ({normalized: (guid, japanese)}, first note wins)."""
    taken: dict[str, tuple[str, str]] = {}
    for guid in p.order:
        for s in p.view(guid).holiday:
            taken.setdefault(norm_sentence(s["japanese"]), (guid, s["japanese"]))
    return {"dup": holiday_duplicates(p), "taken": taken}


def select_holiday_review(p: Pipeline) -> list[str]:
    return [g for g in p.order if p.view(g).holiday]


def user_holiday_review(p: Pipeline, n: Note, ctx: dict[str, Any]) -> str:
    parts = [describe_note(p, n, notes_chars=1200, siblings=False, sentences=True, summary=True, holiday=True)]
    flags = [f"  travel sentence {i} is also used on card {other} - replace it with a different sentence"
             for i, other in ctx["dup"].get(n.guid, {}).items()]
    if flags:
        parts.append("Flags:\n" + "\n".join(flags))
    avoid = [e["japanese"] for e in n.examples] + [s["japanese"] for s in n.sentences]
    # travel sentences other notes already use with this note's forms (a replacement must not land on one of them)
    forms = {f for f in n.core_forms if f} | {s.get("grammar_form", "") for s in n.holiday if s.get("grammar_form")}
    others = [jp for key, (g, jp) in ctx.get("taken", {}).items() if g != n.guid and any(f in key for f in forms)]
    parts.append("Do not use (the guide's example / the regular sentences of this note):\n" + "\n".join(f"  {a}" for a in avoid))
    if others:
        parts.append("Already used as travel sentences on other cards (do not write these either):\n"
                     + "\n".join(f"  {a}" for a in others[:40]))
    parts.append("Audit the travel sentences of this note and return the final version of all of them.")
    return "\n\n".join(parts)


def check_holiday_review(p: Pipeline, n: Note, data: dict[str, Any], ctx: dict[str, Any]) -> list[str]:
    sents = data.get("sentences", [])
    problems = check_holiday_list(n, sents)
    if [s.get("index") for s in sents] != list(range(1, len(n.holiday) + 1)):
        problems.append(f"index must be 1..{len(n.holiday)} in order, one entry per current travel sentence")
    flagged = ctx["dup"].get(n.guid, {})
    taken = ctx.get("taken", {})
    for s in sents:
        i = s.get("index")
        if s.get("verdict") == "drop":
            continue
        key = norm_sentence(s.get("japanese", ""))
        if i in flagged and 1 <= i <= len(n.holiday) and key == norm_sentence(n.holiday[i - 1]["japanese"]):
            problems.append(f"travel sentence {i} must be replaced (used on another card) but is unchanged")
        elif key in taken and taken[key][0] != n.guid:
            problems.append(f"travel sentence {i} ({s.get('japanese', '')!r}) is already used on card N{p.no[taken[key][0]]} - write a different one")
    return problems


def save_holiday_review(p: Pipeline, n: Note, data: dict[str, Any], meta: dict[str, Any]) -> None:
    out = []
    for s in data["sentences"]:
        d = {k: str(s.get(k, "")).strip() for k in HOLIDAY_KEYS}
        d.update(index=s["index"], verdict=s["verdict"], issues=s["issues"])
        out.append(d)
    p.stores["holiday_review"].add({"guid": n.guid, "sentences": out,
                                    "old": [{k: s.get(k, "") for k in HOLIDAY_KEYS} for s in n.holiday], **meta})


register(Round("holiday_review", TASK_HOLIDAY_REVIEW, SCHEMA_HOLIDAY_REVIEW, user_holiday_review, check_holiday_review,
               save_holiday_review, with_index=False, prepare=prepare_holiday_review, store="holiday_review",
               select=select_holiday_review))

# ===========================================================================
# Decision layer - rounds that settle what the audit left open (results -> decisions.jsonl)
# ===========================================================================
NOTE_HTML_OK = {"<br>", "<br/>", "<br />", "<b>", "</b>", "<i>", "</i>"}


def html_tags_ok(s: str) -> list[str]:
    bad = sorted({t for t in TAG_RE.findall(s) if t.lower() not in NOTE_HTML_OK})
    return [f"HTML tag {t} is not allowed (only <br>, <b>, <i>)" for t in bad]


def open_issues(p: Pipeline, guid: str) -> list[dict[str, str]]:
    """Issues of the final check that none of its own patches addressed."""
    fin = p.stores["final"].get(guid)
    if not fin:
        return []
    patched = {pt["field"] for pt in fin["patches"]}
    return [i for i in fin["issues"] if i["field"] not in patched]


def set_decisions(p: Pipeline, guid: str, source: str, entries: list[dict[str, Any]]) -> None:
    """Replace the decisions one round made for one note (a re-run replaces them, they do not pile up)."""
    for d in entries:
        d.update({"guid": guid, "source": source})
    p.stores["decisions"].rewrite(guid, keep=lambda d: d.get("source") != source, new=entries)


# -- offtarget: the guide's example does not show the card's point ---------------
TASK_OFFTARGET = """Task: fix the example of ONE note whose example does not demonstrate the note's grammar point (flagged by the example review and/or the final consistency check; the findings are quoted). The audio is re-recorded by TTS afterwards, so the Japanese text MAY change now - but only as far as needed.
Choose exactly one action:
- add_line: the existing line is worth keeping (the context half of a dialogue, the "before" version of a transformation, a contrasting form): keep it unchanged and add the line(s) that show the point - the guide's own companion sentence when you know it (the findings often quote it), else a sentence in its plain style. The added line must contain the form in the scope this note teaches.
- replace: the existing sentence belongs to a sibling card or shows another form: replace it with the guide's own sentence for THIS point when you know it (the findings may quote it), else write a short natural sentence in the same style (easy vocabulary, 8-25 characters, kanji as a native would write) that shows the point in the taught scope (a [RU-Verbs] card gets a ru-verb, a [Nouns] card a noun, a casual card casual speech, and so on).
- fix_text: the sentence is the right one but its wording is broken or ungrammatical (e.g. a missing particle): return it corrected.
- keep: only if the example does demonstrate the point after all - return the current example unchanged and say why in `reason`.
For every example line return japanese (plain text), ruby, english (keep the guide's literal flavour) and `point`: the exact substring of `japanese` that is this note's grammar form ("" for a pure context line). Unless the action is keep, at least one line must have a non-empty `point`.
searchkey_short: the core forms (no 「」, 1-4 entries) - return the current list unless the new example uses a form of this point that is missing from it.
reason: one or two lines - what was wrong and what you did (say so when you used the guide's own sentence).

""" + RUBY_RULES

SCHEMA_OFFTARGET = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["add_line", "replace", "fix_text", "keep"]},
        "examples": {"type": "array", "items": {
            "type": "object",
            "properties": {"japanese": {"type": "string"}, "ruby": {"type": "string"}, "english": {"type": "string"},
                           "point": {"type": "string", "description": "Exact substring of japanese that is this note's grammar form; empty for a context line."}},
            "required": ["japanese", "ruby", "english", "point"], "additionalProperties": False}},
        "searchkey_short": {"type": "array", "items": {"type": "string"}},
        "reason": {"type": "string"},
    },
    "required": ["action", "examples", "searchkey_short", "reason"], "additionalProperties": False,
}


def example_findings(p: Pipeline, guid: str) -> list[str]:
    out = []
    ex = p.stores["examples"].get(guid) or {}
    if ex and not ex.get("example_demonstrates_point", True):
        out += [f"example review: {i}" for i in ex.get("issues", [])]
    for i in open_issues(p, guid):
        if i["field"].lower().startswith("example"):
            out.append(f"final check ({i['field']}): {i['issue']}")
    return out


def select_offtarget(p: Pipeline) -> list[str]:
    return [g for g in p.order if g not in p.stores["disputed"] and example_findings(p, g)]


def user_offtarget(p: Pipeline, n: Note, ctx: dict[str, Any]) -> str:
    lines = [f"  {i}. japanese: {e['japanese']}\n     ruby: {e['ruby']}\n     english: {e['english']}"
             for i, e in enumerate(n.examples, 1)]
    return "\n\n".join([
        describe_note(p, n, notes_chars=2000, sentences=True, summary=True),
        "Current example lines:\n" + "\n".join(lines),
        "Findings about the example:\n" + "\n".join(f"  - {f}" for f in example_findings(p, n.guid)),
        "Decide the action and return the complete example of this note."])


def check_offtarget(p: Pipeline, n: Note, data: dict[str, Any], ctx: dict[str, Any]) -> list[str]:
    problems = []
    exs = data.get("examples", [])
    if not exs:
        problems.append("examples is empty")
    for i, e in enumerate(exs, 1):
        jp, ruby, en, pt = (e.get(k, "").strip() for k in ("japanese", "ruby", "english", "point"))
        if not jp:
            problems.append(f"example {i}: japanese is empty")
        if TAG_RE.search(jp):
            problems.append(f"example {i}: japanese must not contain HTML")
        if not en:
            problems.append(f"example {i}: english is empty")
        problems += [f"example {i}: {x}" for x in validate_ruby(jp, ruby)]
        if pt and pt not in jp:
            problems.append(f"example {i}: point {pt!r} is not a substring of the japanese")
    cur = [e["japanese"] for e in n.examples]
    new = [e.get("japanese", "").strip() for e in exs]
    action = data.get("action")
    if action == "keep":
        if new != cur:
            problems.append("action keep requires the current Japanese lines unchanged")
    else:
        if not any(e.get("point", "").strip() for e in exs):
            problems.append("at least one line must have a non-empty point (the substring that is the grammar form)")
        if new == cur:
            problems.append(f"action {action} but the Japanese lines are unchanged - change them or choose keep")
        if action == "add_line" and (len(new) <= len(cur) or new[:len(cur)] != cur):
            problems.append("action add_line must keep the current lines unchanged and add the new line(s) after them")
    forms = [f.strip() for f in data.get("searchkey_short", [])]
    if not forms or not all(forms) or len(forms) > 4:
        problems.append("searchkey_short must list 1-4 non-empty forms")
    if any(("「" in f or "」" in f) for f in forms):
        problems.append("searchkey_short entries must not contain 「」")
    return problems


def save_offtarget(p: Pipeline, n: Note, data: dict[str, Any], meta: dict[str, Any]) -> None:
    exs = [{k: e[k].strip() for k in ("japanese", "ruby", "english", "point")} for e in data["examples"]]
    forms = [f.strip() for f in data["searchkey_short"] if f.strip()]
    reason = data["reason"].strip()
    p.stores["offtarget"].add({"guid": n.guid, "action": data["action"], "examples": exs, "searchkey_short": forms,
                               "reason": reason, "old": [e["japanese"] for e in n.examples], **meta})
    if data["action"] != "keep":
        entries = [{"kind": "example", "examples": [{k: e[k] for k in ("japanese", "ruby", "english")} for e in exs],
                    "searchkey_short": forms if forms != n.core_forms else [], "reason": f"{data['action']}: {reason}"}]
    else:
        entries = [{"kind": "resolve", "fields": ["Example", "Example_JP", "Examples_English"], "reason": reason}]
    set_decisions(p, n.guid, "offtarget", entries)


register(Round("offtarget", TASK_OFFTARGET, SCHEMA_OFFTARGET, user_offtarget, check_offtarget, save_offtarget,
               with_index=False, store="offtarget", select=select_offtarget, exclude=("offtarget",)))


# -- notes: the guide's own text with a problem the final check found ------------
TASK_NOTES = """Task: repair the guide's own text on ONE note (fields Notes and Notes_Examples) where the final consistency check found a problem: a reference to an example that is not on the card, a cut-off or duplicated sentence, a merged or self-contradicting paragraph, a typo, or an explanation that belongs to another grammar point. These are the guide's words: change as little as possible and keep the guide's voice.
Rules
- A dangling reference ("the example above", "example 4", "see how it is already 'is tall'") is resolved by ADDING the example it refers to - the guide's own sentence with its translation when you know it, else a faithful equivalent - to Notes_Examples (op append; format: Japanese sentence<br>English translation; several examples separated by <br><br>), or, when that is simpler, by rewording the reference so that it points at the example that is on the card. Never leave a reference the learner cannot resolve.
- A cut-off sentence is completed from the guide; a duplicated passage is removed; a merged or self-contradicting paragraph is rewritten so that it says what the guide says about THIS note's point; an explanation that belongs to another grammar point is replaced by the guide's explanation of this note's point (short, in the same style, if you must write it yourself) or removed when nothing in the guide applies - then say so in reason.
- ops: op "replace" (old = a verbatim excerpt of the current HTML that occurs exactly once; value = its replacement), "append" (value is added at the end of the field), or "set" (value replaces the whole field). Allowed HTML: <br>, <b>, <i> only; no other tags, no other markup. Japanese with kanji; 「」 around forms as in the guide.
- Return an empty ops list when the text is fine as it is (e.g. the problem was already fixed); always give a reason."""

SCHEMA_NOTES = {
    "type": "object",
    "properties": {
        "ops": {"type": "array", "items": {
            "type": "object",
            "properties": {"field": {"type": "string", "enum": ["Notes", "Notes_Examples"]},
                           "op": {"type": "string", "enum": ["replace", "append", "set"]},
                           "old": {"type": "string", "description": "replace: verbatim excerpt of the current HTML that occurs exactly once; else empty"},
                           "value": {"type": "string"}},
            "required": ["field", "op", "old", "value"], "additionalProperties": False}},
        "reason": {"type": "string"},
    },
    "required": ["ops", "reason"], "additionalProperties": False,
}


def notes_findings(p: Pipeline, guid: str) -> list[dict[str, str]]:
    return [i for i in open_issues(p, guid) if i["field"] in ("Notes", "Notes_Examples", "Examples_English")]


def select_notes(p: Pipeline) -> list[str]:
    return [g for g in p.order if notes_findings(p, g)]


def user_notes(p: Pipeline, n: Note, ctx: dict[str, Any]) -> str:
    return "\n\n".join([
        describe_note(p, n, notes_chars=600, siblings=False),
        "Current Notes (raw HTML - copy excerpts verbatim for op replace):\n" + (n.raw["Notes"] or "(empty)"),
        "Current Notes_Examples (raw HTML):\n" + (n.raw["Notes_Examples"] or "(empty)"),
        "Findings of the final check:\n" + "\n".join(f"  - {i['field']}: {i['issue']}" for i in notes_findings(p, n.guid)),
        "Repair the guide's text with the smallest necessary ops (or return no ops if it is fine now)."])


def check_notes(p: Pipeline, n: Note, data: dict[str, Any], ctx: dict[str, Any]) -> list[str]:
    problems = []
    state = {"Notes": n.raw["Notes"], "Notes_Examples": n.raw["Notes_Examples"]}
    for i, op in enumerate(data.get("ops", []), 1):
        fld, kind, old, val = op.get("field"), op.get("op"), op.get("old", ""), op.get("value", "")
        if fld not in state:
            problems.append(f"op {i}: field must be Notes or Notes_Examples")
            continue
        problems += [f"op {i}: {x}" for x in html_tags_ok(val)]
        if kind == "replace":
            if not old:
                problems.append(f"op {i}: replace needs `old`")
            elif state[fld].count(old) != 1:
                problems.append(f"op {i}: `old` must occur exactly once in the current {fld} HTML "
                                f"(found {state[fld].count(old)} times) - copy it verbatim from the prompt")
            else:
                state[fld] = state[fld].replace(old, val, 1)
        elif kind in ("append", "set"):
            if not val.strip():
                problems.append(f"op {i}: {kind} needs a non-empty value")
            state[fld] = (state[fld] + "<br>" + val) if kind == "append" else val
        else:
            problems.append(f"op {i}: unknown op")
    return problems


def save_notes(p: Pipeline, n: Note, data: dict[str, Any], meta: dict[str, Any]) -> None:
    ops = [{k: op[k] for k in ("field", "op", "old", "value")} for op in data["ops"]]
    reason = data["reason"].strip()
    p.stores["notes"].add({"guid": n.guid, "ops": ops, "reason": reason, **meta})
    entries = [{"kind": "raw", "field": op["field"], "op": op["op"], "old": op["old"], "value": op["value"], "reason": reason}
               for op in ops]
    if not entries:
        entries = [{"kind": "resolve", "fields": ["Notes", "Notes_Examples", "Examples_English"], "reason": reason}]
    set_decisions(p, n.guid, "notes", entries)


register(Round("notes", TASK_NOTES, SCHEMA_NOTES, user_notes, check_notes, save_notes,
               with_index=False, store="notes", select=select_notes, exclude=("notes",)))


# -- duplicates: one call per flagged pair ------------------------------------
TASK_DUPLICATES = """Task: decide what to do with TWO notes that the title review flagged as possible duplicates. You see both notes completely. Decide:
- same_point: both teach the same grammar point with the same scope / qualifier, so the deck should keep only one. Choose `keep` (the note whose fields are more complete and accurate; when equal, the one that sits where the chapter order introduces the point) and `retire` (the other; the user deletes it in Anki). If the kept note's Question or Answer gets better by taking over wording from the retired one, return the improved text in questions / answers; otherwise leave those lists empty.
- different_scope: they teach distinguishable points (another form, register, scope or use case, or one is the general case and the other a special case worth its own card). Then make the difference visible: return BOTH Questions in `questions` (unchanged where already clear) in the house style "Description [Qualifier]", under 140 characters, English (Japanese forms in 「」 only when indispensable); the two titles must be unmistakable next to each other. Add an Answer in `answers` only when it must change to state the scope.
reason: two or three lines an editor can follow. Be decisive: a short note is not a duplicate because it is short, and two notes are not different because their titles differ."""

SCHEMA_DUPLICATES = {
    "type": "object",
    "properties": {
        "relation": {"type": "string", "enum": ["same_point", "different_scope"]},
        "keep": {"type": "string", "description": "same_point: N<no> of the note to keep; else empty"},
        "retire": {"type": "string", "description": "same_point: N<no> of the note to retire; else empty"},
        "reason": {"type": "string"},
        "questions": {"type": "array", "items": {
            "type": "object", "properties": {"no": {"type": "string"}, "question": {"type": "string"}},
            "required": ["no", "question"], "additionalProperties": False}},
        "answers": {"type": "array", "items": {
            "type": "object", "properties": {"no": {"type": "string"}, "answer": {"type": "string"}},
            "required": ["no", "answer"], "additionalProperties": False}},
    },
    "required": ["relation", "keep", "retire", "reason", "questions", "answers"], "additionalProperties": False,
}


def duplicate_pairs(p: Pipeline) -> list[tuple[str, str]]:
    """Pairs flagged by the question round (each pair once, lower note number first)."""
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for g in p.order:
        d = (p.stores["question"].get(g) or {}).get("duplicate_of", "") or ""
        if re.fullmatch(r"N\d+", d) and 1 <= int(d[1:]) <= len(p.order):
            a, b = sorted((g, p.order[int(d[1:]) - 1]), key=lambda x: p.no[x])
            if a != b and (a, b) not in seen:
                seen.add((a, b))
                pairs.append((a, b))
    return pairs


def check_duplicates(p: Pipeline, pair: tuple[str, str], data: dict[str, Any]) -> list[str]:
    nos = {f"N{p.no[g]}" for g in pair}
    problems = []
    if data["relation"] == "same_point":
        if data["keep"] not in nos or data["retire"] not in nos or data["keep"] == data["retire"]:
            problems.append(f"same_point: keep and retire must be the two notes {sorted(nos)} and differ")
    else:
        if {q["no"] for q in data["questions"]} != nos or len(data["questions"]) != 2:
            problems.append(f"different_scope: questions must contain exactly one entry for each of {sorted(nos)}")
        qs = [q["question"].strip().lower() for q in data["questions"]]
        if len(qs) == 2 and qs[0] == qs[1]:
            problems.append("different_scope: the two Questions must differ")
    for q in data["questions"]:
        t = q["question"].strip()
        if q["no"] not in nos:
            problems.append(f"questions: {q['no']} is not one of the two notes")
        if not t or len(t) > 220 or TAG_RE.search(t):
            problems.append(f"question for {q['no']} is empty, too long or contains HTML")
        problems += [f"question for {q['no']}: {x}" for x in balanced(t)]
    for a in data["answers"]:
        if a["no"] not in nos or not a["answer"].strip() or TAG_RE.search(a["answer"]):
            problems.append(f"answers: entry for {a['no']} is invalid (unknown note, empty, or HTML)")
    return problems


def save_duplicates(p: Pipeline, pair: tuple[str, str], data: dict[str, Any], meta: dict[str, Any]) -> None:
    p.stores["duplicates"].add({"guid": pair[0], "pair": list(pair),
                                **{k: data[k] for k in SCHEMA_DUPLICATES["properties"]}, **meta})
    by_no = {f"N{p.no[g]}": g for g in pair}
    reason = data["reason"].strip()
    entries: dict[str, list[dict[str, Any]]] = {g: [] for g in pair}
    if data["relation"] == "same_point":
        entries[by_no[data["retire"]]].append({"kind": "retire", "duplicate_of": data["keep"], "reason": reason})
    for q in data["questions"]:
        g = by_no[q["no"]]
        if q["question"].strip() != p.view(g, exclude=("duplicates",)).question:
            entries[g].append({"kind": "patch", "field": "Question", "value": q["question"].strip(), "reason": reason})
    for a in data["answers"]:
        g = by_no[a["no"]]
        if a["answer"].strip() != p.view(g, exclude=("duplicates",)).answer:
            entries[g].append({"kind": "patch", "field": "Answer", "value": a["answer"].strip(), "reason": reason})
    for g, ents in entries.items():
        set_decisions(p, g, "duplicates", ents)


def run_duplicates(p: Pipeline, args: argparse.Namespace, client: anthropic.Anthropic | None) -> int:
    pairs = duplicate_pairs(p)
    if args.guid:
        pairs = [k for k in pairs if set(k) & set(args.guid)]
        if len(args.guid) == 2 and all(g in p.no for g in args.guid) and not pairs:
            a, b = sorted(args.guid, key=lambda x: p.no[x])
            pairs = [(a, b)]                     # pair named on the command line (e.g. flagged by the final check)
    store = p.stores["duplicates"]
    if not args.force:
        pairs = [k for k in pairs if not ((store.get(k[0]) or {}).get("pair") == list(k))]
    if args.limit:
        pairs = pairs[: args.limit]
    system = DECK_PRIMER + "\n\n" + TASK_DUPLICATES + "\n\n" + p.index_text()
    print(f"\n### round duplicates: {len(store.data)} pairs done, {len(pairs)} to do (model={args.model}, effort={args.effort})")

    def user(pair: tuple[str, str]) -> str:
        parts = []
        for g in pair:
            n = p.view(g, exclude=("duplicates",))
            q = p.stores["question"].get(g) or {}
            parts.append(describe_note(p, n, notes_chars=2500, siblings=False, sentences=True, summary=True))
            if q.get("note") or q.get("duplicate_of"):
                parts.append(f"Title review of N{n.no}: {q.get('note') or '-'} (flagged as a duplicate of {q.get('duplicate_of') or '-'})")
        parts.append("Decide what to do with these two notes.")
        return "\n\n".join(parts)

    if args.dry_run:
        if pairs:
            print("=" * 70, "\nSYSTEM PROMPT\n", system, "\n", "=" * 70, "\nUSER PROMPT\n", user(pairs[0]), sep="")
        return 0
    if not pairs:
        return 0
    assert client is not None
    caller = Caller(client, args.model, args.effort, use_fallbacks=not args.no_fallback and "haiku" not in args.model)
    failures = 0

    def work(pair: tuple[str, str]) -> tuple[dict[str, Any], dict[str, Any]]:
        return caller.run(system, user(pair), SCHEMA_DUPLICATES, lambda d: check_duplicates(p, pair, d))

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(work, k): k for k in pairs}
        for fut in as_completed(futures):
            pair = futures[fut]
            label = " / ".join(f"N{p.no[g]}" for g in pair)
            try:
                data, meta = fut.result()
            except Exception as e:  # noqa: BLE001
                failures += 1
                print(f"  FAILED  {label}: {truncate(str(e), 300)}")
                continue
            save_duplicates(p, pair, data, meta)
            print(f"[{label}] {data['relation']}"
                  + (f": keep {data['keep']}, retire {data['retire']}" if data["relation"] == "same_point" else "")
                  + f"  — {truncate(data['reason'], 140)}")
    return failures


register(Round("duplicates", TASK_DUPLICATES, SCHEMA_DUPLICATES, lambda p, n, c: "", lambda p, n, d, c: [],
               lambda p, n, d, m: None, store="duplicates", runner=run_duplicates))


# -- disputed: one card re-decided from scratch ---------------------------------
TASK_DISPUTED = """Task: re-decide ONE card from scratch. The review passes disagreed about it (their findings are quoted), so an expert decision is wanted instead of another round of patching. You are that expert: decide what this card should teach so that every field is accurate, natural, consistent with its sibling card(s) and worth studying - then write the complete card.
Consider: what the guide literally says, and what native speakers actually say or write (register, frequency, set phrases); whether the forms the card lists are really used with the meaning the card gives, or are read as something else (ambiguity with other grammar points of the deck); how the card must be delimited from its sibling(s) so that the two do not overlap; what a learner at this level needs to know.
Return `analysis` (5-15 lines: findings, decision, why), then the complete card: question (house style "Description [Qualifier]"; keep the pairing with the sibling's qualifier; under 140 characters), answer (the rule; it may say in one line what the guide's table claims and how the form is actually used; newline for line breaks, no HTML, under 500 characters), searchkey_short (the core forms, no 「」, 1-4 entries - every entry must be a form that really carries this card's meaning), meaning, pattern, usage (2-4 bullets, exactly one "✗ … → ✓ … (why)"), contrast (1-3 entries, card_no from the index or 0), level, three generated sentences (rules below), and the example: example_action keep / replace / add_line with the complete `examples` list (unchanged when keep; the audio is re-recorded when the text changes) and example_reason.

""" + SENTENCE_RULES + "\n\n" + RUBY_RULES

SCHEMA_DISPUTED = {
    "type": "object",
    "properties": {
        "analysis": {"type": "string"},
        "question": {"type": "string"},
        "answer": {"type": "string"},
        "searchkey_short": {"type": "array", "items": {"type": "string"}},
        "meaning": {"type": "string"},
        "pattern": {"type": "array", "items": {"type": "string"}},
        "usage": {"type": "array", "items": {"type": "string"}},
        "contrast": SCHEMA_ENRICH["properties"]["contrast"],
        "level": {"type": "string", "enum": LEVELS},
        "sentences": {"type": "array", "items": SENTENCE_ITEM},
        "example_action": {"type": "string", "enum": ["keep", "replace", "add_line"]},
        "examples": SCHEMA_EXAMPLES["properties"]["examples"],
        "example_reason": {"type": "string"},
    },
    "required": ["analysis", "question", "answer", "searchkey_short", "meaning", "pattern", "usage", "contrast", "level",
                 "sentences", "example_action", "examples", "example_reason"],
    "additionalProperties": False,
}


def siblings_same_title(p: Pipeline, n: Note) -> list[str]:
    base = n.question.split("[")[0].strip().lower()
    return [g for g in p.order if g != n.guid and p.view(g).question.split("[")[0].strip().lower() == base]


def user_disputed(p: Pipeline, n: Note, ctx: dict[str, Any]) -> str:
    parts = [describe_note(p, n, notes_chars=3000, sentences=True, summary=True)]
    for g in siblings_same_title(p, n):
        parts.append("=== Sibling card (same title, other qualifier) ===\n"
                     + describe_note(p, p.view(g), notes_chars=1500, siblings=False, sentences=True, summary=True))
    fin = p.stores["final"].get(n.guid) or {}
    findings = [f"consistency check ({i['field']}): {i['issue']}" for i in fin.get("issues", [])]
    findings += [f"consistency check (sentence {s['index']}): {s['issue']}" for s in fin.get("sentence_issues", [])]
    gen = p.stores["generate"].get(n.guid) or {}
    aud = p.stores["sentences"].get(n.guid) or {}
    for i, (old, new) in enumerate(zip(gen.get("sentences", []), aud.get("sentences", [])), 1):
        if new.get("verdict") == "replace":
            findings.append(f"sentence review replaced sentence {i} 「{old['japanese']}」 by 「{new['japanese']}」: "
                            + "; ".join(new.get("issues", [])))
        elif new.get("issues"):
            findings.append(f"sentence review on sentence {i}: " + "; ".join(new["issues"]))
    findings += [f"example review: {i}" for i in (p.stores["examples"].get(n.guid) or {}).get("issues", [])]
    q = p.stores["question"].get(n.guid) or {}
    if q.get("verdict") == "fix":
        findings.append(f"title review changed the Question from 「{q.get('old', '')}」 to 「{q.get('question', '')}」: {q.get('note') or '; '.join(q.get('issues', []))}")
    a = p.stores["answer"].get(n.guid) or {}
    if a.get("verdict") == "fix":
        findings.append(f"answer review changed the Answer (was: {truncate((a.get('old') or '').replace(chr(10), ' '), 200)}): {a.get('note') or '; '.join(a.get('issues', []))}")
    for e in p.stores["duplicates"].data.values():
        if n.guid in e.get("pair", []):
            findings.append(f"duplicate review of {' / '.join('N' + str(p.no[g]) for g in e['pair'])}: {e['relation']}"
                            + (f" (keep {e['keep']}, retire {e['retire']})" if e["relation"] == "same_point" else "") + f": {e['reason']}")
    parts.append("Findings of the review passes:\n" + "\n".join(f"  - {f}" for f in findings))
    parts.append("Re-decide this card from scratch and return the complete card. If the card only duplicates a sibling because an "
                 "earlier review re-labelled it, restore the scope the deck's series needs (the original title shows it) rather than "
                 "repeating the sibling.")
    return "\n\n".join(parts)


def check_disputed(p: Pipeline, n: Note, data: dict[str, Any], ctx: dict[str, Any]) -> list[str]:
    problems = []
    q = data.get("question", "").strip()
    if not q or len(q) > 220 or TAG_RE.search(q):
        problems.append("question is empty, too long or contains HTML")
    problems += balanced(q)
    a = data.get("answer", "").strip()
    if not a or TAG_RE.search(a) or len(a) > 1500:
        problems.append("answer is empty, too long or contains HTML (use newline characters for line breaks)")
    forms = [f.strip() for f in data.get("searchkey_short", [])]
    if not forms or not all(forms) or len(forms) > 4 or any(("「" in f or "」" in f) for f in forms):
        problems.append("searchkey_short must list 1-4 non-empty forms without 「」")
    if not data.get("meaning", "").strip():
        problems.append("meaning is empty")
    if not [l for l in data.get("pattern", []) if l.strip()]:
        problems.append("pattern is empty")
    usage = [l for l in data.get("usage", []) if l.strip()]
    if not 2 <= len(usage) <= 5:
        problems.append("usage must have 2-4 bullet points")
    if not any("✗" in u or "✓" in u for u in usage):
        problems.append('one usage bullet must be a common mistake in the form "✗ … → ✓ … (why)"')
    if len(data.get("contrast", [])) > 4:
        problems.append("contrast: at most 3 entries")
    for c in data.get("contrast", []):
        if not c.get("form", "").strip():
            problems.append("contrast entry without form")
        if not 0 <= c.get("card_no", 0) <= len(p.order):
            problems.append(f"contrast card_no {c.get('card_no')} does not exist")
    for k in ("meaning", "pattern", "usage", "contrast"):
        if TAG_RE.search(json.dumps(data.get(k, ""), ensure_ascii=False)):
            problems.append(f"{k} must not contain HTML")
    exs = data.get("examples", [])
    if not exs:
        problems.append("examples is empty")
    for i, e in enumerate(exs, 1):
        jp, ruby, en = (e.get(k, "").strip() for k in ("japanese", "ruby", "english"))
        if not jp or TAG_RE.search(jp) or not en:
            problems.append(f"example {i}: japanese / english empty, or HTML in the japanese")
        problems += [f"example {i}: {x}" for x in validate_ruby(jp, ruby)]
    cur = [e["japanese"] for e in n.examples]
    new = [e.get("japanese", "").strip() for e in exs]
    if data.get("example_action") == "keep" and new != cur:
        problems.append("example_action keep requires the current example lines unchanged")
    if data.get("example_action") != "keep" and new == cur:
        problems.append("example_action replace / add_line but the example is unchanged")
    if data.get("example_action") == "add_line" and (len(new) <= len(cur) or new[:len(cur)] != cur):
        problems.append("example_action add_line must keep the current lines and add new line(s) after them")
    problems += check_sentences_list(data.get("sentences", []), ctx.get("n_sentences", 3), [norm_sentence(x) for x in new])
    return problems


def save_disputed(p: Pipeline, n: Note, data: dict[str, Any], meta: dict[str, Any]) -> None:
    p.stores["disputed"].add({"guid": n.guid, **{k: data[k] for k in SCHEMA_DISPUTED["properties"]}, **meta})
    why = "card re-decided (the review passes disagreed): " + truncate(data["analysis"].strip().replace("\n", " "), 400)
    entries: list[dict[str, Any]] = []
    values = [("Question", data["question"].strip()), ("Answer", data["answer"].strip()),
              ("SearchKey_Short", "\n".join(f.strip() for f in data["searchkey_short"] if f.strip())),
              ("AI_Meaning", data["meaning"].strip()),
              ("AI_Pattern", "\n".join(l.strip() for l in data["pattern"] if l.strip())),
              ("AI_Usage", "\n".join(l.strip() for l in data["usage"] if l.strip())),
              ("AI_Contrast", "\n".join(p.contrast_line(c) for c in data["contrast"] if c.get("form"))),
              ("AI_Level", data["level"])]
    for fld, val in values:
        entries.append({"kind": "patch", "field": fld, "value": val, "reason": why})
    if data["example_action"] != "keep":
        entries.append({"kind": "example", "searchkey_short": [],
                        "examples": [{k: e[k].strip() for k in ("japanese", "ruby", "english")} for e in data["examples"]],
                        "reason": f"{data['example_action']}: {data['example_reason'].strip()}"})
    set_decisions(p, n.guid, "disputed", entries)
    cur = [s["japanese"] for s in n.sentences]
    out = []
    for i, s in enumerate(data["sentences"]):
        d = {k: str(s[k]).strip() for k in SENTENCE_ITEM["required"]}
        d["verdict"] = "keep" if i < len(cur) and cur[i] == d["japanese"] else "replace"
        d["issues"] = [] if d["verdict"] == "keep" else [why]
        out.append(d)
    p.stores["sentences"].add({"guid": n.guid, "sentences": out, **meta})


register(Round("disputed", TASK_DISPUTED, SCHEMA_DISPUTED, user_disputed, check_disputed, save_disputed,
               store="disputed", exclude=("disputed",), effort="max"))


# -- tighten: the longest Answer rewrites ----------------------------------------
TASK_TIGHTEN = """Task: judge the length of ONE rewritten Answer. The Answer review rewrote the rule (you see the text before and after); the rewrite stays when every sentence earns its place: a formation step, a conjugation example, a restriction, a direct answer to the Question. Return verdict "keep" in that case. Return "tighten" with a shorter version only when the text contains repetition, filler, a restatement of the Question, or remarks that belong in the usage notes - never remove a formation step, an example or a restriction, and never go back to the old text's omissions. Keep the guide's terminology and the 「」 notation; newline for line breaks; no HTML. reason: one line."""

SCHEMA_TIGHTEN = {
    "type": "object",
    "properties": {"verdict": {"type": "string", "enum": ["keep", "tighten"]}, "answer": {"type": "string"},
                   "reason": {"type": "string"}},
    "required": ["verdict", "answer", "reason"], "additionalProperties": False,
}


def select_tighten(p: Pipeline) -> list[str]:
    out = []
    for g in p.order:
        a = p.stores["answer"].get(g)
        if not a or a.get("verdict") != "fix":
            continue
        new, old = len(a["answer"]), len(a.get("old", ""))
        if new > 300 and (new > 2.5 * max(old, 1) or new > 400):
            out.append(g)
    return out


def user_tighten(p: Pipeline, n: Note, ctx: dict[str, Any]) -> str:
    a = p.stores["answer"].get(n.guid) or {}
    return "\n\n".join([describe_note(p, n, notes_chars=1500, siblings=False),
                        "Answer before the rewrite:\n" + (a.get("old") or "(none)"),
                        f"Answer now ({len(n.answer)} characters, before {len(a.get('old', ''))}):\n" + n.answer,
                        "Judge the length of the current Answer."])


def check_tighten(p: Pipeline, n: Note, data: dict[str, Any], ctx: dict[str, Any]) -> list[str]:
    a = data.get("answer", "").strip()
    problems = []
    if not a or TAG_RE.search(a):
        problems.append("answer is empty or contains HTML")
    if data.get("verdict") == "keep" and a != n.answer:
        problems.append("verdict keep requires the current Answer unchanged")
    if data.get("verdict") == "tighten" and len(a) >= len(n.answer):
        problems.append("verdict tighten requires a shorter Answer")
    return problems


def save_tighten(p: Pipeline, n: Note, data: dict[str, Any], meta: dict[str, Any]) -> None:
    a = data["answer"].strip()
    reason = data["reason"].strip()
    p.stores["tighten"].add({"guid": n.guid, "verdict": data["verdict"], "answer": a, "reason": reason, "old": n.answer, **meta})
    entries = []
    if data["verdict"] == "tighten" and a != n.answer:
        entries.append({"kind": "patch", "field": "Answer", "value": a, "reason": "tightened: " + reason})
    set_decisions(p, n.guid, "tighten", entries)


register(Round("tighten", TASK_TIGHTEN, SCHEMA_TIGHTEN, user_tighten, check_tighten, save_tighten,
               with_index=False, store="tighten", select=select_tighten, exclude=("tighten",)))

ALL_ORDER = ["generate", "question", "answer", "examples", "enrich", "sentences", "final"]
RESOLVE_ORDER = ["duplicates", "offtarget", "notes", "tighten"]
HOLIDAY_ORDER = ["holiday", "holiday_review"]


# ---------------------------------------------------------------------------
# Claude calls
# ---------------------------------------------------------------------------
class Caller:
    def __init__(self, client: anthropic.Anthropic, model: str, effort: str, use_fallbacks: bool, max_attempts: int = 3):
        self.client = client
        self.model = model
        self.effort = effort
        self.use_fallbacks = use_fallbacks
        self.max_attempts = max_attempts

    def _call(self, system: str, messages: list[dict[str, Any]], schema: dict[str, Any]) -> anthropic.types.Message:
        kwargs: dict[str, Any] = dict(
            model=self.model,
            max_tokens=64000,          # streamed; adaptive thinking (effort max) counts against this budget
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=messages,
            output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": schema}},
        )
        # Streamed so that long calls (effort max) do not hit the HTTP timeout; only the final message is used.
        if self.use_fallbacks:
            # Server-side fallback: if a safety classifier declines the request, the API re-runs it
            # on Anthropic's recommended fallback model inside the same call.
            with self.client.beta.messages.stream(betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs) as s:
                return s.get_final_message()
        with self.client.messages.stream(**kwargs) as s:
            return s.get_final_message()

    def run(self, system: str, user: str, schema: dict[str, Any],
            check: Callable[[dict[str, Any]], list[str]]) -> tuple[dict[str, Any], dict[str, Any]]:
        messages: list[dict[str, Any]] = [{"role": "user", "content": user}]
        usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
        last_problems: list[str] = []
        for attempt in range(1, self.max_attempts + 1):
            resp = self._call(system, messages, schema)
            for k in usage:
                usage[k] += getattr(resp.usage, k, 0) or 0
            if resp.stop_reason == "refusal":
                cat = getattr(getattr(resp, "stop_details", None), "category", None)
                raise RuntimeError(f"model refused (category={cat})")
            if resp.stop_reason == "max_tokens":
                raise RuntimeError("response hit max_tokens")
            text = next((b.text for b in resp.content if b.type == "text"), "")
            try:
                data = json.loads(text)
                problems = check(data)
            except (json.JSONDecodeError, KeyError, TypeError, AttributeError) as e:
                data, problems = {}, [f"response was not valid JSON for the schema: {e}"]
            if not problems:
                return data, {"tokens": usage, "attempts": attempt, "model": self.model, "effort": self.effort}
            last_problems = problems
            if attempt < self.max_attempts:
                messages = messages + [
                    {"role": "assistant", "content": text or "(empty)"},
                    {"role": "user", "content": "Your previous answer failed validation:\n- " + "\n- ".join(problems)
                     + "\n\nReturn the full corrected JSON that satisfies every rule."}]
        raise RuntimeError("validation failed after retries: " + " | ".join(last_problems))


# ---------------------------------------------------------------------------
# Running a round
# ---------------------------------------------------------------------------
def resolve_api_key(arg: str | None) -> str | None:
    if arg:
        return arg
    if os.environ.get("ANTHROPIC_API_KEY"):
        return None  # the SDK reads it itself
    key_file = ROOT / ".api_key"
    if key_file.exists():
        key = key_file.read_text(encoding="utf-8").strip()
        if key:
            return key
    if sys.stdin.isatty():
        key = getpass.getpass("Anthropic API key (input hidden): ").strip()
        return key or None
    return None


def make_client(args: argparse.Namespace) -> anthropic.Anthropic:
    key = resolve_api_key(args.api_key)
    return anthropic.Anthropic(api_key=key, max_retries=5) if key else anthropic.Anthropic(max_retries=5)


def select_todo(p: Pipeline, r: Round, args: argparse.Namespace, guids: list[str] | None = None,
                force: bool | None = None) -> list[str]:
    todo = list(guids) if guids is not None else list(p.order)
    if args.guid:
        todo = [g for g in todo if g in set(args.guid)]
    force = args.force if force is None else force
    if not force:
        todo = [g for g in todo if g not in p.stores[r.store]]
    if args.limit:
        todo = todo[: args.limit]
    return todo


def run_round(p: Pipeline, r: Round, args: argparse.Namespace, client: anthropic.Anthropic | None,
              guids: list[str] | None = None, force: bool | None = None) -> int:
    if r.runner:
        return r.runner(p, args, client)
    if guids is None and r.select:
        guids = r.select(p)
    todo = select_todo(p, r, args, guids, force)
    effort = r.effort or args.effort
    ctx: dict[str, Any] = {"n_sentences": args.sentences}
    if r.prepare:
        ctx.update(r.prepare(p, todo))
    system = DECK_PRIMER + "\n\n" + r.task
    if r.with_index:
        system += "\n\n" + p.index_text()

    print(f"\n### round {r.name}: {len(p.stores[r.store].data)} done, {len(todo)} to do "
          f"(model={args.model}, effort={effort}, {args.workers} workers)")
    if args.dry_run:
        g = todo[0] if todo else p.order[0]
        n = p.view(g, exclude=r.exclude)
        print("=" * 70, "\nSYSTEM PROMPT\n", system, "\n", "=" * 70, "\nUSER PROMPT\n", sep="")
        print(r.user(p, n, ctx))
        print("=" * 70, f"\n(system prompt {len(system)} chars)")
        return 0
    if not todo:
        return 0
    assert client is not None
    caller = Caller(client, args.model, effort, use_fallbacks=not args.no_fallback and "haiku" not in args.model)

    totals = Counter()
    failures: list[tuple[str, str, str]] = []
    done = 0
    start = time.time()

    def work(guid: str) -> tuple[Note, dict[str, Any], dict[str, Any]]:
        n = p.view(guid, exclude=r.exclude)
        data, meta = caller.run(system, r.user(p, n, ctx), r.schema, lambda d: r.check(p, n, d, ctx))
        return n, data, meta

    try:
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = {pool.submit(work, g): g for g in todo}
            for fut in as_completed(futures):
                guid = futures[fut]
                label = truncate(strip_html(p.rows[guid][COL["Question"]]), 60)
                try:
                    n, data, meta = fut.result()
                except anthropic.AuthenticationError:
                    print("\nInvalid API key - stopping.")
                    for f in futures:
                        f.cancel()
                    break
                except Exception as e:  # noqa: BLE001 - report and continue with the other notes
                    failures.append((guid, label, str(e)))
                    print(f"  FAILED  N{p.no[guid]} {label}: {truncate(str(e), 300)}")
                    continue
                r.save(p, n, data, meta)
                done += 1
                totals.update(meta["tokens"])
                print(f"[{done}/{len(todo)}] N{n.no} {label}  →  {summary_line(r, n, data)}"
                      + (f"  (attempt {meta['attempts']})" if meta["attempts"] > 1 else ""))
    except KeyboardInterrupt:
        print("\nInterrupted - results so far are saved; re-run to continue.")
        raise SystemExit(130)

    elapsed = time.time() - start
    print(f"round {r.name}: {done} done, {len(failures)} failed, {elapsed / 60:.1f} min; tokens: "
          + ", ".join(f"{k}={v}" for k, v in totals.items()))
    if failures:
        print("Failed notes (re-run the round to retry them):")
        for guid, label, err in failures:
            print(f"  {guid}  {label}: {truncate(err, 200)}")
    return len(failures)


def summary_line(r: Round, n: Note, data: dict[str, Any]) -> str:
    if r.name == "generate":
        return data["sentences"][0]["japanese"]
    if r.name == "question":
        return "ok" if data["question"].strip() == n.question else f"FIX [{data['severity']}] {truncate(data['question'], 80)}"
    if r.name == "answer":
        return "ok" if data["answer"].strip() == n.answer else f"FIX [{data['severity']}] {truncate(data['answer'], 80)}"
    if r.name == "examples":
        iss = "; ".join(data["issues"])
        return ("ok" if not iss else f"FIX {truncate(iss, 90)}") + ("" if data["example_demonstrates_point"] else "  [example off-target]")
    if r.name == "enrich":
        return f"{data['level']}  {truncate(data['pattern'][0], 50)}" + ("" if n.tags else f"  [chapter {data['chapter']}]")
    if r.name == "sentences":
        v = Counter(s["verdict"] for s in data["sentences"])
        return ", ".join(f"{k}={c}" for k, c in sorted(v.items()))
    if r.name == "final":
        if data["consistent"] and not data["patches"] and not data["sentence_issues"]:
            return "consistent"
        return f"{len(data['issues'])} issue(s), {len(data['patches'])} patch(es), {len(data['sentence_issues'])} sentence flag(s)"
    if r.name == "offtarget":
        return f"{data['action']}: " + " / ".join(e["japanese"] for e in data["examples"])
    if r.name == "notes":
        return f"{len(data['ops'])} op(s): {truncate(data['reason'], 100)}"
    if r.name == "disputed":
        return f"{truncate(data['question'], 60)} | example {data['example_action']}"
    if r.name == "tighten":
        return data["verdict"] + (f" ({len(n.answer)} → {len(data['answer'].strip())} chars)" if data["verdict"] == "tighten" else "")
    if r.name == "holiday":
        s = data["sentences"]
        return (f"{len(s)}: " + " / ".join(x["japanese"] for x in s)) if s else f"none ({truncate(data.get('note', ''), 90)})"
    if r.name == "holiday_review":
        v = Counter(s["verdict"] for s in data["sentences"])
        return ", ".join(f"{k}={c}" for k, c in sorted(v.items()))
    return ""


# ---------------------------------------------------------------------------
# Build the import file + changelog
# ---------------------------------------------------------------------------
def ruby_tokens(ruby: str) -> list[tuple[str, str]]:
    """Split furigana HTML into (plain text, html) tokens: whole <ruby> elements and single characters."""
    out: list[tuple[str, str]] = []
    pos = 0
    for m in RUBY_RE.finditer(ruby):
        out.extend((ch, ch) for ch in ruby[pos:m.start()])
        out.append((m.group(1), m.group(0)))
        pos = m.end()
    out.extend((ch, ch) for ch in ruby[pos:])
    return out


def mark_form(ruby: str, form: str) -> str:
    """Furigana HTML with <b>…</b> around the first occurrence of `form` (widened to whole <ruby> elements,
    like the card's highlighter). Unchanged when the form does not occur."""
    toks = ruby_tokens(ruby)
    plain = "".join(t for t, _ in toks)
    i = plain.find(form) if form else -1
    if i < 0:
        return ruby
    j = i + len(form)
    out: list[str] = []
    pos, state = 0, 0                     # 0 before the form, 1 inside <b>, 2 after it
    for text, html_ in toks:
        start, end = pos, pos + len(text)
        pos = end
        inside = start < j and end > i
        if inside and state == 0:
            out.append("<b>")
            state = 1
        elif not inside and state == 1:
            out.append("</b>")
            state = 2
        out.append(html_)
    if state == 1:
        out.append("</b>")
    return "".join(out)


def mark_key(en: str, key: str) -> str:
    """HTML-escaped English with <b>…</b> around the key words (whole-word match, first occurrence)."""
    if key:
        m = re.search(r"(?<![A-Za-z'])" + re.escape(key) + r"(?![A-Za-z'])", en)
        if m:
            return esc(en[:m.start()]) + "<b>" + esc(key) + "</b>" + esc(en[m.end():])
    return esc(en)


def sentence_cells(s: dict[str, Any] | None, caption: bool = False) -> tuple[str, str]:
    """(JP, EN) cells of one sentence slot: furigana HTML with the form in <b>, English with the key in <b>;
    travel sentences get their situation as a leading "[caption]"."""
    if not s or not s.get("japanese"):
        return "", ""
    jp = mark_form(s["ruby"], s.get("grammar_form", ""))
    en = mark_key(s["english"], s.get("english_key", ""))
    if caption and s.get("situation", "").strip():
        en = f"[{esc(s['situation'].strip())}] {en}"
    return jp, en


def note_to_row(p: Pipeline, n: Note) -> list[str]:
    row = p.rows[n.guid]
    raw = n.raw
    out = [row[COL["guid"]], row[COL["notetype"]], row[COL["deck"]]]
    changed = {c["field"] for c in n.changes}

    question = n.question_html if "Question" in changed else raw["Question"]
    answer = plain_to_html(n.answer) if "Answer" in changed else raw["Answer"]
    searchkey = raw["SearchKey"]
    for s in n.sentences:                      # keep the old SearchKey highlighter working for new forms
        f = s.get("grammar_form", "")
        if f and f not in searchkey and f"「{f}」" not in searchkey:
            searchkey += f"「{f}」"
    if "SearchKey_Short" in changed:
        sk_short = "".join(f"「{f}」" for f in n.core_forms)
    else:
        sk_short = raw["SearchKey_Short"]
    if n.examples_changed:
        ex_jp = "<br>".join(esc(e["japanese"]) for e in n.examples)
        ex_en = "<br>".join(e["ruby"] for e in n.examples) + "<br>" + "<br>".join(esc(e["english"]) for e in n.examples)
    else:
        ex_jp, ex_en = raw["Example_JP"], raw["Examples_English"]
    out += [question, answer, searchkey, sk_short, ex_jp, ex_en, raw["Notes"], raw["Notes_Examples"], raw["Audio"]]

    cells: dict[str, str] = {
        "AI_Meaning": esc(n.ai.get("AI_Meaning", "")),
        "AI_Pattern": plain_to_html(n.ai.get("AI_Pattern", "")),
        "AI_Usage": plain_to_html(n.ai.get("AI_Usage", "")),
        "AI_Contrast": plain_to_html(n.ai.get("AI_Contrast", "")),
        "AI_Level": esc(n.ai.get("AI_Level", "")),
    }
    for i in range(N_SLOTS):
        cells[f"Sentence{i + 1}_JP"], cells[f"Sentence{i + 1}_EN"] = sentence_cells(n.sentences[i] if i < len(n.sentences) else None)
        cells[f"Holiday{i + 1}_JP"], cells[f"Holiday{i + 1}_EN"] = sentence_cells(n.holiday[i] if i < len(n.holiday) else None, caption=True)
    out += [cells[f] for f in NEW_FIELDS]
    out.append(" ".join(n.tags))
    assert len(out) == N_COLS + len(NEW_FIELDS)
    return out


def build(p: Pipeline, out_path: Path) -> None:
    rows, changelog = [], []
    stats: Counter[str] = Counter()
    pair_decision: dict[str, dict[str, Any]] = {}
    for e in p.stores["duplicates"].data.values():
        for g in e.get("pair", []):
            pair_decision[g] = e
    for guid in p.order:
        n = p.view(guid)
        rows.append(note_to_row(p, n))
        for c in n.changes:
            stats[c["field"] if not c["field"].startswith("Sentence") else "Sentences"] += 1
        if n.sentences:
            stats["notes with sentences"] += 1
        if n.ai:
            stats["notes with summary fields"] += 1
        if n.holiday:
            stats["notes with travel sentences"] += 1
            stats["travel sentences"] += len(n.holiday)
        if n.retired:
            stats["retired duplicates"] += 1
        fin = p.stores["final"].get(guid)
        patched = {pt["field"] for pt in fin["patches"]} if fin else set()
        accepted = {f for r in n.resolved for f in r["fields"]}
        why_accepted = {f: r["reason"] for r in n.resolved for f in r["fields"]}
        accepted_sent = {i for r in n.resolved for i in r.get("sentences", [])}
        why_sent = {i: r["reason"] for r in n.resolved for i in r.get("sentences", [])}
        # "possible duplicate" flag of the title review, unless the duplicates round decided the pair
        dup = (p.stores["question"].get(guid) or {}).get("duplicate_of", "")
        pd = pair_decision.get(guid)
        if pd:
            dup = pd["keep"] if (pd["relation"] == "same_point" and n.retired) else ""
        off = not (p.stores["examples"].get(guid) or {"example_demonstrates_point": True})["example_demonstrates_point"]
        if (p.stores["offtarget"].get(guid) or {}).get("action", "keep") != "keep" or guid in p.stores["disputed"]:
            off = False
        changelog.append({"guid": guid, "no": n.no, "question": n.question, "chapter": n.chapter,
                          "level": n.ai.get("AI_Level", ""), "changes": n.changes, "retired": n.retired,
                          "final": {"consistent": fin["consistent"], "issues": fin["issues"],
                                    "sentence_issues": [s for s in fin["sentence_issues"] if s["index"] not in accepted_sent],
                                    "patched": sorted(patched),
                                    "open": [i for i in fin["issues"] if i["field"] not in patched and i["field"] not in accepted],
                                    "resolved": [dict(i, reason=why_accepted[i["field"]]) for i in fin["issues"]
                                                 if i["field"] not in patched and i["field"] in accepted]
                                                + [{"field": f"sentence {s['index']}", "issue": s["issue"], "reason": why_sent[s["index"]]}
                                                   for s in fin["sentence_issues"] if s["index"] in accepted_sent],
                                    } if fin else None,
                          "duplicate_of": dup, "example_off_target": off,
                          "holiday": [{"situation": s.get("situation", ""), "japanese": s["japanese"], "english": s["english"]}
                                      for s in n.holiday]})
    out_path.parent.mkdir(parents=True, exist_ok=True)
    write_anki_tsv(out_path, p.deck.header, rows, tags_col_1based=N_COLS + len(NEW_FIELDS))

    # remaining cross-note duplicates (regular and travel sentences)
    owners: dict[str, list[int]] = defaultdict(list)
    for guid in p.order:
        v = p.view(guid)
        for s in v.sentences + v.holiday:
            owners[norm_sentence(s["japanese"])].append(p.no[guid])
    dups = {k: v for k, v in owners.items() if len(set(v)) > 1}

    # decisions: retired duplicates and re-recorded audio (what the user has to do in Anki)
    retired = [c for c in changelog if c["retired"]]
    audio = [(c, d) for c in changelog for d in p.stores["decisions"].get(c["guid"], []) if d.get("kind") == "audio"]
    decisions = {"retired": [{"no": c["no"], "guid": c["guid"], "duplicate_of": c["retired"], "question": c["question"]} for c in retired],
                 "audio": [{"no": c["no"], "guid": c["guid"], "file": d["file"], "speaker": d.get("speaker"), "text": d.get("text", "")}
                           for c, d in audio]}
    json_path = out_path.with_name("changelog.json")
    json_path.write_text(json.dumps({"stats": stats, "duplicates": dups, "decisions": decisions, "notes": changelog},
                                    ensure_ascii=False, indent=1), encoding="utf-8")
    md = [f"# Changelog for {out_path.name}", "",
          f"{len(rows)} notes. Fields: " + ", ".join(OUT_FIELDS + ["Tags"]), "",
          "## Summary", ""]
    for k, v in sorted(stats.items()):
        md.append(f"- {k}: {v}")
    still_open = sum(1 for c in changelog if c["final"] and (c["final"]["open"] or c["final"]["sentence_issues"]))
    md += ["", f"- generated sentences still shared by two notes: {len(dups)}",
           f"- notes with an issue still open after the final check: {still_open}", ""]
    if retired or audio:
        md += ["## Decisions", ""]
        if retired:
            md.append(f"- Retired duplicates ({len(retired)}): " + ", ".join(f"N{c['no']} → {c['retired']}" for c in retired)
                      + ". They stay in the import file (so the import does not fail) with the tag `duplicate_of_N…`; "
                      "delete them in Anki after the import: Browse → search `tag:duplicate_of_*` → select all → Notes → Delete.")
        if audio:
            md.append(f"- Re-recorded audio ({len(audio)} notes): copy `output/media/*.wav` into Anki's `collection.media` folder before "
                      "the import (the old files stay unused). " + "; ".join(f"N{c['no']} {d['file']} (speaker {d.get('speaker')})" for c, d in audio))
        md.append("")
    md += ["## Per-note changes", ""]
    for c in changelog:
        if not c["changes"] and not c["retired"] and not (c["final"] and (c["final"]["open"] or c["final"]["sentence_issues"])):
            continue
        md.append(f"### N{c['no']} · {c['question']}  ({c['chapter'] or 'no chapter'}, {c['level'] or '?'})")
        if c["retired"]:
            md.append(f"- **retired** · duplicate of {c['retired']} — delete this note in Anki (tag `duplicate_of_{c['retired']}`)")
        for ch in c["changes"]:
            old = ch["old"].replace("\n", " ⏎ ")
            new = ch["new"].replace("\n", " ⏎ ")
            md.append(f"- **{ch['field']}** ({ch['source']}): {old!s}  →  {new!s}" + (f"  — _{ch['reason']}_" if ch.get("reason") else ""))
        if c["final"]:
            for i in c["final"]["open"]:
                md.append(f"- still open · {i['field']}: {i['issue']}")
            for i in c["final"]["sentence_issues"]:
                md.append(f"- still open · sentence {i['index']}: {i['issue']}")
            for i in c["final"].get("resolved", []):
                md.append(f"- accepted · {i['field']}: {i['issue']}  — _{i['reason']}_")
        md.append("")
    out_path.with_name("changelog.md").write_text("\n".join(md), encoding="utf-8")

    print(f"\nWrote {out_path} ({len(rows)} notes, {N_COLS + len(NEW_FIELDS)} columns, tags column {N_COLS + len(NEW_FIELDS)})")
    print(f"Wrote {json_path} and changelog.md")
    for k, v in sorted(stats.items()):
        print(f"  {k}: {v}")
    if dups:
        print(f"  sentences still shared by two notes: {len(dups)}")
    missing = [p.no[g] for g in p.order if not p.stores["enrich"].get(g)]
    if missing:
        print(f"  notes without summary fields: {len(missing)} (e.g. N{missing[0]})")
    no_holiday = [p.no[g] for g in p.order if g in p.stores["holiday"] and not p.view(g).holiday]
    not_run = [p.no[g] for g in p.order if g not in p.stores["holiday"]]
    if no_holiday:
        print(f"  notes whose grammar point got no travel sentence: {len(no_holiday)} (e.g. N{no_holiday[0]})")
    if not_run:
        print(f"  notes without a holiday result yet: {len(not_run)} (run `holiday`)")
    if still_open:
        print(f"  notes with an issue still open after the final check: {still_open}")
    if retired:
        print(f"  retired duplicates (delete in Anki, tag duplicate_of_*): {len(retired)}")
    if audio:
        print(f"  re-recorded audio files in {MEDIA_DIR}/: {len(audio)}")


# ---------------------------------------------------------------------------
# Audio: re-record the guide's example with VOICEVOX when its Japanese text changed
# ---------------------------------------------------------------------------
MEDIA_DIR = OUTPUT_DIR / "media"
AUDIO_RE = re.compile(r"\[sound:voicevox_([0-9a-f]{16})\.wav\]")


def audio_name(text: str, speaker: int) -> str:
    """File name of a recording: voicevox_<sha1("<speaker>|<text>")[:16]>.wav"""
    import hashlib
    return "voicevox_" + hashlib.sha1(f"{speaker}|{text}".encode("utf-8")).hexdigest()[:16] + ".wav"


def note_speaker(p: Pipeline, guid: str) -> int | None:
    """Recover the VOICEVOX speaker of a note's existing audio, if its file name follows audio_name()."""
    m = AUDIO_RE.search(p.rows[guid][COL["Audio"]])
    if not m:
        return None
    raw_jp = p.rows[guid][COL["Example_JP"]]
    plain = strip_html(raw_jp)
    for spk in range(0, 130):
        for text in (plain, plain.replace("\n", ""), raw_jp.replace("<br>", "\n"), raw_jp):
            if audio_name(text, spk) == f"voicevox_{m.group(1)}.wav":
                return spk
    return None


def voicevox_synthesize(base_url: str, text: str, speaker: int) -> bytes:
    import urllib.parse
    import urllib.request
    url = f"{base_url}/audio_query?speaker={speaker}&text={urllib.parse.quote(text)}"
    with urllib.request.urlopen(urllib.request.Request(url, method="POST"), timeout=120) as r:
        query = json.load(r)
    req = urllib.request.Request(f"{base_url}/synthesis?speaker={speaker}", data=json.dumps(query).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=300) as r:
        return r.read()


def audio_todo(p: Pipeline) -> list[tuple[str, str]]:
    """(guid, example text) of every note whose example Japanese differs from what its audio was recorded from."""
    out = []
    for g in p.order:
        ex = p.stores["examples"].get(g) or {}
        if not (ex.get("jp_text_changed") or any(d.get("kind") == "example" for d in p.stores["decisions"].get(g, []))):
            continue
        text = "\n".join(e["japanese"] for e in p.view(g).examples)
        if text != strip_html(p.rows[g][COL["Example_JP"]]):
            out.append((g, text))
    return out


def run_audio(p: Pipeline, args: argparse.Namespace) -> int:
    import urllib.request
    todo = audio_todo(p)
    if args.guid:
        todo = [(g, t) for g, t in todo if g in set(args.guid)]
    pending = []
    for g, text in todo:
        done = [d for d in p.stores["decisions"].get(g, []) if d.get("kind") == "audio"]
        if done and done[-1].get("text") == text and (MEDIA_DIR / done[-1]["file"]).exists() and not args.force:
            continue
        pending.append((g, text))
    print(f"\n### audio: {len(todo)} notes with a changed example, {len(pending)} to record")
    if not pending:
        return 0
    try:
        with urllib.request.urlopen(f"{args.voicevox_url}/version", timeout=10) as r:
            print(f"VOICEVOX engine {r.read().decode().strip()} at {args.voicevox_url}")
    except Exception as e:  # noqa: BLE001
        print(f"VOICEVOX engine not reachable at {args.voicevox_url} ({e}) - start it (or pass --voicevox-url) and re-run `audio`.")
        return len(pending)
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    failures = 0
    for g, text in pending:
        n = p.view(g)
        spk = note_speaker(p, g)
        if spk is None:
            spk = args.voicevox_speaker
            how = f"speaker {spk} (--voicevox-speaker; the note's original speaker could not be recovered)"
        else:
            how = f"the note's original speaker {spk}"
        name = audio_name(text, spk)
        try:
            (MEDIA_DIR / name).write_bytes(voicevox_synthesize(args.voicevox_url, text, spk))
        except Exception as e:  # noqa: BLE001
            failures += 1
            print(f"  FAILED  N{n.no}: {truncate(str(e), 200)}")
            continue
        p.stores["decisions"].rewrite(g, keep=lambda d: d.get("kind") != "audio", new=[
            {"guid": g, "kind": "audio", "source": "audio", "file": name, "text": text, "speaker": spk,
             "reason": f"re-recorded with VOICEVOX ({how}) because the Japanese text of the example changed"}])
        print(f"  N{n.no}  {name}  speaker {spk}  {truncate(text.replace(chr(10), ' / '), 70)}")
    print(f"audio: {len(pending) - failures} file(s) recorded into {MEDIA_DIR}/ (copy them into Anki's collection.media), {failures} failed")
    return failures


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def add_options(ap: argparse.ArgumentParser, sub: bool = False) -> None:
    """The common options. They are accepted before and after the command (`run final --dry-run`);
    on the commands their defaults are suppressed, so they only override what was given."""
    def d(value: Any) -> Any:
        return argparse.SUPPRESS if sub else value
    ap.add_argument("--input", default=d(str(INPUT_DIR / "notes.txt")), help="Anki notes export (tab-separated text)")
    ap.add_argument("--output", default=d(None), help="output tab-separated file (default: output/<input stem>.import.txt)")
    ap.add_argument("--results", default=d(str(RESULTS_DIR / "ai_results.jsonl")), help="sentence results of the generate round")
    ap.add_argument("--rounds-dir", default=d(str(RESULTS_DIR / "ai_rounds")), help="directory for the other rounds' results")
    ap.add_argument("--model", default=d("claude-opus-5-5"), help="Claude model ID (default claude-opus-5-5)")
    ap.add_argument("--effort", default=d("high"), choices=["low", "medium", "high", "xhigh", "max"], help="thinking effort (default high)")
    ap.add_argument("--sentences", type=int, default=d(3), help="sentences per note for the generate round (default 3)")
    ap.add_argument("--workers", type=int, default=d(8), help="parallel requests (default 8)")
    ap.add_argument("--limit", type=int, default=d(0), help="only process the first N notes that are not done")
    ap.add_argument("--guid", action="append", default=d([]), help="only process this note guid (repeatable)")
    ap.add_argument("--force", action="store_true", default=d(False), help="redo notes that already have a result in this round")
    ap.add_argument("--api-key", default=d(None), help="API key (else ANTHROPIC_API_KEY, the file .api_key in the repository root, or a prompt)")
    ap.add_argument("--no-fallback", action="store_true", default=d(False), help="disable the server-side refusal fallback")
    ap.add_argument("--dry-run", action="store_true", default=d(False), help="print the prompts for one note and exit (no API call)")
    ap.add_argument("--voicevox-url", default=d(os.environ.get("VOICEVOX_URL", "http://127.0.0.1:50021")),
                    help="VOICEVOX engine for `audio` (default http://127.0.0.1:50021 or $VOICEVOX_URL)")
    ap.add_argument("--voicevox-speaker", type=int, default=d(3),
                    help="VOICEVOX style ID for notes whose original speaker cannot be recovered (default 3)")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_options(ap)
    sub = ap.add_subparsers(dest="cmd", required=True)
    commands = [
        ("run", "run one round"),
        ("all", "run every round in order (resumable), fix flagged notes, then build"),
        ("build", "write the import file + changelog from the stored results"),
        ("resolve", "decision layer: duplicates, offtarget, notes, tighten, audio, final check of the decided notes, build"),
        ("audio", "re-record changed examples with VOICEVOX into output/media/ (no API calls)"),
        ("holiday", "travel sentences: holiday + holiday_review rounds, a de-duplication pass, build"),
    ]
    for name, help_text in commands:
        sp = sub.add_parser(name, help=help_text)
        if name == "run":
            sp.add_argument("round", choices=list(ROUNDS))
        add_options(sp, sub=True)
    args = ap.parse_args()

    in_path = Path(args.input)
    out_path = Path(args.output) if args.output else OUTPUT_DIR / (in_path.stem + ".import.txt")
    p = Pipeline(in_path, Path(args.results), Path(args.rounds_dir))
    print(f"Loaded {len(p.order)} notes from {in_path}")

    if args.cmd == "build":
        build(p, out_path)
        return
    if args.cmd == "audio":
        run_audio(p, args)
        return
    client = None if args.dry_run else make_client(args)
    if args.cmd == "run":
        run_round(p, ROUNDS[args.round], args, client)
        return
    if args.cmd == "holiday":
        for name in HOLIDAY_ORDER:
            run_round(p, ROUNDS[name], args, client)
        if not args.dry_run:
            holiday_dedup_pass(p, args, client)
            build(p, out_path)
        return
    if args.cmd == "resolve":
        for name in RESOLVE_ORDER:
            run_round(p, ROUNDS[name], args, client)
        if not args.dry_run:
            run_audio(p, args)
            touched = [g for g in p.order if not p.view(g).retired and (
                p.stores["decisions"].get(g) or open_issues(p, g)
                or not (p.stores["final"].get(g) or {"consistent": True})["consistent"]
                or (p.stores["final"].get(g) or {}).get("sentence_issues"))]
            print(f"\n### final check of {len(touched)} decided or still-flagged notes")
            run_round(p, ROUNDS["final"], args, client, guids=touched, force=True)
            flagged = [g for g in touched if p.stores["final"].get(g, {}).get("sentence_issues")]
            if flagged:
                print(f"\n### fix loop: {len(flagged)} notes with sentence flags")
                run_round(p, ROUNDS["sentences"], args, client, guids=flagged, force=True)
                run_round(p, ROUNDS["final"], args, client, guids=flagged, force=True)
            build(p, out_path)
        return

    # all
    for name in ALL_ORDER:
        run_round(p, ROUNDS[name], args, client)
    if not args.dry_run:
        flagged = [g for g in p.order if p.stores["final"].get(g, {}).get("sentence_issues")]
        if flagged:
            print(f"\n### fix loop: {len(flagged)} notes with sentence flags from the final check")
            run_round(p, ROUNDS["sentences"], args, client, guids=flagged, force=True)
            run_round(p, ROUNDS["final"], args, client, guids=flagged, force=True)
    for name in HOLIDAY_ORDER:
        run_round(p, ROUNDS[name], args, client)
    if not args.dry_run:
        holiday_dedup_pass(p, args, client)
        build(p, out_path)


def holiday_dedup_pass(p: Pipeline, args: argparse.Namespace, client: anthropic.Anthropic | None, rounds: int = 3) -> None:
    """Re-audit the notes whose travel sentence is also used by an earlier note (the audit must replace it)."""
    for _ in range(rounds):
        dup = holiday_duplicates(p)
        if not dup:
            return
        print(f"\n### de-duplication pass: {len(dup)} notes share a travel sentence with another note")
        run_round(p, ROUNDS["holiday_review"], args, client, guids=list(dup), force=True)
    if holiday_duplicates(p):
        print("  travel sentences still shared by two notes after the de-duplication passes (listed in the changelog)")


if __name__ == "__main__":
    main()
