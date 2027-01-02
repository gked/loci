"""
Tests for the shared review-list logic in `api.py`: `review_list` (flatten,
deduplicate, order, page) and `apply_review_answer` (the answer mapping, one
undoable commit per note). Both the web page and the chat card will call these.
"""

import json

import pytest

from loci import api as vault_api
from loci import mcp_server as server
from loci.tools import vault_history


@pytest.fixture(autouse=True)
def history_on(monkeypatch):
    """Every write under test is a commit, so each answer is one undoable change
    and the results carry a `commit` hash."""
    monkeypatch.setenv("LOCI_VAULT_HISTORY", "1")
    vault_history.set_source("api")
    vault_history._stat_cache.clear()
    vault_history._last_error.clear()
    vault_history._last_walk.clear()
    yield
    vault_history.set_source("api")


def _save(title, type="document", relations=None, needs_user_review=None, extra=None, allow_duplicate=False):
    """Save a note through the real write path; assert it was written, not
    refused by validation."""
    extra = dict(extra or {})
    if type == "document":
        extra.setdefault("status", "draft")
        extra.setdefault("subtype", "note")
    elif type == "task":
        extra.setdefault("status", "todo")
        extra.setdefault("subtype", "chore")
    elif type == "entity":
        extra.setdefault("subtype", "person")
    if needs_user_review:
        extra["needs_user_review"] = needs_user_review
    result = vault_api.save(
        type=type,
        title=title,
        body=f"Body for {title}.",
        relations=relations or [],
        extra_fields=extra or None,
        allow_duplicate=allow_duplicate,
    )
    assert "errors" not in result, result
    return result


def _rel_item(uid, reason, added):
    return {"item": "relation", "uid": uid, "reason": reason, "added": added}


def _dup_item(uid, reason, added):
    return {"item": "duplicate", "uid": uid, "reason": reason, "added": added}


def _task_item(reason, added):
    return {"item": "task", "reason": reason, "added": added}


def _node_item(reason, added):
    return {"item": "node", "reason": reason, "added": added}


def _entity(title, allow_duplicate=False):
    return _save(
        title,
        type="entity",
        extra={"subtype": "person"},
        allow_duplicate=allow_duplicate,
    )


# ---------------------------------------------------------------------------
# review_list
# ---------------------------------------------------------------------------

def test_review_list_flattens_and_dedupes(tmp_vault):
    matt = _entity("Matt Miller")
    call = _save(
        "Pricing Call",
        relations=[{"uid": matt["uid"], "type": "relates-to"}],
        needs_user_review=[_rel_item(matt["uid"], "only first name 'Matt'", "2026-12-20")],
    )
    followup = _save(
        "Pricing Follow-up",
        relations=[{"uid": matt["uid"], "type": "relates-to"}],
        needs_user_review=[_rel_item(matt["uid"], "only first name 'Matt'", "2026-12-21")],
    )
    _save("Send the plan", type="task", needs_user_review=[_task_item("user said 'maybe'", "2026-12-19")])
    _save("Meeting Notes", needs_user_review=[_node_item("is this a document?", "2026-12-18")])

    result = vault_api.review_list()

    assert result["total"] == 3          # relation (deduped to one), task, node
    assert result["offset"] == 0
    assert result["limit"] == 5
    assert result["next_offset"] is None

    by_kind = {e["kind"]: e for e in result["entries"]}

    relation = by_kind["relation"]
    assert relation["reason"] == "only first name 'Matt'"
    assert relation["target"] == {
        "uid": matt["uid"],
        "title": "Matt Miller",
        "type": "entity",
        "subtype": "person",
    }
    assert relation["answers"] == ["Yes", "Another <type>", "Remove the link", "Someone else"]
    note_uids = {n["uid"] for n in relation["notes"]}
    assert note_uids == {call["uid"], followup["uid"]}   # two notes, one question

    assert by_kind["task"]["answers"] == ["Yes, keep", "Edit", "Delete"]
    assert by_kind["node"]["answers"] == ["Yes, it is this type", "Change type", "Delete"]


def test_review_list_carries_the_question_and_note_type_per_kind(tmp_vault):
    """Each entry carries the question its kind asks, and the target/note `type`
    and `subtype` the surfaces render alongside the title — so a `node` entry's
    note is concrete."""
    matt = _entity("Matt Miller")
    _save(
        "Pricing Call",
        relations=[{"uid": matt["uid"], "type": "relates-to"}],
        needs_user_review=[_rel_item(matt["uid"], "only first name 'Matt'", "2026-12-20")],
    )
    original = _save("The Original", type="document")
    _save(
        "The Original",
        needs_user_review=[_dup_item(original["uid"], "a note with this title already exists", "2026-12-17")],
        allow_duplicate=True,
    )
    _save("Send the plan", type="task", needs_user_review=[_task_item("user said 'maybe'", "2026-12-19")])
    _save("Meeting Notes", needs_user_review=[_node_item("is this a document?", "2026-12-18")])

    by_kind = {e["kind"]: e for e in vault_api.review_list()["entries"]}

    assert by_kind["relation"]["question"] == "What does it belong to?"
    assert by_kind["duplicate"]["question"] == "Do I already have it?"
    assert by_kind["task"]["question"] == "Do you want this task or project?"
    assert by_kind["node"]["question"] == "Do you want to keep this note?"

    assert by_kind["relation"]["target"]["type"] == "entity"
    assert by_kind["relation"]["target"]["subtype"] == "person"
    assert by_kind["duplicate"]["target"]["type"] == "document"
    assert by_kind["duplicate"]["answers"] == ["Keep both", "Merge"]
    assert by_kind["task"]["notes"][0]["type"] == "task"
    assert by_kind["task"]["notes"][0]["subtype"] == "chore"
    assert by_kind["node"]["notes"][0]["type"] == "document"
    assert by_kind["node"]["notes"][0]["subtype"] == "note"


def test_node_question_is_neutral_for_a_non_task_or_project_note(tmp_vault):
    """A `node` item on a note that is not a task/project — an entity the agent
    was unsure about — asks the neutral question and carries the note's subtype,
    so a person surfaces as "person · entity" rather than just "entity"."""
    _save("Some Person", type="entity", needs_user_review=[_node_item("is this a person?", "2026-12-18")])

    entry = vault_api.review_list()["entries"][0]

    assert entry["kind"] == "node"
    assert entry["question"] == "Do you want to keep this note?"
    assert entry["notes"][0]["type"] == "entity"
    assert entry["notes"][0]["subtype"] == "person"
    # The plain-text fallback renders the subtype alongside the type.
    assert "person · entity" in server._review_list_text(vault_api.review_list())


def test_node_question_stays_task_project_for_a_task_or_project_note(tmp_vault):
    """A `node` item on a project (or task) note still asks the task/project
    question, not the neutral one."""
    _save("Atlas", type="project", extra={"status": "active"},
          needs_user_review=[_node_item("is this a project?", "2026-12-18")])

    entry = vault_api.review_list()["entries"][0]

    assert entry["kind"] == "node"
    assert entry["question"] == "Do you want this task or project?"
    assert entry["notes"][0]["type"] == "project"


def test_task_items_never_merge_across_notes(tmp_vault):
    """Two notes each carrying a `task` item with the same reason are two
    entries, and deleting one removes only that note."""
    one = _save("Task One", type="task", needs_user_review=[_task_item("user said 'maybe'", "2026-12-19")])
    two = _save("Task Two", type="task", needs_user_review=[_task_item("user said 'maybe'", "2026-12-19")])

    tasks = [e for e in vault_api.review_list()["entries"] if e["kind"] == "task"]

    assert len(tasks) == 2
    for entry in tasks:
        assert len(entry["notes"]) == 1          # each note's item is its own entry
    assert {e["notes"][0]["title"] for e in tasks} == {"Task One", "Task Two"}

    # Delete one entry; only that note goes, the other keeps its item.
    target = next(e for e in tasks if e["notes"][0]["title"] == "Task One")
    other = next(e for e in tasks if e["notes"][0]["title"] == "Task Two")
    result = vault_api.apply_review_answer(
        "task", None, "Delete", [target["notes"][0]["uid"]], "user said 'maybe'"
    )
    assert result["deleted"] is True
    fm, _ = _frontmatter(other["notes"][0]["uid"])
    assert fm["needs_user_review"][0]["item"] == "task"


def test_review_list_orders_referenced_items_first(tmp_vault):
    matt = _entity("Matt Miller")
    jane = _entity("Jane Doe")

    # Two notes share one question about Matt; a third note links to Matt for real.
    _save(
        "Pricing Call",
        relations=[{"uid": matt["uid"], "type": "relates-to"}],
        needs_user_review=[_rel_item(matt["uid"], "only first name 'Matt'", "2026-12-20")],
    )
    _save(
        "Pricing Follow-up",
        relations=[{"uid": matt["uid"], "type": "relates-to"}],
        needs_user_review=[_rel_item(matt["uid"], "only first name 'Matt'", "2026-12-21")],
    )
    _save("Matt's Bio", relations=[{"uid": matt["uid"], "type": "mentions"}])
    # Jane is referenced by nobody else.
    _save(
        "Coffee with Jane",
        relations=[{"uid": jane["uid"], "type": "relates-to"}],
        needs_user_review=[_rel_item(jane["uid"], "first name 'Jane'", "2026-12-22")],
    )
    _save("Send the plan", type="task", needs_user_review=[_task_item("user said 'maybe'", "2026-12-19")])
    _save("Meeting Notes", needs_user_review=[_node_item("is this a document?", "2026-12-18")])

    entries = vault_api.review_list()["entries"]

    # Matt's target is used by another note, so its question comes first. The
    # unreferenced items follow by `added`: node, task, then the Jane relation.
    assert entries[0]["target"]["uid"] == matt["uid"]
    assert [e["kind"] for e in entries[1:]] == ["node", "task", "relation"]


def test_a_node_item_other_notes_use_sorts_before_an_unused_relation(tmp_vault):
    """A project with a `node` item that three notes link to sorts before a
    relation item with no links — the reference count orders every kind."""
    proj = _save(
        "Atlas",
        type="project",
        extra={"status": "active"},
        needs_user_review=[_node_item("is this a project?", "2026-12-18")],
    )
    for i in range(3):
        _save(f"Atlas Link {i}", relations=[{"uid": proj["uid"], "type": "relates-to"}])
    matt = _entity("Matt Miller")
    _save(
        "Coffee with Matt",
        relations=[{"uid": matt["uid"], "type": "relates-to"}],
        needs_user_review=[_rel_item(matt["uid"], "only first name 'Matt'", "2026-12-20")],
    )

    entries = vault_api.review_list()["entries"]

    assert [e["kind"] for e in entries] == ["node", "relation"]
    assert entries[0]["notes"][0]["uid"] == proj["uid"]


def test_review_list_pages(tmp_vault):
    for i in range(6):
        _save(f"Task {i}", type="task", needs_user_review=[_task_item(f"maybe {i}", "2026-12-19")])

    page1 = vault_api.review_list(offset=0, limit=5)
    assert page1["total"] == 6
    assert len(page1["entries"]) == 5
    assert page1["next_offset"] == 5

    page2 = vault_api.review_list(offset=5, limit=5)
    assert len(page2["entries"]) == 1
    assert page2["next_offset"] is None


def test_review_list_rejects_bad_page_args(tmp_vault):
    with pytest.raises(ValueError):
        vault_api.review_list(offset=-1)
    with pytest.raises(ValueError):
        vault_api.review_list(limit=0)


def test_review_list_skips_a_non_utf8_file(tmp_vault):
    """One non-UTF-8 .md file must not hide every other open question: the walk
    skips it and lists the readable notes."""
    _save("Send the plan", type="task", needs_user_review=[_task_item("user said 'maybe'", "2026-12-19")])
    # A .md whose bytes are not valid UTF-8, dropped straight into the vault.
    (tmp_vault / "binary-note.md").write_bytes(b"\xff\xfe\x00\x01not text")

    result = vault_api.review_list()

    assert result["total"] == 1
    assert result["entries"][0]["kind"] == "task"
    assert result["entries"][0]["notes"][0]["title"] == "Send the plan"


def test_review_list_skips_a_non_list_relations_field(tmp_vault):
    """A hand-edited `relations: 5` (not a list) must not crash the walk: the
    relation scan is skipped and the other open questions still list."""
    _save("Send the plan", type="task", needs_user_review=[_task_item("user said 'maybe'", "2026-12-19")])
    (tmp_vault / "bad-relations.md").write_text(
        "---\n"
        "uid: bad00001\n"
        "type: document\n"
        "subtype: note\n"
        "title: Hand-edited relations\n"
        "relations: 5\n"
        "---\n\n"
        "Body.\n",
        encoding="utf-8",
    )

    result = vault_api.review_list()

    assert result["total"] == 1
    assert result["entries"][0]["kind"] == "task"
    assert result["entries"][0]["notes"][0]["title"] == "Send the plan"


