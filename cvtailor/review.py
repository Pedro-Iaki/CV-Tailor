"""Master reviewer: checks the whole master.yaml against the rules in review_rules.yaml.

It only reports. Nothing here edits the master or writes CV text: a finding names
an item, a rule and why, and the user fixes it (or not) through the normal edit form.

Two tiers:
- code: deterministic checks (CODE_CHECKS), instant and offline.
- llm: judgement rules asked one item at a time with a schema whose keys are the
  rule ids. A finding whose quote is not in the item's text is dropped (like the PDF
  import, nothing the model says about the text is kept unless the text backs it).
  Answers are cached by (model, rule questions, item text), so a second review only
  asks about items that changed.

Dismissed findings ("won't fix") are stored by a key that includes the texts the
finding is about, so a dismissal stops applying once those texts change.

The user may turn rules off or change their severity in Data/review_rules.yaml:

    disabled: [buzzword, end-punctuation]
    severity: {skill-unproven: low}
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

import yaml

from .master import _iter_skill_categories, alt_conflicts, is_placeholder, missing_texts, placeholder_texts
from .langs import LANGUAGES
from .schema import Master, text_of

RULES_PATH = Path(__file__).with_name("review_rules.yaml")
SEVERITIES = ("high", "medium", "low", "info")
SCOPES = ("summary", "headline", "description", "bullet", "entry", "skill", "master")
OWNERS = ("job", "project", "education")


class RulesError(Exception):
    def __init__(self, errors: list[str]):
        super().__init__("\n".join(errors))
        self.errors = errors


# ---------------------------------------------------------------- rules

@dataclass
class Rule:
    id: str
    title: str
    check: str  # code | llm
    scope: list[str]
    severity: str
    why: str
    owners: list[str] = field(default_factory=list)
    langs: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    params: dict[str, Any] = field(default_factory=dict)
    ask: str = ""
    quote: str = "optional"

    def applies(self, slot: "Slot") -> bool:
        if slot.kind not in self.scope:
            return False
        return not (self.owners and slot.kind in ("bullet", "description") and slot.owner not in self.owners)


@dataclass
class Rulebook:
    version: int
    rules: list[Rule]

    def get(self, rule_id: str) -> Optional[Rule]:
        return next((r for r in self.rules if r.id == rule_id), None)

    def of(self, check: str) -> list[Rule]:
        return [r for r in self.rules if r.check == check]


def load_rules(path: Path = RULES_PATH, overrides: Optional[Path] = None) -> Rulebook:
    """The rulebook, with the user's overrides (rules turned off, severities) applied.
    Every problem in either file is reported at once."""
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    errors: list[str] = []
    rules: list[Rule] = []
    seen: set[str] = set()
    for i, raw in enumerate(data.get("rules") or []):
        where = f"rule {raw.get('id') or i + 1}"
        try:
            r = Rule(**raw)
        except TypeError as e:
            errors.append(f"{where}: {e}")
            continue
        if r.id in seen:
            errors.append(f"{where}: duplicate id")
        seen.add(r.id)
        if r.check not in ("code", "llm"):
            errors.append(f"{where}: check must be code or llm")
        if r.check == "code" and r.id not in CODE_CHECKS:
            errors.append(f"{where}: no code check named '{r.id}'")
        if r.check == "llm" and not r.ask.strip():
            errors.append(f"{where}: an llm rule needs 'ask'")
        if r.quote not in ("optional", "required"):
            errors.append(f"{where}: quote must be optional or required")
        if r.severity not in SEVERITIES:
            errors.append(f"{where}: severity must be one of {', '.join(SEVERITIES)}")
        bad = [s for s in r.scope if s not in SCOPES] + [o for o in r.owners if o not in OWNERS]
        if bad or not r.scope:
            errors.append(f"{where}: unknown scope or owner {bad}" if bad else f"{where}: empty scope")
        rules.append(r)
    if overrides is not None and overrides.exists():
        ov = yaml.safe_load(overrides.read_text(encoding="utf-8")) or {}
        off = set(ov.get("disabled") or [])
        sev = ov.get("severity") or {}
        unknown = sorted((off | set(sev)) - seen)
        if unknown:
            errors.append(f"{overrides.name}: unknown rule id(s): {', '.join(unknown)}")
        for rid, s in sev.items():
            if s not in SEVERITIES:
                errors.append(f"{overrides.name}: severity of {rid} must be one of {', '.join(SEVERITIES)}")
        if not errors:
            rules = [r for r in rules if r.id not in off]
            for r in rules:
                r.severity = sev.get(r.id, r.severity)
    if errors:
        raise RulesError(errors)
    return Rulebook(int(data.get("version") or 1), rules)


# ---------------------------------------------------------------- what gets checked

@dataclass
class Slot:
    """One reviewable text of the master: an item's texts by language, and where it sits."""
    id: str            # the item's id, or its entry's for an entry's own texts
    kind: str          # summary | headline | description | bullet | entry | skill
    what: str          # "bullet cur-01", "job job-acme title"...
    texts: dict[str, str]
    shared: bool = False   # one string used in every language (company names, links...)
    owner: Optional[str] = None     # bullets and descriptions: job | project | education
    owner_id: Optional[str] = None
    tags: Optional[list[str]] = None  # None: this kind of text has no tags
    alt_of: list[str] = field(default_factory=list)
    placeholder: bool = False  # still the sample's text: only the placeholder rule applies


