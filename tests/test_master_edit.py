"""The builder's master editor: comment-preserving edits, validation before writing,
history and undo."""

import shutil
from pathlib import Path

import pytest

from cvtailor.master import load_master
from cvtailor.master_edit import EditError, MasterEditor
from cvtailor.schema import text_of

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "master.example.yaml"


@pytest.fixture
def ed(tmp_path):
    p = tmp_path / "master.yaml"
    shutil.copy(EXAMPLE, p)
    return MasterEditor(p, tmp_path / "history")


def test_round_trip_is_identical(ed):
    assert ed.dump(ed.load()) == ed.path.read_text(encoding="utf-8")


def test_update_text_keeps_comments_and_history(ed):
    before = ed.path.read_text(encoding="utf-8")
    m = ed.update("acme-delta-02", {"en": "Migrated 40 tables to Delta Lake.", "tags": "delta, data-modeling"})
    b = next(b for j in m.jobs for b in j.bullets if b.id == "acme-delta-02")
    assert b.get("en") == "Migrated 40 tables to Delta Lake." and b.tags == ["delta", "data-modeling"]
    after = ed.path.read_text(encoding="utf-8")
    assert "# Example master file." in after and "# Projects can have a context line" in after
    changed = [l for l in after.splitlines() if l not in before.splitlines()]
    assert len(changed) == 2  # only the edited lines differ
    assert ed.history_count() == 2  # Start (the file before) and the change


def test_invalid_change_is_rejected_and_file_untouched(ed):
    before = ed.path.read_text(encoding="utf-8")
    with pytest.raises(EditError, match="at least one tag"):
        ed.update("acme-delta-02", {"tags": ""})
    with pytest.raises(EditError, match="English text can't be empty"):
        ed.update("acme-delta-02", {"en": "  "})
    assert ed.path.read_text(encoding="utf-8") == before and ed.history_count() == 0


def test_add_move_delete_undo(ed):
    m, new_id = ed.add("bullet", "job-acme", {"en": "Built a pipeline monitor.", "pt": "Construí um monitor.",
                                              "tags": ["monitoring"]}, after="acme-delta-02")
    ids = [b.id for b in next(j for j in m.jobs if j.id == "job-acme").bullets]
    assert new_id.startswith("acme-") and ids[ids.index("acme-delta-02") + 1] == new_id
    m = ed.move(new_id, -1)
    ids = [b.id for b in next(j for j in m.jobs if j.id == "job-acme").bullets]
    assert ids.index(new_id) == ids.index("acme-delta-02") - 1
    m = ed.delete(new_id)
    assert new_id not in {b.id for j in m.jobs for b in j.bullets}
    m = ed.undo()  # brings the deleted bullet back
    assert new_id in {b.id for j in m.jobs for b in j.bullets}
    assert load_master(ed.path).jobs[0].bullets  # the file on disk is valid


def test_delete_refuses_when_an_alternative_points_at_it(ed):
    ed.add("bullet", "job-acme", {"id": "acme-delta-02b", "alt_of": "acme-delta-02", "en": "Short.",
                                  "pt": "Curto.", "tags": ["delta"]})
    with pytest.raises(EditError, match="acme-delta-02b"):
        ed.delete("acme-delta-02")


def test_skill_category_items_and_duplicate_id(ed):
    m = ed.update("skills-languages", {"items": ["Python", {"en": "SQL", "pt": "SQL"},
                                                 {"en": "Shell scripting", "pt": "Scripts shell"}]})
    cat = next(c for c in m.skills.hands_on if c.id == "skills-languages")
    assert [text_of(i, "en") for i in cat.items] == ["Python", "SQL", "Shell scripting"]
    assert isinstance(cat.items[1], str)  # the same text in every language is written once
    with pytest.raises(EditError, match="already used"):
        ed.add("summary", None, {"id": "sum-platform", "en": "x", "pt": "y", "tags": ["a"]})
    with pytest.raises(EditError, match="not in the master"):
        ed.update("nope", {"en": "x"})


def _bullets(m, job="job-acme"):
    return next(j for j in m.jobs if j.id == job).bullets


