"""Import work logs and status snapshots from admitted project roots."""

import json
from uuid import NAMESPACE_URL, uuid5

import pytest

from research_dashboard.cli import main
from research_dashboard.db import init_db
from research_dashboard.log_sync import latest_log_entry, status_entry, sync_project_logs
from research_dashboard.registry import add_project, add_project_root, get_project
from research_dashboard.settings import Settings
from research_dashboard.state import project_read_model


WORKLOG = """# Work log: Example study

## 2026-12-10 (design review)
- Did: Compared the two designs.
Output: [Report](project_reports/README.md)

## 2026-12-10 (follow-up)
- Decided (proposal): Review the criteria.

## 2026-12-09
- Did: Drafted the outline.
"""

STATUS = """# Status: Example study
**State:** Waiting · _updated 2026-12-10_

The first comparison is ready to review.
The interpretation is provisional.

## Waiting on
Review of the draft interpretation.

## Aim
Compare the two designs.

## Current analysis plan
Draft tables.

## Next steps (pending review)
- Send the outline.
- Review the notes.

## 2026-12-11
Earlier history from the file.
"""


@pytest.fixture
def connection(tmp_path):
    db = init_db(Settings(tmp_path / "runtime"))
    yield db
    db.close()


def registered_root(connection, tmp_path, lifecycle="Active"):
    root = (tmp_path / "study").resolve()
    root.mkdir()
    add_project(connection, {
        "project_id": "study", "name": "Example study", "domain": "Open Science", "lifecycle": lifecycle,
    })
    add_project_root(connection, "study", root)
    return root


@pytest.mark.parametrize(("heading", "item", "title"), [
    (" (design review)", "Did: Compared designs.", "design review"),
    ("", "Did: Compared designs.", "Compared designs."),
    ("", "Decided (proposal): " + "Comparison " * 20, ("Comparison " * 20)[:120].rstrip()),
])
def test_worklog_title_uses_label_or_first_item(heading, item, title):
    entry = latest_log_entry(f"## 2026-12-10{heading}\n- {item}\n- Did: Drafted tables.", worklog=True)
    assert entry["title"] == title
    assert entry["body"] == f"### {heading.strip()}\n- {item}\n- Did: Drafted tables."


def test_worklog_imports_only_newest_date_and_groups_same_day_entries(connection, tmp_path):
    path = registered_root(connection, tmp_path) / "WORKLOG.md"
    path.write_text(WORKLOG, encoding="utf-8")
    preview, = sync_project_logs(connection, dry_run=True)
    assert preview == {
        "project_id": "study", "path": str(path), "event_id": preview["event_id"], "status": "would_import",
    }
    assert project_read_model(connection, "study")["timeline"] == []
    imported, = sync_project_logs(connection)
    assert imported == {**preview, "status": "imported"}
    assert sync_project_logs(connection) == []
    event, = project_read_model(connection, "study")["timeline"]
    assert event["event_type"] == "project_log_update"
    assert event["observed_at"].startswith("2026-12-10T00:00:00")
    assert event["what_changed"] == "2 project updates recorded"
    assert "without assuming recency" in event["context"]
    assert "does not independently validate" in event["context"]
    assert event["context"].partition("\n\n")[2] == (
        "### (design review)\n- Did: Compared the two designs.\nOutput: [Report](project_reports/README.md)\n\n"
        "### (follow-up)\n- Decided (proposal): Review the criteria."
    )
    assert event["source_session"] == "project-log:" + str(path)
    assert event["evidence"][0]["locator"] == str(path)

    newest = WORKLOG.replace(
        "## 2026-12-10 (design review)",
        "## 2026-12-11\n- Did: Revised the draft.\n\n## 2026-12-10 (design review)",
    )
    path.write_text(newest, encoding="utf-8")
    imported, = sync_project_logs(connection)
    timeline = project_read_model(connection, "study")["timeline"]
    assert len(timeline) == 2
    event = next(event for event in timeline if event["event_id"] == imported["event_id"])
    assert event["observed_at"].startswith("2026-12-11T00:00:00")
    assert event["what_changed"] == "Revised the draft."
    assert event["context"].partition("\n\n")[2] == "### \n- Did: Revised the draft."
    assert sync_project_logs(connection) == []


def test_status_imports_selected_sections_without_changing_project_state(connection, tmp_path):
    path = registered_root(connection, tmp_path) / "STATUS.md"
    path.write_text(STATUS, encoding="utf-8")
    imported, = sync_project_logs(connection)
    summary = project_read_model(connection, "study")
    event, = summary["timeline"]
    assert event["event_id"] == imported["event_id"]
    assert event["event_type"] == "project_log_update"
    assert event["observed_at"].startswith("2026-12-10T00:00:00")
    assert event["what_changed"] == "Status: Waiting"
    assert event["new_state"] is None
    assert summary["status"] == "Active"
    assert get_project(connection, "study")["lifecycle"] == "Active"
    lead = "The first comparison is ready to review.\nThe interpretation is provisional."
    waiting = "## Waiting on\nReview of the draft interpretation."
    next_steps = "- Send the outline.\n- Review the notes."
    assert event["progress"] == {
        "current_step": lead, "purpose": "Compare the two designs.", "next_step": next_steps,
    }
    assert event["next_action"] == next_steps
    assert "does not independently validate" in event["context"]
    assert event["context"].partition("\n\n")[2] == (
        f"{lead}\n\n{waiting}\n\n## Next steps (pending review)\n{next_steps}"
    )
    assert event["source_session"] == "project-log:" + str(path)
    assert event["evidence"][0]["locator"] == str(path)


