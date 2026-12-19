"""The history of master.yaml, kept like an image editor's history panel: a line of
states with a head.

Each state is a full copy of master.yaml (`master-<stamp>.yaml`, a memento) with a
sidecar `master-<stamp>.json` naming the command that produced it and what it changed
compared with the state before ({"command", "changes"}). `head.json` says which state
master.yaml is now.

- A change made in the Master tab (a command) drops every state after the head (the
  undone ones), adds the new state and moves the head to it. The app asks before a
  change drops states.
- Undo, Redo and a click on a state only move the head and write that state's text to
  master.yaml. They add nothing to the history.
- master.yaml edited outside the app no longer matches the head: the next change,
  undo or move first keeps it as a state of its own ("Changed outside the app"),
  which counts as a command (it drops the undone states too).

Only the oldest states beyond the limit and the undone states a new command replaces
are ever deleted. Snapshots written by older versions of the app (each the version
*before* a change, with undo/redo/restore sidecars) are converted once, in place.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

import yaml

from .schema import TIERS

_Loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_STAMP = re.compile(r"^master-(\d{8}-\d{6})-(\d+)$")
STAMP_RE = re.compile(r"\d{8}-\d{6}-\d+")
HEAD = "head.json"
FORMAT = 2
START = "Start"
OUTSIDE = "Changed outside the app"
# list key (its last path part) -> what one item of it is called
_KINDS = {"summaries": "summary", "bullets": "bullet", "jobs": "job", "projects": "project",
          "education": "education", "headline_alts": "headline version",
          "description_alts": "description version", **{t: "skill line" for t in TIERS}}


# ------------------------------------------------------------------ snapshots

def snapshots(history: Path) -> list[Path]:
    """The history's states, oldest first."""
    history = Path(history)
    return sorted(history.glob("master-*.yaml")) if history.exists() else []


def stamp_of(path: Path) -> str:
    return Path(path).stem[len("master-"):]


def snapshot_time(stamp: str) -> str:
    """'20261118-201748-...' -> '2026-11-18 20:17:48' (local time, as written)."""
    m = _STAMP.match("master-" + stamp)
    if not m:
        return stamp
    return time.strftime("%Y-%m-%d %H:%M:%S", time.strptime(m.group(1), "%Y%m%d-%H%M%S"))


def _new_stamp(after: Optional[str] = None) -> str:
    """A stamp that sorts after `after` (file names keep the states in order)."""
    stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{time.time_ns():020d}"
    if after and stamp <= after:
        head, _, ns = after.rpartition("-")
        stamp = f"{head}-{int(ns) + 1:020d}"
    return stamp


def _atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


@lru_cache(maxsize=1024)
def _meta_cached(path: str, mtime: int, size: int) -> dict:
    try:
        meta = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def _read_json(path: Path) -> dict:
    try:
        st = path.stat()
    except OSError:
        return {}
    return _meta_cached(str(path), st.st_mtime_ns, st.st_size)


def _summary(command: str, changes: list[dict]) -> str:
    if command == START:
        return "master.yaml before the first change"
    if not changes:
        return "Saved, nothing changed"
    return changes[0]["label"] + (f" and {len(changes) - 1} more" if len(changes) > 1 else "")


