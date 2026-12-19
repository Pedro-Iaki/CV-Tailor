"""Build a first master.yaml from a PDF of the user's own CV.

The CV is the user's own writing, so its text may go into the master, but only as it
is in the PDF. The model only sorts the PDF's text into fields (name, jobs, bullets,
skills...), writes dates in the master's format and adds tags; it is told never to
rephrase. Code then checks every text it returned against the PDF's own text,
ignoring only case, whitespace, hyphens and line breaks (PDF text extraction breaks
lines and words). A text that isn't found there is dropped and reported, never kept.

Nothing is translated: the texts go into the PDF's language, which becomes the main
language; a second language is left for the user to fill in. Where the PDF has
nothing for a required part (no summary, a job whose bullets didn't match), the
sample's placeholders are used, and the app keeps reporting them until replaced.

If the result isn't a usable master (unreadable PDF, no text layer, no model, too
little matched), the import fails with a message and writes nothing.
"""

from __future__ import annotations

import datetime as dt
import io as _io
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import yaml
from ruamel.yaml.comments import CommentedMap, CommentedSeq

from . import langs as langs_mod
from .config import Config, folder_slug
from .llm import LLM, LLMError, Truncated
from .master import DATE_RE, TAG_RE, MasterError, parse_master
from .master_edit import _q, _space_braces, _yaml

MIN_TEXT_CHARS = 200     # less than this: no text layer (a scanned CV)
MAX_TEXT_CHARS = 30000   # more than this isn't a CV, and won't fit the model's context
MIN_MATCHED_SHARE = 0.5  # below this share of matched texts, the import fails

PLACEHOLDER_NAME = "(Your Name)"
PLACEHOLDER_COMPANY = "(Company name)"
PLACEHOLDER_SCHOOL = "(School)"
PLACEHOLDER_CATEGORY = "(Skill area)"
PLACEHOLDER_SUMMARY = ("(Summary: who you are professionally, your strongest result, and what you focus on now.) "
                       "Lorem ipsum dolor sit amet, consectetur adipiscing elit.")
NO_TAGS = "needs-tags"  # for items the model gave no tags (summaries, bullets and projects need one)
PLACEHOLDER_BULLET = "(What you did here, and the result.) Lorem ipsum dolor sit amet, consectetur adipiscing elit."


class ImportFailed(Exception):
    """The PDF couldn't become a master; the message says why (shown to the user)."""


@dataclass
class ImportReport:
    language: str
    languages: list[str]
    counts: dict[str, int] = field(default_factory=dict)
    dropped: list[str] = field(default_factory=list)       # texts not found in the PDF
    placeholders: list[str] = field(default_factory=list)  # gaps filled with sample placeholders
    notes: list[str] = field(default_factory=list)

    def view(self) -> dict[str, Any]:
        return {"language": self.language, "languages": self.languages, "counts": self.counts,
                "dropped": self.dropped, "placeholders": self.placeholders, "notes": self.notes}


# ---------------------------------------------------------------- reading the PDF

def read_pdf(path: Path) -> tuple[str, list[str]]:
    """(text, link urls) of a PDF. Raises ImportFailed when it can't be read."""
    try:
        from pypdf import PdfReader
        reader = PdfReader(str(path))
        if reader.is_encrypted and not reader.decrypt(""):
            raise ImportFailed("The PDF is password-protected. Save an unprotected copy and try again.")
        pages, urls = [], []
        for page in reader.pages:
            pages.append(page.extract_text() or "")
            for annot in page.get("/Annots") or []:
                try:
                    uri = annot.get_object().get("/A", {}).get("/URI")
                except Exception:  # noqa: BLE001 - a broken annotation is just skipped
                    uri = None
                if uri:
                    urls.append(str(uri))
    except ImportFailed:
        raise
    except Exception as e:  # noqa: BLE001 - any parser error means: not a readable PDF
        raise ImportFailed(f"The file couldn't be read as a PDF ({type(e).__name__}: {e}).") from None
    text = "\n".join(pages).strip()
    if len(text) < MIN_TEXT_CHARS:
        raise ImportFailed("The PDF has almost no text that can be read (it may be a scanned image). "
                           "Export your CV as a PDF from the program you wrote it in, and try again.")
    if len(text) > MAX_TEXT_CHARS:
        raise ImportFailed(f"The PDF has {len(text):,} characters of text, more than a CV "
                           f"(the limit is {MAX_TEXT_CHARS:,}). Is it the right file?")
    return text, urls