def test_make_main_swaps_a_version_with_its_original(ed):
    from cvtailor.master import alt_conflicts
    _, v1 = ed.add("bullet", "job-acme", {"id": "acme-delta-02v", "alt_of": ["acme-delta-02"], "en": "Moved 40 tables to Delta.",
                                          "pt": "Migrei 40 tabelas para Delta.", "tags": ["delta"]}, after="acme-delta-02")
    _, v2 = ed.add("bullet", "job-acme", {"id": "acme-delta-02v2", "alt_of": ["acme-delta-02"], "en": "Delta migration.",
                                          "pt": "Migração Delta.", "tags": ["delta"]}, after=v1)
    m, _ = ed.add("description", "job-acme", {"id": "acme-desc-delta", "alt_of": ["acme-delta-02"], "en": "Delta work.",
                                              "pt": "Trabalho Delta.", "tags": ["delta"]})
    texts = {b.id: b.get("en") for b in _bullets(m)}
    before = [b.id for b in _bullets(m)]

    m = ed.make_main(v1)
    bs = {b.id: b for b in _bullets(m)}
    order = [b.id for b in _bullets(m)]
    assert order.index(v1) == before.index("acme-delta-02") and order.index("acme-delta-02") == order.index(v1) + 1
    assert bs[v1].alt_of == [] and bs["acme-delta-02"].alt_of == [v1] and bs[v2].alt_of == [v1]
    assert {i: b.get("en") for i, b in bs.items()} == texts  # no text moves between ids
    desc = next(j for j in m.jobs if j.id == "job-acme").description_alts[0]
    assert desc.alt_of == [v1]
    cx = alt_conflicts(m)
    assert {"acme-delta-02", v2, "acme-desc-delta"} <= cx[v1] and v2 in cx["acme-delta-02"]
    assert load_master(ed.path) is not None
    ed.undo()
    assert [b.id for b in _bullets(load_master(ed.path))] == before


def test_make_main_refuses_what_it_cant_swap(ed):
    before = ed.path.read_text(encoding="utf-8")
    with pytest.raises(EditError, match="already a main item"):
        ed.make_main("acme-delta-02")
    with pytest.raises(EditError, match="not a job"):
        ed.make_main("job-acme")
    ed.add("bullet", "job-acme", {"id": "acme-merge", "alt_of": ["acme-delta-02", "acme-adf-03"], "en": "Both.",
                                  "pt": "Ambos.", "tags": ["delta"]})
    with pytest.raises(EditError, match="several items"):
        ed.make_main("acme-merge")
    assert ed.history_count() == 2 and before != ed.path.read_text(encoding="utf-8")


def test_a_rewording_of_a_former_original_conflicts_with_the_new_main():
    from cvtailor.master import alt_conflicts, load_master as lm
    m = lm(EXAMPLE)
    bullets = _bullets(m)
    orig = next(b for b in bullets if b.id == "acme-delta-02")
    main = orig.model_copy(update={"id": "acme-delta-02v", "alt_of": []})
    bullets.append(main)
    orig.alt_of = ["acme-delta-02v"]
    fact = orig.model_copy(update={"id": "fact-1", "alt_of": ["acme-delta-02"]})  # e.g. an approved rewording
    bullets.append(fact)
    assert "acme-delta-02v" in alt_conflicts(m)["fact-1"]


def test_move_skill_item_keeps_formatting(ed):
    doc = ed.load()
    cat = doc["skills"]["hands_on"][0]
    texts = [x if isinstance(x, str) else x["en"] for x in cat["items"]]
    before = ed.path.read_text(encoding="utf-8")
    m = ed.move_skill_item(cat["id"], texts[0], 2)
    c = next(c for c in m.skills.hands_on if c.id == cat["id"])
    got = [x if isinstance(x, str) else x.get("en") for x in c.items]
    assert got == [texts[1], texts[2], texts[0], *texts[3:]]
    after = ed.path.read_text(encoding="utf-8")
    assert "items: [Spark SQL, Delta Lake, PySpark, pandas]" in after  # still one flow line, unquoted
    assert len(after.splitlines()) == len(before.splitlines())
    with pytest.raises(EditError, match="not an item"):
        ed.move_skill_item(cat["id"], "Nope", 0)
    with pytest.raises(EditError, match="not a skill line"):
        ed.move_skill_item("acme-delta-02", texts[0], 0)


def test_reorder_puts_a_list_in_the_given_order_in_one_step(ed):
    before = [b.id for b in _bullets(load_master(ed.path))]
    new = [before[-1], *before[:-1]]
    m = ed.reorder(new)
    assert [b.id for b in _bullets(m)] == new and ed.history_count() == 2
    assert ed.dump(ed.load()) == ed.path.read_text(encoding="utf-8")
    with pytest.raises(EditError, match="missing"):
        ed.reorder(new[:-1])
    with pytest.raises(EditError, match="not in that list"):
        ed.reorder([*new, "sum-platform"])
    ed.undo()
    assert [b.id for b in _bullets(load_master(ed.path))] == before


