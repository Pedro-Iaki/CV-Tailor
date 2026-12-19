# TODO

Fixes and upgrades for the app, collected over time and done in a batch on request.
Each item says where it shows up and what "done" looks like. Tick items off (`[x]`) when
they ship, then delete them in the next cleanup. Items under **Big projects** need their
own plan before any code.

## Fixes

- [ ] **"+ version" panel: don't ask "Save with the original English?" after a translation.**
  Translating PT from the unchanged EN and saving the version still asks, because the
  EN text is the original's. Skip the question when the other language was just
  translated from it (the form's `trSync`), or reword it for that case.
  (`savever` in `cvtailor/ui/index.html`)
- [ ] **Settings tab opens empty.** Nothing shows until Save is clicked once. Done: the
  fields render on first open.
- [ ] **Settings: hide the Anthropic key field when a local model is selected.**
- [ ] **Settings: misleading subtitles in the advanced fields.** E.g. the embeddings
  field shows `bge-m3` as if it were an example, when it is the default. Done: every
  help text says plainly which value is the default and which are examples.
- [ ] **Settings: the default mode seems to have only one option.** Check the mode
  field's choices and the presets that set it.
- [ ] **Settings: the reasoning fields don't make sense next to fast / careful /
  thorough,** which seem to override them. Decide: remove them from the simple view,
  explain what still uses them, or fold them into the modes.

## Upgrades

### Master tab
- [ ] **Translate button in the entry forms.** Job title, project name, degree,
  institution, note and description lines in the job/project/education forms have no
  "Translate from XX" yet; only bullets, summaries, headlines and descriptions do.
  (`entryForm` in `cvtailor/ui/index.html`, reuses `builder_translate`)
- [x] **Make a version the main one.** A button on a version (`alt_of`) that swaps it
  with the item it is a version of, so it becomes the default wording (ids, applications
  and variants that use either id must keep working, or be reported).
- [x] **Picks persist as the new default.** Ticking items on/off in the Master tab is
  lost when the app is closed and reopened (it goes back to the defaults). What the
  user last set should become the default the next time.
- [x] **Better mouse UX.** Configurable keybinds for picking elements, Ctrl- and
  Shift-click (multi-select, ranges), drag and drop to reorder, etc.
- [ ] **Translation quality review.** Check every item's two languages against each
  other and report mismatches (meaning, numbers, names, missing texts). Report only;
  fixes go through the normal edit form. Numbers, tool names, length and missing
  texts are now code rules of the master reviewer; what's left is meaning (a
  per-item LLM rule in `review_rules.yaml`).

### Setup / master file
- [ ] **Replace the master with one imported from another PDF.** The import exists
  (`pdf_import.py`); add a way to erase the current master and recreate it from a new
  PDF (with a clear warning and the old file kept in `master-history`). No switching
  between several masters: one master is the premise of the app.

### Rate tab
- [ ] **Layout: the note goes below the listing on the right, with the 1-5 buttons
  stacked vertically to its right.**

### Languages
- [ ] **Many more second languages, and a custom one.** Adding ~30 entries to the
  language list should be cheap. Also a "custom" option in the dropdown where the user
  types their own 2-letter code. Check first: unknown codes are rejected by the schema
  (`_known_codes`), and each language carries a name, prompt name, HTML lang and style
  line (`langs.py`), plus template i18n strings, so a custom code needs those filled
  in or sensible fallbacks.

## Big projects (plan first)

- [x] **Master reviewer (prototype).** Rulebook (`cvtailor/review_rules.yaml`), code
  checks and per-item LLM rules (`cvtailor/review.py`), `apply.py review-master`, and
  the Master tab's Review panel with row badges. Design: [docs/REVIEWER.md](docs/REVIEWER.md).
  Follow-ups:
  - [ ] Curate the rulebook after a few weeks of use (rules dismissed most often are
    candidates to drop or soften; `review_dismissed` in applications.db has them).
  - [ ] Whole-master LLM tier: coverage for target roles, tone across items.
  - [ ] Embedding pass for near-duplicates (paraphrases the word overlap misses).
  - [ ] LLM-tier benchmark per model on seeded masters (caught / false findings).
- [ ] **AI overview per CV in the Rate tab.** Toggle between the listing and an
  overview: what this CV did, what it generated and what not, where it differs from the
  usual picks, a mini review, to guide ratings and spot differences fast. Open
  question: who writes it, the run that made the CV or a separate post-run prompt.
  The overview is never part of the CV.
- [ ] **Learn from ratings ("Train from feedback" on the rate summary page).** Use the
  ratings and notes to improve the next CVs automatically. Likely needs a strong model
  (Opus-class, high effort) to read the feedback and update what drives selection
  (e.g. the prompts the local model gets, `worked_examples.yaml`, hints). Still open:
  which files it may change and how changes are reviewed. Like everything else it may
  only change how ids are selected, never CV text.
