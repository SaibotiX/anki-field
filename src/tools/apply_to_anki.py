#!/usr/bin/env python3
"""
Set up the deck's note type in a running Anki through the AnkiConnect add-on (add-on code 2055492159):
add the fields the pipeline writes (summary and sentence fields)
in the right order, install the three card templates from output/templates/ and the styling.
The notes themselves are then imported with File > Import > output/notes.import.txt
(existing notes: Update).

    python src/tools/apply_to_anki.py --dry-run     # show what would change
    python src/tools/apply_to_anki.py               # apply

Without AnkiConnect, use src/tools/apply_to_collection.py instead (works on the closed collection and also
imports the notes). Written against the AnkiConnect API (version 6) - read the printed plan before confirming.
"""
import argparse
import json
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent         # src/tools/
ROOT = HERE.parent.parent                       # the repository root
sys.path.insert(0, str(HERE.parent))
from ankifield import NEW_FIELDS, OUT_FIELDS, note_type_of  # noqa: E402

IMPORT_FILE = ROOT / "output" / "notes.import.txt"
TEMPLATE_DIR = ROOT / "output" / "templates"
TEMPLATE_STEMS = ["1_recall", "2_cloze", "3_read"]
NEW_NAMES = ["Recall", "Cloze", "Read"]        # names for card types that have to be created


def invoke(url: str, action: str, **params):
    req = urllib.request.Request(url, json.dumps({"action": action, "version": 6, "params": params}).encode("utf-8"),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.load(resp)
    if data.get("error"):
        raise RuntimeError(f"{action}: {data['error']}")
    return data.get("result")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default="http://127.0.0.1:8765", help="AnkiConnect URL")
    ap.add_argument("--dry-run", action="store_true", help="only print the plan")
    ap.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    ap.add_argument("--import-file", default=str(IMPORT_FILE), help="the import file written by `build` (its notetype column names the note type)")
    ap.add_argument("--note-type", default=None, help="Anki note type to set up (default: the one named in the import file)")
    args = ap.parse_args()
    if not args.note_type and not Path(args.import_file).exists():
        sys.exit(f"{args.import_file} not found - run `python src/ankifield.py build` first (or pass --note-type)")
    MODEL = args.note_type or note_type_of(Path(args.import_file))

    tdir = TEMPLATE_DIR
    if not (tdir / "styling.css").exists():
        sys.exit(f"{tdir} has no templates - run `python src/tools/build_templates.py` first")
    css = (tdir / "styling.css").read_text(encoding="utf-8")
    tpl = [{"Front": (tdir / f"{stem}_front.html").read_text(encoding="utf-8"),
            "Back": (tdir / f"{stem}_back.html").read_text(encoding="utf-8")} for stem in TEMPLATE_STEMS]

    try:
        ver = invoke(args.url, "version")
    except Exception as e:  # noqa: BLE001
        sys.exit(f"Cannot reach AnkiConnect at {args.url} ({e}). Is Anki running with the AnkiConnect add-on?")
    print(f"AnkiConnect version {ver}")
    if MODEL not in invoke(args.url, "modelNames"):
        sys.exit(f"Note type {MODEL!r} not found in this collection.")

    fields = invoke(args.url, "modelFieldNames", modelName=MODEL)
    add = [f for f in NEW_FIELDS if f not in fields]
    target = fields + add
    existing_tpl = list(invoke(args.url, "modelTemplates", modelName=MODEL))

    print("\nPlan")
    print(f"  fields now:    {fields}")
    print(f"  add fields:    {add or 'none'}")
    if target != OUT_FIELDS:
        print(f"  WARNING: the resulting field order {target} differs from the import file's {OUT_FIELDS}; fix the fields in Anki first.")
        sys.exit(1)
    plan_tpl = [f"update '{existing_tpl[i]}' ← {stem}" if i < len(existing_tpl) else f"add '{NEW_NAMES[i]}' ← {stem}"
                for i, stem in enumerate(TEMPLATE_STEMS)]
    print("  templates:     " + "; ".join(plan_tpl))
    print("  styling:       replace with output/templates/styling.css")
    if args.dry_run:
        return
    if not args.yes and input("\nApply? [y/N] ").strip().lower() != "y":
        return

    for f in add:
        invoke(args.url, "modelFieldAdd", modelName=MODEL, fieldName=f, index=len(invoke(args.url, "modelFieldNames", modelName=MODEL)))
        print(f"  added field {f}")
    existing_tpl = list(invoke(args.url, "modelTemplates", modelName=MODEL))
    for i, stem in enumerate(TEMPLATE_STEMS):
        if i < len(existing_tpl):
            invoke(args.url, "updateModelTemplates", model={"name": MODEL, "templates": {existing_tpl[i]: tpl[i]}})
            print(f"  updated template {existing_tpl[i]!r} ← {stem}")
        else:
            invoke(args.url, "modelTemplateAdd", modelName=MODEL, template={"Name": NEW_NAMES[i], **tpl[i]})
            print(f"  added template {NEW_NAMES[i]!r} ← {stem}")
    invoke(args.url, "updateModelStyling", model={"name": MODEL, "css": css})
    print("  updated styling")
    print(f"\nDone. Now import {Path(args.import_file).name} with File > Import (existing notes: Update), "
          "copy output/media/*.wav into collection.media, and delete the notes tagged duplicate_of_*.")


if __name__ == "__main__":
    main()
