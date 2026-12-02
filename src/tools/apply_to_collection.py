#!/usr/bin/env python3
"""
Apply the pipeline's output to an Anki collection directly, with the `anki` Python library (no add-on needed).
Anki must be CLOSED while this runs (it refuses otherwise).

What it does, in order:
  1. writes an Anki backup into the profile's backups folder
  2. the deck's note type: adds the fields the pipeline writes (summary and sentence fields) at the end,
     in the order of the import file
  3. installs the three card templates (matched by position - the card names you chose are kept) and the styling
  4. imports output/notes.import.txt (existing notes are updated by guid, review history is kept)
  5. copies output/media/*.wav (re-recorded examples) into the collection's media folder
  6. with --delete-duplicates: deletes the notes tagged duplicate_of_* (the retired duplicates)

    python src/tools/apply_to_collection.py --dry-run          # show the plan (works while Anki is open: inspects a copy)
    python src/tools/apply_to_collection.py                    # apply, asks once
    python src/tools/apply_to_collection.py --delete-duplicates --yes

Requires `pip install anki` with the same major version as your Anki (e.g. 26.x); the script prints both.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent         # src/tools/
ROOT = HERE.parent.parent                       # the repository root
sys.path.insert(0, str(HERE.parent))
from ankifield import NEW_FIELDS, OUT_FIELDS, note_type_of  # noqa: E402

IMPORT_FILE = ROOT / "output" / "notes.import.txt"
TEMPLATE_DIR = ROOT / "output" / "templates"
MEDIA_DIR = ROOT / "output" / "media"
TEMPLATE_STEMS = ["1_recall", "2_cloze", "3_read"]


def default_collection() -> Path | None:
    base = Path(os.environ.get("ANKI_BASE", Path.home() / ".local" / "share" / "Anki2"))
    profiles = sorted(p for p in base.glob("*/collection.anki2") if p.parent.name not in ("addons21",))
    if len(profiles) == 1:
        return profiles[0]
    if (base / "User 1" / "collection.anki2").exists():
        return base / "User 1" / "collection.anki2"
    return None


def anki_running() -> bool:
    try:
        return subprocess.run(["pgrep", "-x", "anki"], capture_output=True).returncode == 0
    except FileNotFoundError:
        return False


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--collection", default=None, help="path to collection.anki2 (default: the single profile in $ANKI_BASE or ~/.local/share/Anki2)")
    ap.add_argument("--import-file", default=str(IMPORT_FILE), help="the import file written by `build` (its notetype column names the note type)")
    ap.add_argument("--dry-run", action="store_true", help="only print the plan (inspects a temporary copy of the collection)")
    ap.add_argument("--delete-duplicates", action="store_true", help="delete the notes tagged duplicate_of_* after the import")
    ap.add_argument("--no-media", action="store_true", help="do not copy output/media/*.wav")
    ap.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    ap.add_argument("--allow-running", action="store_true", help="do not check whether Anki is running (dangerous)")
    ap.add_argument("--note-type", default=None, help="Anki note type to update (default: the one named in the import file)")
    args = ap.parse_args()

    try:
        import anki  # noqa: F401
        from anki.collection import Collection
        from anki.import_export_pb2 import ImportCsvRequest
    except ImportError:
        sys.exit("The `anki` Python library is missing: run `pip install anki` (same major version as your Anki) and retry.")
    import anki.buildinfo
    print(f"anki library {anki.buildinfo.version}")

    col_path = Path(args.collection) if args.collection else default_collection()
    if not col_path or not col_path.exists():
        sys.exit("Collection not found - pass --collection /path/to/collection.anki2")
    import_file = Path(args.import_file)
    if not import_file.exists():
        sys.exit(f"{import_file} not found - run `python src/ankifield.py build` first")
    MODEL = args.note_type or note_type_of(import_file)
    for stem in TEMPLATE_STEMS:
        for side in ("front", "back"):
            if not (TEMPLATE_DIR / f"{stem}_{side}.html").exists():
                sys.exit(f"{TEMPLATE_DIR}/{stem}_{side}.html missing - run `python src/tools/build_templates.py` first")

    running = anki_running()
    if running and not args.dry_run and not args.allow_running:
        sys.exit("Anki is running - close it first (File ▸ Exit), then run this script again.")

    work_path = col_path
    tmp = None
    if args.dry_run:
        # never touch the live file for a dry run (Anki may hold it): inspect a copy
        tmp = tempfile.mkdtemp(prefix="ankifield-dryrun-")
        work_path = Path(tmp) / "collection.anki2"
        shutil.copy(col_path, work_path)
    print(f"collection: {col_path}" + ("  (dry run on a temporary copy)" if args.dry_run else ""))

    col = Collection(str(work_path))
    try:
        mm = col.models
        m = mm.by_name(MODEL)
        if not m:
            sys.exit(f"note type {MODEL!r} not found in this collection")
        fields = [f["name"] for f in m["flds"]]
        n_notes = len(col.find_notes(f'"note:{MODEL}"'))
        print(f"note type {MODEL}: {n_notes} notes, {len(m['tmpls'])} card types {[t['name'] for t in m['tmpls']]}")
        print(f"  fields now: {fields}")

        # --- plan: fields ---------------------------------------------------------------
        add = [f for f in NEW_FIELDS if f not in fields]
        target = fields + add
        print(f"  add fields:    {add or 'none'}")
        if target != OUT_FIELDS:
            print(f"  WARNING: the field order after these changes would be\n    {target}\n  but the import file expects\n    {OUT_FIELDS}")
            if [f for f in target if f not in OUT_FIELDS]:
                print("  extra fields are present; reorder or remove them in Anki (Tools ▸ Manage Note Types ▸ Fields) and rerun.")
            sys.exit(1)
        if len(m["tmpls"]) != len(TEMPLATE_STEMS):
            sys.exit(f"expected {len(TEMPLATE_STEMS)} card types, found {len(m['tmpls'])} - adjust the note type's card types first")
        print(f"  templates: {[t['name'] for t in m['tmpls']]} ← {TEMPLATE_STEMS} (front/back + styling replaced, names kept)")
        media = sorted(MEDIA_DIR.glob("*.wav")) if MEDIA_DIR.exists() and not args.no_media else []
        print(f"  media: {len(media)} wav files → {col.media.dir()}")
        dupes = col.find_notes("tag:duplicate_of_*")
        print(f"  retired duplicates (tag duplicate_of_*): {len(dupes)} notes" + (" → delete" if args.delete_duplicates else " (kept; pass --delete-duplicates to delete them)"))
        print(f"  import: {import_file.name} → update {n_notes} notes by guid")
        if args.dry_run:
            print("\nDry run - nothing changed.")
            return
        if not args.yes and input("\nApply? [y/N] ").strip().lower() != "y":
            print("aborted")
            return

        # --- 1. backup ------------------------------------------------------------------
        backups = col_path.parent / "backups"
        backups.mkdir(parents=True, exist_ok=True)
        ok = col.create_backup(backup_folder=str(backups), force=True, wait_for_completion=True)
        print(f"\n1. backup written to {backups}" if ok else "\n1. backup: nothing to do (unchanged since the last one)")

        # --- 2. fields --------------------------------------------------------------------
        for name in add:
            mm.add_field(m, mm.new_field(name))
            print(f"2. added field {name}")
        # --- 3. templates + styling ---------------------------------------------------------
        for t, stem in zip(m["tmpls"], TEMPLATE_STEMS):
            t["qfmt"] = (TEMPLATE_DIR / f"{stem}_front.html").read_text(encoding="utf-8")
            t["afmt"] = (TEMPLATE_DIR / f"{stem}_back.html").read_text(encoding="utf-8")
            print(f"3. template {t['name']!r} ← {stem}")
        m["css"] = (TEMPLATE_DIR / "styling.css").read_text(encoding="utf-8")
        mm.update_dict(m)
        m = mm.by_name(MODEL)
        fields = [f["name"] for f in m["flds"]]
        if fields != OUT_FIELDS:
            sys.exit(f"field order after the change is {fields}, expected {OUT_FIELDS} - stopping before the import")
        print(f"3. styling replaced; fields now: {fields}")

        # --- 4. import --------------------------------------------------------------------
        meta = col.get_csv_metadata(str(import_file), None)
        if not (meta.guid_column and meta.notetype_column and meta.deck_column and meta.tags_column):
            sys.exit(f"unexpected import header (guid/notetype/deck/tags columns): {meta}")
        res = col.import_csv(ImportCsvRequest(path=str(import_file), metadata=meta))
        log = res.log
        print(f"4. import: {log.found_notes} notes in the file, {len(log.updated)} updated, {len(log.new)} new, "
              f"{len(log.duplicate)} unchanged, {len(log.conflicting)} conflicting, {len(log.first_field_match)} first-field matches")
        if log.new:
            print("   WARNING: new notes were created - the guids in the file did not all match existing notes")

        # --- 5. media ------------------------------------------------------------------------
        copied = 0
        for f in media:
            name = col.media.add_file(str(f))
            copied += 1 if name else 0
        if media:
            print(f"5. media: {copied} files added to {col.media.dir()}")

        # --- 6. retired duplicates ---------------------------------------------------------------
        if args.delete_duplicates and dupes:
            col.remove_notes(dupes)
            print(f"6. deleted {len(dupes)} retired duplicate notes")
        elif dupes:
            print(f"6. kept {len(dupes)} retired duplicates (tag duplicate_of_*)")
        print("\nDone. Start Anki, check a few cards (Browse ▸ Preview), then sync.")
    finally:
        col.close()
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