_QUOTES = str.maketrans({"‘": "'", "’": "'", "‚": "'", "‛": "'", "′": "'",
                         "“": '"', "”": '"', "„": '"', "‟": '"', "″": '"'})
# Removed before comparing: whitespace, dashes and hyphens (line-break hyphenation),
# soft hyphens and bullet symbols.
_IGNORED = re.compile(r"[\s\-‐‑‒–—―−­•●▪◦∙·]+")


def squash(text: str) -> str:
    """The form texts are compared in: what may differ between the PDF's text and the
    model's copy (case, line breaks, hyphenation, quote style) is normalized away."""
    t = unicodedata.normalize("NFKC", text).translate(_QUOTES).casefold()
    return _IGNORED.sub("", t)


class Source:
    """The PDF's text, for checking that a text comes from it."""

    def __init__(self, text: str, urls: list[str]):
        self.flat = squash(text)
        self.raw = text
        self.urls = urls
        self.checked = 0
        self.found = 0

    def has(self, text: str) -> bool:
        s = squash(text)
        self.checked += 1
        ok = bool(s) and s in self.flat
        self.found += ok
        return ok

    def has_url(self, url: str) -> bool:
        u = url.strip().rstrip("/")
        bare = re.sub(r"^https?://(www\.)?", "", u)
        return any(re.sub(r"^https?://(www\.)?", "", x.strip().rstrip("/")) == bare for x in self.urls) \
            or squash(bare) in self.flat

    def year_ok(self, date: str) -> bool:
        return bool(DATE_RE.match(date)) and date[:4] in self.raw


# ---------------------------------------------------------------- the model call

SYSTEM_PROMPT = """\
You turn the text of a CV, extracted from a PDF, into structured data for a resume
database. The CV is the person's own writing and must stay exactly as written.

Copy every text exactly as it appears in the CV: the same words, numbers, order and
language. Never rephrase, shorten, summarize, translate, correct or add anything. If
the CV has nothing for a field, leave it empty ("" or []). The text came from a PDF,
so a sentence may be broken across lines: join the lines, but keep every word.

- name, headline (the line under the name, often the role), email, phone, location.
- links: each link or profile shown (label as written, url as written or as linked;
  add https:// to a url written without it).
- summary: the profile or summary paragraph, if there is one.
- jobs: each position. title and company as written (company "" for freelance work
  with no company), location, a description line if the CV has one above the
  bullets, and each bullet point as one entry, without the bullet symbol.
- projects: the same for a projects section, if there is one.
- education: each degree, school, and any note (honours, GPA) as written.
- skills: each line or group of the skills section as one category: the category
  name as written (the section heading if the skills have no groups) and its items,
  split where the CV separates them with commas. kind: "languages" only for spoken
  languages (English, Spanish...), never programming languages; "working" for a line the CV labels as working knowledge or similar;
  "familiar" for a line labelled as familiar with or similar; otherwise "skills".
- links of a project go in its links, not in its description.
- Dates: YYYY-MM, or YYYY when the CV gives only the year. end is "" for a current
  position or when the CV gives no end; set current to true for a current position.
- tags (the only thing you write yourself): 2 to 6 lowercase tags per summary, bullet
  and project, naming the skills, tools and topics it shows, with hyphens inside a tag
  (data-engineering, python, customer-support).
- language: the language the CV is written in.
"""