def test_status_event_identity_tracks_each_selected_field(connection, tmp_path):
    path = registered_root(connection, tmp_path) / "STATUS.md"
    content = STATUS
    path.write_text(content, encoding="utf-8")
    first, = sync_project_logs(connection)
    ids = {first["event_id"]}
    for before, after in (
        ("Waiting ·", "Paused ·"),
        ("ready to review", "ready to share"),
        ("draft interpretation", "revised interpretation"),
        ("two designs", "three designs"),
        ("Send the outline", "Send the revised outline"),
        ("_updated 2026-12-10_", "_updated 2026-12-12_"),
    ):
        content = content.replace(before, after)
        path.write_text(content, encoding="utf-8")
        imported, = sync_project_logs(connection)
        assert imported["event_id"] not in ids
        ids.add(imported["event_id"])
        assert sync_project_logs(connection) == []
    path.write_text(content.replace("Earlier history", "Revised history"), encoding="utf-8")
    assert sync_project_logs(connection) == []
    assert len(project_read_model(connection, "study")["timeline"]) == 7


@pytest.mark.parametrize("state_line", [
    "_updated 2026-12-10_",
    "**State:** Active",
    "**State:** Active · _updated 2026-02-30_",
    "**State:** Active\n_updated 2026-12-10_",
])
def test_status_skips_files_without_valid_date_on_state_line(connection, tmp_path, state_line):
    path = registered_root(connection, tmp_path) / "STATUS.md"
    path.write_text(f"# Status\n{state_line}\n\n## 2026-12-11\nAn entry.\n", encoding="utf-8")
    assert sync_project_logs(connection) == []
    assert project_read_model(connection, "study")["timeline"] == []


def test_status_parser_accepts_case_insensitive_next_steps_prefix():
    entry = status_entry("**State:** Active · _updated 2026-12-10_\n\n"
                         "## nExT sTePs for this week\n- Send the outline.")
    assert entry["current_step"] is None
    assert entry["purpose"] is None
    assert entry["next_step"] == "- Send the outline."


def test_status_import_uses_english_fallbacks_for_missing_sections(connection, tmp_path):
    path = registered_root(connection, tmp_path) / "STATUS.md"
    path.write_text("**State:** Active · _updated 2026-12-10_\n", encoding="utf-8")
    sync_project_logs(connection)
    event, = project_read_model(connection, "study")["timeline"]
    assert event["progress"] == {
        "current_step": "Status: Active", "purpose": "Record dated project-log activity", "next_step": None,
    }
    assert event["next_action"] is None


@pytest.mark.parametrize("lifecycle", ["Active", "Archived", "Completed"])
def test_cli_sync_imports_both_files_only_for_admitted_projects(connection, tmp_path, monkeypatch, capsys, lifecycle):
    monkeypatch.setenv("RESEARCH_DASHBOARD_HOME", str(tmp_path / "runtime"))
    root = registered_root(connection, tmp_path, lifecycle)
    (root / "WORKLOG.md").write_text(WORKLOG, encoding="utf-8")
    (root / "STATUS.md").write_text(STATUS, encoding="utf-8")
    assert main(["sync", "--dry-run"]) == 0
    preview = json.loads(capsys.readouterr().out)["log_updates"]
    expected = {str(root / "WORKLOG.md"), str(root / "STATUS.md")} if lifecycle == "Active" else set()
    assert {receipt["path"] for receipt in preview} == expected
    assert all(receipt["status"] == "would_import" for receipt in preview)
    assert project_read_model(connection, "study")["timeline"] == []
    assert main(["sync"]) == 0
    assert json.loads(capsys.readouterr().out)["log_updates"] == [
        {**receipt, "status": "imported"} for receipt in preview
    ]
    assert len(project_read_model(connection, "study")["timeline"]) == len(expected)


def test_log_sync_skips_symlinks_oversize_files_and_unregistered_logs(connection, tmp_path):
    root = registered_root(connection, tmp_path)
    unregistered = tmp_path / "STATUS.md"
    unregistered.write_text(STATUS, encoding="utf-8")
    (root / "STATUS.md").symlink_to(unregistered)
    (root / "WORKLOG.md").write_text(WORKLOG.ljust(200_001), encoding="utf-8")
    (root / "OTHER.md").write_text(WORKLOG, encoding="utf-8")
    assert sync_project_logs(connection) == []
    assert project_read_model(connection, "study")["timeline"] == []


def test_legacy_log_event_ids_and_payload_are_preserved(connection, tmp_path):
    root = registered_root(connection, tmp_path)
    (root / "project_reports").mkdir()
    paths = [root / name for name in (
        "project_reports/PROJECT_LOG.md", "PROJECT_LOG.md", "CHANGES.md", "CHANGELOG.md",
    )]
    for path in paths:
        path.write_text("## 2026-12-10\nFirst note.\nSecond line.\n", encoding="utf-8")
    # Pin the original digest and UUID namespace/name, with the temporary root supplied at runtime.
    digest = "00e0182e1e88ab8221a90210caa6143409f643fffd50f990906a17be4b4bb871"
    assert {receipt["event_id"] for receipt in sync_project_logs(connection)} == {
        str(uuid5(NAMESPACE_URL, f"dashboard-project-log:study:{path}:{digest}")) for path in paths
    }
    for event in project_read_model(connection, "study")["timeline"]:
        assert event["what_changed"] == "First note."
        assert event["context"] == (
            "Project log dated 2026-12-10 records the following. The source provides a date only; "
            "midnight UTC is an ordering convention, not an observed time. Same-day entries retain file order "
            "without assuming recency. Importing this log does not independently validate analytical claims."
            "\n\n### First note.\nSecond line."
        )
    assert sync_project_logs(connection) == []