def test_review_list_skips_an_impossible_date(tmp_vault):
    """An impossible YAML date (`added: 2026-02-30`) parses to a ValueError, not a
    YAMLError; the walk must skip that file too, not crash the whole list."""
    _save("Send the plan", type="task", needs_user_review=[_task_item("user said 'maybe'", "2026-12-19")])
    (tmp_vault / "bad-date.md").write_text(
        "---\n"
        "uid: 0bad0001\n"
        "type: document\n"
        "subtype: note\n"
        "title: Impossible date\n"
        "needs_user_review:\n"
        "  - item: task\n"
        "    reason: user said 'maybe'\n"
        "    added: 2026-02-30\n"
        "---\n\n"
        "Body.\n",
        encoding="utf-8",
    )

    result = vault_api.review_list()

    assert result["total"] == 1
    assert result["entries"][0]["kind"] == "task"
    assert result["entries"][0]["notes"][0]["title"] == "Send the plan"


def test_review_list_text_fallback_includes_uids(tmp_vault):
    """The plain-text fallback carries the note and target uids, so the agent can
    apply an answer from the text list alone (not only from the card)."""
    matt = _entity("Matt Miller")
    note = _save(
        "Pricing Call",
        relations=[{"uid": matt["uid"], "type": "relates-to"}],
        needs_user_review=[_rel_item(matt["uid"], "only first name 'Matt'", "2026-12-20")],
    )

    text = server._review_list_text(vault_api.review_list())

    assert matt["uid"] in text          # the target uid
    assert note["uid"] in text          # the note uid
    assert "target uid" in text
    assert "note " in text


def test_review_list_text_includes_the_question_and_types(tmp_vault):
    """The plain-text fallback shows the question and both the target's and the
    note's type, so an agent reading only text still sees what it is asking."""
    matt = _entity("Matt Miller")
    note = _save(
        "Pricing Call",
        relations=[{"uid": matt["uid"], "type": "relates-to"}],
        needs_user_review=[_rel_item(matt["uid"], "only first name 'Matt'", "2026-12-20")],
    )

    text = server._review_list_text(vault_api.review_list())

    assert "What does it belong to?" in text
    assert "entity" in text            # the target's type
    assert "document" in text          # the note's type


def test_review_list_text_quotes_the_reason_exactly(tmp_vault):
    """The plain-text list prints the reason JSON-quoted, whitespace and newlines
    intact, so the agent passes it back verbatim and the server's match holds."""
    reason = "  keep this\nline two  "
    _save("Exact reason", type="task", needs_user_review=[_task_item(reason, "2026-12-19")])

    entry = vault_api.review_list()["entries"][0]
    text = server._review_list_text(vault_api.review_list())

    assert entry["reason"] == reason                 # the reason round-trips verbatim
    assert json.dumps(reason, ensure_ascii=False) in text


# ---------------------------------------------------------------------------
# apply_review_answer — relation
# ---------------------------------------------------------------------------

def test_relation_yes_keeps_the_link(tmp_vault):
    matt = _entity("Matt Miller")
    note = _save(
        "Pricing Call",
        relations=[{"uid": matt["uid"], "type": "relates-to"}],
        needs_user_review=[_rel_item(matt["uid"], "only first name 'Matt'", "2026-12-20")],
    )

    result = vault_api.apply_review_answer(
        "relation", matt["uid"], "Yes", [note["uid"]], "only first name 'Matt'"
    )

    assert result["resolved"] is True
    assert result["notes"][0]["removed"]["item"] == "relation"
    assert result["notes"][0]["remaining"] == 0
    # The relation edge stays, and the item is gone.
    fm, _ = _frontmatter(note["uid"])
    assert fm.get("relations") == [{"uid": matt["uid"], "type": "relates-to"}]
    assert "needs_user_review" not in fm


def test_relation_remove_link_drops_edge_and_item(tmp_vault):
    matt = _entity("Matt Miller")
    note = _save(
        "Pricing Call",
        relations=[{"uid": matt["uid"], "type": "relates-to"}],
        needs_user_review=[_rel_item(matt["uid"], "only first name 'Matt'", "2026-12-20")],
    )

    before = len(vault_api.history(note["uid"]))
    result = vault_api.apply_review_answer(
        "relation", matt["uid"], "Remove the link", [note["uid"]], "only first name 'Matt'"
    )

    assert result["unlinked"] is True
    assert result["from"] == matt["uid"]
    fm, _ = _frontmatter(note["uid"])
    assert fm.get("relations") == []
    assert "needs_user_review" not in fm
    # One commit, undoable.
    assert len(vault_api.history(note["uid"])) == before + 1
    lc = vault_api.last_change()
    assert lc["undoable"] is True
    assert lc["subject"].startswith("Remove review relation")

    vault_api.undo_last_change(lc["commit"])
    fm, _ = _frontmatter(note["uid"])
    assert fm.get("relations") == [{"uid": matt["uid"], "type": "relates-to"}]
    assert fm["needs_user_review"][0]["item"] == "relation"


def test_relation_remove_link_is_one_commit_across_all_notes(tmp_vault):
    """Three notes sharing one relation question: answering "Remove the link"
    once makes one commit, and one undo_last_change restores all three."""
    matt = _entity("Matt Miller")
    notes = [
        _save(
            title,
            relations=[{"uid": matt["uid"], "type": "relates-to"}],
            needs_user_review=[_rel_item(matt["uid"], "only first name 'Matt'", "2026-12-20")],
        )
        for title in ("Pricing Call", "Pricing Follow-up", "Pricing Recap")
    ]
    note_uids = [n["uid"] for n in notes]

    before = {uid: len(vault_api.history(uid)) for uid in note_uids}
    result = vault_api.apply_review_answer(
        "relation", matt["uid"], "Remove the link", note_uids, "only first name 'Matt'"
    )

    assert result["unlinked"] is True
    assert set(result["note_uids"]) == set(note_uids)
    for uid in note_uids:
        fm, _ = _frontmatter(uid)
        assert fm.get("relations") == []
        assert "needs_user_review" not in fm

    # Exactly one new commit, covering every note.
    lc = vault_api.last_change()
    assert lc["undoable"] is True
    assert lc["subject"].startswith("Remove review relation")
    assert len(lc["files"]) == len(note_uids)
    for uid in note_uids:
        assert len(vault_api.history(uid)) == before[uid] + 1

    vault_api.undo_last_change(lc["commit"])
    for uid in note_uids:
        fm, _ = _frontmatter(uid)
        assert fm.get("relations") == [{"uid": matt["uid"], "type": "relates-to"}]
        assert fm["needs_user_review"][0]["item"] == "relation"


def test_relation_another_returns_candidates_without_writing(tmp_vault):
    matt = _entity("Matt Miller")
    matt_again = _entity("Matt Miller", allow_duplicate=True)
    matt_smith = _entity("Matt Smith")
    note = _save(
        "Pricing Call",
        relations=[{"uid": matt["uid"], "type": "relates-to"}],
        needs_user_review=[_rel_item(matt["uid"], "only first name 'Matt'", "2026-12-20")],
    )

    result = vault_api.apply_review_answer(
        "relation", matt["uid"], "Another <type>", [note["uid"]], "only first name 'Matt'", extra=None
    )

    uids = {c["uid"] for c in result["candidates"]}
    assert matt_again["uid"] in uids
    assert matt_smith["uid"] in uids
    assert matt["uid"] not in uids       # the target itself is not a candidate
    # No write: the item is still there.
    fm, _ = _frontmatter(note["uid"])
    assert fm["needs_user_review"][0]["item"] == "relation"


def test_relation_another_lists_same_type_nodes_not_only_entities(tmp_vault):
    """A relation "Another <type>" answer lists other nodes of the SAME type as
    the target: a project target lists other projects, not just entities."""
    proj = _save("Atlas", type="project", extra={"status": "active"})
    proj_again = _save("Atlas", type="project", extra={"status": "active"}, allow_duplicate=True)
    note = _save(
        "Atlas Plan",
        relations=[{"uid": proj["uid"], "type": "relates-to"}],
        needs_user_review=[_rel_item(proj["uid"], "only first name 'Atlas'", "2026-12-20")],
    )

    result = vault_api.apply_review_answer(
        "relation", proj["uid"], "Another <type>", [note["uid"]], "only first name 'Atlas'", extra=None
    )

    uids = {c["uid"] for c in result["candidates"]}
    assert proj_again["uid"] in uids
    assert proj["uid"] not in uids       # the target itself is not a candidate
    assert all(c["type"] == "project" for c in result["candidates"])
    # No write: the item is still there.
    fm, _ = _frontmatter(note["uid"])
    assert fm["needs_user_review"][0]["item"] == "relation"


def test_relation_another_lists_only_the_targets_subtype(tmp_vault):
    """A `person` target lists only other `person` entities — not an
    `organization` sharing a first word."""
    matt = _entity("Matt Miller")                     # subtype person
    matt_smith = _entity("Matt Smith")                # subtype person → candidate
    matt_co = _save("Matt Corporation", type="entity", extra={"subtype": "organization"})
    note = _save(
        "Pricing Call",
        relations=[{"uid": matt["uid"], "type": "relates-to"}],
        needs_user_review=[_rel_item(matt["uid"], "only first name 'Matt'", "2026-12-20")],
    )

    result = vault_api.apply_review_answer(
        "relation", matt["uid"], "Another <type>", [note["uid"]], "only first name 'Matt'", extra=None
    )

    uids = {c["uid"] for c in result["candidates"]}
    assert matt_smith["uid"] in uids
    assert matt_co["uid"] not in uids                # same first word, wrong subtype
    assert matt["uid"] not in uids                   # the target itself


def test_review_list_text_fills_the_answer_with_the_target_subtype(tmp_vault):
    """The plain-text answer label says "Another person", not "Another entity",
    when the target has a subtype."""
    matt = _entity("Matt Miller")                     # subtype person
    _save(
        "Pricing Call",
        relations=[{"uid": matt["uid"], "type": "relates-to"}],
        needs_user_review=[_rel_item(matt["uid"], "only first name 'Matt'", "2026-12-20")],
    )

    text = server._review_list_text(vault_api.review_list())

    assert "Another person" in text
    assert "Another entity" not in text


def test_relation_another_does_not_offer_the_note_itself(tmp_vault):
    """A note whose own type/name match the target must not be offered as its own
    replacement: a relation cannot be re-pointed at the note carrying it."""
    matt = _entity("Matt Miller")
    note = _save(
        "Matt Smith",
        type="entity",
        relations=[{"uid": matt["uid"], "type": "relates-to"}],
        needs_user_review=[_rel_item(matt["uid"], "only first name 'Matt'", "2026-12-20")],
    )

    result = vault_api.apply_review_answer(
        "relation", matt["uid"], "Another <type>", [note["uid"]], "only first name 'Matt'", extra=None
    )

    uids = {c["uid"] for c in result["candidates"]}
    assert matt["uid"] not in uids       # the target itself
    assert note["uid"] not in uids       # the note asking the question


def test_relation_yes_refuses_a_self_link(tmp_vault):
    """A relation "Yes" `extra` equal to the note's own uid is a self-link and is
    refused before any write."""
    matt = _entity("Matt Miller")
    note = _save(
        "Pricing Call",
        relations=[{"uid": matt["uid"], "type": "relates-to"}],
        needs_user_review=[_rel_item(matt["uid"], "only first name 'Matt'", "2026-12-20")],
    )

    with pytest.raises(ValueError, match="different note"):
        vault_api.apply_review_answer(
            "relation", matt["uid"], "Yes", [note["uid"]], "only first name 'Matt'", extra=note["uid"]
        )
    # Nothing was changed.
    fm, _ = _frontmatter(note["uid"])
    assert fm.get("relations") == [{"uid": matt["uid"], "type": "relates-to"}]
    assert fm["needs_user_review"][0]["item"] == "relation"


def test_relation_another_with_extra_stores_the_typed_name(tmp_vault):
    matt = _entity("Matt Miller")
    note = _save(
        "Pricing Call",
        relations=[{"uid": matt["uid"], "type": "relates-to"}],
        needs_user_review=[_rel_item(matt["uid"], "only first name 'Matt'", "2026-12-20")],
    )

    result = vault_api.apply_review_answer(
        "relation", matt["uid"], "Another <type>", [note["uid"]], "only first name 'Matt'", extra="New Name"
    )

    assert result["stored_edit"] is True
    assert result["edit"] == {"entity": "New Name"}
    assert "candidates" not in result
    fm, _ = _frontmatter(note["uid"])
    items = fm["needs_user_review"]
    assert items[0]["item"] == "relation"
    assert items[0]["edit"] == {"entity": "New Name"}
    # Nothing re-linked yet: the daily run creates the entity and links it.
    assert fm.get("relations") == [{"uid": matt["uid"], "type": "relates-to"}]


