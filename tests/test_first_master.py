"""A new user's first master: the placeholder sample, and the import from a CV's PDF.

The import may only keep text the PDF has; everything else is dropped and reported,
and a failed import writes nothing."""

import dataclasses
import json
from types import SimpleNamespace

import pytest
import yaml

from cvtailor import pdf_import
from cvtailor.config import SAMPLE_MASTER, Config
from cvtailor.langs import LANGUAGES
from cvtailor.llm import LLM
from cvtailor.master import is_placeholder, load_master, parse_master, placeholder_texts
from cvtailor.master_edit import EditError, create_sample_master
from cvtailor.pdf_import import ImportFailed, Source, import_pdf, squash
from cvtailor.render import format_range, load_i18n
from tests.conftest import EXAMPLE_MASTER

# A fictional CV, as text extraction gives it: broken lines, a hyphenated word, bullets.
CV_TEXT = """Maria Example
Analytics Engineer
maria@example.org · +1 555 0100 · Porto, Portugal · github.com/mariaex
SUMMARY
Analytics engineer with five years of experience turning messy sales data into trusted
dashboards for retail teams.
EXPERIENCE
ANALYTICS ENGINEER, Fictional Retail Co 03/2021 – Present
● Built 40 dbt models for store sales and inven-
tory, used by 12 regional managers every week.
● Cut the monthly close report from 3 days to 4 hours.
Data Analyst, Sample Bank 2018 – 2021
● Automated weekly risk reports in Python.
EDUCATION
BSc in Statistics, University of Nowhere 2018
SKILLS
Data: SQL, dbt, Python, Looker
Working knowledge: Airﬂow, Spark
PROJECTS
Shelf Monitor  Code
● Flags empty shelves from store camera stills.
Languages: Portuguese (native), English (fluent)
"""


def answer(**over):
    """What the model returns for CV_TEXT, with one changed number (2 hours)."""
    data = {
        "language": "en", "name": "Maria Example", "headline": "Analytics Engineer",
        "email": "maria@example.org", "phone": "+1 555 0100", "location": "Porto, Portugal",
        "links": [{"label": "github.com/mariaex", "url": "github.com/mariaex"}],
        "summary": "Analytics engineer with five years of experience turning messy sales data into "
                   "trusted dashboards for retail teams.",
        "summary_tags": ["Analytics", "dbt", "retail data"],
        "jobs": [
            {"title": "Analytics Engineer", "company": "Fictional Retail Co", "location": "", "start": "2021-03",
             "end": "", "current": True, "description": "",
             "bullets": [{"text": "Built 40 dbt models for store sales and inventory, used by 12 regional "
                                  "managers every week.", "tags": ["dbt", "data-modeling"]},
                         {"text": "Cut the monthly close report from 3 days to 2 hours.", "tags": ["reporting"]}]},
            {"title": "Data Analyst", "company": "Sample Bank", "location": "", "start": "2018", "end": "2021",
             "current": False, "description": "",
             "bullets": [{"text": "Automated weekly risk reports in Python.", "tags": ["python"]}]},
        ],
        "projects": [{"name": "Shelf Monitor", "start": "", "end": "", "description": "",
                      "links": [{"label": "Code", "url": "https://github.com/mariaex/shelf"}],
                      "tags": ["computer-vision"],
                      "bullets": [{"text": "Flags empty shelves from store camera stills.", "tags": []}]}],
        "education": [{"degree": "BSc in Statistics", "institution": "University of Nowhere", "note": "",
                       "start": "", "end": "2018"}],
        "skills": [{"kind": "skills", "category": "Data", "items": ["SQL", "dbt", "Python", "Looker"]},
                   {"kind": "working", "category": "Working knowledge", "items": ["Airﬂow", "Spark"]},
                   {"kind": "languages", "category": "Languages",
                    "items": ["Portuguese (native)", "English (fluent)"]}],
    }
    data.update(over)
    return data


class ImportClient:
    def __init__(self, payload, stop="end_turn"):
        self.payload, self.stop, self.calls = payload, stop, []
        self.messages = self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=json.dumps(self.payload))],
            usage=SimpleNamespace(input_tokens=900, output_tokens=700, cache_read_input_tokens=0,
                                  cache_creation_input_tokens=0),
            stop_reason=self.stop)


