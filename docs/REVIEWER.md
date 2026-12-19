# Master reviewer

The reviewer checks the whole `master.yaml` against a curated rulebook and **reports**.
It never edits the master and never writes CV text (the core rule): every finding
names an item, a rule and the reason, and the user fixes what they agree with through
the Master tab's normal edit forms.

| Where | What |
|---|---|
| `cvtailor/review_rules.yaml` | The rulebook: each rule's id, scope, severity, reason and sources |
| `cvtailor/review.py` | Rule loading, the code checks, the per-item LLM tier, cache and dismissals |
| `apply.py review-master` | CLI (`--llm`, `--json`, `--min`, `--dismissed`) |
| Master tab → **Review** | Findings panel in place of the preview; a ⚑ badge on each row with findings |
| `Data/review_rules.yaml` | The user's overrides: `disabled: [ids]`, `severity: {id: level}` |

## Why a curated rulebook and not RAG

Advice on CVs is abundant, contradictory and mostly written to sell tools. A model
reading raw web pages at review time would bring that noise into every finding, and
the result could not be tested. Instead the advice was researched once (university
career centres, Harvard career services, Brazilian recruiting sites, data-hiring
write-ups) and distilled into about 25 rules with their reasons and sources. The
rulebook is small enough to sit whole in a prompt, and every rule applies to every
item in its scope, so retrieval would only risk dropping rules silently.

The rulebook is meant to be curated by hand: keep, edit or drop rules as experience
shows which findings are useful. User-specific preferences belong here too (the
`capability` rule encodes "project bullets show what the project is, not a changelog").

## Tiers

1. **Code checks** (`check: code`), deterministic, instant and offline. They run
   after every change in the Master tab, so the badges stay current:
   placeholders, missing translations, weak openers and buzzwords (EN/PT lists),
   first person, -ing openers, the same opener repeated in one entry, length, a job
   with no number anywhere, inconsistent final periods, spacing slips, **numbers and
   tool names that differ between languages** (`38,000` = `38 mil` = `38k`; `S3`,
   `P2P` are names, not numbers), translations of very different length,
   near-duplicate bullets (versions linked by `alt_of` excepted), tools named in
   bullets but in no skill line, and hands-on skills no item gives evidence for
   (tags and the master's `tag_aliases` count as evidence).
2. **Per-item LLM rules** (`check: llm`), judgement calls asked one item at a time:
   `impact`, `specific`, `readable`, `capability` (project bullets), `summary-focus`,
   `context` (descriptions). The schema's keys are the rule ids that apply to the item;
   each answer is `{reason, quote, verdict}`. Only the primary language is judged
   (translation consistency is the code tier's job).

A whole-master LLM tier (coverage for target roles, narrative across items) is not
built yet; see "Next".

## Precision first

A noisy reviewer gets ignored, so the design favours precision over recall:
- The prompt tells the model to fail a rule only when the problem is clear.
- A failing verdict whose `quote` is not in the item's text (case, spacing and quote
  marks ignored) is **dropped**, like `pdf_import.py` drops text not in the PDF. Rules
  with `quote: required` also drop a failure without a quote.
- Items that still hold the sample's placeholder text only get the placeholder finding.
- Word lists avoid words with common technical meanings (`dynamic`, `dedicated`).
- `tests/test_review.py` keeps the realistic example master free of anything above
  "info", and a seeded copy of it must trigger every code rule.

## Cache and dismissals (`applications.db`, migration 5)

- `review_cache`: the model's answer per (model, prompt, rules, item text). A second
  run only asks about items whose text changed. The app's live refresh uses
  `mode="cached"`: code checks plus cached answers, never a call; items changed since
  the last model run are counted and the panel says so.
- `review_dismissed`: "won't fix", keyed by a hash of the rule, the item and the texts
  the finding is about. When those texts change, the finding comes back.

## Modes

`run_review(ctx, mode=...)`: `code` (code checks only), `cached` (plus earlier model
answers, no calls; the app's default and the CLI's without `--llm`) or `llm` (ask the
model about every item without a cached answer). If the first two calls fail, the
model is taken to be unreachable and the review stops with one error instead of one
per item.

## Next

- **Translation review** (TODO.md): the code tier already compares numbers, tool names
  and length across languages; a per-item LLM rule could compare meaning.
- **Whole-master tier**: one call over the index for coverage (which target roles the
  master supports and where it is thin) and consistency of tone. Needs a large context
  (Claude API, or the 16k local model).
- **Embeddings for near-duplicates**: the lexical check misses paraphrases; the
  embedding model from careful mode (`CV_LLM_EMBED_MODEL`) could add a cosine pass.
- **Measure**: run the LLM tier over seeded masters to track caught/false findings per
  model, like the selection benchmark.
