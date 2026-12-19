"""Opt-in text generation with item-by-item human review.

Flow for one application:
  create_proposals   LLM drafts up to N items (rephrase / merge / new), each checked in code
  review             the user answers each one: "y", "n", "y, <comment>" or "n, <comment>"
                       y            -> rephrase/merge: stored as a FACT (reusable, renderable)
                                       new:           stored as UNSAFE (never rendered until
                                                      promoted by hand with `apply.py unsafe promote`)
                       y, comment   -> revised by the LLM and shown again (nothing stored yet)
                       n[, comment] -> rejected; the comment is kept as feedback for later drafts
  apply_approved     newly approved facts replace their sources in this application's
                     selection, and the PDF is re-rendered (with page fit)

Nothing generated reaches a CV without an explicit "y" on the exact text, and new claims
need a second, manual step on top of that.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from . import db
from .facts import add_fact, add_unsafe, next_id
from .langs import name as lang_name
from .llm import LLMError
from .master import TAG_RE, item_index, item_text
from .pipeline import (
    IO,
    Context,
    PipelineError,
    _fit,
    describe_selection,
    display_path,
    get_app,
    stored_selection,
    write_atomic,
)
from .schema import Master, Selection
from .validate import validate_selection

MAX_PROPOSALS = 5
MAX_REVISIONS = 3
MAX_TEXT = 400
REPLY_RE = re.compile(r"^\s*(y|yes|s|sim|n|no|nao|não)(?![a-z])\s*[,;:.\-]?\s*(.*)$", re.I | re.S)
NUM_RE = re.compile(r"\d+(?:[.,]\d+)?")


class GenerationError(PipelineError):
    pass


def ensure_enabled(ctx: Context) -> None:
    if not ctx.cfg.allow_generation:
        raise GenerationError(
            "text generation is disabled. Set CV_ALLOW_GENERATION=true in .env to enable "
            "LLM-drafted wording (every draft still needs your approval)."
        )


def parse_reply(text: str) -> tuple[bool, Optional[str]]:
    """'y' / 'n' / 'y, comment' / 'n, comment' (also yes/no, s/sim, nao)."""
    m = REPLY_RE.match(text or "")
    if not m:
        raise ValueError(f"could not read reply {text!r}: answer y, n, 'y, <comment>' or 'n, <comment>'")
    approve = m.group(1).lower() in ("y", "yes", "s", "sim")
    comment = m.group(2).strip() or None
    return approve, comment


def numbers(text: str) -> set[str]:
    # TODO: digits only. A spelled-out number ("three") or a new tool name still passes as a rephrase
    return {n.replace(",", ".") for n in NUM_RE.findall(text or "")}


def _all_text(obj: Any) -> str:
    """Every language's text of an item, for the number and name guards."""
    return " ".join(t for t in obj.texts.values() if t)


def draft_texts(raw: dict[str, Any], langs: list[str]) -> dict[str, str]:
    return {c: " ".join(str(raw.get(c) or "").split()) for c in langs}


# ---------------------------------------------------------------- checking drafts