def _texts(value: Any, langs: list[str]) -> tuple[dict[str, str], bool]:
    if value is None:
        return {}, False
    if isinstance(value, str):
        return {lang: value for lang in langs}, True
    return {lang: text_of(value, lang) for lang in langs if text_of(value, lang)}, False


def slots(m: Master) -> list[Slot]:
    langs = m.langs
    out: list[Slot] = []

    def add(id_: str, kind: str, what: str, value: Any, **kw: Any) -> None:
        texts, shared = _texts(value, langs)
        if texts:
            out.append(Slot(id_, kind, what, texts, shared,
                            placeholder=is_placeholder(texts.get(m.primary, "")), **kw))

    add("profile", "headline", "profile headline", m.profile.headline)
    for h in m.profile.headline_alts:
        add(h.id, "headline", f"headline {h.id}", h, tags=list(h.tags))
    for s in m.summaries:
        add(s.id, "summary", f"summary {s.id}", s, tags=list(s.tags), alt_of=list(s.alt_of))
        add(s.id, "headline", f"summary {s.id} headline", s.headline)
    for kind, entries in (("job", m.jobs), ("project", m.projects), ("education", m.education)):
        for o in entries:
            if kind == "job":
                add(o.id, "entry", f"job {o.id} title", o.title)
            elif kind == "project":
                add(o.id, "entry", f"project {o.id} name", o.name)
            else:
                add(o.id, "entry", f"education {o.id} degree", o.degree)
                add(o.id, "entry", f"education {o.id} institution", o.institution)
                add(o.id, "entry", f"education {o.id} note", o.note)
            if kind != "education":
                add(o.id, "description", f"{kind} {o.id} description", o.description,
                    owner=kind, owner_id=o.id)
                for d in o.description_alts:
                    add(d.id, "description", f"description {d.id}", d, owner=kind, owner_id=o.id,
                        tags=list(d.tags), alt_of=list(d.alt_of))
            for b in o.bullets:
                add(b.id, "bullet", f"bullet {b.id}", b, owner=kind, owner_id=o.id,
                    tags=list(b.tags), alt_of=list(b.alt_of))
    for _, c in _iter_skill_categories(m):
        add(c.id, "skill", f"skill line {c.id} name", c.category)
    return out


# ---------------------------------------------------------------- findings

@dataclass
class Finding:
    rule: str
    severity: str
    title: str
    item_id: str        # the item (or entry, or "master") the finding is about
    what: str
    message: str
    why: str = ""
    lang: Optional[str] = None
    quote: str = ""
    related: list[str] = field(default_factory=list)
    tier: str = "code"
    key: str = ""       # identifies this finding on these texts (dismissals)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _key(rule: str, item_id: str, *texts: str) -> str:
    h = hashlib.sha256(json.dumps([rule, item_id, *texts], ensure_ascii=False).encode("utf-8"))
    return h.hexdigest()[:20]


def _finding(rule: Rule, slot: Optional[Slot], message: str, *, lang: Optional[str] = None,
             quote: str = "", related: Iterable[str] = (), item_id: Optional[str] = None,
             what: Optional[str] = None, texts: Iterable[str] = (), tier: str = "code") -> Finding:
    item = item_id or (slot.id if slot else "master")
    basis = list(texts) or ([json.dumps(slot.texts, sort_keys=True, ensure_ascii=False)] if slot else [])
    return Finding(rule=rule.id, severity=rule.severity, title=rule.title, item_id=item,
                   what=what or (slot.what if slot else "master"), message=message, why=rule.why,
                   lang=lang, quote=quote, related=list(related), tier=tier,
                   key=_key(rule.id, item, message if not basis else "", *basis))


# ---------------------------------------------------------------- text helpers

_WORD_RE = re.compile(r"[\wÀ-ÿ][\wÀ-ÿ'’\-]*")
# A number not glued to letters before it (S3, P2P and EC2 are names), with an optional
# scale word: "38,000" and "38 mil" are the same number.
_NUM_RE = re.compile(r"(?<![A-Za-z\d.,])(\d+(?:[.,]\d+)*)(?:\s?(k|m|mm|b|bn|mil|thousand|mi|million|millions|milhão|milhões|"
                     r"bi|billion|billions|bilhão|bilhões)(?![\wÀ-ÿ]))?", re.IGNORECASE)
_SCALE = {"k": 1e3, "m": 1e6, "mm": 1e6, "b": 1e9, "bn": 1e9, "mil": 1e3, "thousand": 1e3, "mi": 1e6, "million": 1e6, "millions": 1e6, "milhão": 1e6,
          "milhões": 1e6, "bi": 1e9, "billion": 1e9, "billions": 1e9, "bilhão": 1e9, "bilhões": 1e9}
