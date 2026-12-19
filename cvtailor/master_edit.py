"""Edit master.yaml from the desktop app's builder, keeping its comments and layout.

The master is the user's own file (trust level 1): this module only applies changes
the user makes by hand in the builder. Every operation loads the file (ruamel.yaml
round-trip, so comments, quotes and order survive), changes one thing, validates the
whole master with the same checks as `validate-master`, and only then writes it as a
new state of the history (master_history.History: the newest HISTORY_KEEP states are
kept). Undo, redo and goto move the history's head and add nothing; a change made
after an undo drops the undone states (the app asks first). Invalid results are
rejected, never repaired.
"""

from __future__ import annotations

import io
import re
from pathlib import Path
from typing import Any, Optional

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

from .config import SAMPLE_MASTER, folder_slug
from .langs import LANGUAGES
from .langs import name as lang_name
from .master import MasterError, parse_master
from .master_history import STAMP_RE, History
from .schema import TIERS, Languages, Master

HISTORY_KEEP = 300
_TEXT_KINDS = ("summary", "bullet", "description", "headline")
_ENTRY_KINDS = ("job", "project", "education")
# Entry fields the builder can change: name -> (kinds, how it is written)
_ENTRY_FIELDS = {
    "title": (("job",), "texts"), "degree": (("education",), "texts"),
    "name": (("project",), "text"), "institution": (("education",), "text"),
    "note": (("education",), "text?"), "description": (("job", "project"), "text?"),
    "company": (("job",), "plain?"), "location": (("job",), "plain?"),
    "start": (_ENTRY_KINDS, "date?"), "end": (_ENTRY_KINDS, "date?"),
    "expected": (("education",), "bool"),
}