def check_proposal(raw: dict[str, Any], master: Master) -> tuple[Optional[dict[str, Any]], list[str]]:
    """Validate an LLM draft. Returns (normalized proposal or None, notes)."""
    idx = item_index(master)
    owners = {e.id for e in [*master.jobs, *master.projects]}  # what a bullet can belong to
    kind = raw.get("kind")
    origin = raw.get("origin")
    texts = draft_texts(raw, master.langs)
    if kind not in ("bullet", "summary") or origin not in ("rephrase", "merge", "new"):
        return None, ["invalid kind or origin"]
    empty = [lang_name(c) for c, t in texts.items() if not t]
    if empty:
        return None, [f"draft is missing its {' and '.join(empty)} text"]
    if any(len(t) > MAX_TEXT for t in texts.values()):
        return None, ["draft is too long"]
    based = list(dict.fromkeys(raw.get("based_on") or []))
    for b in based:
        if b not in idx or idx[b].kind not in ("bullet", "summary"):
            return None, [f"unknown source id '{b}'"]
    # Shape checks come first: the checks below index based[0].
    if kind == "summary" and origin == "merge":
        return None, ["summaries can be rephrased, not merged"]
    if origin == "rephrase" and len(based) != 1:
        return None, ["a rephrase needs exactly one source"]
    if origin == "merge" and not 2 <= len(based) <= 3:
        return None, ["a merge needs 2-3 sources"]

    if kind == "summary":
        job_id = None
        if origin == "rephrase" and idx[based[0]].kind != "summary":
            return None, ["a summary rephrase must be based on a summary"]
    else:
        job_id = raw.get("job_id") or None
        if job_id not in owners:
            return None, [f"unknown job or project '{job_id}'"]
        if origin in ("rephrase", "merge") and any(
            idx[b].kind != "bullet" or idx[b].parent != job_id for b in based
        ):
            return None, ["rephrase/merge sources must be bullets of the same job or project"]

    notes: list[str] = []
    # Deterministic grounding guard: a reworded item may not contain numbers its sources lack.
    if origin in ("rephrase", "merge"):
        src = set()
        for b in based:
            src |= numbers(_all_text(idx[b].obj))
        extra = numbers(" ".join(texts.values())) - src
        if extra:
            origin = "new"
            notes.append(f"contains {', '.join(sorted(extra))}, not found in its sources: "
                         "treated as an unverified new claim")

    want = "summary" if kind == "summary" else "bullet"
    replaces = []
    if origin != "new":
        for r in dict.fromkeys(raw.get("replaces") or []):
            it = idx.get(r)
            if it and it.kind == want and (kind == "summary" or it.parent == job_id):
                replaces.append(r)

    tags = [t for t in dict.fromkeys(raw.get("tags") or []) if isinstance(t, str) and TAG_RE.match(t)]
    if not tags:
        for b in based:
            tags += [t for t in idx[b].obj.tags if t not in tags]
    if not tags:
        return None, ["draft has no valid tags"]

    return {
        "kind": kind,
        "job_id": job_id,
        "origin": origin,
        "destination": "unsafe" if origin == "new" else "fact",
        "based_on": based,
        "replaces": replaces,
        "tags": tags,
        "texts": texts,
        "rationale": str(raw.get("rationale") or "").strip() or None,
        "notes": "; ".join(notes) or None,
    }, notes


# ---------------------------------------------------------------- storage helpers

_row = db.item_row_to_dict


def get_proposal(conn, pid: int) -> Optional[dict[str, Any]]:
    r = conn.execute("SELECT * FROM proposals WHERE id = ?", (pid,)).fetchone()
    return _row(r) if r else None


def pending_proposals(conn, app_id: int) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM proposals WHERE application_id = ? AND status = 'pending' ORDER BY id",
                        (app_id,)).fetchall()
    return [_row(r) for r in rows]


def _insert_proposal(conn, app_id: int, p: dict[str, Any], *, model: str,
                     parent_id: Optional[int] = None, depth: int = 0) -> int:
    data = {**p, "application_id": app_id, "parent_id": parent_id, "depth": depth, "model": model,
            "created_at": db.now_iso()}
    data = {k: (json.dumps(v, ensure_ascii=False) if k in db.ITEM_JSON_COLUMNS else v) for k, v in data.items()}
    cols = ", ".join(data)
    cur = conn.execute(f"INSERT INTO proposals ({cols}) VALUES ({', '.join('?' for _ in data)})",
                       list(data.values()))
    return cur.lastrowid