# Tool-like names: an inner capital (PySpark), all caps (AWS) or letters with digits (S3).
# A hyphen only joins a version (GPT-4o); "S3-based" gives S3.
_NAME_RE = re.compile(r"(?<![\w.])[A-Za-z][A-Za-z0-9+#]*(?:\.[A-Za-z0-9+#]+|-\d[A-Za-z0-9]*)*")
_STOP = set("""a an and are as at be by for from has have in into is it its of on or that the to
was were with via over under per using e o os as um uma uns umas de da do das dos em na no nas nos
por para com sem que se ao aos à às pelo pela pelos pelas mais menos como entre sobre""".split())
# Acronyms that are units, metrics or language-dependent, not tools.
_NOT_TOOLS = {"TB", "GB", "MB", "KB", "PB", "KPI", "KPIs", "SLA", "SLAs", "ROI", "USD", "BRL", "EUR",
              "PDF", "PDFs", "CV", "CVs", "OK", "ID", "IDs", "CEO", "CTO", "CFO", "HR", "RH", "IT", "TI",
              "AI", "IA", "ML", "NLP", "PLN", "BI", "UI", "UX", "QA", "PhD", "MSc", "BSc", "MBA",
              "B2B", "B2C", "SaaS", "TCC", "USP", "LLC", "LTDA", "ETL", "ELT", "API", "APIs",
              "MVP", "MVPs", "PoC", "PoCs", "R&D", "P&D", "H1", "H2", "Q1", "Q2", "Q3", "Q4",
              "DAG", "DAGs", "CNPJ", "CPF", "CEP", "RG", "PIX", "NF", "NFe", "LGPD", "GDPR", "US", "UK", "EU",
              "BR", "SP", "RJ", "NYC", "FAQ", "TODO", "README", "NDA", "CLI", "GUI", "VR", "AR", "JSON",
              "YAML", "CSV", "XML", "EN", "PT", "ES", "FR", "DE", "IT"}
# Acronyms that differ by language but mean the same.
_SAME = [{"AI", "IA"}, {"IT", "TI"}, {"HR", "RH"}, {"NLP", "PLN"}, {"R&D", "P&D"}]


def _starts_with(text: str, phrase: str) -> bool:
    return re.match(r"^\W*" + re.escape(phrase) + r"(?![\wÀ-ÿ])", text.strip(), re.IGNORECASE) is not None


def _contains(text: str, phrase: str) -> Optional[str]:
    m = re.search(r"(?<![\wÀ-ÿ])" + re.escape(phrase) + r"(?![\wÀ-ÿ])", text, re.IGNORECASE)
    return m.group(0) if m else None


def _num_value(digits: str, scale: str) -> str:
    """The value of "38,000", "38.000", "1,5" or "38" + "mil", as a canonical string.
    One separator followed by exactly three digits is a thousands separator."""
    seps = [c for c in digits if c in ".,"]
    if len(set(seps)) == 2:  # 1,234.5 or 1.234,5: the last one is the decimal point
        whole, _, frac = digits.rpartition(seps[-1])
        num = re.sub(r"[.,]", "", whole) + "." + frac
    elif len(seps) == 1 and not re.search(r"[.,]\d{3}$", digits):
        num = digits.replace(",", ".")
    else:
        num = re.sub(r"[.,]", "", digits)
    value = float(num) * _SCALE.get(scale.lower(), 1) if scale else float(num)
    return f"{value:g}"


def _numbers(text: str) -> dict[str, str]:
    """value -> how the text writes it."""
    out: dict[str, str] = {}
    for m in _NUM_RE.finditer(text):
        out.setdefault(_num_value(m.group(1), m.group(2) or ""), m.group(0))
    return out


_SLASHED_RE = re.compile(r"(?<![\w/])[A-Z]{2,}(?:/[A-Z]{2,})+(?![\w/])")  # CI/CD, A/B stays out


def _tool_names(text: str) -> set[str]:
    out = {n for n in _SLASHED_RE.findall(text) if not all(p.lower() in LANGUAGES for p in n.split("/"))}
    text = _SLASHED_RE.sub(" ", text)
    for tok in _NAME_RE.findall(text):
        core = tok.rstrip(".-")
        inner_cap = any(c.isupper() for c in core[1:])
        caps = len(core) >= 2 and core.isupper()
        digits = any(c.isdigit() for c in core) and any(c.isalpha() for c in core)
        if not (inner_cap or caps or digits):
            continue
        if re.fullmatch(r"[A-Z]{2,}s", core):  # APIs -> API
            core = core[:-1]
        out.add(core)
    return out


def _skill_names(m: Master, every: bool = False) -> set[str]:
    """Lowercased names of the skill items, split at brackets and commas ("Python
    (pandas, NumPy)" gives python, pandas, numpy). Only items written the same in every
    language (tool names, not translated concepts), and not spoken languages, unless
    `every`."""
    names: set[str] = set()
    for tier, c in _iter_skill_categories(m):
        if tier == "languages" and not every:
            continue
        for item in c.items:
            texts = {text_of(item, lang) for lang in m.langs} - {""}
            if len(texts) > 1 and not every:
                continue
            for t in texts:
                for part in re.split(r"[(),;]", t):
                    part = part.strip().lower()
                    if len(part) >= 2:
                        names.add(part)
    return names


def _has_word(low: str, word: str) -> bool:
    return re.search(r"(?<![\w])" + re.escape(word) + r"(?![\w])", low) is not None


def _names_in(text: str, skill_names: set[str]) -> set[str]:
    found = {n for n in _tool_names(text) if n not in _NOT_TOOLS}
    for s in skill_names:
        if len(s) >= 3 or s in ("r", "go", "c#", "c"):
            m = re.search(r"(?<![\w])" + re.escape(s) + r"(?![\w])", text, re.IGNORECASE)
            if m:
                found.add(m.group(0))  # as the item writes it ("Delta Lake")
    return found


