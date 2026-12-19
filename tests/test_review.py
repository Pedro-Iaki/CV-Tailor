"""Master reviewer (review.py): rules, code checks, the LLM tier, cache and dismissals."""

import copy
import json
from types import SimpleNamespace

import pytest
import yaml
from typer.testing import CliRunner

import apply
from cvtailor import db
from cvtailor.llm import Usage
from cvtailor.master import parse_master
from cvtailor.review import (CODE_CHECKS, ReviewStore, RulesError, _numbers, _tool_names, load_rules,
                             quote_ok, review)
from tests.conftest import EXAMPLE_MASTER, ROOT

SAMPLE_MASTER = ROOT / "examples" / "master.sample.yaml"


def _bullet(d: dict, bid: str) -> dict:
    for o in [*d["jobs"], *d.get("projects", []), *d.get("education", [])]:
        for b in o.get("bullets", []):
            if b["id"] == bid:
                return b
    raise KeyError(bid)


def _hits(rep, rule: str) -> set[str]:
    return {f.item_id for f in rep.findings if f.rule == rule}


# ---------------------------------------------------------------- rules

def test_rulebook_loads_and_every_code_rule_has_a_check():
    rules = load_rules()
    assert rules.of("code") and rules.of("llm")
    assert all(r.id in CODE_CHECKS for r in rules.of("code"))
    assert all(r.ask.strip() for r in rules.of("llm"))


def test_overrides_turn_off_and_change_severity(tmp_path):
    ov = tmp_path / "review_rules.yaml"
    ov.write_text("disabled: [buzzword]\nseverity: {bullet-length: info}\n", encoding="utf-8")
    rules = load_rules(overrides=ov)
    assert rules.get("buzzword") is None
    assert rules.get("bullet-length").severity == "info"


def test_bad_overrides_report_every_problem(tmp_path):
    ov = tmp_path / "review_rules.yaml"
    ov.write_text("disabled: [no-such-rule]\nseverity: {bullet-length: urgent}\n", encoding="utf-8")
    with pytest.raises(RulesError) as e:
        load_rules(overrides=ov)
    assert len(e.value.errors) == 2


def test_a_code_rule_without_a_check_is_rejected(tmp_path):
    bad = tmp_path / "rules.yaml"
    bad.write_text(yaml.safe_dump({"rules": [{"id": "nope", "title": "x", "check": "code", "scope": ["bullet"],
                                              "severity": "low", "why": "x"}]}), encoding="utf-8")
    with pytest.raises(RulesError, match="no code check"):
        load_rules(bad)


# ---------------------------------------------------------------- code checks

def test_the_realistic_example_has_no_style_findings(master):
    """Precision guard: a well-written fictional master only gets info-level hints."""
    rep = review(master)
    assert [f for f in rep.findings if f.severity != "info"] == []


def test_sample_master_reports_only_placeholders():
    from cvtailor.master import load_master
    rep = review(load_master(SAMPLE_MASTER))
    assert rep.findings and {f.rule for f in rep.findings} == {"placeholder"}
    assert len({f.item_id for f in rep.findings}) == len(rep.findings)  # one finding per item


@pytest.fixture
def seeded(master_dict):
    """The example master with known defects, one per rule."""
    d = copy.deepcopy(master_dict)
    _bullet(d, "acme-dbx-pipeline-01")["en"] = "Responsible for the Databricks pipelines in PySpark processing 2 TB/day of payment events."
    _bullet(d, "acme-delta-02")["en"] = "I migrated 40 legacy tables to a medallion architecture on Delta Lake with schema enforcement."
    _bullet(d, "acme-adf-03")["pt"] = "Orquestrei mais de 70 jobs de ingestão com Azure Data Factory, adicionando alertas que reduziram SLAs perdidos em 80%."
    _bullet(d, "acme-cicd-04")["en"] = "Introducing CI/CD with GitHub Actions and pytest for all data jobs,  raising coverage from 10% to 75%."
    cost = _bullet(d, "acme-cost-05")
    cost["pt"] = "Reduzi o custo de computação em 35% com políticas de cluster e autoscaling."  # drops "Databricks"
    d["summaries"][0]["en"] = "Results-driven data engineer with 4 years building batch and streaming pipelines on Databricks and Azure."
    # a near copy of a bullet of the same job, not marked as a version
    _bullet(d, "acme-streaming-06")["en"] = _bullet(d, "acme-adf-03")["en"].replace("60+", "50+")
    return d


