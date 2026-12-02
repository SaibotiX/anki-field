# anki-field

anki-field is an unofficial tool that works with [Anki](https://github.com/ankitects/anki): it uses [Claude](https://www.anthropic.com/claude) to improve a Japanese grammar deck that has one note per grammar point. You export the deck, the tool goes through it note by note, and you get back an import file with better cards and a changelog.

## What it does

- Writes three new, natural example sentences per grammar point, with furigana and English.
- Checks and corrects the Question and Answer fields, the deck's own example and its core forms.
- Adds learner summary fields: meaning, pattern, usage notes with a typical mistake, contrasts with similar grammar and a JLPT level.
- Writes up to three travel sentences per note (the Holiday fields): things a visitor to Japan says, hears or reads. The `all` command includes these rounds; whether the cards show them is a card setting (`--holiday`).
- Settles open findings in a decision layer: duplicate notes, examples that miss the point, broken guide notes and overlong rewrites.
- Re-records the audio of changed examples with a local [VOICEVOX](https://github.com/VOICEVOX/voicevox_engine) engine (optional).
- Writes an import file that updates the notes in place by GUID, so your review history stays intact, plus `changelog.md` and `changelog.json` listing every change.
- Comes with three card templates: **Recall** (English to Japanese), **Cloze** (fill in the grammar form) and **Read** (understand the Japanese sentence), and an HTML preview of every card and change.

Every round makes one Anthropic API call per note, validates the answer against a JSON Schema and its own checks, retries with the problems listed, and stores the result. An interrupted run resumes where it stopped.

## Requirements

- Python 3.10 or newer with the `fcntl` module (not available on every platform).
- An Anthropic API key.
- The deck exported from Anki as **Notes in Plain Text** with HTML, the GUID column, the note type column, the deck column and tags. The note type must have exactly these nine fields, in this order: `Question`, `Answer`, `SearchKey`, `SearchKey_Short`, `Example_JP`, `Examples_English`, `Notes`, `Notes_Examples`, `Audio`.
- Optional: a running VOICEVOX engine, to re-record audio for changed examples.
- Optional: the [AnkiConnect](https://github.com/FooSoft/anki-connect) add-on, or the `anki` Python package, to set up the note type and import the result automatically.

## Install

```sh
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
mkdir input && cp /path/to/your/export.txt input/notes.txt
export ANTHROPIC_API_KEY=sk-ant-...
```

The `anki` package in `requirements.txt` is only needed for `src/tools/apply_to_collection.py`; install the same major version as your Anki.

## Usage

```sh
python src/ankifield.py run question --limit 5   # try one round on five notes first
python src/ankifield.py run final --dry-run      # print the prompts for one note, no API call
python src/ankifield.py all                      # run every round, then build
python src/ankifield.py holiday                  # travel sentences only, then build
python src/ankifield.py resolve                  # decision layer, audio, final check, build
python src/ankifield.py build                    # rebuild the import file from the stored results
```

Each round stores its result per note in `results/`, so you can stop at any time and continue later without paying for the same call twice. `python src/ankifield.py --help` lists all rounds and options.

The import file is written to `output/notes.import.txt`. To get it into Anki:

1. Build the card templates: `python src/tools/build_templates.py` (writes them to `output/templates/`).
2. Optionally build the preview: `python src/tools/build_preview.py` (writes `output/preview/Grammar_Deck.html`).
3. Close Anki and run `python src/tools/apply_to_collection.py --dry-run` to see what will change.
4. Run it again without `--dry-run`. It writes a backup, adds the new fields to the note type, installs the templates and imports the notes.

To keep Anki open instead, run `python src/tools/apply_to_anki.py` with the AnkiConnect add-on installed, then import the file with File > Import (existing notes: Update).

Notes that the decision layer retired as duplicates stay in the import file with the tag `duplicate_of_N<no>`; delete them in Anki after the import, or pass `--delete-duplicates` to `apply_to_collection.py`. If you publish audio made with VOICEVOX, follow the VOICEVOX terms and the terms of the voice you used.

## Configuration

| Setting | Default | Purpose |
| --- | --- | --- |
| `ANTHROPIC_API_KEY` or `--api-key` | - | API key; otherwise the file `.api_key` in the repository root is read, or you are asked for it |
| `--model` | `claude-opus-5-5` | Claude model ID |
| `--effort` | `high` | Thinking effort: `low`, `medium`, `high`, `xhigh`, `max` |
| `--workers` | `8` | Parallel requests |
| `--sentences` | `3` | Sentences per note in the `generate` round |
| `--limit`, `--guid`, `--force` | - | Limit a round to the first N open notes or to given notes; redo notes that already have a result |
| `--no-fallback` | off | Disable the server-side refusal fallback |
| `--input` | `input/notes.txt` | Anki notes export |
| `--output` | `output/<input stem>.import.txt` | Import file |
| `--results`, `--rounds-dir` | `results/ai_results.jsonl`, `results/ai_rounds/` | Stored round results |
| `VOICEVOX_URL` or `--voicevox-url` | `http://127.0.0.1:50021` | VOICEVOX engine for `audio` |
| `--voicevox-speaker` | `3` | VOICEVOX style ID for notes whose original speaker cannot be recovered |
| `apply_to_anki.py --url` | `http://127.0.0.1:8765` | AnkiConnect address |
| `apply_to_collection.py --collection` | the single profile in `ANKI_BASE` | Path to `collection.anki2` |
| `ANKI_BASE` | `~/.local/share/Anki2` | Anki profile folder searched by `apply_to_collection.py` |
| `--note-type` (both apply tools) | the note type named in the import file | Note type to set up |

The card templates read their settings from CSS variables at the top of the card Styling: `--sentence` (`slot`, `first` or `random`), `--slot-recall`, `--slot-cloze`, `--slot-read`, `--holiday` (`on` or `off`), `--furigana` (`tap` or `shown`) and `--original-example` (`off` or `on`).

## Third-party

| Name | Link | License |
| --- | --- | --- |
| Anki (with the `anki` Python package and the AnkiConnect add-on) | https://github.com/ankitects/anki | AGPL-3.0-or-later; AnkiConnect: GPL-3.0-or-later (https://github.com/FooSoft/anki-connect) |
| Anthropic Python SDK | https://github.com/anthropics/anthropic-sdk-python | Apache-2.0 |
| Claude | https://www.anthropic.com/claude | Proprietary (terms: https://www.anthropic.com/legal/commercial-terms) |
| VOICEVOX ENGINE | https://github.com/VOICEVOX/voicevox_engine | LGPL-3.0-only (dual-licensed, see its LICENSE); attribution: audio made with VOICEVOX needs a VOICEVOX credit and follows the terms of each voice library (https://voicevox.hiroshiba.jp/term/) |

## AI-generated

Every line of code in this repository, except the third-party components listed above, was generated by AI.

## Disclaimer

This project is not maintained. Issues, pull requests and questions will not be answered, and no updates are planned.
It is provided as is, without warranty of any kind. You use it entirely at your own risk and are solely responsible for how you use it, including compliance with all laws, terms of service and licenses that apply to you. SaibotiX accepts no liability for any damage, loss or legal consequence arising from its use.
Names of third-party projects, products and services are used only to identify them. This project is not affiliated with or endorsed by any of them.

## License

MIT, see [LICENSE](LICENSE). Third-party components keep their own licenses as listed above.