def _mentions(text: str, name: str) -> bool:
    """Whether `text` names `name`: as a phrase, an equivalent acronym (AI/IA), or, for
    a name of several words, each of its words ("API da Anthropic" names "Anthropic API")."""
    low = text.lower()
    same = next((g for g in _SAME if name in g), {name})
    if any(_has_word(low, n.lower()) for n in same):
        return True
    if "/" in name and all(_has_word(low, part) for part in name.lower().split("/")):
        return True
    words = [w for w in re.findall(r"[\w+#]+", name.lower()) if len(w) >= 3]
    return len(words) > 1 and all(_has_word(low, w) for w in words)


def _dedupe(names: Iterable[str]) -> list[str]:
    """Sorted, one per name ignoring case, preferring the cased spelling (PySpark over pyspark)."""
    out: dict[str, str] = {}
    for n in sorted(names, key=lambda x: (x.lower(), x.islower())):
        out.setdefault(n.lower(), n)
    return sorted(out.values(), key=str.lower)


def _content_words(text: str) -> set[str]:
    return {w.lower() for w in _WORD_RE.findall(text) if len(w) >= 3 and w.lower() not in _STOP}


# ---------------------------------------------------------------- code checks

CheckFn = Callable[[Rule, Master, list[Slot]], list[Finding]]
CODE_CHECKS: dict[str, CheckFn] = {}


def code_check(rule_id: str) -> Callable[[CheckFn], CheckFn]:
    def deco(fn: CheckFn) -> CheckFn:
        CODE_CHECKS[rule_id] = fn
        return fn
    return deco


def _in_scope(rule: Rule, ss: list[Slot]) -> list[Slot]:
    return [s for s in ss if rule.applies(s) and not s.placeholder]


def _per_lang(rule: Rule, s: Slot, m: Master) -> Iterable[tuple[str, str]]:
    """(lang, text) to check: every language, but a shared string only once."""
    for lang in m.langs:
        if (not rule.langs or lang in rule.langs) and s.texts.get(lang):
            yield lang, s.texts[lang]
            if s.shared:
                return


@code_check("placeholder")
def _placeholder(rule: Rule, m: Master, ss: list[Slot]) -> list[Finding]:
    by_id: dict[str, list[str]] = {}
    for id_, what in placeholder_texts(m):
        by_id.setdefault(id_, []).append(what)
    return [_finding(rule, None, "Still the sample's text: " + ", ".join(whats) + ".", item_id=id_,
                     what=whats[0], texts=whats) for id_, whats in by_id.items()]


@code_check("missing-translation")
def _missing(rule: Rule, m: Master, ss: list[Slot]) -> list[Finding]:
    out = []
    for lang in m.langs[1:]:
        for id_, what in missing_texts(m, lang):
            out.append(_finding(rule, None, f"{what} has no {lang.upper()} text.", item_id=id_,
                                what=what, lang=lang, texts=[what, lang]))
    return out


def _phrase_check(rule: Rule, m: Master, ss: list[Slot], at_start: bool, label: str) -> list[Finding]:
    out = []
    for s in _in_scope(rule, ss):
        for lang, text in _per_lang(rule, s, m):
            phrases = sorted(rule.params.get(lang) or [], key=len, reverse=True)
            hits = []
            for p in phrases:
                if at_start:
                    if _starts_with(text, p):
                        hits.append(text.strip()[:len(p)])
                        break
                else:
                    found = _contains(text, p)
                    if found and not any(found.lower() in h.lower() for h in hits):
                        hits.append(found)
            if hits:
                out.append(_finding(rule, s, f"{label} {', '.join(repr(h) for h in hits)} ({lang.upper()}).",
                                    lang=lang, quote=hits[0], texts=[text]))
    return out


@code_check("weak-opener")
def _weak_opener(rule: Rule, m: Master, ss: list[Slot]) -> list[Finding]:
    return _phrase_check(rule, m, ss, at_start=True, label="Starts with")


@code_check("buzzword")
def _buzzword(rule: Rule, m: Master, ss: list[Slot]) -> list[Finding]:
    return _phrase_check(rule, m, ss, at_start=False, label="Uses")


@code_check("first-person")
def _first_person(rule: Rule, m: Master, ss: list[Slot]) -> list[Finding]:
    out = []
    for s in _in_scope(rule, ss):
        for lang, text in _per_lang(rule, s, m):
            words = set(rule.params.get(lang) or [])
            hits = [w for w in _WORD_RE.findall(text)
                    if (lang == "en" and w == "I") or (w.lower() in words and w.lower() != "i" and not w.isupper())]
            if hits:
                out.append(_finding(rule, s, f"Uses {', '.join(repr(h) for h in dict.fromkeys(hits))} ({lang.upper()}).",
                                    lang=lang, quote=hits[0], texts=[text]))
    return out


@code_check("gerund-opener")
def _gerund(rule: Rule, m: Master, ss: list[Slot]) -> list[Finding]:
    out = []
    for s in _in_scope(rule, ss):
        for lang, text in _per_lang(rule, s, m):
            p = rule.params.get(lang)
            words = _WORD_RE.findall(text)
            if not p or not words:
                continue
            w = words[0].lower()
            if w.endswith(p["suffix"]) and len(w) > len(p["suffix"]) + 2 and w not in (p.get("except") or []):
                out.append(_finding(rule, s, f"Starts with {words[0]!r} ({lang.upper()}).", lang=lang,
                                    quote=words[0], texts=[text]))
    return out