def test_relation_yes_with_extra_relinks(tmp_vault):
    matt = _entity("Matt Miller")
    matt_again = _entity("Matt Miller", allow_duplicate=True)
    note = _save(
        "Pricing Call",
        relations=[{"uid": matt["uid"], "type": "relates-to"}],
        needs_user_review=[_rel_item(matt["uid"], "only first name 'Matt'", "2026-12-20")],
    )

    result = vault_api.apply_review_answer(
        "relation", matt["uid"], "Yes", [note["uid"]], "only first name 'Matt'", extra=matt_again["uid"]
    )

    assert result["relinked"] is True
    assert result["to"] == matt_again["uid"]
    fm, _ = _frontmatter(note["uid"])
    assert fm.get("relations") == [{"uid": matt_again["uid"], "type": "relates-to"}]
    assert "needs_user_review" not in fm


def test_relation_yes_with_extra_does_not_duplicate_an_existing_link(tmp_vault):
    """A "Yes" + replacement that re-points an edge to a target the note already
    links to must write that link once, not twice."""
    matt = _entity("Matt Miller")
    matt_again = _entity("Matt Miller", allow_duplicate=True)
    note = _save(
        "Pricing Call",
        relations=[
            {"uid": matt["uid"], "type": "relates-to"},
            {"uid": matt_again["uid"], "type": "relates-to"},
        ],
        needs_user_review=[_rel_item(matt["uid"], "only first name 'Matt'", "2026-12-20")],
    )

    result = vault_api.apply_review_answer(
        "relation", matt["uid"], "Yes", [note["uid"]], "only first name 'Matt'", extra=matt_again["uid"]
    )

    assert result["relinked"] is True
    assert result["to"] == matt_again["uid"]
    fm, _ = _frontmatter(note["uid"])
    assert fm.get("relations") == [{"uid": matt_again["uid"], "type": "relates-to"}]
    assert "needs_user_review" not in fm


def test_relation_yes_extra_must_be_an_existing_uid(tmp_vault):
    """A relation "Yes" `extra` is a replacement target: refuse anything that is
    not the 8-hex uid of an existing note."""
    matt = _entity("Matt Miller")
    note = _save(
        "Pricing Call",
        relations=[{"uid": matt["uid"], "type": "relates-to"}],
        needs_user_review=[_rel_item(matt["uid"], "only first name 'Matt'", "2026-12-20")],
    )

    with pytest.raises(ValueError, match="8-hex uid"):
        vault_api.apply_review_answer(
            "relation", matt["uid"], "Yes", [note["uid"]], "only first name 'Matt'", extra="not a uid"
        )
    with pytest.raises(ValueError, match="8-hex uid"):
        vault_api.apply_review_answer(
            "relation", matt["uid"], "Yes", [note["uid"]], "only first name 'Matt'", extra="deadbeef"
        )
    # Nothing was changed.
    fm, _ = _frontmatter(note["uid"])
    assert fm.get("relations") == [{"uid": matt["uid"], "type": "relates-to"}]
    assert fm["needs_user_review"][0]["item"] == "relation"


def test_relation_someone_else_stores_the_entity_name(tmp_vault):
    matt = _entity("Matt Miller")
    note = _save(
        "Pricing Call",
        relations=[{"uid": matt["uid"], "type": "relates-to"}],
        needs_user_review=[_rel_item(matt["uid"], "only first name 'Matt'", "2026-12-20")],
    )

    result = vault_api.apply_review_answer(
        "relation", matt["uid"], "Someone else", [note["uid"]], "only first name 'Matt'", extra="Matt Jones"
    )

    assert result["stored_edit"] is True
    assert result["edit"] == {"entity": "Matt Jones"}
    fm, _ = _frontmatter(note["uid"])
    items = fm["needs_user_review"]
    assert items[0]["item"] == "relation"
    assert items[0]["edit"] == {"entity": "Matt Jones"}
    # Nothing re-linked yet: the daily run creates the entity and links it.
    assert fm.get("relations") == [{"uid": matt["uid"], "type": "relates-to"}]


def test_relation_someone_else_refuses_empty_text(tmp_vault):
    matt = _entity("Matt Miller")
    note = _save(
        "Pricing Call",
        relations=[{"uid": matt["uid"], "type": "relates-to"}],
        needs_user_review=[_rel_item(matt["uid"], "only first name 'Matt'", "2026-12-20")],
    )

    with pytest.raises(ValueError, match="needs the new entity's name"):
        vault_api.apply_review_answer(
            "relation", matt["uid"], "Someone else", [note["uid"]], "only first name 'Matt'", extra="   "
        )
    fm, _ = _frontmatter(note["uid"])
    assert "edit" not in fm["needs_user_review"][0]


# ---------------------------------------------------------------------------
# apply_review_answer — duplicate
# ---------------------------------------------------------------------------

def test_duplicate_keep_both_resolves(tmp_vault):
    original = _save("The Original", type="document")
    note = _save(
        "The Original",
        needs_user_review=[_dup_item(original["uid"], "a note with this title already exists", "2026-12-17")],
        allow_duplicate=True,
    )

    result = vault_api.apply_review_answer(
        "duplicate", original["uid"], "Keep both", [note["uid"]], "a note with this title already exists"
    )

    assert result["resolved"] is True
    assert result["notes"][0]["removed"]["item"] == "duplicate"
    fm, _ = _frontmatter(note["uid"])
    assert "needs_user_review" not in fm


DUP_REASON = "a note with this title already exists"


def test_duplicate_merge_combines_bodies_and_fields(tmp_vault):
    """A "Merge" answer folds the duplicate into the target: bodies are appended
    with the separator, list fields union (de-duped), single-value fields keep the
    target's when present, and the duplicate's OTHER review items move over."""
    matt = _entity("Matt Miller")
    jane = _entity("Jane Doe")
    original = _save(
        "The Original",
        type="document",
        relations=[{"uid": matt["uid"], "type": "relates-to"}],
        extra={
            "summary": "target summary",
            "source_url": "https://target.example",
            "tags": ["alpha", "shared"],
            "domains": ["technology-engineering"],
            "aliases": ["orig"],
            "has_asset": [{"format": "pdf", "locations": [{"scheme": "local", "path": "/target.pdf"}]}],
            "needs_user_review": [{"item": "task", "reason": "target question", "added": "2026-12-01"}],
        },
    )
    dup = _save(
        "The Duplicate",
        type="document",
        relations=[
            {"uid": matt["uid"], "type": "relates-to"},   # shared: de-duped
            {"uid": jane["uid"], "type": "mentions"},     # new: unioned in
        ],
        extra={
            "summary": "dup summary",
            "source_url": "https://dup.example",
            "tags": ["beta", "shared"],
            "domains": ["science-research"],
            "aliases": ["dup"],
            "needs_user_review": [
                _dup_item(original["uid"], DUP_REASON, "2026-12-17"),
                _rel_item(jane["uid"], "who is Jane?", "2026-12-02"),
            ],
        },
        allow_duplicate=True,
    )

    result = vault_api.apply_review_answer(
        "duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON
    )

    assert result["merged"] is True
    assert result["notes"][0]["merged_into"] == original["uid"]

    # The duplicate is gone; its body and fields live on the target.
    with pytest.raises(FileNotFoundError):
        vault_api.get(dup["uid"])

    raw = vault_api.get(original["uid"])
    assert raw.count("Body for The Original.") == 1
    assert raw.count("Body for The Duplicate.") == 1
    assert "\n\n---\n\n" in raw

    fm, _ = _frontmatter(original["uid"])
    assert fm["relations"] == [
        {"uid": matt["uid"], "type": "relates-to"},
        {"uid": jane["uid"], "type": "mentions"},
    ]
    assert fm["tags"] == ["alpha", "shared", "beta"]
    assert fm["domains"] == ["technology-engineering", "science-research"]
    assert fm["aliases"] == ["orig", "dup", "The Duplicate"]   # the dup's title lands too
    assert fm["summary"] == "target summary"          # target's non-empty wins
    assert fm["source_url"] == "https://target.example"
    assert fm["has_asset"] == [{"format": "pdf", "locations": [{"scheme": "local", "path": "/target.pdf"}]}]
    # The duplicate's OTHER review item (a relation item) moved onto the target,
    # next to its own; task/node items would be dropped, not moved.
    items = fm["needs_user_review"]
    assert {(i["item"], i["reason"]) for i in items} == {
        ("task", "target question"),
        ("relation", "who is Jane?"),
    }