def recent_feedback(conn, limit: int = 15) -> list[str]:
    rows = conn.execute(
        "SELECT status, origin, texts, comment FROM proposals WHERE comment IS NOT NULL ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    out = []
    for r in rows:
        first = next(iter(json.loads(r["texts"] or "{}").values()), "")
        out.append(f"- {r['status']} {r['origin']} draft \"{first[:140]}\": {r['comment']}")
    return out


def _sources_text(master: Master, ids: list[str]) -> str:
    idx = item_index(master)
    lines = []
    for i in dict.fromkeys(ids):
        if i in idx:
            o = idx[i].obj
            lines.append(i + "".join(f"\n  {c}: {o.get(c)}" for c in master.langs))
    return "\n".join(lines) or "(none)"


# ---------------------------------------------------------------- proposals

def create_proposals(ctx: Context, app_id: int, io: IO = IO(), max_items: int = MAX_PROPOSALS) -> list[dict]:
    ensure_enabled(ctx)
    app = get_app(ctx, app_id)
    sel = stored_selection(ctx, app)
    master = ctx.master
    conn = ctx.db()

    unmatched = app.get("unmatched_requirements")
    context = "\n".join([
        f"CURRENT SELECTION (id and {lang_name(master.primary)} text):",
        *describe_selection(sel, master),
        "",
        "UNMATCHED REQUIREMENTS: " + (", ".join(unmatched) if unmatched else "(none recorded)"),
        "",
        "REVIEWER FEEDBACK ON EARLIER DRAFTS:",
        *(recent_feedback(conn) or ["(none)"]),
    ])
    try:
        raws, usage = ctx.get_llm().propose(app["job_description"], master, context, max_items)
    except LLMError as e:
        raise GenerationError(str(e)) from None

    out = []
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("UPDATE proposals SET status = 'superseded' WHERE application_id = ? AND status = 'pending'",
                     (app_id,))
        for raw in raws:
            p, notes = check_proposal(raw, master)
            if p is None:
                io.out(f"  dropped a draft: {'; '.join(notes)}")
                continue
            pid = _insert_proposal(conn, app_id, p, model=ctx.cfg.model)
            out.append(get_proposal(conn, pid))
        db.add_usage(conn, app_id, usage, ctx.cfg.model)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return out


def proposal_view(p: dict[str, Any], master: Master) -> dict[str, Any]:
    """JSON-friendly view of a proposal for MCP clients."""
    idx = item_index(master)
    return {
        "proposal_id": p["id"],
        "kind": p["kind"],
        "origin": p["origin"],
        "job_id": p["job_id"],
        "if_approved": ("FACT (reusable, used in this CV)" if p["destination"] == "fact"
                        else "UNSAFE (new claim; not used until the user promotes it in the terminal)"),
        "sources": [{"id": b, "text": item_text(idx[b], master.primary)} for b in p["based_on"] if b in idx],
        "replaces": p["replaces"],
        "texts": p["texts"],
        "rationale": p["rationale"],
        "notes": p["notes"],
        "revision": p["depth"],
    }


def format_proposal(p: dict[str, Any], master: Master, n: Optional[int] = None) -> list[str]:
    idx = item_index(master)
    where = f"{p['job_id']}" if p["kind"] == "bullet" else "summary"
    dest = ("approve -> FACT (reusable)" if p["destination"] == "fact"
            else "approve -> UNSAFE (new claim; unused until you run `apply.py unsafe promote`)")
    head = f"[{n}] " if n is not None else ""
    rev = f" (revision {p['depth']})" if p["depth"] else ""
    lines = [f"{head}#{p['id']} {p['origin']} | {where} | {dest}{rev}"]
    for b in p["based_on"]:
        if b in idx:
            lines.append(f"    from {b}: {item_text(idx[b], master.primary)}")
    lines += [f"    {c.upper()}: {t}" for c, t in p["texts"].items()]
    if p["rationale"]:
        lines.append(f"    why: {p['rationale']}")
    if p["notes"]:
        lines.append(f"    note: {p['notes']}")
    return lines


# ---------------------------------------------------------------- review

@dataclass
class ReviewResult:
    facts: list[str] = field(default_factory=list)       # stored fact ids
    unsafe: list[str] = field(default_factory=list)      # stored unsafe ids
    rejected: list[int] = field(default_factory=list)    # proposal ids
    revised: list[dict] = field(default_factory=list)    # new pending proposals to review
    notes: list[str] = field(default_factory=list)


def review(ctx: Context, app_id: int, replies: dict[int, str]) -> ReviewResult:
    """Apply the user's replies to pending proposals. Replies are validated before any
    change is made; each proposal is then handled in its own transaction."""
    ensure_enabled(ctx)
    conn = ctx.db()
    parsed: dict[int, tuple[bool, Optional[str], dict, str]] = {}
    for pid, reply in replies.items():
        p = get_proposal(conn, int(pid))
        if p is None or p["application_id"] != app_id:
            raise ValueError(f"proposal #{pid} does not belong to application #{app_id}")
        if p["status"] != "pending":
            raise ValueError(f"proposal #{pid} was already reviewed ({p['status']})")
        approve, comment = parse_reply(reply)
        if approve and comment and p["depth"] >= MAX_REVISIONS:
            raise ValueError(f"proposal #{pid} reached the revision limit ({MAX_REVISIONS}); answer y or n")
        parsed[int(pid)] = (approve, comment, p, reply)

    res = ReviewResult()
    for pid, (approve, comment, p, reply) in parsed.items():
        if approve and comment:
            _revise(ctx, app_id, p, reply, comment, res)
        elif approve:
            _store(ctx, app_id, p, reply, res)
        else:
            conn.execute(
                "UPDATE proposals SET status = 'rejected', reply = ?, comment = ?, reviewed_at = ? WHERE id = ?",
                (reply, comment, db.now_iso(), pid),
            )
            res.rejected.append(pid)
    if res.facts:
        ctx.invalidate_master()
    return res


def _revise(ctx: Context, app_id: int, p: dict, reply: str, comment: str, res: ReviewResult) -> None:
    master = ctx.master
    draft = {k: p[k] for k in ("kind", "origin", "based_on", "replaces", "tags", "rationale")}
    draft.update(p["texts"])
    draft["job_id"] = p["job_id"] or ""
    try:
        raw, usage = ctx.get_llm().revise(master, draft, comment, _sources_text(master, p["based_on"] + p["replaces"]))
    except LLMError as e:
        res.notes.append(f"#{p['id']}: revision failed ({e}); it is still pending")
        return
    new, notes = check_proposal(raw, master)
    conn = ctx.db()
    conn.execute("BEGIN IMMEDIATE")
    try:
        db.add_usage(conn, app_id, usage, ctx.cfg.model)
        if new is None:
            res.notes.append(f"#{p['id']}: the revision was invalid ({'; '.join(notes)}); it is still pending")
        else:
            child = _insert_proposal(conn, app_id, new, model=ctx.cfg.model, parent_id=p["id"], depth=p["depth"] + 1)
            conn.execute(
                "UPDATE proposals SET status = 'revised', reply = ?, comment = ?, reviewed_at = ? WHERE id = ?",
                (reply, comment, db.now_iso(), p["id"]),
            )
            res.revised.append(get_proposal(conn, child))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _store(ctx: Context, app_id: int, p: dict, reply: str, res: ReviewResult) -> None:
    conn = ctx.db()
    conn.execute("BEGIN IMMEDIATE")
    try:
        new_id = next_id(conn, ctx.master, p["kind"], p["job_id"])
        comments = [r["comment"] for r in conn.execute(
            "WITH RECURSIVE chain(id, parent_id, comment) AS ("
            " SELECT id, parent_id, comment FROM proposals WHERE id = ?"
            " UNION ALL SELECT q.id, q.parent_id, q.comment FROM proposals q JOIN chain c ON q.id = c.parent_id)"
            " SELECT comment FROM chain WHERE comment IS NOT NULL", (p["id"],))]
        item = {
            "id": new_id, "kind": p["kind"], "job_id": p["job_id"], "origin": p["origin"],
            "based_on": p["based_on"], "tags": p["tags"], "texts": p["texts"],
            "comment": " | ".join(reversed(comments)) or None,
            "proposal_id": p["id"], "source_application_id": app_id,
        }
        if p["destination"] == "fact":
            add_fact(conn, item, approved_via="review")
            res.facts.append(new_id)
        else:
            add_unsafe(conn, item, p["rationale"])
            res.unsafe.append(new_id)
        conn.execute(
            "UPDATE proposals SET status = 'approved', reply = ?, stored_id = ?, reviewed_at = ? WHERE id = ?",
            (reply, new_id, db.now_iso(), p["id"]),
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


# ---------------------------------------------------------------- apply to the CV

def _apply_one(sel: dict, p: dict, project_ids: frozenset = frozenset()) -> None:
    fid = p["stored_id"]
    if p["kind"] == "summary":
        sel["summary_id"] = fid
        return
    owner = p["job_id"]  # a job id or a project id
    if owner in project_ids and owner not in sel["project_ids"]:
        sel["project_ids"].append(owner)  # an approved project bullet brings its project in
    lst = sel["bullets"].setdefault(owner, [])
    # Remove every selected source too, not only `replaces`: a fact may never be
    # selected together with an item it rewords (selection rule 8).
    targets = [i for i in dict.fromkeys(p["replaces"] + p["based_on"]) if i in lst]
    if targets:
        pos = min(lst.index(t) for t in targets)
        for t in targets:
            lst.remove(t)
        lst.insert(pos, fid)
    else:
        lst.append(fid)


def apply_approved(ctx: Context, app_id: int, io: IO = IO()) -> Optional[Path]:
    """Put newly approved facts into the application's CV and re-render it."""
    conn = ctx.db()
    rows = [_row(r) for r in conn.execute(
        "SELECT * FROM proposals WHERE application_id = ? AND status = 'approved' AND destination = 'fact' "
        "AND applied = 0 ORDER BY id", (app_id,))]
    if not rows:
        return None
    ctx.invalidate_master()
    master = ctx.master
    app = get_app(ctx, app_id)
    sel = stored_selection(ctx, app).model_dump()
    used = list(app.get("generated_ids") or [])
    for p in rows:
        trial = json.loads(json.dumps(sel))
        _apply_one(trial, p, frozenset(x.id for x in master.projects))
        errors = validate_selection(Selection.model_validate(trial), master)
        if errors:
            io.out(f"  {p['stored_id']} saved as a fact but not used in #{app_id}: {errors[0]}")
            continue
        sel = trial
        used.append(p["stored_id"])
    fit = _fit(ctx, Selection.model_validate(sel), app["lang"], trim=True, io=io)
    path = Path(app["pdf_path"])
    conn.execute("BEGIN IMMEDIATE")
    try:
        db.update_application(conn, app_id, {
            "selection": fit.selection.model_dump(),
            "trimmed": fit.removed,
            "generated_ids": [u for u in used if u not in fit.removed],
        })
        conn.executemany("UPDATE proposals SET applied = 1 WHERE id = ?", [(p["id"],) for p in rows])
        write_atomic(path, fit.rendered.pdf)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    io.out(f"#{app_id} re-rendered -> {display_path(path)}")
    return path


# ---------------------------------------------------------------- versions (Master tab)
# "+ version" in the Master tab can draft alternative wordings of one bullet or summary.
# Drafts only fill the edit form: nothing is written to master.yaml until the user saves
# the exact (possibly edited) text. Numbers and names the sources don't contain are
# flagged on each draft so a new claim is never saved by accident.

MAX_VERSION_DRAFTS = 3
_NAME_RE = re.compile(r"[A-Za-zÀ-ÿ][\w+#./-]*")


def _names(text: str) -> set[str]:
    """Capitalised or mixed words that aren't the first word of a sentence (tools,
    companies, products), lowercased."""
    out = set()
    for sentence in re.split(r"(?<=[.!?:;])\s+", text or ""):
        for i, w in enumerate(_NAME_RE.findall(sentence)):
            w = w.rstrip(".,;:/-")
            if i and any(c.isupper() for c in w):
                out.add(w.lower())
    return out


def _words(text: str) -> set[str]:
    return {w.lower().rstrip(".,;:/-") for w in _NAME_RE.findall(text or "")}


def version_sources(master: Master, item_id: str) -> tuple[Any, list[Any], list[Any], str]:
    """(item, other items of its entry, its existing versions, where it sits)."""
    idx = item_index(master)
    it = idx.get(item_id)
    if it is None or it.kind not in ("bullet", "summary"):
        raise GenerationError(f"'{item_id}' is not a bullet or summary")
    group = list(master.summaries) if it.kind == "summary" else list(idx[it.parent].obj.bullets)
    root = set(it.obj.alt_of) or {item_id}
    versions = [x for x in group if x.id != item_id and (x.id in root or set(x.alt_of) & root)]
    others = [x for x in group if x.id != item_id and x not in versions]
    if it.kind == "summary":
        where = "the profile summary at the top of the CV"
    else:
        o = idx[it.parent]
        where = f"a bullet of the {o.kind} '{item_text(o, master.primary)}'" + (
            f" at {o.obj.company}" if getattr(o.obj, "company", None) else "")
    return it.obj, others, versions, where


def check_version(draft: dict[str, Any], sources: list[Any],
                  langs: list[str] = ("en", "pt")) -> Optional[dict[str, Any]]:
    """Normalize a drafted version and flag what its sources don't contain."""
    texts = draft_texts(draft, list(langs))
    if not all(texts.values()) or any(len(t) > MAX_TEXT * 2 for t in texts.values()):
        return None
    src_text = " ".join(_all_text(s) for s in sources)
    warnings = []
    extra = numbers(" ".join(texts.values())) - numbers(src_text)
    if extra:
        warnings.append("numbers not in the original: " + ", ".join(sorted(extra)))
    known = _words(src_text)
    new = sorted(set().union(*(_names(t) for t in texts.values())) - known)
    if new:
        warnings.append("names not in the original: " + ", ".join(new))
    return {**texts, "note": " ".join(str(draft.get("note") or "").split()), "warnings": warnings}


def drafting_llm(ctx: Context) -> tuple[Any, str, Optional[str], int]:
    """(llm, label, reasoning, max_tokens) for drafting versions: one short call with
    no thinking (a few sentences don't need it, and thinking costs minutes on local
    hardware), on the model already configured for tailoring, so Ollama doesn't have
    to swap models."""
    cfg = ctx.cfg
    if not cfg.llm_base_url:
        return ctx.get_llm(), cfg.model, None, 4000
    from .llm import LLM
    from .local_llm import LocalClient
    client = LocalClient(cfg.llm_base_url, cfg.llm_api_key, cfg.llm_timeout)
    return LLM(cfg.model, None, client=client), cfg.model, "none", 1500


def draft_versions(ctx: Context, item_id: str, note: str = "", previous: Optional[list[dict]] = None,
                   n: int = MAX_VERSION_DRAFTS, io: IO = IO(),
                   on_text: Optional[Any] = None) -> list[dict[str, Any]]:
    """Draft up to n alternative wordings of one bullet or summary, each checked
    against its sources. Writes nothing. on_text(text so far) gets the raw answer as
    it streams (local servers), for a live preview only."""
    ensure_enabled(ctx)
    master = ctx.master
    langs, first = master.langs, master.primary
    item, others, versions, where = version_sources(master, item_id)

    def texts(x: Any, indent: str) -> str:
        return ("\n" + indent).join(f"{c}: {x.get(c)}" for c in langs)

    def block(items: list[Any]) -> list[str]:
        return [f"- {texts(x, '  ')}" for x in items] or ["(none)"]

    shown = [{c: str(d.get(c, "")) for c in langs} for d in (previous or [])][-12:]
    context = "\n".join([
        f"ITEM ({where}), id {item_id}:", texts(item, ""), "",
        "OTHER ITEMS OF THE SAME ENTRY:", *block(others), "",
        "EXISTING VERSIONS OF THIS ITEM:", *block(versions), "",
        "DRAFTS ALREADY OFFERED (write different ones):",
        *([f"- {d[first]}" for d in shown] or ["(none)"]), "",
        "CANDIDATE'S NOTE:", note.strip() or "(none: offer a few good alternatives, e.g. tighter, outcome first)",
    ])
    llm, label, reasoning, max_tokens = drafting_llm(ctx)
    io.out(f"Drafting with {label}...")
    started = time.monotonic()
    try:
        raws, usage = llm.versions(context, n=n, reasoning=reasoning, max_tokens=max_tokens, on_text=on_text,
                                   langs=langs)
    except LLMError as e:
        raise GenerationError(str(e)) from None
    io.out(f"{usage.output_tokens} tokens in {time.monotonic() - started:.0f} s")
    sources = [item, *versions] + (others if note.strip() else [])
    seen = {item.get(first), *(v.get(first) for v in versions), *(d[first] for d in shown)}
    out = []
    for raw in raws:
        d = check_version(raw, sources, langs)
        if d is None or d[first] in seen:
            continue
        seen.add(d[first])
        out.append(d)
    if not out:
        raise GenerationError("the model returned no usable drafts; try again or change the note")
    return out


# ---------------------------------------------------------------- translating one text (Master tab)
# The translation only fills the edit form's box for the other language; the user checks
# it and saves the exact text, like a drafted version. Numbers and names that the
# original doesn't contain are flagged.

def _translation_examples(master: Master, ref: str, src: str, dst: str, text: str,
                          k: int = 6) -> list[tuple[str, str]]:
    """Up to k of the user's own src/dst pairs near the item (its entry's bullets, or
    the summaries), for terminology and voice."""
    idx = item_index(master)
    it = idx.get(ref)
    if it is not None and it.kind in ("bullet", "description") and it.parent in idx:
        group = list(idx[it.parent].obj.bullets)
    elif it is not None and it.kind in ("job", "project", "education"):
        group = list(it.obj.bullets)
    else:
        group = list(master.summaries)
    pairs = []
    for x in group:
        a, b = (x.texts.get(src) or "").strip(), (x.texts.get(dst) or "").strip()
        if a and b and a != b and a != text:
            pairs.append((a, b))
    return pairs[:k]


def _parts(text: str) -> list[str]:
    """Words split at / . - too, so "TB/dia" from "TB/day" isn't flagged as a new name."""
    return [p for w in _NAME_RE.findall(text or "") for p in re.split(r"[/.\-]+", w) if p]


def _name_parts(text: str) -> set[str]:
    """_names, per part: the capitalised parts of words that don't start a sentence."""
    out = set()
    for sentence in re.split(r"(?<=[.!?:;])\s+", text or ""):
        for w in _NAME_RE.findall(sentence)[1:]:
            out |= {p.lower() for p in _parts(w) if any(c.isupper() for c in p)}
    return out


def translate_text(ctx: Context, text: str, src: str, dst: str, ref: str = "",
                   io: IO = IO()) -> dict[str, Any]:
    """Translate one text from src to dst: {"text", "warnings"}. Writes nothing."""
    ensure_enabled(ctx)
    master = ctx.master
    text = " ".join(str(text or "").split())
    if src not in master.langs or dst not in master.langs or src == dst:
        raise GenerationError(f"can't translate from '{src}' to '{dst}': the CV languages are "
                              + ", ".join(master.langs))
    if not text:
        raise GenerationError(f"the {lang_name(src)} text is empty")
    llm, label, reasoning, max_tokens = drafting_llm(ctx)
    io.out(f"Translating with {label}...")
    started = time.monotonic()
    try:
        raw, usage = llm.translate(text, src, dst, _translation_examples(master, ref, src, dst, text),
                                   reasoning=reasoning, max_tokens=max_tokens)
    except LLMError as e:
        raise GenerationError(str(e)) from None
    io.out(f"{usage.output_tokens} tokens in {time.monotonic() - started:.0f} s")
    out = " ".join(raw.split()).strip().strip('"“”')
    if not out:
        raise GenerationError("the model returned an empty translation; try again")
    warnings = []
    extra = numbers(out) - numbers(text)
    if extra:
        warnings.append("numbers not in the original: " + ", ".join(sorted(extra)))
    new = sorted(_name_parts(out) - {p.lower() for p in _parts(text)})
    if new:
        warnings.append("names not in the original: " + ", ".join(new))
    return {"text": out, "warnings": warnings}