def build_schema(codes: list[str]) -> dict[str, Any]:
    s = {"type": "string"}
    tags = {"type": "array", "items": s}
    bullets = {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                          "required": ["text", "tags"], "properties": {"text": s, "tags": tags}}}

    def obj(props: dict[str, Any]) -> dict[str, Any]:
        return {"type": "object", "additionalProperties": False, "required": list(props), "properties": props}

    return obj({
        "language": {"type": "string", "enum": codes},
        "name": s, "headline": s, "email": s, "phone": s, "location": s,
        "links": {"type": "array", "items": obj({"label": s, "url": s})},
        "summary": s, "summary_tags": tags,
        "jobs": {"type": "array", "items": obj({
            "title": s, "company": s, "location": s, "start": s, "end": s, "current": {"type": "boolean"},
            "description": s, "bullets": bullets})},
        "projects": {"type": "array", "items": obj({
            "name": s, "start": s, "end": s, "links": {"type": "array", "items": obj({"label": s, "url": s})},
            "description": s, "tags": tags, "bullets": bullets})},
        "education": {"type": "array", "items": obj({
            "degree": s, "institution": s, "note": s, "start": s, "end": s})},
        "skills": {"type": "array", "items": obj({
            "kind": {"type": "string", "enum": ["skills", "working", "familiar", "languages"]}, "category": s,
            "items": {"type": "array", "items": s}})},
    })


def import_llm(cfg: Config, log: Callable[[str], None]) -> tuple[LLM, Optional[str]]:
    """(llm, reasoning) for the import: the configured engine. With Ollama, the 16k
    context name of the main model when it exists or can be made (a CV plus its
    structured copy needs more than Ollama's default window)."""
    if not cfg.llm_base_url:
        return LLM(cfg.model, cfg.effort), None
    from . import ollama_setup
    from .local_llm import LocalClient
    model = cfg.model
    st = ollama_setup.status(cfg.llm_base_url)
    if st["installed"] and not st["running"]:
        raise ImportFailed("Ollama isn't running. Start it in the Setup tab, then try again.")
    if st["running"]:
        models = st["models"]
        if ollama_setup.has_model(models, ollama_setup.LONG_CONTEXT_MODEL):
            model = ollama_setup.LONG_CONTEXT_MODEL
        elif ollama_setup.has_model(models, ollama_setup.MAIN_MODEL):
            try:
                log("creating the 16k-context name of the model (no download)...")
                model = ollama_setup.create_long_context(cfg.llm_base_url)
            except Exception:  # noqa: BLE001 - the plain model may still be enough
                model = ollama_setup.MAIN_MODEL
        elif not ollama_setup.has_model(models, model):
            raise ImportFailed(f"The model isn't downloaded yet. Download {ollama_setup.MAIN_MODEL} "
                               "in the Setup tab, then try again.")
    client = LocalClient(cfg.llm_base_url, cfg.llm_api_key, cfg.llm_timeout)
    return LLM(model, None, client=client), "none"


# ---------------------------------------------------------------- building the master

def _tags(raw: Any) -> list[str]:
    out: list[str] = []
    for t in raw or []:
        t = re.sub(r"[^a-z0-9]+", "-", str(t).lower()).strip("-")
        if t and TAG_RE.match(t) and t not in out:
            out.append(t)
    return out[:8]


def _str(v: Any) -> str:
    """Whitespace collapsed, and PDF font artefacts (ligatures such as "ﬂ") written
    as plain letters."""
    return " ".join(unicodedata.normalize("NFKC", str(v or "")).split())