def test_undo_and_redo_move_the_head_and_add_no_state(ed):
    v0 = ed.path.read_text(encoding="utf-8")
    ed.update("acme-delta-02", {"en": "First wording."})
    v1 = ed.path.read_text(encoding="utf-8")
    ed.update("acme-delta-02", {"en": "Second wording."})
    v2 = ed.path.read_text(encoding="utf-8")
    assert ed.history_count() == 3  # Start, and one state per change
    assert ed.undo_count() == 2 and not ed.can_redo()

    ed.undo()
    assert ed.path.read_text(encoding="utf-8") == v1
    assert ed.history_count() == 3  # an undo adds nothing
    assert ed.undo_count() == 1 and ed.redo_count() == 1
    ed.undo()
    assert ed.path.read_text(encoding="utf-8") == v0 and ed.undo_count() == 0 and ed.redo_count() == 2
    with pytest.raises(EditError, match="nothing to undo"):
        ed.undo()

    ed.redo()
    assert ed.path.read_text(encoding="utf-8") == v1 and ed.undo_count() == 1
    ed.redo()
    assert ed.path.read_text(encoding="utf-8") == v2 and ed.undo_count() == 2 and not ed.can_redo()
    with pytest.raises(EditError, match="nothing to redo"):
        ed.redo()
    assert ed.history_count() == 3


def test_a_command_after_an_undo_drops_the_undone_states(ed):
    from cvtailor.master_history import snapshots
    ed.update("acme-delta-02", {"en": "Undone, then replaced."})
    lost = ed.path.read_text(encoding="utf-8")
    ed.undo()
    assert ed.erases() == 1 and ed.erases(move=True) == 0
    ed.update("acme-adf-03", {"en": "Another change."})
    assert not ed.can_redo() and ed.erases() == 0
    assert ed.history_count() == 2  # Start and the new change; the undone state is gone
    assert lost not in [p.read_text(encoding="utf-8") for p in snapshots(ed.history)]


def test_goto_moves_the_head_back_and_forward(ed):
    v0 = ed.path.read_text(encoding="utf-8")
    ed.update("acme-delta-02", {"en": "One."})
    ed.update("acme-delta-02", {"en": "Two."})
    v2 = ed.path.read_text(encoding="utf-8")
    first, *_, last = ed.hist.stamps()
    ed.goto(first)
    assert ed.path.read_text(encoding="utf-8") == v0 and ed.undo_count() == 0 and ed.redo_count() == 2
    ed.goto(last)
    assert ed.path.read_text(encoding="utf-8") == v2 and ed.history_count() == 3
    with pytest.raises(EditError, match="unknown version"):
        ed.goto("../master")
    with pytest.raises(EditError, match="no longer in the history"):
        ed.goto("20000101-000000-1")


def test_an_outside_edit_is_kept_as_a_state_before_an_undo(ed):
    from cvtailor.master_history import OUTSIDE, list_history
    ed.update("acme-delta-02", {"en": "In the app."})
    v1 = ed.path.read_text(encoding="utf-8")
    outside = v1.replace("In the app.", "In a text editor.")
    ed.path.write_text(outside, encoding="utf-8", newline="")
    h = list_history(ed.path, ed.history)
    assert h["outside"] and h["undo"] == 2 and not h["redo"]
    ed.undo()  # keeps the outside edit as a state, then steps back from it
    assert ed.path.read_text(encoding="utf-8") == v1
    rows = list_history(ed.path, ed.history)["rows"]
    assert [(r["command"], r["pos"]) for r in rows] == [("Start", "past"), ("Edit", "head"), (OUTSIDE, "future")]
    ed.redo()
    assert ed.path.read_text(encoding="utf-8") == outside


def test_an_outside_edit_after_an_undo_drops_the_undone_states(ed):
    from cvtailor.master_history import OUTSIDE
    v0 = ed.path.read_text(encoding="utf-8")
    ed.update("acme-delta-02", {"en": "Undone."})
    ed.undo()
    ed.path.write_text(v0.replace("# Example master file.", "# Edited by hand."), encoding="utf-8", newline="")
    assert ed.erases(move=True) == 1  # the app asks before an undo here
    ed.undo()
    assert ed.path.read_text(encoding="utf-8") == v0
    assert [ed.hist.meta(s)["command"] for s in ed.hist.stamps()] == ["Start", OUTSIDE]