def test_seeded_defects_are_found(seeded):
    rep = review(parse_master(seeded))
    assert "acme-dbx-pipeline-01" in _hits(rep, "weak-opener")
    assert "acme-delta-02" in _hits(rep, "first-person")
    assert "acme-adf-03" in _hits(rep, "translation-numbers")
    assert "acme-cicd-04" in _hits(rep, "gerund-opener")
    assert "acme-cicd-04" in _hits(rep, "typography")
    assert "acme-cost-05" in _hits(rep, "translation-names")
    assert seeded["summaries"][0]["id"] in _hits(rep, "buzzword")
    dup = [f for f in rep.findings if f.rule == "near-duplicate"]
    assert dup and {dup[0].item_id, *dup[0].related} == {"acme-adf-03", "acme-streaming-06"}
    nums = next(f for f in rep.findings if f.rule == "translation-numbers" and f.item_id == "acme-adf-03")
    assert "60" in nums.message and "70" in nums.message


def test_versions_are_not_duplicates(seeded):
    _bullet(seeded, "acme-streaming-06")["alt_of"] = ["acme-adf-03"]
    rep = review(parse_master(seeded))
    assert not [f for f in rep.findings if f.rule == "near-duplicate"]


def test_numbers_match_across_ways_of_writing_them():
    assert set(_numbers("38,000 users, 3.9M events, 1.5x")) == set(_numbers("38 mil usuários, 3,9 milhões de eventos, 1,5x"))
    assert _numbers("P2P over S3 and EC2") == {}


def test_tool_names():
    assert _tool_names("S3-based NDA-protected GPT-4o PySpark CI/CD on EN/PT") >= {"S3", "GPT-4o", "PySpark", "CI/CD"}
    assert "EN/PT" not in _tool_names("in EN/PT")
    assert "based" not in " ".join(_tool_names("S3-based"))


# ---------------------------------------------------------------- the LLM tier

class FakeJudge:
    """Stands in for LLM.extract: answers every rule "pass" unless told otherwise."""

    def __init__(self, fails: dict[str, dict[str, tuple[str, str]]]):
        self.fails = fails  # item text fragment -> rule -> (quote, reason)
        self.calls: list[str] = []

    def extract(self, system, user, schema, max_tokens=0, **kw):
        self.calls.append(user)
        answer = {rid: {"reason": "fine", "quote": "", "verdict": "pass"} for rid in schema["required"]}
        for fragment, rules in self.fails.items():
            if fragment in user:
                for rid, (quote, reason) in rules.items():
                    if rid in answer:
                        answer[rid] = {"reason": reason, "quote": quote, "verdict": "fail"}
        return answer, Usage(input_tokens=10, output_tokens=5)


def test_llm_findings_need_their_quote_in_the_text(master, tmp_path):
    judge = FakeJudge({
        "Migrated 40 legacy tables": {"impact": ("", "Says what was migrated, not why it mattered.")},
        "Orchestrated 60+ ingestion jobs": {"specific": ("improved the pipelines", "Vague.")},  # not in the text
        "Reduced Databricks compute cost": {"specific": ("", "No quote although required.")},
        "Introduced CI/CD": {"readable": ("GitHub Actions and pytest", "A run of tool names.")},
    })
    rep = review(master, llm=judge, store=ReviewStore(db.connect(tmp_path / "a.db")), model="m")
    llm = {(f.item_id, f.rule) for f in rep.findings if f.tier == "llm"}
    assert llm == {("acme-delta-02", "impact"), ("acme-cicd-04", "readable")}
    assert rep.llm.dropped == 2 and rep.notes
    f = next(f for f in rep.findings if f.rule == "readable")
    assert f.quote == "GitHub Actions and pytest" and f.message == "A run of tool names."
    # only items in a rule's scope are asked; never the job titles or skills
    assert all("ITEM (a bullet" in u or "ITEM (the summary" in u or "ITEM (the context" in u for u in judge.calls)


def test_llm_answers_are_cached_per_text(master_dict, tmp_path):
    store = ReviewStore(db.connect(tmp_path / "a.db"))
    judge = FakeJudge({})
    first = review(parse_master(master_dict), llm=judge, store=store, model="m")
    asked = len(judge.calls)
    assert asked and first.llm.asked == asked
    again = review(parse_master(master_dict), llm=judge, store=store, model="m")
    assert len(judge.calls) == asked and again.llm.cached == asked
    _bullet(master_dict, "acme-delta-02")["en"] = "Migrated 41 legacy tables to a medallion architecture on Delta Lake."
    review(parse_master(master_dict), llm=judge, store=store, model="m")
    assert len(judge.calls) == asked + 1  # only the edited item is asked again


def test_quote_ok_ignores_case_spacing_and_quotes():
    assert quote_ok("  built   PIPELINES ", "Built pipelines in PySpark")
    assert quote_ok("“Built pipelines”", "Built pipelines in PySpark")
    assert not quote_ok("built a platform", "Built pipelines in PySpark")
    assert not quote_ok("", "anything")


# ---------------------------------------------------------------- dismissals