class _Builder:
    def __init__(self, src: Source, primary: str, report: ImportReport):
        self.src, self.lang, self.report = src, primary, report
        self.ids: set[str] = set()
        self.untagged = 0

    def text(self, value: Any, what: str) -> Optional[str]:
        """The text if the PDF has it; None (and a report line) otherwise."""
        t = _str(value)
        if not t:
            return None
        if self.src.has(t):
            return t
        self.report.dropped.append(f"{what}: “{t[:90]}{'…' if len(t) > 90 else ''}”")
        return None

    def tags(self, raw: Any) -> list[str]:
        t = _tags(raw)
        if t:
            return t
        self.untagged += 1
        return [NO_TAGS]

    def placeholder(self, text: str, what: str) -> str:
        self.report.placeholders.append(what)
        return text

    def new_id(self, base: str) -> str:
        base = re.sub(r"-+", "-", base).strip("-") or "item"
        id_, n = base, 2
        while id_ in self.ids:
            id_, n = f"{base}-{n}", n + 1
        self.ids.add(id_)
        return id_

    def links(self, raw: Any) -> list[dict[str, str]]:
        """Links whose url the PDF has (as a link or as text) and whose label it shows."""
        out = []
        for link in raw or []:
            label, url = _str((link or {}).get("label")), _str((link or {}).get("url"))
            if not url:
                continue
            if not re.match(r"^https?://", url):
                url = "https://" + url
            if not self.src.has_url(url):
                self.report.dropped.append(f"link: {url} (not in the PDF)")
                continue
            label = self.text(label, "link label") or self.text(re.sub(r"^https?://(www\.)?", "", url), "link label")
            if label:
                out.append({"label": label, "url": url})
        return out

    def date(self, value: Any, what: str) -> Optional[str]:
        d = _str(value)
        if not d:
            return None
        if self.src.year_ok(d):
            return d
        self.report.dropped.append(f"{what}: date “{d}” (not a YYYY-MM date found in the PDF)")
        return None

    def bullets(self, raw: Any, prefix: str, where: str) -> list[dict[str, Any]]:
        out = []
        for b in raw or []:
            t = self.text((b or {}).get("text"), f"bullet in {where}")
            if t:
                out.append({"id": self.new_id(f"{prefix}-{len(out) + 1:02d}"), "tags": self.tags(b.get("tags")),
                            self.lang: t})
        return out