def test_history_lists_states_with_their_commands_and_the_head(ed):
    from cvtailor.master_history import history_detail, list_history
    ed.update("acme-delta-02", {"en": "Migrated 40 tables to Delta Lake."})
    _, new_id = ed.add("bullet", "job-acme", {"en": "Built a monitor.", "pt": "Construí um monitor.",
                                              "tags": ["monitoring"]})
    ed.move(new_id, -1)
    ed.delete(new_id)
    ed.undo()
    h = list_history(ed.path, ed.history)
    rows = h["rows"]
    assert [r["command"] for r in rows] == ["Start", "Edit", "Add", "Move", "Delete"]
    assert [r["pos"] for r in rows] == ["past", "past", "past", "head", "future"]
    assert h["undo"] == 3 and h["redo"] == 1 and h["head"] == rows[3]["stamp"]
    assert rows[0]["title"] == "master.yaml before the first change"
    assert rows[4]["title"] == f"Deleted bullet {new_id} in job-acme"
    assert rows[3]["title"] == "Reordered bullets in job-acme"
    d = history_detail(ed.path, ed.history, rows[1]["stamp"])
    edit = d["changes"][0]
    assert edit["label"] == "Changed bullet acme-delta-02 (en)"
    assert edit["fields"][0]["new"] == "Migrated 40 tables to Delta Lake."
    assert history_detail(ed.path, ed.history, rows[4]["stamp"])["changes"][0]["text"] == "Built a monitor."
    assert not history_detail(ed.path, ed.history, "../x")["ok"]


def test_old_snapshots_are_converted_into_states_once(tmp_path):
    import json
    from cvtailor.master_history import History
    v0 = EXAMPLE.read_text(encoding="utf-8")
    v1, v2 = v0.replace("# Example master file.", "# v1"), v0.replace("# Example master file.", "# v2")
    hist = tmp_path / "history"
    hist.mkdir()
    # the old format: each snapshot is the version before a change; the newest is only master.yaml
    (hist / "master-20261101-100000-00000000000000000001.yaml").write_text(v0, encoding="utf-8")
    (hist / "master-20261101-100001-00000000000000000002.yaml").write_text(v1, encoding="utf-8")
    (hist / "master-20261101-100001-00000000000000000002.json").write_text(
        json.dumps({"action": "undo", "target": "x"}), encoding="utf-8")
    (tmp_path / "master.yaml").write_text(v2, encoding="utf-8")
    h = History(hist, tmp_path / "master.yaml")
    stamps = h.stamps()
    assert [h.meta(s)["command"] for s in stamps] == ["Oldest kept version", "Edit", "Undo (old history)"]
    assert [h.text(s) for s in stamps] == [v0, v1, v2] and h.head() == stamps[-1]
    assert not h.outside() and h.state() == {"undo": 2, "redo": 0, "future": 0, "outside": False}
    assert History(hist, tmp_path / "master.yaml").stamps() == stamps  # not converted twice


def test_compare_reports_sections_and_moves():
    from cvtailor.master_history import compare
    old = {"profile": {"name": "A", "headline": {"en": "X"}},
           "jobs": [{"id": "j1", "bullets": [{"id": "b1", "en": "t"}]}, {"id": "j2", "bullets": [{"id": "b2", "en": "u"}]}]}
    new = {"profile": {"name": "A", "headline": {"en": "Y"}},
           "jobs": [{"id": "j1", "bullets": []}, {"id": "j2", "bullets": [{"id": "b2", "en": "u"}, {"id": "b1", "en": "t"}]}]}
    labels = [c["label"] for c in compare(old, new)]
    assert "Changed section profile (headline.en)" in labels
    assert "Moved bullet b1 from j1 to j2" in labels


def test_pruning_keeps_the_newest_states_with_their_sidecars(ed, monkeypatch):
    import cvtailor.master_edit as me
    monkeypatch.setattr(me, "HISTORY_KEEP", 2)
    ed.update("acme-delta-02", {"en": "A."})
    ed.update("acme-delta-02", {"en": "B."})
    ed.update("acme-delta-02", {"en": "C."})
    assert ed.history_count() == 2
    assert {p.stem for p in ed.history.glob("master-*.json")} == {p.stem for p in ed.history.glob("master-*.yaml")}
    ed.undo()
    assert "B." in ed.path.read_text(encoding="utf-8") and ed.undo_count() == 0


def test_delete_many_is_one_step_and_allows_a_version_with_its_original(ed):
    ed.add("bullet", "job-acme", {"id": "acme-delta-02v", "alt_of": ["acme-delta-02"], "en": "Short.",
                                  "pt": "Curto.", "tags": ["delta"]})
    with pytest.raises(EditError, match="acme-delta-02v"):
        ed.delete_many(["acme-delta-02"])
    with pytest.raises(EditError, match="whole job"):
        ed.delete_many(["acme-adf-03", "job-acme"])
    assert ed.history_count() == 2
    m = ed.delete_many(["acme-delta-02", "acme-delta-02v", "acme-streaming-06"])
    assert not {"acme-delta-02", "acme-delta-02v", "acme-streaming-06"} & {b.id for b in _bullets(m)}
    assert ed.history_count() == 3
    ed.undo()
    assert {"acme-delta-02", "acme-delta-02v", "acme-streaming-06"} <= {b.id for b in _bullets(load_master(ed.path))}
