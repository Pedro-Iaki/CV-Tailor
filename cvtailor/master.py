"""Load and validate the master YAML; build the tag vocabulary and the LLM index."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

import yaml
from pydantic import ValidationError

from .langs import name as lang_name
from .schema import (
    TIERS,
    Master,
    SkillCategory,
    Texts,
    has_text,
    skill_item_text,
    text_of,
)

TAG_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
DATE_RE = re.compile(r"^(\d{4})(?:-(0[1-9]|1[0-2]))?$")


class MasterError(Exception):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("master file is invalid:\n  - " + "\n  - ".join(errors))


# ---------------------------------------------------------------- loading

def _format_pydantic(err: ValidationError) -> list[str]:
    out = []
    for e in err.errors():
        loc = ".".join(str(p) for p in e["loc"])
        out.append(f"{loc}: {e['msg']}")
    return out


def parse_master(data: Any) -> Master:
    if not isinstance(data, dict):
        raise MasterError(["master file must be a YAML mapping"])
    try:
        master = Master.model_validate(data)
    except ValidationError as e:
        raise MasterError(_format_pydantic(e)) from None
    errors = check_master(master)
    if errors:
        raise MasterError(errors)
    return master


def load_master(path: Path | str) -> Master:
    path = Path(path)
    if not path.exists():
        raise MasterError([f"master file not found: {path} (start from examples/master.example.yaml)"])
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise MasterError([f"YAML parse error: {e}"]) from None
    return parse_master(data)


# ---------------------------------------------------------------- semantic checks

def parse_date(s: str) -> Optional[tuple[int, Optional[int]]]:
    m = DATE_RE.match(s or "")
    if not m:
        return None
    return int(m.group(1)), (int(m.group(2)) if m.group(2) else None)


def date_lt(a: tuple[int, Optional[int]], b: tuple[int, Optional[int]]) -> bool:
    """a < b, comparing months only when both dates have them."""
    if a[0] != b[0]:
        return a[0] < b[0]
    if a[1] is None or b[1] is None:
        return False
    return a[1] < b[1]


def _iter_skill_categories(master: Master) -> Iterable[tuple[str, SkillCategory]]:
    for tier in TIERS:
        for cat in master.skills.tier(tier):
            yield tier, cat


def check_master(m: Master) -> list[str]:
    errors: list[str] = []

    # 1. unique ids
    seen: dict[str, str] = {}

    def see(id_: str, where: str) -> None:
        if not id_ or not str(id_).strip():
            errors.append(f"{where}: empty id")
            return
        if id_ in seen:
            errors.append(f"duplicate id '{id_}' ({seen[id_]} and {where})")
        else:
            seen[id_] = where

    for s in m.summaries:
        see(s.id, "summaries")
    for j in m.jobs:
        see(j.id, "jobs")
        for b in j.bullets:
            see(b.id, f"bullets of {j.id}")
    for p in m.projects:
        see(p.id, "projects")
        for b in p.bullets:
            see(b.id, f"bullets of {p.id}")
    for e in m.education:
        see(e.id, "education")
        for b in e.bullets:
            see(b.id, f"bullets of {e.id}")
    for o in [*m.jobs, *m.projects]:
        for d in o.description_alts:
            see(d.id, f"description_alts of {o.id}")
    for tier, c in _iter_skill_categories(m):
        see(c.id, f"skills.{tier}")
    for h in m.profile.headline_alts:
        see(h.id, "profile.headline_alts")

    # 2. non-empty text in the primary language (the secondary one may be missing:
    # such items are left out of CVs in that language, see missing_texts)
    primary = m.primary

    def need_text(obj: Any, where: str) -> None:
        if isinstance(obj, str):  # a Text given as one string for every language
            if not obj.strip():
                errors.append(f"{where}: empty")
            return
        if not obj.get(primary).strip():
            errors.append(f"{where}: '{primary}' ({lang_name(primary)}) is empty")

    def maybe_text(obj: Any, where: str) -> None:
        if obj is not None:
            need_text(obj, where)

    if m.profile.headline is not None:
        need_text(m.profile.headline, "profile headline")
    for i, link in enumerate(m.profile.links):
        need_text(link.label, f"profile link {i + 1} label")
    for h in m.profile.headline_alts:
        need_text(h, f"headline {h.id}")
    if m.profile.headline_alts and m.profile.headline is None:
        errors.append("profile: headline_alts need a default headline")

    for s in m.summaries:
        need_text(s, f"summary {s.id}")
        maybe_text(s.headline, f"summary {s.id} headline")
    for o in [*m.jobs, *m.projects]:
        for d in o.description_alts:
            need_text(d, f"description {d.id}")
        if o.description_alts and o.description is None:
            errors.append(f"{o.id}: description_alts need a default description")
    for j in m.jobs:
        need_text(j.title, f"job {j.id} title")
        maybe_text(j.description, f"job {j.id} description")
        for b in j.bullets:
            need_text(b, f"bullet {b.id}")
    for p in m.projects:
        need_text(p.name, f"project {p.id} name")
        maybe_text(p.description, f"project {p.id} description")
        for i, link in enumerate(p.links):
            need_text(link.label, f"project {p.id} link {i + 1} label")
        for b in p.bullets:
            need_text(b, f"bullet {b.id}")
        if p.description is None and not p.bullets:
            errors.append(f"project {p.id}: needs a description or bullets")
    for e in m.education:
        need_text(e.degree, f"education {e.id} degree")
        need_text(e.institution, f"education {e.id} institution")
        maybe_text(e.note, f"education {e.id} note")
        for b in e.bullets:
            need_text(b, f"bullet {b.id}")
        if e.expected and e.end is None:
            errors.append(f"education {e.id}: 'expected' needs an end date")
    for tier, c in _iter_skill_categories(m):
        need_text(c.category, f"skill category {c.id}")
        if c.min_items is not None and not 1 <= c.min_items <= len(c.items):
            errors.append(f"skill category {c.id}: min_items must be between 1 and its {len(c.items)} items")
        for i, item in enumerate(c.items):
            if isinstance(item, Texts):
                need_text(item, f"skill category {c.id} item {i + 1}")
            elif not item.strip():
                errors.append(f"skill category {c.id} item {i + 1}: empty")

    # 3. skill items unique across tiers and overall, except between a category and
    # its alternatives (which are never shown together)
    conflicts = alt_conflicts(m)
    first_seen: dict[str, list[tuple[str, str]]] = {}
    for tier, c in _iter_skill_categories(m):
        for item in c.items:
            key = skill_item_text(item, primary).strip().lower()
            if not key:
                continue
            clash = [(t, cid) for t, cid in first_seen.get(key, []) if cid not in conflicts.get(c.id, ())]
            first_seen.setdefault(key, []).append((tier, c.id))
            if clash:
                prev_tier, prev_cat = clash[0]
                if prev_tier != tier:
                    errors.append(
                        f"skill '{skill_item_text(item, primary)}' appears in more than one tier "
                        f"({prev_tier}/{prev_cat} and {tier}/{c.id})"
                    )
                else:
                    errors.append(
                        f"skill '{skill_item_text(item, primary)}' appears more than once "
                        f"({prev_cat} and {c.id})"
                    )

    # 3b. alternatives point at existing items of the same kind (bullets: same owner)
    idx = item_index(m)
    for it in idx.values():
        for target in getattr(it.obj, "alt_of", None) or []:
            t = idx.get(target)
            kind = it.kind.replace("_", " ")
            where = f"{kind} {it.id}: alt_of '{target}'"
            if target == it.id:
                errors.append(f"{where} is the item itself")
            elif t is None:
                errors.append(f"{where} does not exist")
            elif it.kind == "description":
                if t.kind != "bullet" or t.parent != it.parent:
                    errors.append(f"{where} must be a bullet of {it.parent}")
            elif t.kind != it.kind:
                errors.append(f"{where} is a {t.kind.replace('_', ' ')}, not a {kind}")
            elif it.kind == "bullet" and t.parent != it.parent:
                errors.append(f"{where} belongs to {t.parent}, not {it.parent}")

    # 4. tags
    def check_tags(tags: list[str], where: str) -> None:
        if not tags:
            errors.append(f"{where}: tags list is empty")
        for t in tags:
            if not isinstance(t, str) or not TAG_RE.match(t):
                errors.append(f"{where}: invalid tag '{t}' (use lowercase a-z, 0-9 and single hyphens)")

    for s in m.summaries:
        check_tags(s.tags, f"summary {s.id}")
    for j in m.jobs:
        for b in j.bullets:
            check_tags(b.tags, f"bullet {b.id}")
    for p in m.projects:
        check_tags(p.tags, f"project {p.id}")
        for b in p.bullets:
            check_tags(b.tags, f"bullet {b.id}")
        if p.only_for_tags:
            check_tags(p.only_for_tags, f"project {p.id} only_for_tags")
    for h in m.profile.headline_alts:
        if h.tags:
            check_tags(h.tags, f"headline {h.id}")
    for e in m.education:
        for b in e.bullets:
            check_tags(b.tags, f"bullet {b.id}")
    for o in [*m.jobs, *m.projects]:
        for d in o.description_alts:
            check_tags(d.tags, f"description {d.id}")

    # 5. dates
    def check_dates(start: str, end: Optional[str], where: str) -> None:
        ps = parse_date(start)
        if ps is None:
            errors.append(f"{where}: start '{start}' is not YYYY-MM or YYYY")
        if end is None:
            return
        pe = parse_date(end)
        if pe is None:
            errors.append(f"{where}: end '{end}' is not YYYY-MM or YYYY")
        elif ps is not None and date_lt(pe, ps):
            errors.append(f"{where}: end {end} is earlier than start {start}")

    for j in m.jobs:
        check_dates(j.start, j.end, f"job {j.id}")
    for e in m.education:
        check_dates(e.start, e.end, f"education {e.id}")
    for p in m.projects:
        if p.start is not None:
            check_dates(p.start, p.end, f"project {p.id}")
        elif p.end is not None:
            errors.append(f"project {p.id}: end date without a start date")

    # 6. tag aliases
    used_tags = tag_vocabulary(m)
    alias_owner: dict[str, str] = {}
    for tag, aliases in m.tag_aliases.items():
        if tag not in used_tags:
            errors.append(f"tag_aliases: '{tag}' is not a tag used anywhere in the file")
        for a in aliases or []:
            key = " ".join(str(a).lower().split())
            if not key:
                errors.append(f"tag_aliases.{tag}: empty alias")
                continue
            if key in alias_owner:
                errors.append(
                    f"tag_aliases: alias '{a}' is used by both '{alias_owner[key]}' and '{tag}'"
                )
            else:
                alias_owner[key] = tag

    # 7. limits
    lim = m.limits
    for name in ("min_bullets_per_job", "max_bullets_per_job", "max_bullets_per_project",
                 "max_total_bullets", "max_projects", "max_pages"):
        if getattr(lim, name) < 1:
            errors.append(f"limits.{name} must be a positive integer")
    if lim.min_bullets_per_job > lim.max_bullets_per_job:
        errors.append("limits: min_bullets_per_job is greater than max_bullets_per_job")
    if lim.min_bullets_per_job * len(m.jobs) > lim.max_total_bullets:
        errors.append(
            f"limits: min_bullets_per_job ({lim.min_bullets_per_job}) x jobs ({len(m.jobs)}) "
            f"exceeds max_total_bullets ({lim.max_total_bullets})"
        )
    for j in m.jobs:
        if len(j.bullets) < lim.min_bullets_per_job:
            errors.append(
                f"job {j.id} has {len(j.bullets)} bullets, fewer than min_bullets_per_job "
                f"({lim.min_bullets_per_job})"
            )

    # 8. layout
    for name in sorted({s for s in m.layout.sections if m.layout.sections.count(s) > 1}):
        errors.append(f"layout.sections: '{name}' is listed more than once")

    if not m.summaries:
        errors.append("summaries: at least one summary is required")
    if not m.jobs:
        errors.append("jobs: at least one job is required")
    return errors


# ---------------------------------------------------------------- lookups

def tag_vocabulary(m: Master) -> set[str]:
    tags: set[str] = set()
    for s in m.summaries:
        tags.update(s.tags)
    for j in m.jobs:
        for b in j.bullets:
            tags.update(b.tags)
    for p in m.projects:
        tags.update(p.tags)
        tags.update(p.only_for_tags)
        for b in p.bullets:
            tags.update(b.tags)
    for e in m.education:
        for b in e.bullets:
            tags.update(b.tags)
    for o in [*m.jobs, *m.projects]:
        for d in o.description_alts:
            tags.update(d.tags)
    for h in m.profile.headline_alts:
        tags.update(h.tags)
    return tags


TITLE_AREA = 400  # characters at the top of a posting where its job title is


def _title_words(text: str) -> list[str]:
    """Lowercase, accent-free words of 2+ characters ("Engenheiro(a)" -> "engenheiro")."""
    import unicodedata
    plain = unicodedata.normalize("NFKD", text.lower()).encode("ascii", "ignore").decode()
    return [w for w in re.findall(r"[a-z0-9]+", plain) if len(w) >= 2]


def _names_role(phrase: str, top: list[str]) -> bool:
    """The phrase's words appear in order in `top`. Words of 5+ letters may differ in
    their last letter (Portuguese o/a: engenheiro, engenheira)."""
    want = _title_words(phrase)

    def same(a: str, b: str) -> bool:
        return a == b or (len(a) >= 5 and len(b) == len(a) and a[:-1] == b[:-1])
    return bool(want) and any(all(same(w, top[i + k]) for k, w in enumerate(want))
                              for i in range(len(top) - len(want) + 1))


def gate_headlines(m: Master, job_text: str) -> Master:
    """Headline options are only offered when the top of the posting names that role
    (the option's English or Portuguese text, word for word). Otherwise the CV keeps
    the default headline."""
    if not m.profile.headline_alts:
        return m
    top = _title_words(job_text[:TITLE_AREA])

    def named(h) -> bool:
        return any(_names_role(t, top) for t in h.texts.values() if t)
    keep = [h for h in m.profile.headline_alts if named(h)]
    if len(keep) == len(m.profile.headline_alts):
        return m
    return m.model_copy(update={"profile": m.profile.model_copy(update={"headline_alts": keep})})


def gate_projects(m: Master, job_tags: Iterable[str]) -> Master:
    """The master as the selector sees it for one job: projects with only_for_tags are
    left out unless the job mentions one of those tags. The selection is validated
    against this copy, so a gated project can't be selected."""
    tags = set(job_tags)
    keep = [p for p in m.projects if not p.only_for_tags or tags & set(p.only_for_tags)]
    if len(keep) == len(m.projects):
        return m
    return m.model_copy(update={"projects": keep})


def _text_slots(m: Master) -> Iterable[tuple[str, str, Any]]:
    """(id, what, value) for every per-language text of the master. The id is the
    item's, or its entry's for an entry's own texts (title, name, description, links);
    "profile" for the profile's."""
    yield "profile", "profile headline", m.profile.headline
    for i, link in enumerate(m.profile.links):
        yield "profile", f"profile link {i + 1} label", link.label
    for h in m.profile.headline_alts:
        yield h.id, f"headline {h.id}", h
    for s in m.summaries:
        yield s.id, f"summary {s.id}", s
        yield s.id, f"summary {s.id} headline", s.headline
    for o in [*m.jobs, *m.projects]:
        yield o.id, f"{o.id} description", o.description
        for d in o.description_alts:
            yield d.id, f"description {d.id}", d
    for j in m.jobs:
        yield j.id, f"job {j.id} title", j.title
    for p in m.projects:
        yield p.id, f"project {p.id} name", p.name
        for i, link in enumerate(p.links):
            yield p.id, f"project {p.id} link {i + 1} label", link.label
    for e in m.education:
        yield e.id, f"education {e.id} degree", e.degree
        yield e.id, f"education {e.id} institution", e.institution
        yield e.id, f"education {e.id} note", e.note
    for o in [*m.jobs, *m.projects, *m.education]:
        for b in o.bullets:
            yield b.id, f"bullet {b.id}", b
    for _, c in _iter_skill_categories(m):
        yield c.id, f"skill category {c.id}", c.category
        for i, item in enumerate(c.items):
            yield c.id, f"skill category {c.id} item {i + 1}", item


def missing_texts(m: Master, lang: str) -> list[tuple[str, str]]:
    """(id, what) for every text that has nothing in `lang`. A CV in `lang` can't
    show these."""
    return [(id_, what) for id_, what, value in _text_slots(m) if not has_text(value, lang)]


# Sample placeholders: "(Company name)", or filler text with "Lorem ipsum".
_PLACEHOLDER_RE = re.compile(r"^\(.*\)$|lorem ipsum", re.IGNORECASE | re.DOTALL)


def is_placeholder(text: str) -> bool:
    return bool(text) and bool(_PLACEHOLDER_RE.search(text.strip()))


def placeholder_texts(m: Master) -> list[tuple[str, str]]:
    """(id, what) for every text that still holds a sample placeholder (in the primary
    language), such as "(Company name)" or Lorem ipsum. These were not written by the
    user, so they are reported until replaced."""
    lang = m.primary
    out = [("profile", what) for what, v in (("profile name", m.profile.name),
                                              ("profile location", m.profile.location),
                                              ("profile phone", m.profile.phone)) if is_placeholder(v)]
    out += [(j.id, f"job {j.id} company") for j in m.jobs if is_placeholder(j.company or "")]
    for id_, what, value in _text_slots(m):
        if value is None:
            continue
        if is_placeholder(text_of(value, lang) or ""):
            out.append((id_, what))
    return out


def gate_language(m: Master, lang: str) -> Master:
    """The master as the selector sees it for a CV in `lang`: summaries, bullets,
    description and headline options, projects and skill lines without text in that
    language are left out (like gate_projects), so a partly translated master still
    makes CVs from what is translated. Job and education entries always show; a missing
    title there is reported when rendering."""
    missing = {id_ for id_, _ in missing_texts(m, lang)}
    if not missing:
        return m
    ok = lambda x: x.id not in missing  # noqa: E731

    def entry(o: Any) -> Any:
        upd: dict[str, Any] = {"bullets": [b for b in o.bullets if ok(b)]}
        if hasattr(o, "description_alts"):
            upd["description_alts"] = [d for d in o.description_alts if ok(d)]
        return o.model_copy(update=upd)
    skills = m.skills.model_copy(update={t: [c for c in m.skills.tier(t) if ok(c)] for t in TIERS})
    profile = m.profile.model_copy(update={"headline_alts": [h for h in m.profile.headline_alts if ok(h)]})
    return m.model_copy(update={
        "profile": profile,
        "summaries": [s for s in m.summaries if ok(s)],
        "jobs": [entry(j) for j in m.jobs],
        "projects": [entry(p) for p in m.projects if ok(p)],
        "education": [entry(e) for e in m.education],
        "skills": skills,
    })


@dataclass
class Item:
    id: str
    kind: str  # summary | job | bullet | project | education | skill_category | description
    obj: Any
    parent: Optional[str] = None  # bullets, descriptions: id of the job, project or education entry
    tier: Optional[str] = None


def item_index(m: Master) -> dict[str, Item]:
    out: dict[str, Item] = {}
    for s in m.summaries:
        out[s.id] = Item(s.id, "summary", s)
    for j in m.jobs:
        out[j.id] = Item(j.id, "job", j)
        for b in j.bullets:
            out[b.id] = Item(b.id, "bullet", b, parent=j.id)
        for d in j.description_alts:
            out[d.id] = Item(d.id, "description", d, parent=j.id)
    for p in m.projects:
        out[p.id] = Item(p.id, "project", p)
        for b in p.bullets:
            out[b.id] = Item(b.id, "bullet", b, parent=p.id)
        for d in p.description_alts:
            out[d.id] = Item(d.id, "description", d, parent=p.id)
    for e in m.education:
        out[e.id] = Item(e.id, "education", e)
        for b in e.bullets:
            out[b.id] = Item(b.id, "bullet", b, parent=e.id)
    for tier, c in _iter_skill_categories(m):
        out[c.id] = Item(c.id, "skill_category", c, tier=tier)
    return out


def item_text(item: Item, lang: str) -> str:
    o = item.obj
    if item.kind in ("summary", "bullet", "description"):
        return o.get(lang)
    if item.kind == "project":
        return text_of(o.name, lang)
    if item.kind == "job":
        return f"{o.title.get(lang)} @ {o.company}" if o.company else o.title.get(lang)
    if item.kind == "education":
        return f"{o.degree.get(lang)}, {text_of(o.institution, lang)}"
    if item.kind == "skill_category":
        return f"{o.category.get(lang)}: " + ", ".join(skill_item_text(i, lang) for i in o.items)
    return ""


def skill_item_keys(item: Any) -> set[str]:
    """The texts a selection may name a skill item by: any of its languages (selections
    store the primary language's text; older ones may hold another language's)."""
    return {item} if isinstance(item, str) else {t for t in item.texts.values() if t}


def find_skill_item(cat: SkillCategory, text: str) -> Optional[Any]:
    return next((i for i in cat.items if text in skill_item_keys(i)), None)


def shown_skill_items(cat: SkillCategory, chosen: Optional[list[str]]) -> list[Any]:
    """The items of a skill category a selection shows: `chosen` (exact texts, in
    order) or, when None, every item in master order. Unknown texts are skipped here;
    validate_selection reports them."""
    if chosen is None:
        return list(cat.items)
    found = [find_skill_item(cat, t) for t in chosen]
    return [i for i in found if i is not None]


def alt_conflicts(m: Master) -> dict[str, set[str]]:
    """id -> ids it may never be selected with.

    An item conflicts with the items it is an alternative of (master `alt_of`) or a
    rewording of (approved facts, `based_on`), and with other alternatives or
    rewordings of the same items. Skill categories are the exception to the last
    part: two categories that replace the same one can be halves of one alternative
    layout (a "Hands-on" line and a "Working knowledge" line), so they only conflict
    with what they list in alt_of.
    """
    out: dict[str, set[str]] = {}
    by_target: dict[str, list[str]] = {}
    idx = item_index(m)

    def link(a: str, b: str) -> None:
        out.setdefault(a, set()).add(b)
        out.setdefault(b, set()).add(a)

    def expand(targets: list[str]) -> list[str]:
        """A target that is itself a version of a bullet or summary (e.g. an original
        after its version was made the main one) also stands for what it is a version
        of: rewording it rewords that too."""
        seen: list[str] = []
        todo = list(targets)
        while todo:
            t = todo.pop(0)
            if t in seen:
                continue
            seen.append(t)
            ti = idx.get(t)
            if ti is not None and ti.kind in ("bullet", "summary"):
                todo += list(getattr(ti.obj, "alt_of", None) or [])
        return seen

    for it in idx.values():
        targets = [*(getattr(it.obj, "alt_of", None) or []), *(getattr(it.obj, "based_on", None) or [])]
        if it.kind != "skill_category":
            targets = expand(targets)
        for target in targets:
            if target != it.id:
                link(it.id, target)
                if it.kind != "skill_category":
                    by_target.setdefault(target, []).append(it.id)
    for ids in by_target.values():
        for i, a in enumerate(ids):
            for b in ids[i + 1:]:
                if a != b:
                    link(a, b)
    return out


def job_sort_key(start: str, end: Optional[str]) -> tuple:
    """Sort key for reverse-chronological order (use with reverse=True)."""
    e = parse_date(end) if end else (9999, 12)
    s = parse_date(start) or (0, 0)
    e = e or (0, 0)
    return (e[0], e[1] or 12, s[0], s[1] or 1)


# ---------------------------------------------------------------- LLM index

def _never_with(id_: str, conflicts: dict[str, set[str]]) -> dict[str, Any]:
    # Alternatives and approved rewordings, listed on both sides so the model sees
    # the exclusion whichever item it looks at.
    return {"never_with": sorted(conflicts[id_])} if conflicts.get(id_) else {}


def _index_item(it: Any, conflicts: dict[str, set[str]], lang: str) -> dict[str, Any]:
    d = {"id": it.id, "tags": it.tags, "text": it.get(lang)}
    if getattr(it, "headline", None):
        d["headline"] = text_of(it.headline, lang)  # shown under the name when this summary is picked
    return d | _never_with(it.id, conflicts)


def _descriptions(o: Any, conflicts: dict[str, set[str]], lang: str) -> dict[str, Any]:
    if not o.description_alts:
        return {"text": text_of(o.description, lang)} if o.description is not None else {}
    return {"description_options": [
        {"id": "default", "text": text_of(o.description, lang)},
        *({"id": d.id, "tags": d.tags, "text": d.get(lang)} | _never_with(d.id, conflicts)
          for d in o.description_alts),
    ]}


def build_llm_index(m: Master) -> str:
    """Compact, deterministic JSON index sent to the selection model, in the primary
    language. No profile data."""
    cx = alt_conflicts(m)
    lang = m.primary
    headlines: dict[str, Any] = {}
    if m.profile.headline_alts:
        headlines["headline_options"] = [
            {"id": "default", "text": text_of(m.profile.headline, lang)},
            *({"id": h.id, "text": h.get(lang)} | ({"tags": h.tags} if h.tags else {}) for h in m.profile.headline_alts),
        ]
    idx = {
        **headlines,
        "summaries": [_index_item(s, cx, lang) for s in m.summaries],
        "jobs": [
            {
                "id": j.id,
                "company": j.company,
                "title": j.title.get(lang),
                "start": j.start,
                "end": j.end or "present",
                **_descriptions(j, cx, lang),
                "bullets": [_index_item(b, cx, lang) for b in j.bullets],
            }
            for j in m.jobs
        ],
        "projects": [
            {
                "id": p.id,
                "name": text_of(p.name, lang),
                "tags": p.tags,
                **_descriptions(p, cx, lang),
                "bullets": [_index_item(b, cx, lang) for b in p.bullets],
            }
            for p in m.projects
        ],
        # Education is always shown; only its optional detail lines are selectable.
        "education_details": [
            {"id": e.id, "degree": e.degree.get(lang), "bullets": [_index_item(b, cx, lang) for b in e.bullets]}
            for e in m.education if e.bullets
        ],
        "skill_categories": [
            {
                "id": c.id,
                "tier": tier,
                "category": c.category.get(lang),
                "items": [skill_item_text(i, lang) for i in c.items],
                **({"required": True} if c.required else {}),
                **({"min_items": c.min_items} if c.min_items else {}),
                **_never_with(c.id, cx),
            }
            for tier, c in _iter_skill_categories(m)
        ],
        "limits": {
            "min_bullets_per_job": m.limits.min_bullets_per_job,
            "max_bullets_per_job": m.limits.max_bullets_per_job,
            "max_bullets_per_project": m.limits.max_bullets_per_project,
            "max_total_bullets": m.limits.max_total_bullets,
            "max_projects": m.limits.max_projects,
        },
    }
    return json.dumps(idx, ensure_ascii=False, separators=(",", ":"))