def build_master(data: dict[str, Any], src: Source, primary: str, secondary: Optional[str],
                 report: ImportReport) -> dict[str, Any]:
    """The master as a plain dict, from the model's answer, keeping only texts the
    PDF has. Raises ImportFailed when too little is left."""
    b = _Builder(src, primary, report)
    L = primary
    profile: dict[str, Any] = {"name": b.text(data.get("name"), "name")
                               or b.placeholder(PLACEHOLDER_NAME, "your name")}
    headline = b.text(data.get("headline"), "headline")
    if headline:
        profile["headline"] = {L: headline}
    for key in ("email", "phone", "location"):
        v = b.text(data.get(key), key)
        if v:
            profile[key] = v
    links = b.links(data.get("links"))
    if links:
        profile["links"] = links

    summary = b.text(data.get("summary"), "summary")
    if not summary:
        summary = b.placeholder(PLACEHOLDER_SUMMARY, "the summary (the PDF has none that matched)")
    summaries = [{"id": b.new_id("sum-main"), "tags": b.tags(data.get("summary_tags")), L: summary}]

    jobs = []
    for j in data.get("jobs") or []:
        title = b.text(j.get("title"), "job title")
        if not title:
            continue
        where = f"“{title}”"
        start = b.date(j.get("start"), f"start of {where}")
        if not start:
            report.dropped.append(f"job {where}: left out, no start date found")
            continue
        job: dict[str, Any] = {"id": b.new_id(f"job-{folder_slug(_str(j.get('company')) or title, 24)}")}
        company = _str(j.get("company"))
        if company:
            job["company"] = b.text(company, f"company of {where}") or b.placeholder(
                PLACEHOLDER_COMPANY, f"the company of {where}")
        job["title"] = {L: title}
        job["start"] = start
        end = None if j.get("current") else b.date(j.get("end"), f"end of {where}")
        if _str(j.get("end")) and not j.get("current") and not end:
            report.dropped.append(f"job {where}: left out, its end date wasn't found")
            continue
        job["end"] = end
        loc = b.text(j.get("location"), f"location of {where}")
        if loc:
            job["location"] = loc
        desc = b.text(j.get("description"), f"description of {where}")
        if desc:
            job["description"] = {L: desc}
        prefix = job["id"].removeprefix("job-").split("-")[0][:12] or "job"
        job["bullets"] = b.bullets(j.get("bullets"), prefix, where) or [
            {"id": b.new_id(f"{prefix}-01"), "tags": b.tags([]),
             L: b.placeholder(PLACEHOLDER_BULLET, f"a bullet for {where} (none matched)")}]
        jobs.append(job)

    projects = []
    for p in data.get("projects") or []:
        name = b.text(p.get("name"), "project name")
        if not name:
            continue
        where = f"“{name}”"
        proj: dict[str, Any] = {"id": b.new_id(f"proj-{folder_slug(name, 24)}"), "name": {L: name},
                                "tags": b.tags(p.get("tags"))}
        start = b.date(p.get("start"), f"start of {where}")
        end = b.date(p.get("end"), f"end of {where}") if start else None
        if start:
            proj["start"], proj["end"] = start, end
        links = b.links(p.get("links"))
        if links:
            proj["links"] = links
        desc = b.text(p.get("description"), f"description of {where}")
        if desc:
            proj["description"] = {L: desc}
        prefix = proj["id"].removeprefix("proj-").split("-")[0][:12] or "proj"
        proj["bullets"] = b.bullets(p.get("bullets"), prefix, where)
        if not desc and not proj["bullets"]:
            report.dropped.append(f"project {where}: left out, none of its text matched")
            continue
        projects.append(proj)

    education = []
    for e in data.get("education") or []:
        degree = b.text(e.get("degree"), "degree")
        if not degree:
            continue
        where = f"“{degree}”"
        start = b.date(e.get("start"), f"start of {where}")
        end = b.date(e.get("end"), f"end of {where}")
        if not start and end:
            start = end  # one date in the CV: shown once (the range collapses)
        if not start:
            report.dropped.append(f"education {where}: left out, no date found")
            continue
        entry: dict[str, Any] = {"id": b.new_id(f"edu-{folder_slug(degree, 24)}"),
                                 "institution": b.text(e.get("institution"), f"school of {where}")
                                 or b.placeholder(PLACEHOLDER_SCHOOL, f"the school of {where}"),
                                 "degree": {L: degree}}
        note = b.text(e.get("note"), f"note of {where}")
        if note:
            entry["note"] = note
        entry["start"], entry["end"] = start, end
        if end and end > dt.date.today().strftime("%Y-%m")[: len(end)]:
            entry["expected"] = True
        education.append(entry)

    skills: dict[str, list[dict[str, Any]]] = {}
    seen: set[str] = set()
    for c in data.get("skills") or []:
        tier = {"languages": "languages", "working": "working", "familiar": "familiar"}.get(c.get("kind"), "hands_on")
        items = []
        for it in c.get("items") or []:
            t = b.text(it, "skill")
            if t and t.casefold() not in seen:
                seen.add(t.casefold())
                items.append(t)
        if not items:
            continue
        name = b.text(c.get("category"), "skill category") or b.placeholder(
            PLACEHOLDER_CATEGORY, f"the name of the skill line starting “{items[0]}”")
        skills.setdefault(tier, []).append({"id": b.new_id(f"skills-{folder_slug(name, 20)}"),
                                            "category": {L: name}, "items": items})

    if not jobs and not projects:
        raise ImportFailed("No job or project in the PDF could be matched, so there is nothing to build "
                           "a master from. (The model may have misread the layout: two-column CVs are the "
                           "hardest.)")
    if src.checked and src.found / src.checked < MIN_MATCHED_SHARE:
        raise ImportFailed(f"Only {src.found} of the {src.checked} texts the model returned were found in "
                           "the PDF as written, so the import was stopped instead of keeping a partial copy.")

    if b.untagged:
        report.notes.append(f"{b.untagged} item(s) got no tags from the model and are tagged \"{NO_TAGS}\": "
                            "give them real tags in the Master tab so postings can match them.")
    report.counts = {"jobs": len(jobs), "projects": len(projects), "education": len(education),
                     "bullets": sum(len(x["bullets"]) for x in [*jobs, *projects]),
                     "skill lines": sum(len(v) for v in skills.values())}
    master: dict[str, Any] = {"languages": {"primary": primary, "secondary": secondary},
                              "profile": profile, "summaries": summaries}
    if projects:
        master["projects"] = projects
    master["jobs"] = jobs
    if education:
        master["education"] = education
    if skills:
        master["skills"] = skills
    return master


# ---------------------------------------------------------------- writing

def _is_texts(d: dict) -> bool:
    return bool(d) and all(k in langs_mod.LANGUAGES for k in d)


