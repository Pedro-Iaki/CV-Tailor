# CV Tailor

A local Python CLI and MCP server that builds one-page CV PDFs by selecting and ordering items from `data/master.yaml`, in the languages the master names (`languages: {primary, secondary}`; English + Brazilian Portuguese when absent). The design and its known limitations are in [docs/DESIGN.md](docs/DESIGN.md).

## The core rule (do not break it)

CV text comes only from **human-verified** sources. The selector LLM, and you when you use this project, only **selects and orders ids**.

Trust levels, highest first:
1. `data/master.yaml`: written by the user. A first master may also come from the sample (every text a visible placeholder, flagged by `placeholder_texts` until replaced) or from the user's own CV as a PDF (`pdf_import.py`: only text found in the PDF as written is kept; the model only sorts it into fields and adds tags).
2. The `facts` table: LLM drafts the user approved with an explicit `y`. These can only reword or merge existing items, and a number guard downgrades drafts that add numbers. Unsafe items the user promoted by hand also land here.
3. The `unsafe_items` table: approved drafts that make **new claims**. They are never merged into the master, so they can't be selected or rendered. The only way out is `apply.py unsafe promote` in a terminal. There is deliberately **no MCP tool** for promotion; do not add one.

Implementation rules:
- Generation is opt-in (`CV_ALLOW_GENERATION`, off by default) and lives only in `cvtailor/generation.py`. Every draft is reviewed one by one. `y, <comment>` produces a revision that is shown again; it is never stored directly. The Master tab's drafted versions (`draft_versions`) and translations (`translate_text`, the "Translate from XX" button) only fill the edit form; the user saves the exact text themselves, and drafts with numbers or names missing from the sources are flagged.
- The template receives only a `RenderInput` (master + facts, validated selection, lang, i18n). Never add meta, suggestions, job tags, proposals or unsafe items to it.
- To change a CV, change the selection (ids), go through the proposal review, or suggest that the user edit their master file. Never write experience the user didn't state.

## Layout