@code_check("repeated-opener")
def _repeated(rule: Rule, m: Master, ss: list[Slot]) -> list[Finding]:
    conflicts = alt_conflicts(m)
    lang = m.primary
    by_owner: dict[str, list[Slot]] = {}
    for s in _in_scope(rule, ss):
        if s.texts.get(lang):
            by_owner.setdefault(s.owner_id or "", []).append(s)
    out = []
    for group in by_owner.values():
        by_word: dict[str, list[Slot]] = {}
        for s in group:
            words = _WORD_RE.findall(s.texts[lang])
            if words:
                by_word.setdefault(words[0].lower(), []).append(s)
        for word, same in by_word.items():
            # versions of one bullet never show together, so they don't count
            kept: list[Slot] = []
            for s in same:
                if not any(k.id in conflicts.get(s.id, set()) for k in kept):
                    kept.append(s)
            if len(kept) >= 3 or (len(kept) == 2 and len(group) <= 4):
                first = _WORD_RE.findall(kept[0].texts[lang])[0]
                for s in kept[1:]:
                    out.append(_finding(rule, s, f"Starts with {first!r} like {', '.join(k.id for k in kept if k is not s)}.",
                                        lang=lang, quote=first, related=[k.id for k in kept if k is not s],
                                        texts=[k.texts[lang] for k in kept]))
    return out


def _length_check(rule: Rule, m: Master, ss: list[Slot]) -> list[Finding]:
    lo, hi = rule.params.get("min_chars", 0), rule.params.get("max_chars", 10 ** 6)
    out = []
    for s in _in_scope(rule, ss):
        text = s.texts.get(m.primary, "")
        n = len(text.strip())
        if not n:
            continue
        if n > hi:
            out.append(_finding(rule, s, f"{n} characters (over {hi}).", lang=m.primary, texts=[text]))
        elif n < lo:
            out.append(_finding(rule, s, f"{n} characters (under {lo}).", lang=m.primary, texts=[text]))
    return out


CODE_CHECKS["bullet-length"] = _length_check
CODE_CHECKS["summary-length"] = _length_check


@code_check("no-number-in-entry")
def _no_number(rule: Rule, m: Master, ss: list[Slot]) -> list[Finding]:
    by_owner: dict[str, list[Slot]] = {}
    for s in _in_scope(rule, ss):
        by_owner.setdefault(s.owner_id or "", []).append(s)
    out = []
    for owner_id, group in by_owner.items():
        if len(group) >= 2 and not any(re.search(r"\d", s.texts.get(m.primary, "")) for s in group):
            out.append(_finding(rule, None, f"None of its {len(group)} bullets has a number.",
                                item_id=owner_id, what=f"job {owner_id}",
                                texts=[s.texts.get(m.primary, "") for s in group]))
    return out


@code_check("end-punctuation")
def _end_punct(rule: Rule, m: Master, ss: list[Slot]) -> list[Finding]:
    lang = m.primary
    items = [(s, s.texts[lang].rstrip()) for s in _in_scope(rule, ss) if s.texts.get(lang, "").strip()]
    if len(items) < 4:
        return []
    with_dot = [(s, t) for s, t in items if t.endswith(".")]
    without = [(s, t) for s, t in items if not t.endswith(".")]
    minority, style = (with_dot, "ends with a period") if len(with_dot) < len(without) else (without, "has no final period")
    if not minority or len(minority) * 3 > len(items):  # no clear house style
        return []
    return [_finding(rule, s, f"It {style}; most bullets don't." if style.startswith("ends") else
                     f"It {style}; most bullets end with one.", lang=lang, texts=[t]) for s, t in minority]


@code_check("typography")
def _typography(rule: Rule, m: Master, ss: list[Slot]) -> list[Finding]:
    out = []
    for s in _in_scope(rule, ss):
        for lang, text in _per_lang(rule, s, m):
            problems = []
            if re.search(r"\S  +\S", text):
                problems.append("a double space")
            space_punct = r" [,.](?=\s|$)" if lang == "fr" else r" [,.;:!?](?=\s|$)"
            mm = re.search(space_punct, text)
            if mm:
                problems.append(f"a space before {mm.group(0).strip()!r}")
            for o, c in ("()", "[]"):
                if text.count(o) != text.count(c):
                    problems.append(f"unbalanced {o}{c}")
            if text.count('"') % 2:
                problems.append('an unclosed "')
            if problems:
                out.append(_finding(rule, s, f"Has {', '.join(problems)} ({lang.upper()}).", lang=lang, texts=[text]))
    return out


def _translated(rule: Rule, m: Master, ss: list[Slot]) -> Iterable[tuple[Slot, str, str, str, str]]:
    """(slot, primary lang, its text, other lang, its text) for every translated text."""
    p = m.primary
    for s in _in_scope(rule, ss):
        if s.shared or not s.texts.get(p):
            continue
        for lang in m.langs[1:]:
            if s.texts.get(lang):
                yield s, p, s.texts[p], lang, s.texts[lang]


@code_check("translation-numbers")
def _tr_numbers(rule: Rule, m: Master, ss: list[Slot]) -> list[Finding]:
    out = []
    for s, p, a, lang, b in _translated(rule, m, ss):
        na, nb = _numbers(a), _numbers(b)
        if set(na) != set(nb):
            only_a = [raw for v, raw in na.items() if v not in nb]
            only_b = [raw for v, raw in nb.items() if v not in na]
            parts = ([f"only {p.upper()} has {', '.join(only_a)}"] if only_a else []) + \
                    ([f"only {lang.upper()} has {', '.join(only_b)}"] if only_b else [])
            out.append(_finding(rule, s, "; ".join(parts).capitalize() + ".", lang=lang, texts=[a, b]))
    return out