def _to_doc(obj: Any, key: str = "") -> Any:
    """The master dict as a ruamel document in the master's style: texts as
    { en: "..." } maps, tags and items as flow lists, strings quoted."""
    if isinstance(obj, dict):
        if _is_texts(obj) and key != "languages":
            m = CommentedMap([(k, _q(v)) for k, v in obj.items()])
            m.fa.set_flow_style()
            return m
        m = CommentedMap((k, _to_doc(v, k)) for k, v in obj.items())
        if "primary" in obj:  # languages: { primary: en, secondary: pt }
            m.fa.set_flow_style()
        return m
    if isinstance(obj, list):
        seq = CommentedSeq(_to_doc(v, key) for v in obj)
        if key in ("tags", "items"):
            seq.fa.set_flow_style()
        return seq
    if isinstance(obj, str) and key not in ("id", "tags", "primary", "secondary"):
        return _q(obj)
    return obj


def dump_master(master: dict[str, Any], header: str) -> str:
    doc = _to_doc(master)
    doc.yaml_set_start_comment(header)
    buf = _io.StringIO()
    _yaml().dump(doc, buf)
    return _space_braces(buf.getvalue())


def import_pdf(cfg: Config, pdf_path: Path, languages: dict[str, Any], out_path: Path,
               log: Callable[[str], None] = lambda _: None, llm: Optional[LLM] = None,
               reasoning: Optional[str] = None,
               on_text: Optional[Callable[[str], None]] = None) -> ImportReport:
    """Read the PDF, have the model sort its text into the master's fields, keep what
    the PDF really says, and write master.yaml. Raises ImportFailed (writing nothing)
    when that isn't possible."""
    out_path = Path(out_path)
    # TODO: offer to replace the current master with a new import (clear warning, old file kept in
    # master-history). Still one master only, no switching
    if out_path.exists():
        raise ImportFailed(f"{out_path.name} already exists; edit it in the Master tab.")
    chosen = [c for c in (languages.get("primary"), languages.get("secondary")) if c]
    chosen = [c for c in dict.fromkeys(chosen) if c in langs_mod.LANGUAGES] or ["en"]
    log(f"reading {Path(pdf_path).name}...")
    text, urls = read_pdf(Path(pdf_path))
    log(f"{len(text):,} characters of text, {len(urls)} link(s)")
    if llm is None:
        llm, reasoning = import_llm(cfg, log)
    log(f"sorting the CV into sections with {llm.model} (this can take a few minutes)...")
    codes = list(langs_mod.LANGUAGES)
    try:
        data, usage = llm.extract(SYSTEM_PROMPT, "CV TEXT:\n" + text, build_schema(codes),
                                  max_tokens=12000, reasoning=reasoning, on_text=on_text)
    except Truncated:
        raise ImportFailed("The model's answer was cut off before it finished (the CV may be too long "
                           "for its context window).") from None
    except LLMError as e:
        raise ImportFailed(f"The model couldn't be used: {e}") from None
    log(usage.line())
    pdf_lang = data.get("language") if data.get("language") in langs_mod.LANGUAGES else chosen[0]
    primary = pdf_lang
    secondary = next((c for c in chosen if c != primary), None)
    report = ImportReport(language=primary, languages=[primary, *([secondary] if secondary else [])])
    if primary != chosen[0]:
        report.notes.append(f"Your CV is in {langs_mod.name(primary)}, so {langs_mod.name(primary)} is the "
                            "main language: nothing was translated.")
    if secondary:
        report.notes.append(f"The {langs_mod.name(secondary)} texts are empty: add them in the Master tab. "
                            f"Until then, {langs_mod.name(secondary)} CVs leave those items out.")
    master = build_master(data, Source(text, urls), primary, secondary, report)
    header = (f"Imported from {Path(pdf_path).name} on {dt.date.today().isoformat()}. Every text was found in\n"
              "that PDF as written; the model only sorted it into sections and added tags.\n"
              "Check it in the Master tab, replace any (placeholders), and add other versions of items.")
    out = dump_master(master, header)
    try:
        parse_master(yaml.safe_load(out))
    except MasterError as e:
        raise ImportFailed("The imported master didn't pass the master checks:\n" + "\n".join(e.errors)) from None
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(out_path.name + ".tmp")
    tmp.write_text(out, encoding="utf-8", newline="")
    tmp.replace(out_path)
    log(f"wrote {out_path}")
    return report