def test_dismissed_findings_come_back_when_the_text_changes(seeded, tmp_path):
    store = ReviewStore(db.connect(tmp_path / "a.db"))
    rep = review(parse_master(seeded), store=store)
    weak = next(f for f in rep.findings if f.rule == "weak-opener")
    store.dismiss(weak.as_dict(), note="I like it")
    rep = review(parse_master(seeded), store=store)
    assert weak.key not in {f.key for f in rep.findings} and weak.key in {f.key for f in rep.dismissed}
    _bullet(seeded, "acme-dbx-pipeline-01")["en"] = "Responsible for Databricks pipelines in PySpark, 2 TB/day."
    rep = review(parse_master(seeded), store=store)
    assert "acme-dbx-pipeline-01" in _hits(rep, "weak-opener")
    store.undismiss(weak.key)
    assert store.dismissed() == set()


# ---------------------------------------------------------------- CLI

def test_cli_review_master(tmp_path, monkeypatch):
    monkeypatch.setenv("CV_MASTER", str(EXAMPLE_MASTER))
    monkeypatch.setenv("CV_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CV_OUTPUT_DIR", str(tmp_path / "out"))
    r = CliRunner().invoke(apply.app, ["review-master"])
    assert r.exit_code == 0, r.output
    assert "0 high, 0 medium, 0 low" in r.output
    r = CliRunner().invoke(apply.app, ["review-master", "--json"])
    data = json.loads(r.output)
    assert data["counts"]["high"] == 0 and data["rules"]


def test_cache_only_uses_earlier_answers_without_calls(master_dict, tmp_path):
    store = ReviewStore(db.connect(tmp_path / "a.db"))
    judge = FakeJudge({"Migrated 40 legacy tables": {"impact": ("", "No result.")}})
    review(parse_master(master_dict), llm=judge, store=store, model="m")
    calls = len(judge.calls)
    _bullet(master_dict, "acme-cicd-04")["en"] = "Introduced CI/CD with GitHub Actions for every data job, raising test coverage to 75%."
    rep = review(parse_master(master_dict), store=store, model="m", cache_only=True)
    assert len(judge.calls) == calls
    assert ("acme-delta-02", "impact") in {(f.item_id, f.rule) for f in rep.findings}
    assert rep.llm.unasked == 1 and rep.llm.asked == 0


def test_an_unreachable_model_stops_the_review(master, tmp_path):
    from cvtailor.llm import LLMError

    class Down:
        def extract(self, *a, **k):
            raise LLMError("API call failed: connection refused")
    with pytest.raises(LLMError, match="could not review"):
        review(master, llm=Down(), store=ReviewStore(db.connect(tmp_path / "a.db")), model="m")


# ---------------------------------------------------------------- desktop API

def test_desktop_review_dismiss_and_restore(make_ctx, master_dict, tmp_path, monkeypatch):
    from cvtailor.desktop import Api
    from tests.test_desktop import wait
    seeded_master = parse_master({**master_dict, "summaries": [
        {**master_dict["summaries"][0], "en": "Results-driven data engineer with 4 years on Databricks and Azure pipelines."},
        *master_dict["summaries"][1:]]})

    def factory():
        ctx = make_ctx()
        ctx._base_master = seeded_master
        return ctx
    desk = Api(factory)
    j = wait(desk, desk.review_master("cached"))
    assert j["error"] is None, j
    buzz = next(f for f in j["result"]["findings"] if f["rule"] == "buzzword")
    assert desk.review_dismiss(buzz, "keeping it")
    j = wait(desk, desk.review_master("cached"))
    assert buzz["key"] not in {f["key"] for f in j["result"]["findings"]}
    assert buzz["key"] in {f["key"] for f in j["result"]["dismissed"]}
    desk.review_undismiss(buzz["key"])
    j = wait(desk, desk.review_master("cached"))
    assert buzz["key"] in {f["key"] for f in j["result"]["findings"]}


def test_desktop_opens_only_the_rulebook_sources(make_ctx, monkeypatch):
    import webbrowser
    from cvtailor.desktop import Api
    opened = []
    monkeypatch.setattr(webbrowser, "open", opened.append)
    desk = Api(lambda: make_ctx())
    src = next(s for r in load_rules().rules for s in r.sources)
    assert desk.open_url(src) and opened == [src]
    assert not desk.open_url("file:///C:/Windows/system32/calc.exe") and len(opened) == 1


def test_a_quote_from_the_heading_keeps_the_finding_without_it(master_dict, tmp_path):
    master_dict["jobs"][0]["description"] = {"en": "Worked here for two years.", "pt": "Trabalhei aqui por dois anos."}
    judge = FakeJudge({"Worked here for two years": {"context": ("Acme Pagamentos", "Doesn't say what the company does.")}})
    rep = review(parse_master(master_dict), llm=judge, store=ReviewStore(db.connect(tmp_path / "a.db")), model="m")
    f = next(f for f in rep.findings if f.rule == "context")
    assert f.item_id == master_dict["jobs"][0]["id"] and f.quote == "" and rep.llm.dropped == 0