class History:
    """The states of one master.yaml and where its head is (see the module doc)."""

    def __init__(self, folder: Path, master: Path):
        self.folder = Path(folder)
        self.master = Path(master)

    # -------------------------------------------------------------- reading

    def _snap(self, stamp: str) -> Path:
        return self.folder / f"master-{stamp}.yaml"

    def stamps(self) -> list[str]:
        """Every state, oldest first."""
        self._migrate()
        return [stamp_of(p) for p in snapshots(self.folder)]

    def head(self, stamps: Optional[list[str]] = None) -> Optional[str]:
        stamps = self.stamps() if stamps is None else stamps
        try:  # not cached: it is rewritten on every move, always with the same size
            h = str(json.loads((self.folder / HEAD).read_text(encoding="utf-8")).get("head") or "")
        except (OSError, ValueError, AttributeError):
            h = ""
        return h if h in stamps else (stamps[-1] if stamps else None)

    def meta(self, stamp: str) -> dict:
        m = _read_json(self._snap(stamp).with_suffix(".json"))
        return {"command": str(m.get("command") or "Edit"), "changes": list(m.get("changes") or [])}

    def outside(self, head: Optional[str] = None) -> bool:
        """master.yaml differs from the head state (it was edited outside the app)."""
        head = self.head() if head is None else head
        if head is None or not self.master.exists():
            return False
        try:
            return self.master.read_bytes() != self._snap(head).read_bytes()
        except OSError:
            return True

    def state(self) -> dict[str, Any]:
        """{"undo": steps Undo can take, "redo": steps Redo can take, "future": undone
        states a new command would drop, "outside": master.yaml edited outside the app}."""
        stamps = self.stamps()
        head = self.head(stamps)
        if head is None:
            return {"undo": 0, "redo": 0, "future": 0, "outside": False}
        i = stamps.index(head)
        future = len(stamps) - i - 1
        out = self.outside(head)
        # with an outside edit pending, Undo first keeps it (one more step back) and
        # nothing is left to redo
        return {"undo": i + (1 if out else 0), "redo": 0 if out else future, "future": future, "outside": out}

    def erases(self, move: bool) -> int:
        """How many undone states an operation would drop: a command always drops them; a
        move (undo, redo, a click on a state) only when an outside edit must be kept first."""
        st = self.state()
        return st["future"] if (not move or st["outside"]) else 0

    def future_titles(self) -> list[str]:
        stamps = self.stamps()
        head = self.head(stamps)
        if head is None:
            return []
        out = []
        for s in stamps[stamps.index(head) + 1:]:
            m = self.meta(s)
            out.append(f"{m['command']}: {_summary(m['command'], m['changes'])}")
        return out

    def text(self, stamp: str) -> str:
        return self._snap(stamp).read_text(encoding="utf-8")

    # -------------------------------------------------------------- writing

    def _add(self, data: bytes, command: str, prev: Optional[str], after: Optional[str]) -> str:
        """Store a state after `after` (its changes compared with state `prev`)."""
        self.folder.mkdir(parents=True, exist_ok=True)
        stamp = _new_stamp(after)
        snap = self._snap(stamp)
        _atomic(snap, data)
        changes = compare_files(self._snap(prev), snap) if prev else []
        _atomic(snap.with_suffix(".json"), json.dumps({"command": command, "changes": changes},
                                                      ensure_ascii=False).encode("utf-8"))
        return stamp

    def _drop(self, stamp: str) -> None:
        self._snap(stamp).unlink(missing_ok=True)
        self._snap(stamp).with_suffix(".json").unlink(missing_ok=True)

    def _set_head(self, stamp: str) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        _atomic(self.folder / HEAD, json.dumps({"format": FORMAT, "head": stamp}).encode("utf-8"))

    def _write_master(self, data: bytes) -> None:
        self.master.parent.mkdir(parents=True, exist_ok=True)
        _atomic(self.master, data)

    def sync(self) -> Optional[str]:
        """Make sure master.yaml as it is now is a state, and return the head. An empty
        history starts with the current file ("Start"); an outside edit becomes a state
        after the head, dropping the undone ones."""
        stamps = self.stamps()
        head = self.head(stamps)
        if not self.master.exists():
            return head
        if head is None:
            head = self._add(self.master.read_bytes(), START, None, None)
            self._set_head(head)
        elif self.outside(head):
            for s in stamps[stamps.index(head) + 1:]:
                self._drop(s)
            head = self._add(self.master.read_bytes(), OUTSIDE, head, stamps[-1])
            self._set_head(head)
        return head

    def commit(self, text: str, command: str, keep: int) -> str:
        """A command: drop the undone states, store `text` as the new head and write it
        to master.yaml. Only the oldest states beyond `keep` are pruned."""
        head = self.sync()
        stamps = self.stamps()
        if head is not None:
            for s in stamps[stamps.index(head) + 1:]:
                self._drop(s)
        new = self._add(text.encode("utf-8"), command, head, head)
        self._write_master(text.encode("utf-8"))
        self._set_head(new)
        stamps = self.stamps()
        while len(stamps) > max(keep, 1) and stamps[0] != new:
            self._drop(stamps.pop(0))
        return new

    def move(self, stamp: str) -> None:
        """Make state `stamp` the head and master.yaml its text. Adds no state."""
        self._write_master(self._snap(stamp).read_bytes())
        self._set_head(stamp)

    def neighbour(self, step: int) -> Optional[str]:
        """The state `step` places from the head (-1: Undo's target, +1: Redo's)."""
        stamps = self.stamps()
        head = self.head(stamps)
        if head is None:
            return None
        i = stamps.index(head) + step
        return stamps[i] if 0 <= i < len(stamps) else None

    # -------------------------------------------------------------- old format

    def _migrate(self) -> None:
        """Convert snapshots of the old format (each the version before a change, the
        newest version only in master.yaml) into states, once."""
        if (self.folder / HEAD).exists():
            return
        snaps = snapshots(self.folder)
        if not snaps:
            return
        old = [_read_json(p.with_suffix(".json")) for p in snaps]
        if any("command" in m for m in old):  # already states; only head.json was lost
            self._set_head(stamp_of(snaps[-1]))
            return
        names = {"undo": "Undo (old history)", "redo": "Redo (old history)", "restore": "Restore (old history)"}
        commands = ["Oldest kept version"] + [names.get(str(m.get("action")), "Edit") for m in old]
        paths = list(snaps)
        if self.master.exists():
            stamp = _new_stamp(stamp_of(snaps[-1]))
            shutil.copy2(self.master, self._snap(stamp))
            paths.append(self._snap(stamp))
        prev = None
        for p, command in zip(paths, commands):
            changes = compare_files(prev, p) if prev else []
            _atomic(p.with_suffix(".json"), json.dumps({"command": command, "changes": changes},
                                                       ensure_ascii=False).encode("utf-8"))
            prev = p
        self._set_head(stamp_of(paths[-1]))