@code_check("translation-names")
def _tr_names(rule: Rule, m: Master, ss: list[Slot]) -> list[Finding]:
    skill_names = _skill_names(m)
    out = []
    for s, p, a, lang, b in _translated(rule, m, ss):
        only_a = _dedupe(n for n in _names_in(a, skill_names) if not _mentions(b, n))
        only_b = _dedupe(n for n in _names_in(b, skill_names) if not _mentions(a, n))
        if only_a or only_b:
            parts = ([f"only {p.upper()} names {', '.join(only_a)}"] if only_a else []) + \
                    ([f"only {lang.upper()} names {', '.join(only_b)}"] if only_b else [])
            out.append(_finding(rule, s, "; ".join(parts).capitalize() + ".", lang=lang, texts=[a, b]))
    return out


@code_check("translation-length")
def _tr_length(rule: Rule, m: Master, ss: list[Slot]) -> list[Finding]:
    lo, hi, floor = rule.params.get("min_ratio", 0.65), rule.params.get("max_ratio", 1.6), rule.params.get("min_chars", 60)
    out = []
    for s, p, a, lang, b in _translated(rule, m, ss):
        if len(a) < floor:
            continue
        r = len(b) / len(a)
        if r < lo or r > hi:
            out.append(_finding(rule, s, f"The {lang.upper()} text is {r:.0%} the length of the {p.upper()} one.",
                                lang=lang, texts=[a, b]))
    return out


# TODO: embedding pass for paraphrases the word overlap misses
@code_check("near-duplicate")
def _near_dup(rule: Rule, m: Master, ss: list[Slot]) -> list[Finding]:
    lang = m.primary
    conflicts = alt_conflicts(m)
    items = [s for s in _in_scope(rule, ss) if s.texts.get(lang) and s.kind == "bullet"]
    words = [_content_words(s.texts[lang]) for s in items]
    lim = rule.params.get("min_similarity", 0.6)
    out = []
    for i, a in enumerate(items):
        for j in range(i + 1, len(items)):
            b = items[j]
            if b.id in conflicts.get(a.id, set()) or a.kind != b.kind:
                continue
            wa, wb = words[i], words[j]
            if not wa or not wb:
                continue
            sim = len(wa & wb) / len(wa | wb)
            if sim >= lim:
                out.append(_finding(rule, b, f"{sim:.0%} of its words are shared with {a.id}.", related=[a.id],
                                    lang=lang, texts=[a.texts[lang], b.texts[lang]]))
    return out


@code_check("skill-unlisted")
def _skill_unlisted(rule: Rule, m: Master, ss: list[Slot]) -> list[Finding]:
    lang = m.primary
    listed = " | ".join(sorted(_skill_names(m, every=True)))
    where: dict[str, list[str]] = {}
    for s in ss:
        if s.kind in ("bullet", "summary", "description") and s.texts.get(lang) and not s.placeholder:
            for n in _tool_names(s.texts[lang]):
                if n in _NOT_TOOLS or n.lower() in _NOT_TOOLS:
                    continue
                if not re.search(r"(?<![\w])" + re.escape(n.lower()) + r"(?![\w])", listed):
                    where.setdefault(n, [])
                    if s.id not in where[n]:
                        where[n].append(s.id)
    if not where:
        return []
    names = sorted(where, key=lambda n: (-len(where[n]), n.lower()))
    msg = "Named in your items but in no skill line: " + "; ".join(
        f"{n} ({', '.join(where[n][:3])}{'...' if len(where[n]) > 3 else ''})" for n in names) + "."
    return [_finding(rule, None, msg, item_id="master", what="skills", related=sorted({i for v in where.values() for i in v}),
                     texts=names)]


@code_check("skill-unproven")
def _skill_unproven(rule: Rule, m: Master, ss: list[Slot]) -> list[Finding]:
    shown = [s for s in ss if s.kind in ("bullet", "summary", "description") and not s.placeholder]
    evidence = " \n ".join(t for s in shown for t in s.texts.values())
    tags = {t for s in shown for t in (s.tags or [])}
    # a skill is shown by any name the master's tag aliases give it ("Apache Spark" by "spark")
    groups = [{t.lower(), *(a.lower() for a in al)} for t, al in m.tag_aliases.items()]
    out = []
    for c in m.skills.hands_on:
        missing = []
        for item in c.items:
            name = re.split(r"\s*\(", text_of(item, m.primary))[0].strip()
            keys = {text_of(item, lang).split("(")[0].strip().lower() for lang in m.langs} - {""}
            keys |= {k for g in groups if keys & g for k in g}
            keys |= {k.removeprefix("apache ") for k in keys}
            if name and not any(_mentions(evidence, k) or k.replace(" ", "-") in tags for k in keys):
                missing.append(name)
        if missing:
            out.append(_finding(rule, None, "No bullet, summary or description mentions: " + ", ".join(missing) + ".",
                                item_id=c.id, what=f"skill line {c.id}", texts=missing))
    return out


# ---------------------------------------------------------------- the LLM tier