class EditError(Exception):
    """A change was rejected; `errors` lists why (shown to the user)."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("; ".join(errors))


def _yaml() -> YAML:
    y = YAML()
    y.preserve_quotes = True
    y.width = 100000  # never wrap long lines
    y.indent(mapping=2, sequence=4, offset=2)
    # write None as "null" (ruamel's default is an empty value)
    y.representer.add_representer(
        type(None), lambda r, _: r.represent_scalar("tag:yaml.org,2002:null", "null"))
    return y


def _space_braces(text: str) -> str:
    """ruamel writes flow maps as {a: 1}; the master uses { a: 1 }. Restores the spaces
    outside quoted strings, and gives them back from the gap before a trailing comment
    so comments stay in their column."""
    out = []
    for line in text.splitlines(keepends=True):
        res: list[str] = []
        quote: Optional[str] = None
        added = 0
        i = 0
        while i < len(line):
            ch = line[i]
            if quote:
                res.append(ch)
                if ch == quote and line[i - 1] != "\\":
                    quote = None
            elif ch in "\"'":
                quote = ch
                res.append(ch)
            elif ch == "#" and (i == 0 or line[i - 1] == " "):
                text_before = "".join(res)
                gap = len(text_before) - len(text_before.rstrip(" "))
                take = min(added, max(0, gap - 2))
                res = [text_before[: len(text_before) - take]] if take else res
                res.append(line[i:])
                break
            elif ch == "{" and i + 1 < len(line) and line[i + 1] not in " }":
                res.append("{ ")
                added += 1
            elif ch == "}" and res and res[-1] not in (" ", "{ ") and not res[-1].endswith(" "):
                res.append(" }")
                added += 1
            else:
                res.append(ch)
            i += 1
        out.append("".join(res))
    return "".join(out)


def _q(s: str) -> DoubleQuotedScalarString:
    return DoubleQuotedScalarString(str(s))


def _flow(items: list[str]) -> CommentedSeq:
    seq = CommentedSeq([str(x) for x in items])
    seq.fa.set_flow_style()
    return seq


def doc_languages(doc: Any) -> Languages:
    """The languages a master document declares (English + Portuguese without the key)."""
    raw = doc.get("languages") if isinstance(doc, dict) else None
    try:
        return Languages.model_validate(dict(raw)) if isinstance(raw, dict) else Master.model_fields[
            "languages"].default_factory()
    except Exception as e:  # noqa: BLE001 - reported like any other problem with the file
        raise EditError([f"languages: {e}"]) from None


def _texts(v: Any, langs: list[str], old: Any = None) -> Any:
    """A per-language value as a flow map ({ en: "...", es: "..." }), the file's style.
    Languages the change doesn't mention keep their old text; empty ones are left out.
    A plain string stays a string (the same text in every language)."""
    if not isinstance(v, dict):
        return _q(str(v).strip())
    merged = dict(old) if isinstance(old, dict) else {}
    merged.update({k: str(x).strip() for k, x in v.items() if k in LANGUAGES})
    order = [*langs, *(k for k in merged if k not in langs)]
    m = CommentedMap([(k, _q(merged[k])) for k in order if str(merged.get(k) or "").strip()])
    m.fa.set_flow_style()
    return m


def _lang_values(data: dict[str, Any]) -> dict[str, str]:
    return {k: str(v).strip() for k, v in data.items() if k in LANGUAGES and str(v or "").strip()}


def _skill_items(value: Any, langs: list[str]) -> CommentedSeq:
    """A skill line's items: strings, or a text per language. The same text in every
    language is written once, as a string."""
    items = CommentedSeq()
    for it in value or []:
        if isinstance(it, dict):
            texts = _lang_values(it)
            if texts.get(langs[0]):
                items.append(_q(texts[langs[0]]) if set(texts.values()) == {texts[langs[0]]}
                             else _texts(texts, langs))
        elif isinstance(it, str) and it.strip():
            items.append(_q(it.strip()))
    return items


def _need_primary(texts: dict[str, str], langs: list[str], what: str = "text") -> None:
    if not texts.get(langs[0]):
        raise EditError([f"the {lang_name(langs[0])} {what} can't be empty"])


def _alt_ids(value: Any) -> list[str]:
    """alt_of as a list (it may be one id or a list of ids)."""
    if not value:
        return []
    return [str(value)] if isinstance(value, str) else [str(v) for v in value]


def _clean_tags(tags: Any) -> list[str]:
    if isinstance(tags, str):
        tags = re.split(r"[,\s]+", tags)
    return [t.strip().lower() for t in (tags or []) if str(t).strip()]


def create_master(path: Path, data: dict[str, Any]) -> Master:
    """Write a first master.yaml from the setup wizard's answers: the languages, the
    profile, one summary, jobs (each with its first bullets) and education. The file
    is checked like any other master and never replaces an existing one."""
    path = Path(path)
    if path.exists():
        raise EditError([f"{path.name} already exists; edit it in the Master tab"])
    langs = Languages.model_validate(data.get("languages") or {}).codes
    ed = MasterEditor(path, path.parent / "master-history")
    doc = CommentedMap()
    lang_node = CommentedMap([("primary", langs[0]), ("secondary", langs[1] if len(langs) > 1 else None)])
    lang_node.fa.set_flow_style()
    doc["languages"] = lang_node
    doc.yaml_set_start_comment("Your master resume: every CV is picked from what is written here.\n"
                               "Edit it in the app's Master tab, or here (the app checks it on every run).")
    p = data.get("profile") or {}
    profile = CommentedMap([("name", str(p.get("name") or "").strip())])
    headline = _lang_values(p.get("headline") or {})
    if headline:
        profile["headline"] = _texts(headline, langs)
    for key in ("email", "phone", "location"):
        if str(p.get(key) or "").strip():
            profile[key] = _q(str(p[key]).strip())
    links = CommentedSeq()
    for link in p.get("links") or []:
        if str(link.get("url") or "").strip():
            node = CommentedMap([("label", _q(str(link.get("label") or link["url"]).strip())),
                                 ("url", str(link["url"]).strip())])
            node.fa.set_flow_style()
            links.append(node)
    if links:
        profile["links"] = links
    doc["profile"] = profile
    doc["summaries"] = CommentedSeq()
    doc["jobs"] = CommentedSeq()
    s = data.get("summary") or {}
    texts = _lang_values(s)
    errors = [] if profile["name"] else ["your name is missing"]
    if texts.get(langs[0]):
        node = CommentedMap([("id", "sum-main"), ("tags", _flow(_clean_tags(s.get("tags"))))])
        for code in langs:
            if code in texts:
                node[code] = _q(texts[code])
        doc["summaries"].append(node)
    else:
        errors.append(f"the summary needs its {lang_name(langs[0])} text")
    if errors:
        raise EditError(errors)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        for kind, key in (("education", "education"), ("job", "jobs")):
            for entry in reversed(data.get(key) or []):  # _add_entry puts each first
                entry = dict(entry)
                bullets = [b for b in entry.pop("bullets", None) or [] if _lang_values(b).get(langs[0])]
                if bullets:
                    entry["bullet"] = bullets[0]
                ed._add_entry(doc, kind, entry, langs, write=False)
                node = doc[key][0]
                for b in bullets[1:]:
                    bt = _lang_values(b)
                    prefix = node["id"].split("-", 1)[-1]
                    bn = CommentedMap([("id", ed.new_id(doc, [], prefix, bt[langs[0]])),
                                       ("tags", _flow(_clean_tags(b.get("tags"))))])
                    for code in langs:
                        if code in bt:
                            bn[code] = _q(bt[code])
                    node["bullets"].append(bn)
        if not doc.get("education"):
            doc.pop("education", None)
        text = ed.dump(doc)
        master = parse_master(yaml.safe_load(text))
    except MasterError as e:
        raise EditError(e.errors) from None
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="")
    tmp.replace(path)
    return master


def _rekey_languages(node: Any, langs: list[str]) -> None:
    """Give every per-language text of a sample document the texts of `langs`: a
    language the sample has keeps its text, any other gets the English one (they are
    placeholders, not translations). Languages not in `langs` are removed."""
    if isinstance(node, dict):
        keys = [k for k in node if k in LANGUAGES]
        if keys:
            old = {k: node[k] for k in keys}
            pos = list(node).index(keys[0])
            for k in keys:
                del node[k]
            for i, code in enumerate(langs):
                node.insert(pos + i, code, old.get(code, old.get("en", next(iter(old.values())))))
        for v in node.values():
            _rekey_languages(v, langs)
    elif isinstance(node, list):
        for v in node:
            _rekey_languages(v, langs)


def create_sample_master(path: Path, languages: dict[str, Any], sample: Path = SAMPLE_MASTER) -> Master:
    """Write the sample master (every text a placeholder) as a first master.yaml, in
    the chosen languages. Never replaces an existing file."""
    path = Path(path)
    if path.exists():
        raise EditError([f"{path.name} already exists; edit it in the Master tab"])
    try:
        langs = Languages.model_validate(languages or {}).codes
    except Exception as e:  # noqa: BLE001 - shown to the user
        raise EditError([f"languages: {e}"]) from None
    ed = MasterEditor(path, path.parent / "master-history")
    doc = _yaml().load(Path(sample).read_text(encoding="utf-8"))
    for key in ("languages", "profile", "summaries", "projects", "jobs", "education", "skills"):
        if key in doc and key != "languages":
            _rekey_languages(doc[key], langs)
    lang_node = CommentedMap([("primary", langs[0]), ("secondary", langs[1] if len(langs) > 1 else None)])
    lang_node.fa.set_flow_style()
    doc["languages"] = lang_node
    text = ed.dump(doc)
    try:
        master = parse_master(yaml.safe_load(text))
    except MasterError as e:
        raise EditError(e.errors) from None
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="")
    tmp.replace(path)
    return master


class MasterEditor:
    def __init__(self, path: Path, history_dir: Path):
        self.path = Path(path)
        self.history = Path(history_dir)
        self.hist = History(self.history, self.path)

    # ------------------------------------------------------------ io

    def load(self) -> CommentedMap:
        return _yaml().load(self.path.read_text(encoding="utf-8"))

    def dump(self, doc: CommentedMap) -> str:
        buf = io.StringIO()
        _yaml().dump(doc, buf)
        return _space_braces(buf.getvalue())

    def commit(self, doc: CommentedMap, command: str = "Edit") -> Master:
        """Validate the changed document and write it as a new state of the history
        (dropping any undone states: the app asks first)."""
        text = self.dump(doc)
        try:
            master = parse_master(yaml.safe_load(text))
        except MasterError as e:
            raise EditError(e.errors) from None
        self.hist.commit(text, command, keep=HISTORY_KEEP)
        return master

    # ------------------------------------------------------------ history
    # A line of states with a head (master_history.History). Commands add a state;
    # undo, redo and goto only move the head, adding nothing.

    def _check(self, stamp: str) -> Master:
        """The master a state holds, if it passes today's checks."""
        try:
            text = self.hist.text(stamp)
        except OSError:
            raise EditError([f"version {stamp} is no longer in the history"]) from None
        try:
            return parse_master(yaml.safe_load(text))
        except MasterError as e:
            raise EditError(["that version doesn't pass today's checks:", *e.errors]) from None
        except yaml.YAMLError as e:
            raise EditError([f"that version can't be read: {e}"]) from None

    def _move(self, stamp: str) -> Master:
        master = self._check(stamp)
        self.hist.move(stamp)
        return master

    def history_count(self) -> int:
        """How many states the history holds."""
        return len(self.hist.stamps())

    def undo_count(self) -> int:
        """How many steps Undo can still take."""
        return self.hist.state()["undo"]

    def redo_count(self) -> int:
        return self.hist.state()["redo"]

    def can_redo(self) -> bool:
        return self.redo_count() > 0

    def erases(self, move: bool = False) -> int:
        """How many undone states the next command (or, `move`, the next undo, redo or
        goto) would drop."""
        return self.hist.erases(move)

    def undo(self) -> Master:
        """Move the head one state back (an edit made outside the app is kept first)."""
        self.hist.sync()
        target = self.hist.neighbour(-1)
        if target is None:
            raise EditError(["nothing to undo"])
        return self._move(target)

    def redo(self) -> Master:
        """Move the head one state forward, to the newest undone one."""
        self.hist.sync()
        target = self.hist.neighbour(1)
        if target is None:
            raise EditError(["nothing to redo"])
        return self._move(target)

    def goto(self, stamp: str) -> Master:
        """Move the head to any state, back or forward (a click in the History panel)."""
        stamp = str(stamp)
        if not STAMP_RE.fullmatch(stamp):
            raise EditError([f"unknown version '{stamp}'"])
        self.hist.sync()
        if stamp not in self.hist.stamps():
            raise EditError([f"version {stamp} is no longer in the history"])
        return self._move(stamp)

    # ------------------------------------------------------------ lookup

    def _locate(self, doc: CommentedMap, id_: str) -> tuple[CommentedSeq, int, str, Optional[str]]:
        """(list holding the item, index, kind, owner id) for any item with an id."""
        def scan(seq: Any, kind: str, owner: Optional[str] = None):
            for i, node in enumerate(seq or []):
                if isinstance(node, dict) and node.get("id") == id_:
                    return seq, i, kind, owner
            return None

        hits = [scan(doc.get("summaries"), "summary"),
                scan((doc.get("profile") or {}).get("headline_alts"), "headline")]
        for key, kind in (("jobs", "job"), ("projects", "project"), ("education", "education")):
            hits.append(scan(doc.get(key), kind))
            for entry in doc.get(key) or []:
                hits += [scan(entry.get("bullets"), "bullet", entry.get("id")),
                         scan(entry.get("description_alts"), "description", entry.get("id"))]
        for tier in TIERS:
            hits.append(scan((doc.get("skills") or {}).get(tier), "skill_category", tier))
        found = [h for h in hits if h is not None and h[0] is not None]
        if not found:
            raise EditError([f"'{id_}' is not in the master"])
        return found[-1]

    def _entry(self, doc: CommentedMap, owner: str) -> tuple[CommentedMap, str]:
        for key, kind in (("jobs", "job"), ("projects", "project"), ("education", "education")):
            for entry in doc.get(key) or []:
                if entry.get("id") == owner:
                    return entry, kind
        raise EditError([f"'{owner}' is not a job, project or education entry"])

    def all_ids(self, doc: CommentedMap) -> set[str]:
        ids: set[str] = set()

        def walk(node: Any) -> None:
            if isinstance(node, dict):
                if isinstance(node.get("id"), str):
                    ids.add(node["id"])
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)
        walk(doc)
        return ids

    def referrers(self, doc: CommentedMap, id_: str) -> list[str]:
        """Ids of items whose alt_of points at id_ (they would break if it went away)."""
        out: list[str] = []

        def walk(node: Any) -> None:
            if isinstance(node, dict):
                alt = node.get("alt_of")
                alts = [alt] if isinstance(alt, str) else list(alt or [])
                if id_ in alts and node.get("id") != id_:
                    out.append(str(node.get("id")))
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)
        walk(doc)
        return out

    def new_id(self, doc: CommentedMap, siblings: list[Any], fallback: str, text: str = "") -> str:
        """A fresh id in the style of the siblings: their common prefix, a word from
        the text and a number (e.g. brd-pipeline-08)."""
        sib = [str(s.get("id")) for s in siblings if isinstance(s, dict) and s.get("id")]
        prefix = sib[0].split("-")[0] if sib else fallback
        word = next((w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 3), "item")
        taken = self.all_ids(doc)
        n = len(sib) + 1
        while f"{prefix}-{word}-{n:02d}" in taken:
            n += 1
        return f"{prefix}-{word}-{n:02d}"

    # ------------------------------------------------------------ operations

    def update(self, id_: str, changes: dict[str, Any]) -> Master:
        """Change an item's text in one or more languages (keys: language codes), tags
        or alt_of; a skill category's name, items, required or min_items; a job's,
        project's or education entry's own fields (title, dates, description...)."""
        doc = self.load()
        langs = doc_languages(doc).codes
        seq, i, kind, _ = self._locate(doc, id_)
        node = seq[i]
        for key, value in changes.items():
            if key in LANGUAGES and kind in _TEXT_KINDS:
                if str(value or "").strip():
                    node[key] = _q(str(value).strip())
                elif key == langs[0]:
                    raise EditError([f"the {lang_name(key)} text can't be empty"])
                else:
                    node.pop(key, None)
            elif key in _ENTRY_FIELDS and kind in _ENTRY_FIELDS[key][0]:
                self._set_entry_field(node, key, value, langs)
            elif key == "tags" and kind in (*_TEXT_KINDS, "project"):
                tags = _clean_tags(value)
                if not tags and kind != "headline":
                    raise EditError(["give it at least one tag"])
                node["tags"] = _flow(tags)
            elif key == "only_for_tags" and kind == "project":
                tags = _clean_tags(value)
                if tags:
                    node["only_for_tags"] = _flow(tags)
                else:
                    node.pop("only_for_tags", None)
            elif key == "alt_of" and kind in ("bullet", "summary", "skill_category"):
                alts = _clean_tags(value)
                if alts:
                    node["alt_of"] = _flow(alts) if len(alts) > 1 or kind == "skill_category" else alts[0]
                else:
                    node.pop("alt_of", None)
            elif key == "category" and kind == "skill_category":
                node["category"] = _texts(value, langs, node.get("category"))
            elif key == "items" and kind == "skill_category":
                items = _skill_items(value, langs)
                if not items:
                    raise EditError(["a skill line needs at least one item"])
                node["items"] = items
            elif key in ("required", "min_items") and kind == "skill_category":
                if key == "required":
                    if value:
                        node["required"] = True
                    else:
                        node.pop("required", None)
                elif value in (None, "", 0):
                    node.pop("min_items", None)
                else:
                    node["min_items"] = int(value)
            else:
                raise EditError([f"can't change '{key}' of a {kind.replace('_', ' ')}"])
        return self.commit(doc, "Edit")

    def _set_entry_field(self, node: CommentedMap, key: str, value: Any, langs: list[str]) -> None:
        """One field of a job, project or education entry (from the entry form)."""
        how = _ENTRY_FIELDS[key][1]
        empty = value is None or (isinstance(value, str) and not value.strip()) or (
            isinstance(value, dict) and not _lang_values(value))
        if how.endswith("?") and empty:
            node.pop(key, None)
            return
        how = how.rstrip("?")
        if how == "bool":
            if value:
                node[key] = True
            else:
                node.pop(key, None)
        elif how == "date":
            node[key] = str(value).strip()
        elif how == "plain":
            node[key] = _q(str(value).strip())
        else:  # "texts" (always per language) or "text" (a string, or per language)
            if isinstance(value, dict):
                texts = _lang_values(value)
                _need_primary(texts, langs, key)
                node[key] = _texts(texts, langs, node.get(key))
            elif how == "texts":
                raise EditError([f"{key} needs a text per language"])
            elif str(value).strip():
                node[key] = _q(str(value).strip())
            else:
                raise EditError([f"{key} can't be empty"])

    def add(self, kind: str, parent: Optional[str], data: dict[str, Any],
            after: Optional[str] = None) -> tuple[Master, str]:
        """Add a bullet (parent: job, project or education id), a summary, a description
        alternative (parent: job or project id), a headline option, a skill category
        (parent: its tier), or a job, project or education entry (data: its fields; a
        job also needs its first bullet, as data["bullet"]). Returns the new master and
        the new id."""
        doc = self.load()
        langs = doc_languages(doc).codes
        if kind in _ENTRY_KINDS:
            return self._add_entry(doc, kind, data, langs)
        texts = _lang_values(data)
        first = texts.get(langs[0], "")
        if kind == "bullet":
            entry, _ = self._entry(doc, parent or "")
            seq = entry.setdefault("bullets", CommentedSeq())
            fallback = (parent or "item").split("-")[-1]
        elif kind == "description":
            entry, _ = self._entry(doc, parent or "")
            seq = entry.setdefault("description_alts", CommentedSeq())
            fallback = (parent or "desc").split("-")[-1] + "-desc"
        elif kind == "summary":
            seq, fallback = doc.setdefault("summaries", CommentedSeq()), "sum"
        elif kind == "headline":
            profile = doc.setdefault("profile", CommentedMap())
            seq, fallback = profile.setdefault("headline_alts", CommentedSeq()), "hl"
        elif kind == "skill_category":
            if parent not in TIERS:
                raise EditError([f"'{parent}' is not a skill tier ({', '.join(TIERS)})"])
            skills = doc.setdefault("skills", CommentedMap())
            seq, fallback = skills.setdefault(parent, CommentedSeq()), "skills"
        else:
            raise EditError([f"can't add a {kind}"])

        category = _lang_values(data.get("category") or {}) if isinstance(data.get("category"), dict) else {}
        new_id = str(data.get("id") or "").strip() or self.new_id(doc, list(seq), fallback, first or str(
            category.get(langs[0], "")))
        if new_id in self.all_ids(doc):
            raise EditError([f"id '{new_id}' is already used"])
        node = CommentedMap([("id", new_id)])
        if kind == "skill_category":
            node["category"] = _texts(category or texts, langs)
            node["items"] = _skill_items(data.get("items"), langs)
        else:
            _need_primary(texts, langs)
            if data.get("alt_of"):
                node["alt_of"] = _clean_tags(data["alt_of"])[0] if len(_clean_tags(data["alt_of"])) == 1 \
                    else _flow(_clean_tags(data["alt_of"]))
            node["tags"] = _flow(_clean_tags(data.get("tags")))
            for code in [*langs, *(c for c in texts if c not in langs)]:
                if code in texts:
                    node[code] = _q(texts[code])
        if kind == "headline":
            node.fa.set_flow_style()
        pos = len(seq)
        if after:
            ids = [str(x.get("id")) for x in seq]
            if after in ids:
                pos = ids.index(after) + 1
        seq.insert(pos, node)
        return self.commit(doc, "Add"), new_id

    def _add_entry(self, doc: CommentedMap, kind: str, data: dict[str, Any],
                   langs: list[str], write: bool = True) -> tuple[Optional[Master], str]:
        key = {"job": "jobs", "project": "projects", "education": "education"}[kind]
        seq = doc.setdefault(key, CommentedSeq())
        label = data.get({"job": "company", "project": "name", "education": "institution"}[kind]) or ""
        if isinstance(label, dict):
            label = _lang_values(label).get(langs[0], "")
        if kind == "job" and not label:
            label = _lang_values(data.get("title") or {}).get(langs[0], "")
        stem = {"job": "job", "project": "proj", "education": "edu"}[kind]
        base = f"{stem}-{folder_slug(str(label), 24)}"
        new_id, n, taken = base, 2, self.all_ids(doc)
        while new_id in taken:
            new_id, n = f"{base}-{n}", n + 1
        node = CommentedMap([("id", new_id)])
        order = {"job": ("title", "company", "location", "start", "end", "description"),
                 "project": ("name", "start", "end", "description"),
                 "education": ("degree", "institution", "note", "start", "end", "expected")}[kind]
        for f in order:
            if f in data:
                self._set_entry_field(node, f, data[f], langs)
        need = {"job": ("title", "start"), "project": ("name",), "education": ("degree", "institution", "start")}[kind]
        missing = [f for f in need if f not in node]
        if missing:
            raise EditError([f"the new {kind} needs: {', '.join(missing)}"])
        if kind == "project":
            node.insert(2, "tags", _flow(_clean_tags(data.get("tags"))))
        bullet = data.get("bullet")
        if bullet:
            texts = _lang_values(bullet)
            _need_primary(texts, langs, "bullet")
            prefix = new_id.split("-", 1)[-1] or stem
            b = CommentedMap([("id", self.new_id(doc, [], prefix, texts[langs[0]])),
                              ("tags", _flow(_clean_tags(bullet.get("tags"))))])
            for code in langs:
                if code in texts:
                    b[code] = _q(texts[code])
            node["bullets"] = CommentedSeq([b])
        seq.insert(0, node)  # newest first, as master files usually are (the CV sorts by date)
        return (self.commit(doc, "Add") if write else None), new_id

    def set_languages(self, primary: str, secondary: Optional[str]) -> Master:
        """Change the CV's languages. Texts are never translated or removed: items
        without the new secondary language are left out of CVs in it until their text
        is added, and texts in a language no longer used stay in the file."""
        from pydantic import ValidationError

        from .master import load_master, missing_texts
        try:
            langs = Languages(primary=primary, secondary=secondary)
        except ValidationError as e:
            raise EditError([x["msg"].removeprefix("Value error, ") for x in e.errors()]) from None
        lost = missing_texts(load_master(self.path), langs.primary)
        if lost:
            raise EditError([f"{len(lost)} text{'s have' if len(lost) > 1 else ' has'} no {lang_name(langs.primary)} "
                             f"yet, and the main language must be on every item. Add them first (in the Master "
                             f"tab, switch to {langs.primary.upper()}: items without it are marked), or keep "
                             f"{lang_name(langs.primary)} as the second language.",
                             *(f"  {what}" for _, what in lost[:8]), *(["  ..."] if len(lost) > 8 else [])])
        doc = self.load()
        node = CommentedMap([("primary", langs.primary), ("secondary", langs.secondary)])
        node.fa.set_flow_style()
        if "languages" in doc:
            doc["languages"] = node
        else:
            doc.insert(0, "languages", node, comment="the CV's languages; every text is keyed by these codes")
        return self.commit(doc, "Languages")

    def delete(self, id_: str) -> Master:
        doc = self.load()
        seq, i, kind, _ = self._locate(doc, id_)
        if kind in ("job", "project", "education"):
            raise EditError([f"deleting a whole {kind} isn't done here; edit master.yaml for that"])
        refs = self.referrers(doc, id_)
        if refs:
            raise EditError([f"'{id_}' has alternatives that point at it ({', '.join(refs)}); "
                             "delete or change those first"])
        del seq[i]
        return self.commit(doc, "Delete")

    def move_skill_item(self, cat_id: str, item: str, to: int) -> Master:
        """Move one item of a skill line (named by its primary text) to position `to`.
        The item nodes are moved as they are, so their formatting is kept."""
        doc = self.load()
        langs = doc_languages(doc).codes
        seq, i, kind, _ = self._locate(doc, cat_id)
        if kind != "skill_category":
            raise EditError([f"'{cat_id}' is not a skill line"])
        items = seq[i].get("items") or []
        texts = [x if isinstance(x, str) else str((x or {}).get(langs[0]) or "") for x in items]
        if item not in texts:
            raise EditError([f"'{item}' is not an item of {cat_id}"])
        k = texts.index(item)
        to = max(0, min(len(items) - 1, int(to)))
        if to == k:
            return parse_master(yaml.safe_load(self.dump(doc)))
        node = items.pop(k)
        items.insert(to, node)
        return self.commit(doc, "Move skill")

    def make_main(self, id_: str) -> Master:
        """Make a version (a bullet or summary with one alt_of) the main wording: it
        takes its original's place in the list and loses alt_of, the original becomes a
        version of it, and the other versions (and descriptions that cover the
        original) point at it instead. No id or text changes, so applications, variants
        and facts that use either id keep their exact text."""
        doc = self.load()
        seq, i, kind, owner = self._locate(doc, id_)
        if kind not in ("bullet", "summary"):
            raise EditError([f"only a bullet or summary version can be made the main one, not a {kind}"])
        node = seq[i]
        alts = _alt_ids(node.get("alt_of"))
        if not alts:
            raise EditError([f"'{id_}' is already a main item"])
        if len(alts) > 1:
            raise EditError([f"'{id_}' is a version of several items ({', '.join(alts)}), "
                             "so it can't take the place of one of them"])
        root_id = alts[0]
        ids = [str(x.get("id")) for x in seq]
        if root_id not in ids:
            raise EditError([f"'{root_id}' is not in the same list as '{id_}'"])
        root = seq[ids.index(root_id)]
        if _alt_ids(root.get("alt_of")):
            raise EditError([f"'{root_id}' is itself a version of something; fix that in master.yaml first"])

        def retarget(items: Any) -> None:
            for x in items or []:
                if x is node or x is root or not isinstance(x, dict):
                    continue
                a = _alt_ids(x.get("alt_of"))
                if root_id in a:
                    new = list(dict.fromkeys(id_ if t == root_id else t for t in a))
                    x["alt_of"] = new[0] if len(new) == 1 else _flow(new)
        retarget(seq)
        if kind == "bullet":
            retarget(self._entry(doc, owner or "")[0].get("description_alts"))
        node.pop("alt_of")
        root.insert(1, "alt_of", id_)
        seq.pop(i)
        seq.insert([str(x.get("id")) for x in seq].index(root_id), node)
        return self.commit(doc, "Make main")

    def delete_many(self, ids: list[str]) -> Master:
        """Delete several items in one change (one Undo step). Alternatives may point at
        each other only when they go too."""
        ids = list(dict.fromkeys(str(i) for i in ids))
        if not ids:
            raise EditError(["nothing to delete"])
        doc = self.load()
        errors: list[str] = []
        for id_ in ids:
            try:
                _, _, kind, _ = self._locate(doc, id_)
            except EditError as e:
                errors += e.errors
                continue
            if kind in ("job", "project", "education"):
                errors.append(f"deleting a whole {kind} ({id_}) isn't done here; edit master.yaml for that")
                continue
            refs = [r for r in self.referrers(doc, id_) if r not in ids]
            if refs:
                errors.append(f"'{id_}' has alternatives that point at it ({', '.join(refs)}); "
                              "delete or change those first")
        if errors:
            raise EditError(errors)
        for id_ in ids:
            seq, i, _, _ = self._locate(doc, id_)
            del seq[i]
        return self.commit(doc, "Delete")

    def reorder(self, ids: list[str]) -> Master:
        """Put one list (an entry's bullets, the summaries, the projects, a skill tier...)
        in the given order. `ids` must name every item of that list exactly once; the
        nodes are moved as they are, so their formatting is kept."""
        ids = [str(i) for i in ids]
        if not ids:
            raise EditError(["nothing to reorder"])
        doc = self.load()
        seq, _, _, _ = self._locate(doc, ids[0])
        have = [str(x.get("id")) for x in seq if isinstance(x, dict)]
        if len(have) != len(seq) or sorted(have) != sorted(ids):
            missing, extra = [i for i in have if i not in ids], [i for i in ids if i not in have]
            raise EditError([f"the new order must name each item of {ids[0]}'s list once"
                             + (f"; missing: {', '.join(missing)}" if missing else "")
                             + (f"; not in that list: {', '.join(extra)}" if extra else "")])
        if have == ids:
            return parse_master(yaml.safe_load(self.dump(doc)))
        for k, id_ in enumerate(ids):  # in place: the list keeps its own formatting
            cur = [str(x.get("id")) for x in seq].index(id_)
            if cur != k:
                seq.insert(k, seq.pop(cur))
        return self.commit(doc, "Reorder")

    def move(self, id_: str, delta: int) -> Master:
        """Move an item up (delta < 0) or down within its own list."""
        doc = self.load()
        seq, i, _, _ = self._locate(doc, id_)
        j = max(0, min(len(seq) - 1, i + delta))
        if j == i:
            return parse_master(yaml.safe_load(self.dump(doc)))
        node = seq.pop(i)
        seq.insert(j, node)
        return self.commit(doc, "Move")