# ------------------------------------------------------------------ comparing

@lru_cache(maxsize=512)
def _parse_cached(path: str, mtime: int, size: int) -> Any:
    return yaml.load(Path(path).read_text(encoding="utf-8"), Loader=_Loader)


def _parse(path: Path) -> Any:
    st = Path(path).stat()
    return _parse_cached(str(path), st.st_mtime_ns, st.st_size)


def _is_id_list(v: Any) -> bool:
    return isinstance(v, list) and bool(v) and all(isinstance(x, dict) and "id" in x for x in v)


def _flatten(doc: Any) -> tuple[dict[str, dict], dict[tuple[Optional[str], str], list[str]]]:
    """Items by id ({kind, parent, fields}) and the order of every list of items.
    Top-level sections without ids (profile, languages, limits...) are items named
    after their key. A field is a dotted path inside its item (e.g. "title.en")."""
    items: dict[str, dict] = {}
    orders: dict[tuple[Optional[str], str], list[str]] = {}

    def walk(node: dict, owner: str, prefix: str) -> None:
        fields = items[owner]["fields"]
        for k, v in node.items():
            path = f"{prefix}{k}"
            if _is_id_list(v):
                add_list(v, owner, path)
            elif isinstance(v, dict):
                walk(v, owner, path + ".")
            elif k != "id":
                fields[path] = v

    def add_list(seq: list, owner: Optional[str], path: str) -> None:
        orders[(owner, path)] = [str(x["id"]) for x in seq]
        kind = _KINDS.get(path.rsplit(".", 1)[-1], path)
        for x in seq:
            iid = str(x["id"])
            items[iid] = {"kind": kind, "parent": owner, "list": path, "fields": {}}
            walk(x, iid, "")

    for k, v in (doc or {}).items() if isinstance(doc, dict) else ():
        if _is_id_list(v):
            add_list(v, None, k)
        elif isinstance(v, dict):
            items[k] = {"kind": "section", "parent": None, "list": None, "fields": {}}
            walk(v, k, "")
        else:
            items.setdefault("(top)", {"kind": "section", "parent": None, "list": None, "fields": {}})
            items["(top)"]["fields"][k] = v
    return items, orders