LLM_SYSTEM_PROMPT = """\
You review one item of a candidate's master resume against a few rules. You only
judge: never rewrite the text, never suggest new wording, never add facts.

For each rule, answer:
- reason: one short sentence on why it passes or fails.
- quote: when it fails, the exact words of the item's text (below ITEM, not its
  heading) the problem is in, copied character for character: a few words, not the
  whole item. Empty when it passes, or when the problem is something missing.
- verdict: "pass" or "fail".

Be fair. Fail a rule only when the problem is clear to a recruiter reading the item;
when in doubt, pass. Judge the item as it is written, in its own language.
"""


def _llm_schema(rule_ids: list[str]) -> dict[str, Any]:
    one = {"type": "object", "additionalProperties": False, "required": ["reason", "quote", "verdict"],
           "properties": {"reason": {"type": "string"}, "quote": {"type": "string"},
                          "verdict": {"type": "string", "enum": ["pass", "fail"]}}}
    return {"type": "object", "additionalProperties": False, "required": list(rule_ids),
            "properties": {rid: one for rid in rule_ids}}


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("’", "'").replace("“", '"').replace("”", '"')).strip().casefold()


def quote_ok(quote: str, text: str) -> bool:
    q = _norm(quote).strip(' ."\'…').removesuffix("...")
    return bool(q) and q in _norm(text)


def _context(m: Master, s: Slot) -> str:
    kinds = {"summary": "the summary at the top of the CV", "description": "the context line above an entry's bullets",
             "bullet": "a bullet"}
    where = kinds.get(s.kind, s.kind)
    if s.owner_id:
        o = next((x for x in [*m.jobs, *m.projects, *m.education] if x.id == s.owner_id), None)
        if o is not None:
            name = (text_of(o.title, m.primary) + (f" at {o.company}" if o.company else "")) if s.owner == "job" \
                else text_of(getattr(o, "name", None) or getattr(o, "degree", None), m.primary)
            where += f" of the {s.owner} \"{name}\""
    return where


@dataclass
class LLMStats:
    asked: int = 0
    cached: int = 0
    dropped: int = 0  # failing verdicts whose quote is not in the text
    unasked: int = 0  # cache_only: items with no cached answer (changed since the last model run)
    errors: list[str] = field(default_factory=list)


def llm_findings(m: Master, rules: list[Rule], llm: Any, *, cache: Optional["ReviewStore"] = None,
                 model: str = "", only: Optional[set[str]] = None, cache_only: bool = False,
                 on_progress: Optional[Callable[[int, int, str], None]] = None) -> tuple[list[Finding], LLMStats, Any]:
    """Ask the llm rules of every item in scope, one call per item. Returns the findings,
    counts, and the usage of the calls made (None if every answer was cached).
    cache_only: no calls; items without a cached answer are skipped (the app's live
    refresh after an edit). If the first two calls fail, the model is taken to be
    unreachable and LLMError is raised instead of failing item by item."""
    from .llm import LLMError
    stats = LLMStats()
    usage = None
    todo = [(s, [r for r in rules if r.applies(s)]) for s in slots(m)]
    todo = [(s, rs) for s, rs in todo if rs and s.texts.get(m.primary) and (only is None or s.id in only)]
    todo = [(s, rs) for s, rs in todo if not s.placeholder]
    out: list[Finding] = []
    for n, (s, rs) in enumerate(todo, 1):
        text = s.texts[m.primary]
        ctx = _context(m, s)
        rules_text = "\n".join(f"- {r.id}: {r.ask}" for r in rs)
        user = f"ITEM ({ctx}):\n{text}\n\nRULES:\n{rules_text}"
        ck = _key("llm", model, LLM_SYSTEM_PROMPT, user)
        answer = cache.cached(ck) if cache else None
        if answer is None and cache_only:
            stats.unasked += 1
            continue
        if answer is None:
            if on_progress:  # only real calls: cached answers are instant
                on_progress(n, len(todo), s.id)
            try:
                answer, u = llm.extract(LLM_SYSTEM_PROMPT, user, _llm_schema([r.id for r in rs]), max_tokens=6000)
            except Exception as e:  # noqa: BLE001 - one failed item doesn't stop the review
                stats.errors.append(f"{s.id}: {e}")
                if stats.asked == 0 and len(stats.errors) >= 2:
                    raise LLMError(f"the model could not review the master: {e}") from None
                continue
            usage = u if usage is None else usage.add(u)
            stats.asked += 1
            if cache:
                cache.store(ck, answer, model)
        else:
            stats.cached += 1
        for r in rs:
            a = answer.get(r.id) if isinstance(answer, dict) else None
            if not isinstance(a, dict) or a.get("verdict") != "fail":
                continue
            quote = str(a.get("quote") or "").strip()
            if quote and not quote_ok(quote, text) and r.quote == "optional" and quote_ok(quote, ctx):
                quote = ""  # quoted the heading (the entry's name), not the item: keep the finding, not the quote
            if (quote and not quote_ok(quote, text)) or (r.quote == "required" and not quote):
                stats.dropped += 1
                continue
            out.append(_finding(r, s, str(a.get("reason") or "").strip() or r.title, lang=m.primary,
                                quote=quote, tier="llm", texts=[text]))
    return out, stats, usage


# ---------------------------------------------------------------- storage (cache, dismissals)