def test_duplicate_merge_takes_dup_single_values_when_target_lacks_them(tmp_vault):
    """When the target's summary/source_url/has_asset are absent, the merge takes
    the duplicate's."""
    original = _save("The Original", type="document", extra={"summary": None})
    dup = _save(
        "The Duplicate",
        type="document",
        extra={
            "summary": "dup summary",
            "source_url": "https://dup.example",
            "has_asset": [{"format": "pdf", "locations": [{"scheme": "local", "path": "/dup.pdf"}]}],
            "needs_user_review": [_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        },
        allow_duplicate=True,
    )

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    fm, _ = _frontmatter(original["uid"])
    assert fm["summary"] == "dup summary"
    assert fm["source_url"] == "https://dup.example"
    assert fm["has_asset"] == [{"format": "pdf", "locations": [{"scheme": "local", "path": "/dup.pdf"}]}]


def test_duplicate_merge_repoints_inbound_links(tmp_vault):
    """A third note that linked to the duplicate is re-pointed at the target, in
    the same commit."""
    original = _save("The Original", type="document")
    dup = _save(
        "The Duplicate",
        type="document",
        needs_user_review=[_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        allow_duplicate=True,
    )
    linker = _save("The Linker", type="document", relations=[{"uid": dup["uid"], "type": "relates-to"}])

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    fm, _ = _frontmatter(linker["uid"])
    assert fm["relations"] == [{"uid": original["uid"], "type": "relates-to"}]


def test_duplicate_merge_repoints_subject_uid(tmp_vault):
    """A `log` note whose `subject_uid` points at the deleted duplicate is
    re-pointed at the target, in the same commit."""
    original = _save("The Original", type="document")
    dup = _save(
        "The Duplicate",
        type="document",
        needs_user_review=[_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        allow_duplicate=True,
    )
    log_note = _save(
        "Reading The Duplicate",
        type="log",
        extra={"subject_uid": dup["uid"], "log_status": "in-progress"},
    )

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    fm, _ = _frontmatter(log_note["uid"])
    assert fm["subject_uid"] == original["uid"]


def test_duplicate_merge_drops_links_between_target_and_duplicate(tmp_vault):
    """A duplicate that links to the target, and a target that links to the
    duplicate: after the merge the surviving target has no self-loop and no edge
    to the deleted duplicate."""
    original = _save("The Original", type="document")
    dup = _save(
        "The Duplicate",
        type="document",
        relations=[{"uid": original["uid"], "type": "relates-to"}],
        needs_user_review=[_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        allow_duplicate=True,
    )
    # The target links back at the duplicate.
    vault_api.patch(original["uid"], {"relations": [{"uid": dup["uid"], "type": "mentions"}]})

    result = vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    assert result["merged"] is True
    fm, _ = _frontmatter(original["uid"])
    assert fm["relations"] == []


def test_duplicate_merge_is_one_commit_and_undo_restores_everything(tmp_vault):
    original = _save("The Original", type="document")
    dup = _save(
        "The Duplicate",
        type="document",
        needs_user_review=[_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        allow_duplicate=True,
    )
    linker = _save("The Linker", type="document", relations=[{"uid": dup["uid"], "type": "relates-to"}])

    before = {uid: len(vault_api.history(uid)) for uid in (original["uid"], dup["uid"], linker["uid"])}
    result = vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    assert result["merged"] is True
    assert "commit" in result
    # One commit covers the target rewrite, the re-pointed linker and the delete.
    lc = vault_api.last_change()
    assert lc["undoable"] is True
    assert lc["subject"].startswith("Merge 1 duplicate note(s) into The Original")
    from pathlib import Path

    assert {Path(f).name for f in lc["files"]} == {"the-original.md", "the-duplicate.md", "the-linker.md"}
    assert len(vault_api.history(original["uid"])) == before[original["uid"]] + 1
    assert len(vault_api.history(dup["uid"])) == before[dup["uid"]] + 1
    assert len(vault_api.history(linker["uid"])) == before[linker["uid"]] + 1

    vault_api.undo_last_change(lc["commit"])

    # Everything is back: the duplicate file, its review item, the target's body,
    # and the linker's edge to the duplicate.
    fm_dup, _ = _frontmatter(dup["uid"])
    assert fm_dup["needs_user_review"][0]["item"] == "duplicate"
    raw = vault_api.get(original["uid"])
    assert raw.count("Body for The Duplicate.") == 0
    fm_link, _ = _frontmatter(linker["uid"])
    assert fm_link["relations"] == [{"uid": dup["uid"], "type": "relates-to"}]


def test_duplicate_merge_merges_both_duplicates_of_a_shared_entry(tmp_vault):
    """A deduplicated question with two duplicates: one "Merge" answer merges
    both into the target, as one commit."""
    original = _save("The Original", type="document")
    dup_a = _save(
        "The Duplicate A",
        type="document",
        needs_user_review=[_dup_item(original["uid"], DUP_REASON, "2026-12-16")],
        allow_duplicate=True,
    )
    dup_b = _save(
        "The Duplicate B",
        type="document",
        needs_user_review=[_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        allow_duplicate=True,
    )

    result = vault_api.apply_review_answer(
        "duplicate", original["uid"], "Merge", [dup_a["uid"], dup_b["uid"]], DUP_REASON
    )

    assert result["merged"] is True
    assert set(result["note_uids"]) == {dup_a["uid"], dup_b["uid"]}
    raw = vault_api.get(original["uid"])
    assert raw.count("Body for The Duplicate A.") == 1
    assert raw.count("Body for The Duplicate B.") == 1
    with pytest.raises(FileNotFoundError):
        vault_api.get(dup_a["uid"])
    with pytest.raises(FileNotFoundError):
        vault_api.get(dup_b["uid"])

    # One commit, undoable.
    lc = vault_api.last_change()
    assert lc["undoable"] is True
    assert lc["subject"].startswith("Merge 2 duplicate note(s) into The Original")


def test_duplicate_merge_dedupes_repeated_note_uids(tmp_vault):
    """The same uid repeated in `note_uids` is merged once, so its body is not
    appended twice."""
    original = _save("The Original", type="document")
    dup = _save(
        "The Duplicate",
        type="document",
        needs_user_review=[_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        allow_duplicate=True,
    )

    result = vault_api.apply_review_answer(
        "duplicate", original["uid"], "Merge", [dup["uid"], dup["uid"]], DUP_REASON
    )

    assert result["merged"] is True
    raw = vault_api.get(original["uid"])
    assert raw.count("Body for The Duplicate.") == 1


def test_duplicate_merge_refuses_a_type_mismatch(tmp_vault):
    """Merging across types would corrupt the target's type; refuse and write
    nothing."""
    original = _save("The Original", type="document")
    dup = _save(
        "The Duplicate",
        type="task",
        needs_user_review=[_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        allow_duplicate=True,
    )

    with pytest.raises(ValueError, match="differs"):
        vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    # Nothing changed: both notes survive, the review item is intact.
    vault_api.get(original["uid"])
    fm, _ = _frontmatter(dup["uid"])
    assert fm["needs_user_review"][0]["item"] == "duplicate"


def test_duplicate_merge_refuses_conflicting_asset_files(tmp_vault):
    """Two different asset files would lose one on merge; refuse and write
    nothing."""
    original = _save(
        "The Original",
        type="document",
        extra={"has_asset": [{"format": "pdf", "locations": [{"scheme": "local", "path": "/a.pdf"}]}]},
    )
    dup = _save(
        "The Duplicate",
        type="document",
        extra={
            "has_asset": [{"format": "pdf", "locations": [{"scheme": "local", "path": "/b.pdf"}]}],
            "needs_user_review": [_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        },
        allow_duplicate=True,
    )

    with pytest.raises(ValueError, match="different asset files"):
        vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    vault_api.get(original["uid"])
    fm, _ = _frontmatter(dup["uid"])
    assert fm["needs_user_review"][0]["item"] == "duplicate"


def test_duplicate_merge_refuses_two_duplicates_with_different_files(tmp_vault):
    """The target has no asset but two duplicates name different files. The merge
    keeps a single `has_asset`, so it must refuse rather than keep only the first
    file; nothing is written."""
    original = _save("The Original", type="document")
    dup_a = _save(
        "The Duplicate A",
        type="document",
        extra={
            "has_asset": [{"format": "pdf", "locations": [{"scheme": "local", "path": "/a.pdf"}]}],
            "needs_user_review": [_dup_item(original["uid"], DUP_REASON, "2026-12-16")],
        },
        allow_duplicate=True,
    )
    dup_b = _save(
        "The Duplicate B",
        type="document",
        extra={
            "has_asset": [{"format": "pdf", "locations": [{"scheme": "local", "path": "/b.pdf"}]}],
            "needs_user_review": [_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        },
        allow_duplicate=True,
    )

    with pytest.raises(ValueError, match="different asset files"):
        vault_api.apply_review_answer(
            "duplicate", original["uid"], "Merge", [dup_a["uid"], dup_b["uid"]], DUP_REASON
        )

    # Nothing written: all three notes survive with their review items, and the
    # target did not adopt either file.
    vault_api.get(original["uid"])
    fm_target, _ = _frontmatter(original["uid"])
    assert "has_asset" not in fm_target
    fm_a, _ = _frontmatter(dup_a["uid"])
    fm_b, _ = _frontmatter(dup_b["uid"])
    assert fm_a["needs_user_review"][0]["item"] == "duplicate"
    assert fm_b["needs_user_review"][0]["item"] == "duplicate"


def test_duplicate_merge_two_duplicates_same_file_merge(tmp_vault):
    """Positive control: the target has no asset but both duplicates name the same
    file, so the merge proceeds and keeps that one file."""
    original = _save("The Original", type="document")
    dup_a = _save(
        "The Duplicate A",
        type="document",
        extra={
            "has_asset": [{"format": "pdf", "locations": [{"scheme": "local", "path": "/same.pdf"}]}],
            "needs_user_review": [_dup_item(original["uid"], DUP_REASON, "2026-12-16")],
        },
        allow_duplicate=True,
    )
    dup_b = _save(
        "The Duplicate B",
        type="document",
        extra={
            "has_asset": [{"format": "pdf", "locations": [{"scheme": "local", "path": "/same.pdf"}]}],
            "needs_user_review": [_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        },
        allow_duplicate=True,
    )

    result = vault_api.apply_review_answer(
        "duplicate", original["uid"], "Merge", [dup_a["uid"], dup_b["uid"]], DUP_REASON
    )

    assert result["merged"] is True
    fm, _ = _frontmatter(original["uid"])
    assert fm["has_asset"] == [{"format": "pdf", "locations": [{"scheme": "local", "path": "/same.pdf"}]}]
    with pytest.raises(FileNotFoundError):
        vault_api.get(dup_a["uid"])
    with pytest.raises(FileNotFoundError):
        vault_api.get(dup_b["uid"])


def test_duplicate_merge_carries_type_specific_scalar_and_list_fields(tmp_vault):
    """An entity duplicate's organization/website/roles survive onto a target
    that lacks them — the general carry-over, not a fixed field list."""
    original = _save("Jane Doe", type="entity", extra={"subtype": "person"})
    dup = _save(
        "Jane Doe",
        type="entity",
        extra={
            "subtype": "person",
            "organization": "Acme Corp",
            "website": "https://acme.example",
            "roles": ["CEO", "Founder"],
            "needs_user_review": [_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        },
        allow_duplicate=True,
    )

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    fm, _ = _frontmatter(original["uid"])
    assert fm["organization"] == "Acme Corp"
    assert fm["website"] == "https://acme.example"
    assert fm["roles"] == ["CEO", "Founder"]


def test_duplicate_merge_conversation_participants_survive(tmp_vault):
    """A conversation duplicate's `participants` list is unioned into the target's."""
    original = _save("Pricing Chat", type="conversation", extra={"participants": ["alice"], "platform": "claude"})
    dup = _save(
        "Pricing Chat (notes)",
        type="conversation",
        extra={
            "participants": ["alice", "bob"],
            "platform": "claude",
            "needs_user_review": [_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        },
        allow_duplicate=True,
    )

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    fm, _ = _frontmatter(original["uid"])
    assert fm["participants"] == ["alice", "bob"]
    assert fm["platform"] == "claude"


def test_duplicate_merge_normalizes_scalar_list_fields(tmp_vault):
    """A scalar where a list is expected (a bare `domains: work`) is one item,
    not split into characters — on both the target and the duplicate."""
    original = _save(
        "The Original",
        type="document",
        extra={"domains": "technology-engineering", "aliases": "orig"},
    )
    dup = _save(
        "The Duplicate",
        type="document",
        extra={
            "domains": "science-research",
            "aliases": "dup",
            "needs_user_review": [_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        },
        allow_duplicate=True,
    )

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    fm, _ = _frontmatter(original["uid"])
    assert fm["domains"] == ["technology-engineering", "science-research"]
    assert fm["aliases"] == ["orig", "dup", "The Duplicate"]


def test_duplicate_merge_keeps_a_scalar_target_list_field(tmp_vault):
    """A non-list target value is not replaced with []: a scalar target
    `participants` becomes a one-item list that the duplicate is unioned into."""
    original = _save("Pricing Chat", type="conversation", extra={"participants": "alice", "platform": "claude"})
    dup = _save(
        "Pricing Chat (notes)",
        type="conversation",
        extra={
            "participants": ["bob"],
            "platform": "claude",
            "needs_user_review": [_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        },
        allow_duplicate=True,
    )

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    fm, _ = _frontmatter(original["uid"])
    assert fm["participants"] == ["alice", "bob"]


def test_duplicate_merge_keeps_plain_string_references(tmp_vault):
    """A `references` list of plain strings (not mappings) is kept and unioned by
    value, not dropped by the mapping-only canonical key."""
    original = _save("The Original", type="document", extra={"references": ["https://a.example"]})
    dup = _save(
        "The Duplicate",
        type="document",
        extra={
            "references": ["https://a.example", "https://b.example"],
            "needs_user_review": [_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        },
        allow_duplicate=True,
    )

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    fm, _ = _frontmatter(original["uid"])
    assert fm["references"] == ["https://a.example", "https://b.example"]


def test_duplicate_merge_preserves_scalar_conflict_in_body(tmp_vault):
    """A scalar both notes hold but disagree on keeps the target's value and is
    preserved as a lossless note in the body, never silently dropped."""
    original = _save("Send the plan", type="task", extra={"priority": "high"})
    dup = _save(
        "Send the plan (copy)",
        type="task",
        extra={
            "priority": "low",
            "needs_user_review": [_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        },
        allow_duplicate=True,
    )

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    fm, _ = _frontmatter(original["uid"])
    assert fm["priority"] == "high"                          # the target's wins
    assert "Merged from a duplicate: priority: low" in vault_api.get(original["uid"])


def test_duplicate_merge_keeps_target_steps_and_notes_differing_steps(tmp_vault):
    """An ordered list (`steps`) is never unioned or de-duplicated: the target's
    list stays unchanged, and a differing duplicate is recorded in the body."""
    original = _save(
        "Bake bread",
        type="procedure",
        extra={"steps": ["mix", "knead"], "expected_outcome": "a loaf"},
    )
    dup = _save(
        "Bake bread (copy)",
        type="procedure",
        extra={
            "steps": ["mix", "bake"],
            "needs_user_review": [_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        },
        allow_duplicate=True,
    )

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    fm, _ = _frontmatter(original["uid"])
    assert fm["steps"] == ["mix", "knead"]                   # unchanged, order kept
    assert "Merged from a duplicate: steps: ['mix', 'bake']" in vault_api.get(original["uid"])


def test_duplicate_merge_union_keeps_target_duplicates_and_order(tmp_vault):
    """A non-ordered list union appends only items not already present, keeping
    the target's own order and its own duplicates untouched."""
    original = _save("Jane Doe", type="entity", extra={"subtype": "person", "roles": ["CEO", "CEO"]})
    dup = _save(
        "Jane Doe (copy)",
        type="entity",
        extra={
            "subtype": "person",
            "roles": ["CEO", "Founder"],
            "needs_user_review": [_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        },
        allow_duplicate=True,
    )

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    fm, _ = _frontmatter(original["uid"])
    assert fm["roles"] == ["CEO", "CEO", "Founder"]          # the target's "CEO" repeat stays


def test_duplicate_merge_preserves_summary_source_url_conflict_in_body(tmp_vault):
    """`summary`/`source_url` are single-valued: when both sides are non-empty and
    DIFFER, the target's value stays and the duplicate's is recorded in the body,
    never dropped."""
    original = _save(
        "The Original",
        type="document",
        extra={"summary": "target summary", "source_url": "https://target.example"},
    )
    dup = _save(
        "The Duplicate",
        type="document",
        extra={
            "summary": "dup summary",
            "source_url": "https://dup.example",
            "needs_user_review": [_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        },
        allow_duplicate=True,
    )

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    fm, _ = _frontmatter(original["uid"])
    assert fm["summary"] == "target summary"
    assert fm["source_url"] == "https://target.example"
    raw = vault_api.get(original["uid"])
    assert "Merged from a duplicate: summary: dup summary" in raw
    assert "Merged from a duplicate: source_url: https://dup.example" in raw


def test_duplicate_merge_adds_duplicate_title_to_aliases(tmp_vault):
    """The duplicate's title becomes an alias, so a name that used to find the
    duplicate still finds the surviving note."""
    original = _save("The Original", type="document")
    dup = _save(
        "The Duplicate",
        type="document",
        needs_user_review=[_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        allow_duplicate=True,
    )

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    fm, _ = _frontmatter(original["uid"])
    assert "The Duplicate" in fm["aliases"]


def test_duplicate_merge_repoints_review_items_and_drops_dangling(tmp_vault):
    """A third note's relation item pointing at the duplicate is re-pointed at the
    target; the target's own items pointing at the duplicate or itself are dropped."""
    original = _save("The Original", type="document")
    dup = _save(
        "The Duplicate",
        type="document",
        needs_user_review=[_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        allow_duplicate=True,
    )
    linker = _save(
        "The Linker",
        type="document",
        needs_user_review=[_rel_item(dup["uid"], "who is this?", "2026-12-18")],
    )
    # The target carries a relation item to the duplicate (dangling after the
    # merge), one to itself (self), and one to elsewhere (kept).
    vault_api.patch(
        original["uid"],
        {
            "needs_user_review": [
                _rel_item(dup["uid"], "links to a dup", "2026-12-19"),
                _rel_item(original["uid"], "links to itself", "2026-12-20"),
                _rel_item("othernote", "kept", "2026-12-21"),
            ]
        },
    )

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    # The linker's item now points at the target.
    fm_linker, _ = _frontmatter(linker["uid"])
    assert fm_linker["needs_user_review"][0]["uid"] == original["uid"]

    # The target keeps only the unrelated item.
    fm, _ = _frontmatter(original["uid"])
    assert {i["uid"] for i in fm["needs_user_review"]} == {"othernote"}


def test_duplicate_merge_drops_duplicate_task_and_node_items(tmp_vault):
    """The duplicate's `task`/`node` review items are dropped, not moved onto the
    target: "Merge" answers them, and moving them would make "Delete" delete the
    surviving original. Its `relation` item still moves over."""
    original = _save("The Original", type="document")
    dup = _save(
        "The Duplicate",
        type="document",
        extra={
            "needs_user_review": [
                _dup_item(original["uid"], DUP_REASON, "2026-12-17"),
                _task_item("do the thing", "2026-12-02"),
                _node_item("is this the right type?", "2026-12-03"),
                _rel_item("othernote", "who is this?", "2026-12-04"),
            ],
        },
        allow_duplicate=True,
    )

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    fm, _ = _frontmatter(original["uid"])
    items = fm.get("needs_user_review", [])
    kinds = {i["item"] for i in items}
    assert "task" not in kinds
    assert "node" not in kinds
    assert {i["item"] for i in items} == {"relation"}


def test_duplicate_merge_repoints_session_queue_note(tmp_vault):
    """A transcript→note queue entry naming the deleted duplicate is re-pointed at
    the target, so the daily run updates the surviving note instead of
    re-creating the merged one."""
    from loci.tools import session_queue

    original = _save("The Original", type="document")
    dup = _save(
        "The Duplicate",
        type="document",
        needs_user_review=[_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        allow_duplicate=True,
    )
    session_queue.record_note("/tmp/chat.jsonl", dup["uid"])

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    assert session_queue.note_for("/tmp/chat.jsonl") == original["uid"]


def test_duplicate_merge_refuses_a_subtype_mismatch(tmp_vault):
    """Merging across subtypes would corrupt the target's subtype; refuse and write
    nothing (an entity/person into an entity/organization)."""
    original = _save("Jane Doe", type="entity", extra={"subtype": "person"})
    dup = _save(
        "Jane Doe",
        type="entity",
        extra={
            "subtype": "organization",
            "needs_user_review": [_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        },
        allow_duplicate=True,
    )

    with pytest.raises(ValueError, match="subtype"):
        vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    vault_api.get(original["uid"])
    fm, _ = _frontmatter(dup["uid"])
    assert fm["needs_user_review"][0]["item"] == "duplicate"


def test_duplicate_merge_legacy_target_true_keeps_duplicate_asset_location(tmp_vault):
    """A legacy `has_asset: true` on the target names no file, so it must not
    win over the duplicate's real asset location."""
    original = _save("The Original", type="document", extra={"has_asset": True})
    dup = _save(
        "The Duplicate",
        type="document",
        extra={
            "has_asset": [{"format": "pdf", "locations": [{"scheme": "local", "path": "/dup.pdf"}]}],
            "needs_user_review": [_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        },
        allow_duplicate=True,
    )

    result = vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    assert result["merged"] is True
    fm, _ = _frontmatter(original["uid"])
    assert fm["has_asset"] == [{"format": "pdf", "locations": [{"scheme": "local", "path": "/dup.pdf"}]}]


def test_duplicate_merge_equal_asset_locations_merge(tmp_vault):
    """Both sides name the same asset file: the merge proceeds and keeps one."""
    original = _save(
        "The Original",
        type="document",
        extra={"has_asset": [{"format": "pdf", "locations": [{"scheme": "local", "path": "/same.pdf"}]}]},
    )
    dup = _save(
        "The Duplicate",
        type="document",
        extra={
            "has_asset": [{"format": "pdf", "locations": [{"scheme": "local", "path": "/same.pdf"}]}],
            "needs_user_review": [_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        },
        allow_duplicate=True,
    )

    result = vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    assert result["merged"] is True
    fm, _ = _frontmatter(original["uid"])
    assert fm["has_asset"] == [{"format": "pdf", "locations": [{"scheme": "local", "path": "/same.pdf"}]}]


def test_duplicate_merge_refuses_a_missing_target(tmp_vault):
    """A target uid that names no note refuses; nothing is written."""
    dup = _save(
        "The Duplicate",
        type="document",
        needs_user_review=[_dup_item("deadbeef", DUP_REASON, "2026-12-17")],
        allow_duplicate=True,
    )

    with pytest.raises(FileNotFoundError):
        vault_api.apply_review_answer("duplicate", "deadbeef", "Merge", [dup["uid"]], DUP_REASON)

    vault_api.get(dup["uid"])
    fm, _ = _frontmatter(dup["uid"])
    assert fm["needs_user_review"][0]["item"] == "duplicate"


def test_duplicate_merge_takes_a_real_article_author(tmp_vault):
    """A duplicate article's real `author` replaces the target's default
    ("self"), so the merge does not drop the content's author."""
    original = _save(
        "The Article",
        type="article",
        extra={"subtype": "article", "source_url": "https://target.example"},
    )
    dup = _save(
        "The Article (copy)",
        type="article",
        extra={
            "subtype": "article",
            "source_url": "https://dup.example",
            "author": "Jane Writer",
            "needs_user_review": [_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        },
        allow_duplicate=True,
    )

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    fm, _ = _frontmatter(original["uid"])
    assert fm["author"] == "Jane Writer"


def test_duplicate_merge_keeps_differing_real_authors_in_body(tmp_vault):
    """Two different real authors keep the target's and preserve the duplicate's
    in the body, never dropped."""
    original = _save(
        "The Article",
        type="article",
        extra={
            "subtype": "article",
            "source_url": "https://target.example",
            "author": "Alice Author",
        },
    )
    dup = _save(
        "The Article (copy)",
        type="article",
        extra={
            "subtype": "article",
            "source_url": "https://dup.example",
            "author": "Jane Writer",
            "needs_user_review": [_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        },
        allow_duplicate=True,
    )

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    fm, _ = _frontmatter(original["uid"])
    assert fm["author"] == "Alice Author"
    assert "Merged from a duplicate: author: Jane Writer" in vault_api.get(original["uid"])


def test_duplicate_merge_repoints_parent_topic(tmp_vault):
    """A topic whose `parent_topic` names a deleted duplicate is re-pointed at
    the target, in the same commit."""
    original = _save("Technology", type="topic", extra={"status": "active"})
    dup = _save(
        "Technology (copy)",
        type="topic",
        extra={
            "status": "active",
            "needs_user_review": [_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        },
        allow_duplicate=True,
    )
    child = _save("Databases", type="topic", extra={"status": "active", "parent_topic": dup["uid"]})

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    fm, _ = _frontmatter(child["uid"])
    assert fm["parent_topic"] == original["uid"]


def test_duplicate_merge_drops_a_parent_topic_pointing_at_itself(tmp_vault):
    """A duplicate that names the target as its parent would otherwise make the
    survivor its own parent; that `parent_topic` is dropped."""
    original = _save("Technology", type="topic", extra={"status": "active"})
    dup = _save(
        "Technology (copy)",
        type="topic",
        extra={
            "status": "active",
            "parent_topic": original["uid"],
            "needs_user_review": [_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        },
        allow_duplicate=True,
    )

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    fm, _ = _frontmatter(original["uid"])
    assert "parent_topic" not in fm


def test_duplicate_merge_drops_the_targets_own_parent_topic_to_a_duplicate(tmp_vault):
    """The target's OWN `parent_topic` naming a deleted duplicate is re-pointed to
    the target, which would make the survivor its own parent, so it is dropped."""
    original = _save("Technology", type="topic", extra={"status": "active"})
    dup = _save(
        "Technology (copy)",
        type="topic",
        extra={
            "status": "active",
            "needs_user_review": [_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        },
        allow_duplicate=True,
    )
    # The target itself points at the duplicate as its parent topic.
    vault_api.patch(original["uid"], {"parent_topic": dup["uid"]})

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    fm, _ = _frontmatter(original["uid"])
    assert "parent_topic" not in fm


def test_duplicate_merge_repoints_the_targets_own_stored_edit_entity(tmp_vault):
    """A stored `edit.entity` on the TARGET naming a deleted duplicate is re-pointed
    at the target, even though `_repoint_inbound` skips the target."""
    original = _save("The Original", type="document")
    dup = _save(
        "The Duplicate",
        type="document",
        needs_user_review=[_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        allow_duplicate=True,
    )
    vault_api.patch(
        original["uid"],
        {
            "needs_user_review": [
                {
                    "item": "relation",
                    "uid": "othernote",
                    "reason": "who is this?",
                    "added": "2026-12-18",
                    "edit": {"entity": dup["uid"]},
                },
            ]
        },
    )

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    fm, _ = _frontmatter(original["uid"])
    item = fm["needs_user_review"][0]
    assert item["uid"] == "othernote"
    assert item["edit"] == {"entity": original["uid"]}


def test_duplicate_merge_drops_a_duplicates_edit_entity_naming_the_target(tmp_vault):
    """A duplicate's stored `edit.entity` naming the target (the survivor) would be
    a self-reference once the item moves onto the target; it is dropped."""
    original = _save("The Original", type="document")
    dup = _save(
        "The Duplicate",
        type="document",
        needs_user_review=[
            _dup_item(original["uid"], DUP_REASON, "2026-12-17"),
            {
                "item": "relation",
                "uid": "othernote",
                "reason": "who is this?",
                "added": "2026-12-18",
                "edit": {"entity": original["uid"]},
            },
        ],
        allow_duplicate=True,
    )

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    fm, _ = _frontmatter(original["uid"])
    item = fm["needs_user_review"][0]
    assert item["uid"] == "othernote"
    assert "edit" not in item


def test_duplicate_merge_repoints_author_organization_and_affiliation_uids(tmp_vault):
    """A note whose `author`, `organization`, and `affiliations[].organization`
    hold an 8-hex uid naming the deleted duplicate is re-pointed at the target,
    while plain names in those fields are left alone."""
    original = _save("The Original", type="document")
    dup = _save(
        "The Duplicate",
        type="document",
        needs_user_review=[_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        allow_duplicate=True,
    )
    holder = _save(
        "Alice",
        type="entity",
        extra={
            "subtype": "person",
            "author": dup["uid"],
            "organization": dup["uid"],
            "affiliations": [
                {"organization": dup["uid"], "roles": ["Researcher"], "from": 2020, "to": None},
                {"organization": "Acme Corp", "roles": ["Editor"], "from": 2021, "to": None},
            ],
        },
    )
    plain = _save(
        "Bob",
        type="entity",
        extra={
            "subtype": "person",
            "author": "Jane Writer",
            "organization": "Plain Org",
        },
    )

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    fm, _ = _frontmatter(holder["uid"])
    assert fm["author"] == original["uid"]
    assert fm["organization"] == original["uid"]
    assert fm["affiliations"][0]["organization"] == original["uid"]
    assert fm["affiliations"][1]["organization"] == "Acme Corp"

    fm_plain, _ = _frontmatter(plain["uid"])
    assert fm_plain["author"] == "Jane Writer"
    assert fm_plain["organization"] == "Plain Org"


def test_duplicate_merge_makes_an_archived_target_active(tmp_vault):
    """Merging an active duplicate into an archived target makes the survivor
    active, so the new content is not hidden."""
    original = _save("The Original", type="document")
    vault_api.patch(original["uid"], {"state": "archived", "archived_at": "2026-01-01T00:00:00Z"})
    dup = _save(
        "The Duplicate",
        type="document",
        needs_user_review=[_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        allow_duplicate=True,
    )

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    fm, _ = _frontmatter(original["uid"])
    assert fm["state"] == "active"
    assert fm["archived_at"] is None


def test_duplicate_merge_repoints_a_stored_edit_entity(tmp_vault):
    """A third note's relation item whose stored edit names the deleted
    duplicate as the entity is re-pointed at the target."""
    original = _save("The Original", type="document")
    dup = _save(
        "The Duplicate",
        type="document",
        needs_user_review=[_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        allow_duplicate=True,
    )
    linker = _save(
        "The Linker",
        type="document",
        needs_user_review=[{
            "item": "relation",
            "uid": dup["uid"],
            "reason": "who is this?",
            "added": "2026-12-18",
            "edit": {"entity": dup["uid"]},
        }],
    )

    vault_api.apply_review_answer("duplicate", original["uid"], "Merge", [dup["uid"]], DUP_REASON)

    fm, _ = _frontmatter(linker["uid"])
    item = fm["needs_user_review"][0]
    assert item["uid"] == original["uid"]
    assert item["edit"] == {"entity": original["uid"]}


def test_duplicate_update_existing_is_unknown(tmp_vault):
    """"Update the existing note" is not an answer: "Keep both" and "Merge" are
    the two duplicate answers."""
    original = _save("The Original", type="document")
    note = _save(
        "The Original",
        needs_user_review=[_dup_item(original["uid"], DUP_REASON, "2026-12-17")],
        allow_duplicate=True,
    )

    with pytest.raises(ValueError):
        vault_api.apply_review_answer(
            "duplicate", original["uid"], "Update the existing note", [note["uid"]], DUP_REASON
        )


# ---------------------------------------------------------------------------
# apply_review_answer — task and node
# ---------------------------------------------------------------------------

def test_task_yes_keep_resolves(tmp_vault):
    note = _save("Send the plan", type="task", needs_user_review=[_task_item("user said 'maybe'", "2026-12-19")])

    result = vault_api.apply_review_answer("task", None, "Yes, keep", [note["uid"]], "user said 'maybe'")

    assert result["resolved"] is True
    assert result["notes"][0]["removed"]["item"] == "task"
    fm, _ = _frontmatter(note["uid"])
    assert "needs_user_review" not in fm


def test_task_yes_keep_resolves_all_same_key_items(tmp_vault):
    """A note with two task items sharing kind+reason (different dates) is one
    entry; "Yes, keep" removes both in the one commit, not just the first."""
    note = _save(
        "Send the plan",
        type="task",
        needs_user_review=[
            _task_item("user said 'maybe'", "2026-12-18"),
            _task_item("user said 'maybe'", "2026-12-19"),
        ],
    )

    entries = vault_api.review_list()["entries"]
    assert len(entries) == 1
    assert entries[0]["kind"] == "task"
    assert len(entries[0]["notes"]) == 1

    result = vault_api.apply_review_answer("task", None, "Yes, keep", [note["uid"]], "user said 'maybe'")

    assert result["resolved"] is True
    assert result["notes"][0]["removed"]["item"] == "task"
    assert result["notes"][0]["removed_count"] == 2
    assert result["notes"][0]["remaining"] == 0
    fm, _ = _frontmatter(note["uid"])
    assert "needs_user_review" not in fm


def test_task_delete_removes_the_note(tmp_vault):
    note = _save("Send the plan", type="task", needs_user_review=[_task_item("user said 'maybe'", "2026-12-19")])

    result = vault_api.apply_review_answer("task", None, "Delete", [note["uid"]], "user said 'maybe'")

    assert result["deleted"] is True
    with pytest.raises(FileNotFoundError):
        vault_api.get(note["uid"])


def test_task_edit_stores_and_keeps_the_item(tmp_vault):
    note = _save("Send the plan", type="task", needs_user_review=[_task_item("user said 'maybe'", "2026-12-19")])

    result = vault_api.apply_review_answer(
        "task", None, "Edit", [note["uid"]], "user said 'maybe'", extra="move it to Monday"
    )

    assert result["stored_edit"] is True
    assert result["edit"] == "move it to Monday"
    fm, _ = _frontmatter(note["uid"])
    items = fm["needs_user_review"]
    assert items[0]["item"] == "task"
    assert items[0]["edit"] == "move it to Monday"


def test_task_edit_refuses_empty_text(tmp_vault):
    note = _save("Send the plan", type="task", needs_user_review=[_task_item("user said 'maybe'", "2026-12-19")])

    with pytest.raises(ValueError, match="needs the edit text"):
        vault_api.apply_review_answer(
            "task", None, "Edit", [note["uid"]], "user said 'maybe'", extra=""
        )
    fm, _ = _frontmatter(note["uid"])
    assert "edit" not in fm["needs_user_review"][0]


def test_node_yes_resolves(tmp_vault):
    note = _save("Meeting Notes", needs_user_review=[_node_item("is this a document?", "2026-12-18")])

    result = vault_api.apply_review_answer("node", None, "Yes, it is this type", [note["uid"]], "is this a document?")

    assert result["resolved"] is True
    assert result["notes"][0]["removed"]["item"] == "node"
    fm, _ = _frontmatter(note["uid"])
    assert "needs_user_review" not in fm


def test_node_change_type_stores_type_and_keeps_the_item(tmp_vault):
    note = _save("Meeting Notes", needs_user_review=[_node_item("is this a document?", "2026-12-18")])

    result = vault_api.apply_review_answer(
        "node", None, "Change type", [note["uid"]], "is this a document?", extra="project"
    )

    assert result["stored_edit"] is True
    assert result["edit"] == {"type": "project"}
    fm, _ = _frontmatter(note["uid"])
    assert fm["needs_user_review"][0]["edit"] == {"type": "project"}


def test_node_change_type_refuses_empty_text(tmp_vault):
    note = _save("Meeting Notes", needs_user_review=[_node_item("is this a document?", "2026-12-18")])

    with pytest.raises(ValueError, match="needs the new type"):
        vault_api.apply_review_answer(
            "node", None, "Change type", [note["uid"]], "is this a document?", extra="   "
        )
    fm, _ = _frontmatter(note["uid"])
    assert "edit" not in fm["needs_user_review"][0]


def test_node_delete_removes_the_note(tmp_vault):
    """A node-item "Delete" removes exactly that note, like a task Delete."""
    note = _save("Meeting Notes", needs_user_review=[_node_item("is this a document?", "2026-12-18")])

    result = vault_api.apply_review_answer(
        "node", None, "Delete", [note["uid"]], "is this a document?"
    )

    assert result["deleted"] is True
    with pytest.raises(FileNotFoundError):
        vault_api.get(note["uid"])


def test_node_edit_is_no_longer_an_answer(tmp_vault):
    """"Edit" left the node answer list; "Change type" is the type edit."""
    note = _save("Meeting Notes", needs_user_review=[_node_item("is this a document?", "2026-12-18")])

    with pytest.raises(ValueError):
        vault_api.apply_review_answer(
            "node", None, "Edit", [note["uid"]], "is this a document?", extra="fix the date"
        )


# ---------------------------------------------------------------------------
# apply_review_answer — store_edit=False (the MCP/agent path)
# ---------------------------------------------------------------------------

def test_store_edit_false_task_edit_returns_an_apply_instruction(tmp_vault):
    note = _save("Send the plan", type="task", needs_user_review=[_task_item("user said 'maybe'", "2026-12-19")])

    result = vault_api.apply_review_answer(
        "task", None, "Edit", [note["uid"]], "user said 'maybe'",
        extra="move it to Monday", store_edit=False,
    )

    assert result["apply"] is True
    assert result["edit"] == "move it to Monday"
    assert result["note_uids"] == [note["uid"]]
    assert result["kind"] == "task"
    assert result["target_uid"] is None
    assert "stored_edit" not in result
    assert "message" in result
    # Each note carries every matching item (with `added`) for resolve_review_item.
    assert len(result["notes"]) == 1
    n = result["notes"][0]
    assert n["uid"] == note["uid"]
    assert n["path"].endswith(".md")
    assert len(n["items"]) == 1
    assert n["items"][0]["item"] == "task"
    assert n["items"][0]["reason"] == "user said 'maybe'"
    assert n["items"][0]["added"] == "2026-12-19"
    # Nothing was stored: the item is unchanged and unresolved.
    fm, _ = _frontmatter(note["uid"])
    assert fm["needs_user_review"][0]["item"] == "task"
    assert "edit" not in fm["needs_user_review"][0]


def test_store_edit_false_notes_let_the_agent_resolve_without_rereading(tmp_vault):
    """The returned note item matches what resolve_review_item needs, so the
    agent can resolve the question with exactly that item — no re-read."""
    note = _save("Send the plan", type="task", needs_user_review=[_task_item("user said 'maybe'", "2026-12-19")])

    result = vault_api.apply_review_answer(
        "task", None, "Edit", [note["uid"]], "user said 'maybe'",
        extra="move it to Monday", store_edit=False,
    )

    item = result["notes"][0]
    resolved = vault_api.resolve_review_item(item["path"], item["items"][0], user_confirmed=True)

    assert resolved["uid"] == note["uid"]
    assert resolved["removed"]["item"] == "task"
    fm, _ = _frontmatter(note["uid"])
    assert "needs_user_review" not in fm


def test_store_edit_false_task_edit_returns_every_same_key_item(tmp_vault):
    """A note carrying two same-key task items (same reason, different dates)
    returns both in the note's `items`, so the agent can resolve each one and the
    question does not reappear after resolving only the first."""
    note = _save(
        "Send the plan",
        type="task",
        needs_user_review=[
            _task_item("user said 'maybe'", "2026-12-19"),
            _task_item("user said 'maybe'", "2026-12-20"),
        ],
    )

    result = vault_api.apply_review_answer(
        "task", None, "Edit", [note["uid"]], "user said 'maybe'",
        extra="move it to Monday", store_edit=False,
    )

    assert len(result["notes"]) == 1
    n = result["notes"][0]
    assert len(n["items"]) == 2
    assert {item["added"] for item in n["items"]} == {"2026-12-19", "2026-12-20"}
    # Nothing was stored: both items are unchanged and unresolved.
    fm, _ = _frontmatter(note["uid"])
    assert len(fm["needs_user_review"]) == 2

    # Resolving each returned item empties the note's needs_user_review.
    for item in n["items"]:
        vault_api.resolve_review_item(n["path"], item, user_confirmed=True)
    fm, _ = _frontmatter(note["uid"])
    assert "needs_user_review" not in fm


def test_store_edit_false_node_change_type_returns_an_apply_instruction(tmp_vault):
    note = _save("Meeting Notes", needs_user_review=[_node_item("is this a document?", "2026-12-18")])

    result = vault_api.apply_review_answer(
        "node", None, "Change type", [note["uid"]], "is this a document?",
        extra="project", store_edit=False,
    )

    assert result["apply"] is True
    assert result["edit"] == {"type": "project"}
    fm, _ = _frontmatter(note["uid"])
    assert "edit" not in fm["needs_user_review"][0]


def test_store_edit_false_relation_someone_else_returns_an_apply_instruction(tmp_vault):
    matt = _entity("Matt Miller")
    note = _save(
        "Pricing Call",
        relations=[{"uid": matt["uid"], "type": "relates-to"}],
        needs_user_review=[_rel_item(matt["uid"], "only first name 'Matt'", "2026-12-20")],
    )

    result = vault_api.apply_review_answer(
        "relation", matt["uid"], "Someone else", [note["uid"]], "only first name 'Matt'",
        extra="Matt Jones", store_edit=False,
    )

    assert result["apply"] is True
    assert result["edit"] == {"entity": "Matt Jones"}
    fm, _ = _frontmatter(note["uid"])
    assert "edit" not in fm["needs_user_review"][0]


def test_store_edit_false_relation_another_returns_an_apply_instruction(tmp_vault):
    matt = _entity("Matt Miller")
    note = _save(
        "Pricing Call",
        relations=[{"uid": matt["uid"], "type": "relates-to"}],
        needs_user_review=[_rel_item(matt["uid"], "only first name 'Matt'", "2026-12-20")],
    )

    result = vault_api.apply_review_answer(
        "relation", matt["uid"], "Another <type>", [note["uid"]], "only first name 'Matt'",
        extra="New Name", store_edit=False,
    )

    assert result["apply"] is True
    assert result["edit"] == {"entity": "New Name"}
    assert "candidates" not in result
    fm, _ = _frontmatter(note["uid"])
    assert "edit" not in fm["needs_user_review"][0]


# ---------------------------------------------------------------------------
# apply_review_answer — guards
# ---------------------------------------------------------------------------

def test_unknown_answer_raises(tmp_vault):
    note = _save("Send the plan", type="task", needs_user_review=[_task_item("user said 'maybe'", "2026-12-19")])
    with pytest.raises(ValueError):
        vault_api.apply_review_answer("task", None, "Bogus answer", [note["uid"]], "user said 'maybe'")


def test_unknown_kind_raises(tmp_vault):
    with pytest.raises(ValueError):
        vault_api.apply_review_answer("bogus", None, "Yes", ["n0000000"], "reason")


def test_no_matching_item_raises(tmp_vault):
    note = _save("Send the plan", type="task", needs_user_review=[_task_item("user said 'maybe'", "2026-12-19")])
    with pytest.raises(ValueError):
        vault_api.apply_review_answer("task", None, "Yes, keep", [note["uid"]], "a different reason")


# ---------------------------------------------------------------------------
# the MCP tool routes to api.apply_review_answer
# ---------------------------------------------------------------------------

def _run_async(coro):
    """Run a coroutine to completion on its own thread (see tests/test_save_review.py)."""
    import asyncio
    import threading

    box = {}

    def target():
        try:
            box["value"] = asyncio.run(coro)
        except BaseException as exc:
            box["error"] = exc

    t = threading.Thread(target=target)
    t.start()
    t.join()
    if "error" in box:
        raise box["error"]
    return box["value"]


def _call(name, args):
    from mcp.shared.memory import create_connected_server_and_client_session as connect

    async def run():
        async with connect(server.mcp._mcp_server) as client:
            return await client.call_tool(name, args)
    return _run_async(run())


def json_of(result):
    import json
    return result.structuredContent or json.loads(result.content[0].text)


def test_mcp_tool_keep_both_resolves_the_duplicate(tmp_vault):
    original = _save("The Original", type="document")
    note = _save(
        "The Original",
        needs_user_review=[_dup_item(original["uid"], "a note with this title already exists", "2026-12-17")],
        allow_duplicate=True,
    )

    out = json_of(_call("apply_review_answer", {
        "kind": "duplicate",
        "target_uid": original["uid"],
        "answer": "Keep both",
        "note_uids": [note["uid"]],
        "reason": "a note with this title already exists",
        "user_confirmed": True,
    }))

    assert out["resolved"] is True
    assert out["notes"][0]["removed"]["item"] == "duplicate"
    fm, _ = _frontmatter(note["uid"])
    assert "needs_user_review" not in fm


def test_mcp_tool_bad_answer_returns_an_error(tmp_vault):
    note = _save("Send the plan", type="task", needs_user_review=[_task_item("user said 'maybe'", "2026-12-19")])

    out = json_of(_call("apply_review_answer", {
        "kind": "task",
        "answer": "Bogus answer",
        "note_uids": [note["uid"]],
        "reason": "user said 'maybe'",
        "user_confirmed": True,
    }))

    assert "error" in out
    assert "Unknown answer" in out["error"]


def test_mcp_tool_requires_user_confirmation(tmp_vault):
    """Without user_confirmed the MCP tool refuses and writes nothing; with it the
    answer applies."""
    note = _save("Send the plan", type="task", needs_user_review=[_task_item("user said 'maybe'", "2026-12-19")])

    refused = json_of(_call("apply_review_answer", {
        "kind": "task",
        "answer": "Yes, keep",
        "note_uids": [note["uid"]],
        "reason": "user said 'maybe'",
    }))
    assert "error" in refused
    assert "user_confirmed" in refused["error"]
    fm, _ = _frontmatter(note["uid"])
    assert fm["needs_user_review"][0]["item"] == "task"   # nothing changed

    done = json_of(_call("apply_review_answer", {
        "kind": "task",
        "answer": "Yes, keep",
        "note_uids": [note["uid"]],
        "reason": "user said 'maybe'",
        "user_confirmed": True,
    }))
    assert "error" not in done
    assert done["resolved"] is True
    fm, _ = _frontmatter(note["uid"])
    assert "needs_user_review" not in fm


def test_mcp_tool_is_marked_destructive():
    tools = {t.name: t for t in server.mcp._tool_manager.list_tools()}
    assert tools["apply_review_answer"].annotations.destructiveHint is True


def test_mcp_tool_accepts_null_target_uid_and_extra(tmp_vault):
    """The docstring says "else None" for target_uid/extra; an explicit JSON null
    for either must be accepted, not refused as the wrong type."""
    note = _save("Send the plan", type="task", needs_user_review=[_task_item("user said 'maybe'", "2026-12-19")])

    out = json_of(_call("apply_review_answer", {
        "kind": "task",
        "target_uid": None,
        "answer": "Yes, keep",
        "note_uids": [note["uid"]],
        "reason": "user said 'maybe'",
        "extra": None,
        "user_confirmed": True,
    }))

    assert "error" not in out
    assert out["resolved"] is True
    fm, _ = _frontmatter(note["uid"])
    assert "needs_user_review" not in fm


def _frontmatter(uid):
    from loci.tools.frontmatter import load_frontmatter

    raw = vault_api.get(uid)
    return load_frontmatter(raw)


# ---------------------------------------------------------------------------
# Derived archive review entries
# ---------------------------------------------------------------------------

def _ago(days: int) -> str:
    """An ISO UTC timestamp `days` days before now."""
    from datetime import datetime, timedelta, timezone

    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rewrite(uid, **changes):
    """Rewrite a saved note's frontmatter fields directly on disk: the archive
    rule reads files, not the graph."""
    from loci.tools.frontmatter import load_frontmatter
    from loci.tools.write_file import serialize_frontmatter

    path = vault_api._resolve_vault_path(uid)
    fm, body = load_frontmatter(path.read_text(encoding="utf-8"))
    fm.update(changes)
    path.write_text(serialize_frontmatter(fm) + "\n" + body.lstrip("\n"), encoding="utf-8")


def _archive_entries(result):
    return [e for e in result["entries"] if e["kind"] == "archive"]


def test_archive_candidate_is_derived_from_a_closure_old_enough(tmp_vault):
    note = _save("Ship old task", type="task", extra={"status": "done"})
    _rewrite(note["uid"], updated_at=_ago(200))

    result = vault_api.review_list()

    assert result["total"] == 1
    entry = result["entries"][0]
    assert entry["kind"] == "archive"
    assert entry["question"] == "Archive this completed item?"
    assert entry["answers"] == ["Archive", "Keep"]
    assert entry["target"] is None
    assert entry["notes"][0]["uid"] == note["uid"]
    assert entry["reason"].startswith("Done ")
    assert "(200 days ago)" in entry["reason"]
    assert entry["added"] == entry["reason"].split()[1].strip("(")
    assert entry["archive"] == {"label": "Done", "date": entry["added"], "days": 200}
    # Derived: nothing is stored on the note.
    fm, _ = _frontmatter(note["uid"])
    assert "needs_user_review" not in fm


def test_recently_closed_note_is_not_offered(tmp_vault):
    note = _save("Just done", type="task", extra={"status": "done"})
    _rewrite(note["uid"], updated_at=_ago(89))

    assert vault_api.review_list()["total"] == 0


@pytest.mark.parametrize("type_, extra, label", [
    ("task", {"status": "done"}, "Done"),
    ("task", {"status": "cancelled"}, "Cancelled"),
    ("task", {"status": "duplicate"}, "Duplicate"),
    ("project", {"status": "completed"}, "Completed"),
    ("project", {"status": "abandoned"}, "Abandoned"),
])
def test_every_closed_status_is_offered(tmp_vault, type_, extra, label):
    """Anything with a status counts, not only done tasks: task cancelled or
    duplicate, project completed or abandoned."""
    note = _save(f"Closed {label}", type=type_, extra=extra)
    _rewrite(note["uid"], updated_at=_ago(200))

    entries = _archive_entries(vault_api.review_list())

    assert len(entries) == 1
    assert entries[0]["reason"].startswith(f"{label} ")


def test_finished_log_is_offered_via_its_log_status(tmp_vault):
    subject = _save("A book", type="document")
    note = vault_api.save(
        type="log",
        title="Reading the book",
        body="notes",
        relations=[],
        extra_fields={"subject_uid": subject["uid"], "log_status": "finished"},
    )
    assert "errors" not in note, note
    _rewrite(note["uid"], updated_at=_ago(150))

    entries = _archive_entries(vault_api.review_list())

    assert [e["notes"][0]["uid"] for e in entries] == [note["uid"]]
    assert entries[0]["reason"].startswith("Finished ")


def test_open_statuses_are_not_offered(tmp_vault):
    """Still-open notes (todo task, draft document, active project) are never
    archive candidates, however old."""
    for type_, extra in (
        ("task", {"status": "todo"}),
        ("task", {"status": "in-progress"}),
        ("document", {"subtype": "note", "status": "draft"}),
        ("project", {"status": "paused"}),
    ):
        note = _save(f"Open {type_} {extra.get('status')}", type=type_, extra=extra)
        _rewrite(note["uid"], updated_at=_ago(400))

    assert vault_api.review_list()["total"] == 0


def test_archived_note_is_not_offered(tmp_vault):
    note = _save("Already archived", type="task", extra={"status": "done"})
    _rewrite(note["uid"], updated_at=_ago(200), state="archived", archived_at=_ago(190))

    assert vault_api.review_list()["total"] == 0


def test_ended_event_is_offered_by_its_timeline(tmp_vault):
    note = _save("Old offsite", type="event", extra={"start_at": _ago(210)})
    _rewrite(note["uid"], updated_at=_ago(205), start_at=_ago(210), end_at=_ago(200))

    entries = _archive_entries(vault_api.review_list())

    assert len(entries) == 1
    assert entries[0]["reason"].startswith("Ended ")
    assert "(200 days ago)" in entries[0]["reason"]


def test_start_at_only_event_is_offered_by_its_timeline(tmp_vault):
    """An event with no end_at uses its start_at as the timeline end."""
    note = _save("Past meetup", type="event", extra={"start_at": _ago(150)})
    _rewrite(note["uid"], updated_at=_ago(150), start_at=_ago(150))

    entries = _archive_entries(vault_api.review_list())

    assert len(entries) == 1
    assert entries[0]["reason"].startswith("Ended ")
    assert "(150 days ago)" in entries[0]["reason"]


def test_native_yaml_date_is_parsed_for_the_age(tmp_vault):
    """An unquoted frontmatter date loads as a datetime.date, not a string."""
    from datetime import date

    note = _save("Date object aged", type="task", extra={"status": "done"})
    _rewrite(note["uid"], updated_at=date(2025, 1, 1))
    assert "updated_at: 2025-01-01" in vault_api.get(note["uid"])

    entries = _archive_entries(vault_api.review_list())

    assert len(entries) == 1
    assert entries[0]["archive"]["date"] == "2025-01-01"


def test_an_extreme_timestamp_is_skipped_not_fatal(tmp_vault):
    """A sentinel timestamp whose timezone conversion overflows must not take
    down review_list for every other note."""
    bad = _save("Sentinel timestamp", type="task", extra={"status": "done"})
    _rewrite(bad["uid"], updated_at="9999-12-31T23:00:00-01:00")
    good = _save("Normal old task", type="task", extra={"status": "done"})
    _rewrite(good["uid"], updated_at=_ago(200))

    entries = _archive_entries(vault_api.review_list())

    assert [e["notes"][0]["uid"] for e in entries] == [good["uid"]]


def test_an_unparseable_end_at_is_not_closed_by_its_start_at(tmp_vault):
    """A present but unconvertible end_at ('TBD', or an overflowing sentinel)
    must not silently fall back to start_at and offer the event as Ended."""
    for end_at in ("TBD", "9999-12-31T23:00:00-01:00"):
        note = _save(f"Bad end {end_at[:6]}", type="event", extra={"start_at": _ago(300)})
        _rewrite(note["uid"], start_at=_ago(300), end_at=end_at, updated_at=_ago(250))

    assert vault_api.review_list()["total"] == 0


def test_offset_event_end_shows_the_local_date_as_written(tmp_vault):
    """An end_at with a negative offset ends 2026-09-01 locally although its
    UTC instant is 2026-09-02; the shown date is the one on the note."""
    note = _save("Evening meetup", type="event", extra={"start_at": "2026-09-01T20:00:00-07:00"})
    _rewrite(
        note["uid"],
        start_at="2026-09-01T20:00:00-07:00",
        end_at="2026-09-01T22:00:00-07:00",
        updated_at=_ago(120),
    )

    entries = _archive_entries(vault_api.review_list())

    assert len(entries) == 1
    assert entries[0]["reason"].startswith("Ended 2026-09-01 ")
    assert entries[0]["archive"]["date"] == "2026-09-01"


def test_open_status_with_a_past_start_at_is_not_offered(tmp_vault):
    """A timeline alone closes only a note with no status-ish field: an open
    task/document/project that happens to carry start_at/end_at stays open."""
    for type_, extra in (
        ("task", {"status": "in-progress"}),
        ("document", {"subtype": "note", "status": "draft"}),
        ("project", {"status": "active"}),
    ):
        note = _save(f"Open {type_}", type=type_, extra=extra)
        _rewrite(note["uid"], updated_at=_ago(300), start_at=_ago(300), end_at=_ago(200))

    assert vault_api.review_list()["total"] == 0


def test_a_stored_archive_item_is_ignored(tmp_vault):
    """`archive` is derived only: a hand-written needs_user_review item of that
    kind must not become an entry (the linter rejects it too)."""
    note = _save(
        "Hand-written archive item",
        type="task",
        needs_user_review=[{"item": "archive", "reason": "hand written", "added": "2026-01-01"}],
    )
    _rewrite(note["uid"], updated_at=_ago(200), status="done")

    entries = _archive_entries(vault_api.review_list())

    assert len(entries) == 1
    assert entries[0]["reason"].startswith("Done ")
    assert entries[0]["reason"] != "hand written"


def test_russian_text_fallback_translates_an_archive_reason():
    entry = {
        "kind": "archive",
        "reason": "Done 2026-04-28 (247 days ago)",
        "archive": {"label": "Done", "date": "2026-04-28", "days": 247},
    }
    assert server._entry_reason_text(entry, "ru-RU") == "Готово 2026-04-28 (247 дн. назад)"
    assert server._entry_reason_text(entry, "en") == "Done 2026-04-28 (247 days ago)"


def test_future_or_recently_ended_event_is_not_offered(tmp_vault):
    future = _save("Next week", type="event", extra={"start_at": _ago(-7)})
    _rewrite(future["uid"], updated_at=_ago(300), start_at=_ago(-7), end_at=_ago(-2))
    # Ended recently although last edited long ago: the timeline end is the anchor.
    recent = _save("Ended last week", type="event", extra={"start_at": _ago(10)})
    _rewrite(recent["uid"], updated_at=_ago(300), start_at=_ago(10), end_at=_ago(3))

    assert vault_api.review_list()["total"] == 0


def test_event_edited_after_it_ended_keeps_its_end_date_in_the_reason(tmp_vault):
    """The age anchor is the later edit, but the shown date is when it ended."""
    note = _save("Edited old event", type="event", extra={"start_at": _ago(400)})
    _rewrite(
        note["uid"],
        start_at=_ago(400),
        end_at="2025-01-01T00:00:00Z",
        updated_at=_ago(120),
    )

    entries = _archive_entries(vault_api.review_list())

    assert len(entries) == 1
    assert entries[0]["reason"].startswith("Ended 2025-01-01 ")
    assert entries[0]["archive"]["date"] == "2025-01-01"


def test_active_parent_task_blocks_the_offer(tmp_vault):
    parent = _save("Open parent", type="task", extra={"status": "todo"})
    child = _save(
        "Done child",
        type="task",
        extra={"status": "done"},
        relations=[{"uid": parent["uid"], "type": "belongs-to"}],
    )
    _rewrite(child["uid"], updated_at=_ago(200))

    assert vault_api.review_list()["total"] == 0


def test_active_parent_task_blocks_via_inverse_parent_of(tmp_vault):
    child = _save("Done child", type="task", extra={"status": "done"})
    _save(
        "Parent in progress",
        type="task",
        extra={"status": "in-progress"},
        relations=[{"uid": child["uid"], "type": "parent-of"}],
    )
    _rewrite(child["uid"], updated_at=_ago(200))

    assert vault_api.review_list()["total"] == 0


def test_active_parent_task_blocks_via_is_part_of(tmp_vault):
    parent = _save("Open parent", type="task", extra={"status": "todo"})
    child = _save(
        "Done child",
        type="task",
        extra={"status": "done"},
        relations=[{"uid": parent["uid"], "type": "is-part-of"}],
    )
    _rewrite(child["uid"], updated_at=_ago(200))

    assert vault_api.review_list()["total"] == 0


def test_active_parent_task_blocks_via_inverse_has_part(tmp_vault):
    child = _save("Done child", type="task", extra={"status": "done"})
    _save(
        "Parent with parts",
        type="task",
        extra={"status": "todo"},
        relations=[{"uid": child["uid"], "type": "has-part"}],
    )
    _rewrite(child["uid"], updated_at=_ago(200))

    assert vault_api.review_list()["total"] == 0


def test_closed_or_archived_parent_task_does_not_block(tmp_vault):
    done_parent = _save("Done parent", type="task", extra={"status": "done"})
    child = _save(
        "Done child",
        type="task",
        extra={"status": "done"},
        relations=[{"uid": done_parent["uid"], "type": "belongs-to"}],
    )
    archived_parent = _save("Archived parent", type="task", extra={"status": "todo"})
    _rewrite(archived_parent["uid"], state="archived", archived_at=_ago(100))
    child2 = _save(
        "Done child two",
        type="task",
        extra={"status": "done"},
        relations=[{"uid": archived_parent["uid"], "type": "belongs-to"}],
    )
    for uid in (child["uid"], child2["uid"]):
        _rewrite(uid, updated_at=_ago(200))

    assert len(_archive_entries(vault_api.review_list())) == 2


def test_active_project_parent_does_not_block(tmp_vault):
    project = _save("Active project", type="project", extra={"status": "active"})
    task = _save(
        "Done task in active project",
        type="task",
        extra={"status": "done"},
        relations=[{"uid": project["uid"], "type": "belongs-to"}],
    )
    _rewrite(task["uid"], updated_at=_ago(200))

    entries = _archive_entries(vault_api.review_list())

    assert [e["notes"][0]["uid"] for e in entries] == [task["uid"]]


def test_an_open_log_parent_does_not_block(tmp_vault):
    """Only a parent task's own `status` (todo/in-progress) blocks; a log with
    log_status: in-progress is not a parent task."""
    subject = _save("Some topic", type="document")
    log = vault_api.save(
        type="log",
        title="An open log",
        body="notes",
        relations=[],
        extra_fields={"subject_uid": subject["uid"], "log_status": "in-progress"},
    )
    assert "errors" not in log, log
    child = _save(
        "Done child of a log",
        type="task",
        extra={"status": "done"},
        relations=[{"uid": log["uid"], "type": "belongs-to"}],
    )
    _rewrite(child["uid"], updated_at=_ago(200))

    entries = _archive_entries(vault_api.review_list())

    assert [e["notes"][0]["uid"] for e in entries] == [child["uid"]]


def test_archive_entries_follow_stored_questions_oldest_first(tmp_vault):
    _save("Unsure task", type="task", needs_user_review=[_task_item("maybe", "2026-12-19")])
    older = _save("Older done", type="task", extra={"status": "done"})
    _rewrite(older["uid"], updated_at=_ago(300))
    newer = _save("Newer done", type="task", extra={"status": "done"})
    _rewrite(newer["uid"], updated_at=_ago(120))

    entries = vault_api.review_list()["entries"]

    assert [e["kind"] for e in entries] == ["task", "archive", "archive"]
    assert [e["notes"][0]["uid"] for e in entries[1:]] == [older["uid"], newer["uid"]]


def test_review_list_text_includes_archive_entries(tmp_vault):
    note = _save("Done old", type="task", extra={"status": "done"})
    _rewrite(note["uid"], updated_at=_ago(200))

    text = server._review_list_text(vault_api.review_list())

    assert "Archive this completed item?" in text
    assert "Archive | Keep" in text
    assert note["uid"] in text


def test_archive_answer_archives_every_note_in_one_undoable_commit(tmp_vault):
    first = _save("Done one", type="task", extra={"status": "done"})
    second = _save("Cancelled two", type="task", extra={"status": "cancelled"})
    _rewrite(first["uid"], updated_at=_ago(200))
    _rewrite(second["uid"], updated_at=_ago(150))
    entries = _archive_entries(vault_api.review_list())
    assert len(entries) == 2
    before = len(vault_api.history(first["uid"]))

    result = vault_api.apply_review_answer(
        "archive", None, "Archive", [first["uid"], second["uid"]], entries[0]["reason"]
    )

    assert result["archived"] is True
    assert result["note_uids"] == [first["uid"], second["uid"]]
    fm, _ = _frontmatter(first["uid"])
    assert fm["state"] == "archived"
    assert fm["archived_at"]
    fm2, _ = _frontmatter(second["uid"])
    assert fm2["state"] == "archived"
    assert vault_api.review_list()["total"] == 0
    lc = vault_api.last_change()
    assert lc["undoable"] is True
    assert lc["subject"].startswith("Archive ")
    assert len(vault_api.history(first["uid"])) == before + 1

    vault_api.undo_last_change(lc["commit"])
    fm, _ = _frontmatter(first["uid"])
    assert fm["state"] == "active"
    assert fm.get("archived_at") is None
    fm2, _ = _frontmatter(second["uid"])
    assert fm2["state"] == "active"


def test_archive_answer_dedupes_repeated_note_uids(tmp_vault):
    note = _save("Done twice", type="task", extra={"status": "done"})
    _rewrite(note["uid"], updated_at=_ago(200))

    result = vault_api.apply_review_answer(
        "archive", None, "Archive", [note["uid"], note["uid"]], "Done 200 days ago"
    )

    assert result["note_uids"] == [note["uid"]]
    assert len(result["notes"]) == 1


def test_keep_writes_nothing_and_the_entry_stays(tmp_vault):
    note = _save("Done kept", type="task", extra={"status": "done"})
    _rewrite(note["uid"], updated_at=_ago(200))
    entry = _archive_entries(vault_api.review_list())[0]
    before = vault_api.get(note["uid"])

    result = vault_api.apply_review_answer("archive", None, "Keep", [note["uid"]], entry["reason"])

    assert result["kept"] is True
    assert "archived" not in result
    assert vault_api.get(note["uid"]) == before
    again = vault_api.review_list()
    assert [e["notes"][0]["uid"] for e in _archive_entries(again)] == [note["uid"]]


def test_archive_answer_refuses_a_note_that_is_not_closed(tmp_vault):
    note = _save("Still open", type="task")

    with pytest.raises(ValueError, match="not a closed item"):
        vault_api.apply_review_answer("archive", None, "Archive", [note["uid"]], "x")
    fm, _ = _frontmatter(note["uid"])
    assert fm["state"] == "active"


def test_archive_answer_refuses_an_already_archived_note(tmp_vault):
    note = _save("Done archived", type="task", extra={"status": "done"})
    _rewrite(note["uid"], updated_at=_ago(200), state="archived", archived_at=_ago(190))

    with pytest.raises(ValueError, match="already archived"):
        vault_api.apply_review_answer("archive", None, "Archive", [note["uid"]], "x")


def test_archive_answer_refuses_a_missing_note_and_leaves_the_batch_active(tmp_vault):
    note = _save("Done kept on disk", type="task", extra={"status": "done"})
    _rewrite(note["uid"], updated_at=_ago(200))

    with pytest.raises(FileNotFoundError):
        vault_api.apply_review_answer("archive", None, "Archive", [note["uid"], "deadbeef"], "x")

    fm, _ = _frontmatter(note["uid"])
    assert fm["state"] == "active"


def test_archive_answer_rejects_an_unknown_answer_label(tmp_vault):
    note = _save("Done old", type="task", extra={"status": "done"})
    _rewrite(note["uid"], updated_at=_ago(200))

    with pytest.raises(ValueError, match="Unknown answer"):
        vault_api.apply_review_answer("archive", None, "Yes", [note["uid"]], "x")


def test_mcp_apply_archive_requires_confirmation(tmp_vault):
    note = _save("Done old", type="task", extra={"status": "done"})
    _rewrite(note["uid"], updated_at=_ago(200))
    entry = _archive_entries(vault_api.review_list())[0]

    refused = json_of(_call("apply_review_answer", {
        "kind": "archive",
        "target_uid": None,
        "answer": "Archive",
        "note_uids": [note["uid"]],
        "reason": entry["reason"],
        "user_confirmed": False,
    }))
    assert "error" in refused
    fm, _ = _frontmatter(note["uid"])
    assert fm["state"] == "active"

    out = json_of(_call("apply_review_answer", {
        "kind": "archive",
        "target_uid": None,
        "answer": "Archive",
        "note_uids": [note["uid"]],
        "reason": entry["reason"],
        "user_confirmed": True,
    }))
    assert out.get("archived") is True
    fm, _ = _frontmatter(note["uid"])
    assert fm["state"] == "archived"