@pytest.fixture
def run_import(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_import, "read_pdf", lambda p: (CV_TEXT, ["https://github.com/mariaex",
                                                                      "https://github.com/mariaex/shelf"]))

    def go(payload, languages=None, stop="end_turn"):
        out = tmp_path / "data" / "master.yaml"
        client = ImportClient(payload, stop)
        report = import_pdf(None, tmp_path / "cv.pdf", languages or {"primary": "en", "secondary": "pt"}, out,
                            llm=LLM("m", None, client=client))
        return report, out, client
    return go


# ---------------------------------------------------------------- comparing with the PDF

def test_squash_ignores_layout_but_not_words():
    src = Source(CV_TEXT, [])
    assert src.has("Built 40 dbt models for store sales and inventory, used by 12 regional managers every week.")
    assert src.has("Analytics Engineer")          # the PDF has it in capitals too
    assert src.has("Data: SQL, dbt")
    assert not src.has("Cut the monthly close report from 3 days to 2 hours.")
    assert not src.has("Built 40 dbt models for store sales, used by 12 regional managers every week.")
    assert not src.has("")
    assert squash("A “quoted”  re-\nport") == squash('a "quoted" report')


# ---------------------------------------------------------------- import

def test_import_keeps_only_text_found_in_the_pdf(run_import):
    report, out, client = run_import(answer())
    m = load_master(out)
    assert m.profile.name == "Maria Example" and m.profile.email == "maria@example.org"
    assert m.langs == ["en", "pt"] and m.primary == "en"
    texts = [b.get("en") for j in m.jobs for b in j.bullets]
    assert "Cut the monthly close report from 3 days to 2 hours." not in texts
    assert "Automated weekly risk reports in Python." in texts
    assert any("2 hours" in d for d in report.dropped)
    assert m.jobs[0].end is None and m.jobs[1].start == "2018" and m.jobs[1].end == "2021"
    # one date for a degree: start = end, rendered once
    assert m.education[0].start == m.education[0].end == "2018"
    assert format_range("2018", "2018", load_i18n()["en"], "") == "2018"
    # tags are cleaned to the master's format
    assert m.summaries[0].tags == ["analytics", "dbt", "retail-data"]
    assert {c.id for c in m.skills.languages} and m.skills.hands_on[0].items == ["SQL", "dbt", "Python", "Looker"]
    assert m.profile.links[0].url == "https://github.com/mariaex"
    # ligatures from PDF fonts become plain letters; a "working knowledge" line keeps its tier
    assert m.skills.working[0].items == ["Airflow", "Spark"]
    proj = m.projects[0]
    assert proj.links[0].url == "https://github.com/mariaex/shelf" and proj.bullets[0].tags == ["needs-tags"]
    assert any("needs-tags" in n for n in report.notes)
    assert report.counts["jobs"] == 2 and report.counts["bullets"] == 3
    assert any("Portuguese texts are empty" in n for n in report.notes)
    assert placeholder_texts(m) == []
    # the model saw the PDF's text and the answer schema; nothing from a master
    assert "CV TEXT:\nMaria Example" in client.calls[0]["messages"][0]["content"]
    assert "Imported from cv.pdf" in out.read_text(encoding="utf-8")


def test_gaps_become_placeholders_and_language_follows_the_pdf(run_import):
    data = answer(language="pt", summary="A summary the CV does not have.", jobs=[
        {**answer()["jobs"][1], "company": "Sample Bank Holdings",
         "bullets": [{"text": "Reworded bullet.", "tags": []}]}])
    report, out, _ = run_import(data, {"primary": "en", "secondary": "es"})
    m = load_master(out)
    assert m.langs == ["pt", "en"]  # the PDF's language is the main one; nothing is translated
    assert any("so Portuguese is the main language" in n for n in report.notes)
    assert is_placeholder(m.summaries[0].get("pt")) and is_placeholder(m.jobs[0].company)
    assert is_placeholder(m.jobs[0].bullets[0].get("pt"))
    ids = {i for i, _ in placeholder_texts(m)}
    assert {"sum-main", m.jobs[0].id, m.jobs[0].bullets[0].id} <= ids
    assert len(report.placeholders) == 3


@pytest.mark.parametrize("payload,expect", [
    ({"jobs": [], "projects": []}, "No job or project"),
    ({"name": "X", "headline": "Y", "summary": "Not there.", "jobs": [
        {**answer()["jobs"][1], "bullets": [{"text": f"Invented {i}.", "tags": []} for i in range(30)]}]},
     "were found in the PDF"),
])
def test_import_fails_without_writing(run_import, payload, expect):
    with pytest.raises(ImportFailed, match=expect):
        run_import(answer(**payload))