# TODO: curate the rulebook after a few weeks of use. Rules dismissed most often (review_dismissed)
# are candidates to drop or soften
class ReviewStore:
    """LLM answers and dismissals, in the applications database."""

    def __init__(self, conn: Any):
        self.conn = conn

    def cached(self, key: str) -> Optional[dict]:
        row = self.conn.execute("SELECT answer FROM review_cache WHERE key = ?", (key,)).fetchone()
        try:
            return json.loads(row[0]) if row else None
        except ValueError:
            return None

    def store(self, key: str, answer: dict, model: str) -> None:
        from .db import now_iso
        self.conn.execute("INSERT OR REPLACE INTO review_cache (key, answer, model, created_at) VALUES (?, ?, ?, ?)",
                          (key, json.dumps(answer, ensure_ascii=False), model, now_iso()))

    def dismissed(self) -> set[str]:
        return {r[0] for r in self.conn.execute("SELECT key FROM review_dismissed")}

    def dismiss(self, f: dict, note: str = "") -> None:
        from .db import now_iso
        self.conn.execute("INSERT OR REPLACE INTO review_dismissed (key, rule, item_id, message, note, created_at) "
                          "VALUES (?, ?, ?, ?, ?, ?)",
                          (f["key"], f["rule"], f["item_id"], f.get("message", ""), note, now_iso()))

    def undismiss(self, key: str) -> None:
        self.conn.execute("DELETE FROM review_dismissed WHERE key = ?", (key,))


# ---------------------------------------------------------------- the review

@dataclass
class Report:
    findings: list[Finding]
    dismissed: list[Finding]
    rules: Rulebook
    llm: Optional[LLMStats] = None
    usage: Any = None
    notes: list[str] = field(default_factory=list)

    def counts(self) -> dict[str, int]:
        return {s: sum(1 for f in self.findings if f.severity == s) for s in SEVERITIES}

    def as_dict(self) -> dict[str, Any]:
        return {"findings": [f.as_dict() for f in self.findings],
                "dismissed": [f.as_dict() for f in self.dismissed],
                "counts": self.counts(),
                "llm": asdict(self.llm) if self.llm else None,
                "usage": self.usage.line() if self.usage is not None else None,
                "notes": self.notes,
                "rules": [{"id": r.id, "title": r.title, "check": r.check, "severity": r.severity,
                           "why": r.why, "sources": r.sources} for r in self.rules.rules]}


def _order(f: Finding, ids: dict[str, int]) -> tuple:
    return (SEVERITIES.index(f.severity), ids.get(f.item_id, 10 ** 6), f.rule, f.lang or "")


# TODO: whole-master LLM tier (coverage for target roles, tone across items)
# TODO: benchmark the LLM tier per model on seeded masters (caught vs false findings)
def review(m: Master, rules: Optional[Rulebook] = None, *, llm: Any = None, store: Optional[ReviewStore] = None,
           model: str = "", only: Optional[set[str]] = None, cache_only: bool = False,
           on_progress: Optional[Callable[[int, int, str], None]] = None) -> Report:
    """Review the master. Code checks always run; llm rules when `llm` is given, or
    from cached answers only (no calls) with cache_only and a store."""
    rules = rules or load_rules()
    ss = slots(m)
    found: list[Finding] = []
    for r in rules.of("code"):
        found += CODE_CHECKS[r.id](r, m, ss)
    stats = usage = None
    if (llm is not None or (cache_only and store is not None)) and rules.of("llm"):
        more, stats, usage = llm_findings(m, rules.of("llm"), llm, cache=store, model=model, only=only,
                                          cache_only=cache_only, on_progress=on_progress)
        found += more
    if only is not None:
        found = [f for f in found if f.item_id in only or set(f.related) & only]
    # one finding per key (the same issue can surface from two slots of one item)
    uniq: dict[str, Finding] = {}
    for f in found:
        uniq.setdefault(f.key, f)
    order = {s.id: i for i, s in enumerate(ss)}
    order["master"] = -1
    gone = store.dismissed() if store else set()
    findings = sorted((f for f in uniq.values() if f.key not in gone), key=lambda f: _order(f, order))
    dismissed = sorted((f for f in uniq.values() if f.key in gone), key=lambda f: _order(f, order))
    notes = []
    if stats:
        if stats.dropped:
            notes.append(f"{stats.dropped} model finding(s) dropped: their quote was not in the item's text.")
        if stats.errors:
            notes.append(f"{len(stats.errors)} item(s) could not be reviewed by the model: " + "; ".join(stats.errors[:3]))
    return Report(findings, dismissed, rules, stats, usage, notes)


def run_review(ctx: Any, *, mode: str = "code", only: Optional[set[str]] = None,
               on_progress: Optional[Callable[[int, int, str], None]] = None) -> Report:
    """Review master.yaml (the user's own file; approved facts are not part of it) with
    the user's overrides from Data/review_rules.yaml. mode: "code" (code checks only),
    "cached" (plus the model's cached answers, no calls) or "llm" (ask the model about
    every item without a cached answer)."""
    if mode not in ("code", "cached", "llm"):
        raise ValueError(f"unknown review mode '{mode}'")
    rules = load_rules(overrides=ctx.cfg.data_dir / "review_rules.yaml")
    store = ReviewStore(ctx.db())
    llm = ctx.get_llm() if mode == "llm" else None
    return review(ctx.base_master, rules, llm=llm, store=store, model=ctx.cfg.model, only=only,
                  cache_only=mode == "cached", on_progress=on_progress)