- `apply.py`: Typer CLI. Keep it thin; logic belongs in `cvtailor/`.
- `cvtailor/pipeline.py`: the `new`, `render`, `regen`, `edit` and `approve` operations. These are UI-free and take an `IO` object for output and prompts.
- `cvtailor/mcp_server.py`: MCP tools over the same pipeline. stdout is the protocol channel, so never `print` there.
- `cvtailor/llm.py`: Anthropic SDK calls. Structured output uses a schema built from the master (enums of real ids). The system prompt plus the master index form the cached prefix.
- `cvtailor/choices.py`: the choice format used with local models. Bullets are ranked per owner (`{id: rank}`, so no duplicates), bullet versions become one slot plus a version pick, and conflicting skill categories become whole layouts (`anyOf`) with per-category item lists. `decode()` maps the answer back to plain ids before validation. It never repairs.
- `cvtailor/careful.py`: careful mode (`new --careful`). Hints from tags and embeddings, a free-text analysis pass (with `data/worked_examples.yaml`), the constrained selection, then one review and revision. Free text only goes back to the model or to verbose output, never into the CV.
- `cvtailor/ratings.py`: `apply.py rate`, a local page (127.0.0.1) for blind 1-5 ratings of CVs (applications plus JSONL candidates), stored in the `cv_ratings` table.
- `cvtailor/desktop.py` + `cvtailor/ui/index.html`: the desktop app (pywebview, WebView2 on Windows) over the same pipeline. Tabs: New CV, Applications, Master (builder, with the History panel), Rate, Setup, Settings (simple presets over advanced keys). Long work runs as polled jobs. Each call gets its own Context (SQLite is per-thread). `cv_tailor_app.py` is the entry point; `build_portable.ps1` builds the portable folder with PyInstaller.
- `cvtailor/langs.py`: the supported languages. Texts are keyed by language code everywhere (master items, facts, drafts); never hard-code `en`/`pt`. The primary language is required on every item; a missing secondary text is not an error (`missing_texts`), `gate_language` hides such items from the selector and rendering refuses them (`MissingTextError`).
- `cvtailor/master_edit.py`: the Master tab's editor for master.yaml (ruamel round-trip, so comments and layout survive). Each change is validated with the master checks before writing, then stored as a new state of the history (`commit(doc, command)`). Undo, redo and `goto` only move the history's head; they never add a state. It only applies the user's own edits; it never generates text. `make_main` swaps a version with its original by moving `alt_of` links, never texts or ids. `create_master` writes the first master from the setup wizard's answers, `create_sample_master` copies the placeholder sample (`examples/master.sample.yaml`) in the chosen languages, and `set_languages` changes the languages without touching any text.
- `cvtailor/master_history.py`: the history of master.yaml, like an image editor's history panel. `History` keeps a line of full copies (mementos, `Data/master-history/master-<stamp>.yaml`, newest 300) with a head (`head.json`); each sidecar `.json` names the command and stores what it changed by item id (added, deleted, texts changed, reordered, moved). A command drops the states after the head (the undone ones) and the app asks first: `builder_edit` and `set_languages` return `erase` until called with `erase_ok`. Never drop undone states without that confirmation. An edit made outside the app is kept as a state ("Changed outside the app") before the next change or move. Snapshots of the old format (each the version before a change) are converted once. The Master tab shows it as a panel under the list.
- `cvtailor/pdf_import.py`: a first master from a PDF of the user's CV (`init-master --from-pdf`, or the app's first run). Every text the model returns is checked against the PDF's text (only case, whitespace, hyphens and line breaks are ignored); what isn't found is dropped and reported, never kept or "fixed". It never translates. A failed import raises `ImportFailed` and writes nothing.
- `cvtailor/review.py` + `cvtailor/review_rules.yaml`: the master reviewer (`review-master`, the Master tab's Review panel). Code checks plus per-item LLM judgement rules; it only reports, never edits or drafts text. LLM findings whose quote isn't in the item's text are dropped. Answers are cached and dismissals stored in `applications.db`. Design in [docs/REVIEWER.md](docs/REVIEWER.md).
- `cvtailor/ollama_setup.py`: Ollama detection, start, install (winget or download page), model pulls, and the 16k-context name of the main model that thorough mode uses.
- Portable layout (`config.py`): the packaged exe, or `CV_PORTABLE=1`, keeps everything next to the exe in `Data/` (with `settings.env`) and `Output/`. From source, `data/`, `output/` and `.env` stay as before.
- PDFs: `render.BrowserRenderer` prints through headless Edge or Chrome (nothing bundled, same engine as the window); `WeasyRenderer` is the fallback. `CV_PDF_ENGINE` picks one.
- `cvtailor/local_llm.py`: `LocalClient`, used when `CV_LLM_BASE_URL` is set. It mimics `client.messages.create` over an OpenAI-compatible server (Ollama, llama.cpp, LM Studio), so `llm.py` prompts, schemas and validation are shared. Stdlib only.
- Other modules each own one pipeline concern (see the module table in docs/DESIGN.md): `schema`, `master`, `tags`, `validate`, `route`, `variants`, `trim`, `render`, `editor`, `db`, `stats`.
- `jackbox-l10n/`: an unrelated side project (Jackbox game translation pipeline) with its own CLAUDE.md, skills and tests. The CV rules above don't apply there, and root `pytest` doesn't collect it.

## Commands

```bash
.venv/Scripts/python -m pytest              # all tests (LLM mocked; PDF tests skip without Pango)
.venv/Scripts/python apply.py --help
.venv/Scripts/python apply.py validate-master
.venv/Scripts/python -m cvtailor.mcp_server # MCP server over stdio (normally started by .mcp.json)
```

On macOS/Linux, use `.venv/bin/python`. WeasyPrint needs Pango from the operating system (see the README). Without it, everything except PDF writing works.

## Conventions

- Validation reports **all** errors at once and never auto-repairs. Selection failures are rejected, not fixed.
- Every write to an application (row + PDF) is one transaction. On failure, no row is written and no partial files are left.
- Tests: use the fakes in `tests/conftest.py` (`FakeClient`, `FakeRenderer`, `make_ctx`). Never call the real API in tests except `tests/test_integration.py` (gated by `CV_INTEGRATION=1`).
- Anthropic SDK 2.x: don't send `temperature`. The current models reject sampling parameters. `CV_EFFORT` controls effort.
- MCP SDK 2.x: the server class is `MCPServer` (not `FastMCP`). Raise `ToolError` for failures the model should see.

## Privacy

`data/` (master, variants, applications.db), `output/` and `.env` hold personal data and are gitignored. Never commit them, paste their contents into external services, or put real personal data in tests or examples. Use `examples/` (fictional data) for demos.
