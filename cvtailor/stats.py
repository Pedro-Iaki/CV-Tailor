"""Callback-rate computation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from .db import age_days

LOW_SAMPLE = 10


class Group(object):
    def __init__(self, key, n=0, screen=0, interview=0):
        self.key = key
        self.n = n
        self.screen = screen
        self.interview = interview

    def __repr__(self):
        return "Group(key={!r}, n={}, screen={}, interview={})".format(self.key, self.n, self.screen, self.interview)

    @property
    def screen_rate(self) -> float:
        return self.screen / self.n if self.n else 0.0

    @property
    def interview_rate(self) -> float:
        return self.interview / self.n if self.n else 0.0

    @property
    def low_sample(self) -> bool:
        return self.n < LOW_SAMPLE

    def add(self, row: Dict[str, Any]) -> None:
        self.n += 1
        if row["furthest_stage"] >= 1:
            self.screen += 1
        if row["furthest_stage"] >= 2:
            self.interview += 1


class Stats(object):
    def __init__(self, overall, by_variant=None, by_lang=None, by_route=None, pending=0, discarded=0):
        self.overall = overall
        self.by_variant = by_variant or []
        self.by_lang = by_lang or []
        self.by_route = by_route or []
        self.pending = pending
        self.discarded = discarded


def is_pending(row: dict[str, Any], min_age: int, now: Optional[datetime] = None) -> bool:
    return row["status"] == "applied" and age_days(row["created_at"], now) < min_age


def counted(rows: list[dict[str, Any]], min_age: int, now: Optional[datetime] = None) -> tuple[list[dict], int, int]:
    out, pending, discarded = [], 0, 0
    for r in rows:
        if r["status"] == "discarded":
            discarded += 1
        elif is_pending(r, min_age, now):
            pending += 1
        else:
            out.append(r)
    return out, pending, discarded


def _group(rows: List[dict], keyfn: Callable[[dict], str]) -> List[Group]:
    groups: Dict[str, Group] = {}
    for r in rows:
        k = keyfn(r)
        groups.setdefault(k, Group(k)).add(r)
    return sorted(groups.values(), key=lambda g: (-g.n, g.key))


def compute_stats(rows: list[dict[str, Any]], min_age: int = 14, now: Optional[datetime] = None) -> Stats:
    rows, pending, discarded = counted(rows, min_age, now)
    overall = Group("overall")
    for r in rows:
        overall.add(r)
    return Stats(
        overall=overall,
        by_variant=_group(rows, lambda r: r.get("variant_name") or "(one-off)"),
        by_lang=_group(rows, lambda r: r["lang"]),
        by_route=_group(rows, lambda r: r["route"]),
        pending=pending,
        discarded=discarded,
    )


@dataclass
class VariantUsage:
    applications: int  # rows that used the variant, excluding discarded
    screen_plus: int   # counted rows that reached screen or further
    n: int             # counted rows (not discarded, not pending)


def variant_usage(rows: list[dict[str, Any]], name: str, min_age: int = 14,
                  now: Optional[datetime] = None) -> VariantUsage:
    mine = [r for r in rows if r["variant_name"] == name]
    done, _, _ = counted(mine, min_age, now)
    return VariantUsage(
        applications=sum(1 for r in mine if r["status"] != "discarded"),
        screen_plus=sum(1 for r in done if r["furthest_stage"] >= 1),
        n=len(done),
    )


def fmt_rate(count: int, n: int) -> str:
    if not n:
        return "-"
    return "{:.0f}% ({}/{})".format(100 * count / n, count, n)
