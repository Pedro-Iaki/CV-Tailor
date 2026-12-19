"""The desktop app's API (no window), portable layout, settings and the Ollama checks."""

import io
import json
import time

import pytest

from cvtailor import config, ollama_setup
from cvtailor.desktop import Api, ensure_portable_layout, reload_settings
from tests.conftest import FakeClient, FakeRenderer


def wait(api, job_id, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        j = api.job_status(job_id)
        if j["done"]:
            return j
        time.sleep(0.05)
    raise AssertionError("job did not finish")


@pytest.fixture
def desk(make_ctx, selection_dict):
    client = FakeClient(selections=[selection_dict] * 3)
    renderer = FakeRenderer()

    def factory():
        return make_ctx(client=client, renderer=renderer)
    return Api(factory)


def test_new_cv_job_and_applications(desk, job_text):
    j = wait(desk, desk.new_cv(job_text, {"lang": "en"}))
    assert j["error"] is None, j
    r = j["result"]
    assert r["app_id"] == 1 and r["company"] == "Acme Pagamentos" and r["pdf"].endswith(".pdf")
    assert "unmatched" in r and any("tags:" in line for line in j["lines"])

    rows = desk.list_apps()
    assert [(x["id"], x["status"], x["lang"]) for x in rows] == [(1, "applied", "en")]
    desk.set_status(1, "interview")
    assert desk.list_apps()[0]["status"] == "interview"
    assert '<html lang="pt-BR">' in desk.preview(1, "pt")

    # same posting again: blocked unless allowed
    dup = wait(desk, desk.new_cv(job_text, {}))
    assert dup["error"] and "duplicate of #1" in dup["error"]
    ok = wait(desk, desk.new_cv(job_text, {"allow_duplicate": True}))
    assert ok["error"] is None and ok["result"]["app_id"] == 2


def test_dry_run_and_errors(desk, job_text):
    j = wait(desk, desk.new_cv(job_text, {"dry_run": True}))
    assert j["result"]["app_id"] is None and any("dry run" in line for line in j["lines"])
    assert desk.list_apps() == []
    bad = wait(desk, desk.new_cv("   ", {}))
    assert "empty" in bad["error"]
    assert desk.job_status("nope")["error"] == "unknown job"


def test_state_and_rating(desk, job_text):
    s = desk.get_state()
    assert s["master_ok"] and s["local"] is False and s["ollama"] is None
    assert [m["name"] for m in s["recommended"]] == ["qwen3.5:35b-a3b", "bge-m3"]
    wait(desk, desk.new_cv(job_text, {}))
    [item] = desk.rate_items()
    assert item["key"] == "app:1" and item["label"] == ""
    assert desk.rate("app:1", 4)["label"].startswith("application #1")
    assert desk.rate_summary()[0]["mean"] == 4.0


def test_broken_candidate_file_is_reported_not_fatal(desk, job_text):
    wait(desk, desk.new_cv(job_text, {}))
    cand_dir = desk._ctx().cfg.data_dir / "candidates"
    cand_dir.mkdir(parents=True, exist_ok=True)
    (cand_dir / "bad.jsonl").write_text('{"key": "x", "job_text": "j", "selection": {}, '
                                        '"master_path": "missing.yaml"}\n', encoding="utf-8")
    assert [i["key"] for i in desk.rate_items()] == ["app:1"]
    info = desk.rate_info()
    assert info["count"] == 1 and len(info["problems"]) == 1 and "bad.jsonl" in info["problems"][0]


def test_portable_layout_and_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("CV_PORTABLE", "1")
    monkeypatch.setenv("CV_APP_HOME", str(tmp_path))
    for k in ("CV_MODEL", "CV_LLM_REASONING", "CV_LLM_BASE_URL", "CV_DATA_DIR", "CV_OUTPUT_DIR"):
        monkeypatch.delenv(k, raising=False)
    assert config.default_dirs() == (tmp_path / "Data", tmp_path / "Output", tmp_path / "Data" / "settings.env")
    ensure_portable_layout()
    text = (tmp_path / "Data" / "settings.env").read_text(encoding="utf-8")
    assert "CV_MODEL=qwen3.5:35b-a3b" in text and (tmp_path / "Output").is_dir()
    reload_settings()
    cfg = config.Config.from_env()
    assert cfg.data_dir == tmp_path / "Data" and cfg.model == "qwen3.5:35b-a3b" and cfg.llm_reasoning == "none"

    api = Api()
    fields = {f["key"]: f for f in api.get_settings()["fields"]}
    assert fields["CV_MODEL"]["value"] == "qwen3.5:35b-a3b"
    monkeypatch.setattr(ollama_setup, "status", lambda base: {"running": False, "models": []})
    api.save_settings({"CV_MODEL": "lfm2.5:8b", "CV_LLM_REASONING": "", "NOT_A_SETTING": "x"})
    saved = (tmp_path / "Data" / "settings.env").read_text(encoding="utf-8")
    assert "CV_MODEL=lfm2.5:8b" in saved and "CV_LLM_REASONING" not in saved and "NOT_A_SETTING" not in saved
    cfg = config.Config.from_env()
    assert cfg.model == "lfm2.5:8b" and cfg.llm_reasoning is None


def test_ollama_status(monkeypatch):
    replies = {"/api/version": {"version": "0.40.16"},
               "/api/tags": {"models": [{"name": "qwen3.5:35b-a3b"}, {"name": "bge-m3:latest"}]}}

    def urlopen(url, timeout=None):
        path = url.split("11434", 1)[1]
        return io.BytesIO(json.dumps(replies[path]).encode())
    monkeypatch.setattr(ollama_setup.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(ollama_setup, "find_executable", lambda: None)
    s = ollama_setup.status("http://localhost:11434/v1")
    assert s["running"] and s["installed"] and s["version"] == "0.40.16"
    assert ollama_setup.has_model(s["models"], "bge-m3") and ollama_setup.has_model(s["models"], "qwen3.5:35b-a3b")
    assert not ollama_setup.has_model(s["models"], "lfm2.5:8b")

    def down(url, timeout=None):
        raise OSError("refused")
    monkeypatch.setattr(ollama_setup.urllib.request, "urlopen", down)
    s = ollama_setup.status(None)
    assert not s["running"] and not s["installed"] and s["server"] == "http://localhost:11434"


def test_ollama_pull_progress(monkeypatch):
    lines = [b'{"status":"pulling manifest"}\n', b'{"status":"downloading","completed":5,"total":10}\n',
             b'{"status":"success"}\n']
    monkeypatch.setattr(ollama_setup.urllib.request, "urlopen", lambda req, timeout=None: io.BytesIO(b"".join(lines)))
    seen = []
    ollama_setup.pull(None, "lfm2.5:8b", lambda s, d, t: seen.append((s, d, t)))
    assert seen == [("pulling manifest", 0, 0), ("downloading", 5, 10), ("success", 0, 0)]
    monkeypatch.setattr(ollama_setup.urllib.request, "urlopen",
                        lambda req, timeout=None: io.BytesIO(b'{"error":"model not found"}\n'))
    with pytest.raises(RuntimeError, match="not found"):
        ollama_setup.pull(None, "nope", lambda *a: None)


# ---------------------------------------------------------------- Master tab (builder)

@pytest.fixture
def bdesk(make_ctx, tmp_path, selection_dict):
    import dataclasses
    import shutil
    from cvtailor.pipeline import Context
    from tests.conftest import EXAMPLE_MASTER
    (tmp_path / "data").mkdir(exist_ok=True)
    mp = tmp_path / "data" / "master.yaml"
    shutil.copy(EXAMPLE_MASTER, mp)
    client, renderer = FakeClient(selections=[selection_dict] * 3), FakeRenderer()

    def factory():
        base = make_ctx(client=client, renderer=renderer)
        ctx = Context(dataclasses.replace(base.cfg, master_path=mp))
        ctx.llm, ctx.renderer = base.llm, renderer
        return ctx
    return Api(factory)


def test_builder_state_preview_and_fit(bdesk, selection_dict):
    st = bdesk.builder_state()
    assert st["master"]["profile"]["name"] == "Ana Souza" and st["undo"] == 0 and isinstance(st["conflicts"], dict)
    r = bdesk.builder_preview(selection_dict, "en")
    assert r["errors"] == [] and "Ana Souza" in r["html"]
    bad = {**selection_dict, "summary_id": "nope"}
    assert any("nope" in e for e in bdesk.builder_preview(bad, "en")["errors"])
    j = wait(bdesk, bdesk.builder_fit(selection_dict, "pt"))
    assert j["error"] is None and j["result"]["pages"] >= 1


def test_builder_edit_undo_and_delete_confirm(bdesk, selection_dict, job_text):
    r = bdesk.builder_edit("update", {"id": "acme-delta-02", "changes": {"en": "Migrated 40 tables."}})
    assert r["ok"] and r["undo"] == 1
    bullet = next(b for b in r["master"]["jobs"][0]["bullets"] if b["id"] == "acme-delta-02")
    assert bullet["en"] == "Migrated 40 tables."
    bad = bdesk.builder_edit("update", {"id": "acme-delta-02", "changes": {"tags": ""}})
    assert not bad["ok"] and bad["errors"]
    r = bdesk.builder_edit("undo", {})
    assert r["ok"] and r["undo"] == 0 and r["redo"]
    # the History panel: the undone state stays after the head, greyed out
    h = bdesk.master_history()
    assert [(row["command"], row["pos"]) for row in h["rows"]] == [("Start", "head"), ("Edit", "future")]
    d = bdesk.master_history_detail(h["rows"][1]["stamp"])
    assert d["ok"] and d["changes"][0]["fields"][0]["new"] == "Migrated 40 tables."
    assert not bdesk.master_history_detail("../x")["ok"]
    r = bdesk.builder_edit("goto", {"stamp": h["rows"][1]["stamp"]})
    assert r["ok"] and r["undo"] == 1 and not r["redo"]
    assert next(b for b in r["master"]["jobs"][0]["bullets"] if b["id"] == "acme-delta-02")["en"] == "Migrated 40 tables."
    assert bdesk.builder_edit("undo", {})["ok"]
    # a change now would drop the undone state: it asks first
    other = {"id": "acme-delta-02", "changes": {"en": "Other."}}
    r = bdesk.builder_edit("update", other)
    assert r == {"ok": False, "erase": 1, "steps": ["Edit: Changed bullet acme-delta-02 (en)"]}
    assert bdesk.builder_edit("redo", {})["ok"]  # moving the head drops nothing, so it doesn't ask
    assert bdesk.builder_edit("undo", {})["ok"]
    r = bdesk.builder_edit("update", {**other, "erase_ok": True})
    assert r["ok"] and r["undo"] == 1 and not r["redo"]
    assert [row["command"] for row in bdesk.master_history()["rows"]] == ["Start", "Edit"]
    # an item used by an application asks first
    assert wait(bdesk, bdesk.new_cv(job_text, {"lang": "en"}))["error"] is None
    r = bdesk.builder_edit("delete", {"id": "acme-delta-02"})
    assert r == {"ok": False, "confirm": [1]}
    r = bdesk.builder_edit("delete", {"id": "acme-delta-02", "force": True})
    assert r["ok"] and "acme-delta-02" not in {b["id"] for b in r["master"]["jobs"][0]["bullets"]}
    loaded = bdesk.builder_from_app(1)
    assert loaded["selection"]["summary_id"] == selection_dict["summary_id"]


def test_builder_make_main_keeps_applications(bdesk, selection_dict, job_text):
    r = bdesk.builder_edit("add", {"kind": "bullet", "parent": "job-acme", "after": "acme-delta-02",
                                   "data": {"id": "acme-delta-02v", "alt_of": ["acme-delta-02"], "en": "Moved 40 tables to Delta.",
                                            "pt": "Migrei 40 tabelas para Delta.", "tags": "delta"}})
    assert r["ok"]
    assert wait(bdesk, bdesk.new_cv(job_text, {"lang": "en"}))["error"] is None
    before = bdesk.builder_from_app(1)["selection"]
    r = bdesk.builder_edit("makemain", {"id": "acme-delta-02v"})
    assert r["ok"] and r["undo"] == 2
    bs = {b["id"]: b for b in r["master"]["jobs"][0]["bullets"]}
    assert bs["acme-delta-02v"]["alt_of"] == [] and bs["acme-delta-02"]["alt_of"] == ["acme-delta-02v"]
    assert "acme-delta-02v" in r["conflicts"]["acme-delta-02"]
    assert bdesk.builder_from_app(1)["selection"] == before
    assert bdesk.builder_preview(before, "en")["errors"] == []  # the stored CV still validates
    bad = bdesk.builder_edit("makemain", {"id": "acme-delta-02v"})
    assert not bad["ok"] and "already a main item" in bad["errors"][0]


def test_builder_reorder_and_delete_many(bdesk, job_text):
    ids = [b["id"] for b in bdesk.builder_state()["master"]["jobs"][0]["bullets"]]
    r = bdesk.builder_edit("reorder", {"ids": ids[::-1]})
    assert r["ok"] and r["undo"] == 1 and [b["id"] for b in r["master"]["jobs"][0]["bullets"]] == ids[::-1]
    assert not bdesk.builder_edit("reorder", {"ids": ids[1:]})["ok"]
    assert wait(bdesk, bdesk.new_cv(job_text, {"lang": "en"}))["error"] is None
    used = bdesk.builder_from_app(1)["selection"]["bullets"]["job-acme"]
    r = bdesk.builder_edit("deletemany", {"ids": [used[0], "acme-streaming-06"]})
    assert r == {"ok": False, "confirm": [1]}
    r = bdesk.builder_edit("deletemany", {"ids": [used[0], "acme-streaming-06"], "force": True})
    assert r["ok"] and r["undo"] == 2
    assert not {used[0], "acme-streaming-06"} & {b["id"] for b in r["master"]["jobs"][0]["bullets"]}


def test_builder_picks_round_trip(bdesk, selection_dict):
    assert bdesk.builder_picks() is None
    picks = {"selection": selection_dict, "lang": "pt", "app_id": None, "dirty": True}
    assert bdesk.builder_save_picks(picks) is True
    assert bdesk.builder_picks() == picks
    bdesk._picks_path().write_text("{broken", encoding="utf-8")
    assert bdesk.builder_picks() is None
    assert bdesk.builder_picks("default") is None  # the user's default is a separate file
    bdesk.builder_save_picks({"selection": selection_dict}, "default")
    assert bdesk.builder_picks("default") == {"selection": selection_dict} and bdesk.builder_picks() is None
    assert bdesk.builder_picks("../x") is None
    with pytest.raises(ValueError):
        bdesk.builder_save_picks({"selection": {}}, "../x")


def test_settings_have_layers_and_presets(tmp_path, monkeypatch):
    monkeypatch.setenv("CV_PORTABLE", "1")
    monkeypatch.setenv("CV_APP_HOME", str(tmp_path))
    ensure_portable_layout()
    s = Api().get_settings()
    levels = {f["key"]: f["level"] for f in s["fields"]}
    assert levels["CV_MODEL"] == "advanced" and levels["CV_PDF_NAME"] == "simple"
    assert set(s["presets"]["quality"]) == {"fast", "careful", "thorough"}
    assert s["presets"]["quality"]["thorough"]["CV_LLM_CAREFUL_REASONING"] == "default"


def test_careful_reasoning_default_means_model_default(monkeypatch):
    monkeypatch.setenv("CV_LLM_CAREFUL_REASONING", "default")
    assert config.Config.from_env().careful_reasoning == ""
    monkeypatch.delenv("CV_LLM_CAREFUL_REASONING")
    assert config.Config.from_env().careful_reasoning is None


def test_quality_presets_per_run(make_ctx):
    import dataclasses
    from cvtailor.desktop import PRESETS, current_quality, with_quality
    cfg = dataclasses.replace(make_ctx().cfg, llm_base_url="http://localhost:11434/v1", model="qwen3.5:35b-a3b")
    t = with_quality(cfg, "thorough")
    assert t.careful and t.model == ollama_setup.LONG_CONTEXT_MODEL and t.careful_reasoning == ""
    assert t.llm_max_tokens == 10000 and t.embed_model == "bge-m3"
    f = with_quality(t, "fast")
    assert not f.careful and f.model == ollama_setup.MAIN_MODEL and f.careful_reasoning is None
    assert with_quality(cfg, None) is cfg and with_quality(cfg, "nope") is cfg
    anthropic = dataclasses.replace(cfg, llm_base_url=None)
    assert with_quality(anthropic, "thorough") is anthropic
    assert current_quality(dict(PRESETS["quality"]["careful"])) == "careful"
    assert current_quality({"CV_MODEL": "something"}) == "custom"


def test_page_cache_cleared_but_local_storage_kept(tmp_path):
    from cvtailor.desktop import _clear_page_cache
    profile = tmp_path / "webview" / "EBWebView" / "Default"
    for d in ("Cache/Cache_Data", "Code Cache/js", "Local Storage/leveldb"):
        (profile / d).mkdir(parents=True)
        (profile / d / "f").write_text("x")
    _clear_page_cache(tmp_path / "webview")
    assert not (profile / "Cache").exists() and not (profile / "Code Cache").exists()
    assert (profile / "Local Storage" / "leveldb" / "f").exists()
    _clear_page_cache(tmp_path / "missing")  # first start: nothing there yet