def _show(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    return json.dumps(v, ensure_ascii=False, default=str)


def _preview(item: dict, lang: str) -> str:
    f = item["fields"]
    for key in (lang, "name", "company", f"title.{lang}", f"degree.{lang}", "institution"):
        if isinstance(f.get(key), str) and f[key].strip():
            return f[key]
    return next((v for v in f.values() if isinstance(v, str) and v.strip()), "")


def _primary(doc: Any) -> str:
    langs = doc.get("languages") if isinstance(doc, dict) else None
    return str((langs or {}).get("primary") or "en")


def compare(old: Any, new: Any) -> list[dict]:
    """What changed from one master document to another, item by item.

    Each change: {"type": added|removed|changed|reordered, "id", "kind", "parent",
    "label", ...}; "changed" has "fields": [{"field", "old", "new"}], added/removed
    have "text" (the item's main text), reordered has "list" and "old"/"new" orders.
    """
    a_items, a_orders = _flatten(old)
    b_items, b_orders = _flatten(new)
    lang = _primary(new)
    out: list[dict] = []

    def where(item: dict) -> str:
        return f" in {item['parent']}" if item.get("parent") else ""

    ids = list(a_items) + [i for i in b_items if i not in a_items]
    for iid in ids:
        a, b = a_items.get(iid), b_items.get(iid)
        if a is None:
            out.append({"type": "added", "id": iid, "kind": b["kind"], "parent": b["parent"],
                        "text": _preview(b, lang), "label": f"Added {b['kind']} {iid}{where(b)}"})
        elif b is None:
            out.append({"type": "removed", "id": iid, "kind": a["kind"], "parent": a["parent"],
                        "text": _preview(a, lang), "label": f"Deleted {a['kind']} {iid}{where(a)}"})
        else:
            keys = list(a["fields"]) + [k for k in b["fields"] if k not in a["fields"]]
            fields = [{"field": k, "old": _show(a["fields"].get(k)), "new": _show(b["fields"].get(k))}
                      for k in keys if a["fields"].get(k) != b["fields"].get(k)]
            moved = a["parent"] != b["parent"]
            if fields or moved:
                what = ", ".join(f["field"] for f in fields)
                label = f"Changed {b['kind']} {iid}" + (f" ({what})" if what else "")
                if moved:
                    label = f"Moved {b['kind']} {iid} from {a['parent'] or 'the top'} to {b['parent'] or 'the top'}" + \
                            (f"; changed {what}" if what else "")
                out.append({"type": "changed", "id": iid, "kind": b["kind"], "parent": b["parent"],
                            "fields": fields, "moved_from": a["parent"] if moved else None, "label": label})
    for key, old_order in a_orders.items():
        new_order = b_orders.get(key)
        if not new_order:
            continue
        common = set(old_order) & set(new_order)
        a_seq = [i for i in old_order if i in common]
        b_seq = [i for i in new_order if i in common]
        if a_seq != b_seq:
            owner, path = key
            kind = _KINDS.get(path.rsplit(".", 1)[-1], path)
            plural = path.rsplit(".", 1)[-1].replace("_", " ")
            out.append({"type": "reordered", "id": owner or path, "kind": kind, "parent": owner, "list": path,
                        "old": a_seq, "new": b_seq,
                        "label": f"Reordered {plural}" + (f" in {owner}" if owner else "")})
    return out


def compare_files(old: Path, new: Path) -> list[dict]:
    try:
        return compare(_parse(old), _parse(new))
    except (OSError, yaml.YAMLError) as e:
        return [{"type": "error", "id": "", "kind": "", "parent": None, "label": f"can't compare: {e}"}]


# ------------------------------------------------------------------ the listing

def list_history(master: Path, history: Path) -> dict[str, Any]:
    """Every state, oldest first, each with the command that made it, a one-line summary
    of what it changed and where it is: "past", "head" or "future" (undone)."""
    h = History(history, master)
    stamps = h.stamps()
    head = h.head(stamps)
    st = h.state()
    hi = stamps.index(head) if head else -1
    rows = []
    for i, s in enumerate(stamps):
        m = h.meta(s)
        rows.append({"stamp": s, "time": snapshot_time(s), "command": m["command"],
                     "title": _summary(m["command"], m["changes"]), "n": len(m["changes"]),
                     "pos": "head" if i == hi else "past" if i < hi else "future"})
    return {"rows": rows, "total": len(stamps), "head": head, **st, "folder": str(history)}


def history_detail(master: Path, history: Path, stamp: str) -> dict[str, Any]:
    """What one state changed compared with the state before it."""
    h = History(history, master)
    if not STAMP_RE.fullmatch(str(stamp)) or not h._snap(stamp).exists():
        return {"ok": False, "errors": [f"version {stamp} is no longer in the history"]}
    m = h.meta(stamp)
    return {"ok": True, "stamp": stamp, "time": snapshot_time(stamp), "command": m["command"],
            "title": _summary(m["command"], m["changes"]), "changes": m["changes"]}