def test_cut_off_answer_and_existing_master(run_import, tmp_path):
    with pytest.raises(ImportFailed, match="cut off"):
        run_import(answer(), stop="max_tokens")
    assert not (tmp_path / "data" / "master.yaml").exists()
    run_import(answer())
    with pytest.raises(ImportFailed, match="already exists"):
        run_import(answer())


def test_unreadable_pdfs(tmp_path):
    bad = tmp_path / "notes.pdf"
    bad.write_text("not a pdf", encoding="utf-8")
    with pytest.raises(ImportFailed, match="couldn't be read as a PDF"):
        pdf_import.read_pdf(bad)
    from pypdf import PdfWriter
    w = PdfWriter()
    w.add_blank_page(595, 842)
    scanned = tmp_path / "scan.pdf"
    with scanned.open("wb") as f:
        w.write(f)
    with pytest.raises(ImportFailed, match="scanned image"):
        pdf_import.read_pdf(scanned)


def test_ollama_not_running_is_reported(monkeypatch):
    from cvtailor import ollama_setup
    monkeypatch.setattr(ollama_setup, "status", lambda base: {"installed": True, "running": False, "models": []})
    cfg = SimpleNamespace(llm_base_url="http://localhost:11434/v1", model="m")
    with pytest.raises(ImportFailed, match="isn't running"):
        pdf_import.import_llm(cfg, print)
    monkeypatch.setattr(ollama_setup, "status", lambda base: {"installed": True, "running": True, "models": []})
    with pytest.raises(ImportFailed, match="isn't downloaded"):
        pdf_import.import_llm(cfg, print)


# ---------------------------------------------------------------- sample master

def test_sample_master_is_valid_and_all_placeholders():
    m = load_master(SAMPLE_MASTER)
    ph = placeholder_texts(m)
    assert ("profile", "profile name") in ph
    assert {s.id for s in m.summaries} <= {i for i, _ in ph}
    assert all(is_placeholder(b.get("en")) for o in [*m.jobs, *m.projects] for b in o.bullets)
    assert placeholder_texts(load_master(EXAMPLE_MASTER)) == []
    assert is_placeholder("(Company name)") and is_placeholder("Lorem ipsum dolor") and not is_placeholder("Acme (Brazil)")


@pytest.mark.parametrize("langs,expect", [
    ({"primary": "en", "secondary": "pt"}, ["en", "pt"]),
    ({"primary": "es", "secondary": "en"}, ["es", "en"]),
    ({"primary": "pt", "secondary": None}, ["pt"]),
])
def test_create_sample_master_in_any_languages(tmp_path, langs, expect):
    path = tmp_path / "master.yaml"
    m = create_sample_master(path, langs)
    assert m.langs == expect
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    bullet = raw["jobs"][0]["bullets"][0]
    assert [k for k in bullet if k in LANGUAGES] == expect  # only the chosen languages, in order
    if "pt" in expect:  # the sample's own Portuguese placeholders are kept
        assert bullet["pt"].startswith("(Seu maior resultado")
    if "es" in expect:  # languages the sample doesn't have get the English placeholder
        assert bullet["es"] == bullet["en"]
    assert "# Sample master resume" in path.read_text(encoding="utf-8")  # comments kept
    parse_master(raw)
    with pytest.raises(EditError, match="already exists"):
        create_sample_master(path, langs)


def test_desktop_first_run_with_the_sample(tmp_path):
    from cvtailor.desktop import Api
    from cvtailor.pipeline import Context
    cfg = Config(data_dir=tmp_path, output_dir=tmp_path / "out", master_path=tmp_path / "master.yaml",
                 variants_dir=tmp_path / "variants", db_path=tmp_path / "a.db", model="m", effort=None,
                 route_threshold=0.6, pdf_name="{name}_{LANG}")
    api = Api(lambda: Context(dataclasses.replace(cfg)))
    assert api.get_state()["master_missing"]
    r = api.create_sample_master({"primary": "fr", "secondary": None})
    assert r["ok"] and r["languages"]["primary"] == "fr" and r["placeholders"] > 50
    bs = api.builder_state()
    assert "cur-01" in bs["placeholders"] and "job-current" in bs["placeholders"]
    assert not api.create_sample_master({"primary": "en"})["ok"]  # never replaces a master
