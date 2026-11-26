import json
from pathlib import Path

from gitlab_activity_exporter.replay import load_export, replay_to_git, write_export
from gitlab_activity_exporter.models import ActivityItem, ExportManifest


def _sample_export() -> ExportManifest:
    return ExportManifest(
        version=1,
        exported_at="2026-03-26T12:00:00+00:00",
        gitlab_host="https://gitlab.example.com",
        user={"id": 1, "username": "ada", "name": "Ada"},
        summary={"total": 2, "commit": 1, "merge_request": 1},
        activities=[
            ActivityItem(
                id="a1",
                timestamp="2025-01-01T10:00:00+00:00",
                type="commit",
                action="authored",
                project_path="g/a",
                title="First",
                commit_message="[gitlab] commit/authored (g/a): First",
            ),
            ActivityItem(
                id="a2",
                timestamp="2025-01-02T10:00:00+00:00",
                type="merge_request",
                action="opened",
                project_path="g/b",
                title="Second",
                commit_message="[gitlab] merge_request/opened (g/b): Second",
            ),
        ],
    )


def test_write_and_load_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "out.json"
    write_export(_sample_export(), path)
    loaded = load_export(path)
    assert loaded.summary["total"] == 2
    assert loaded.activities[0].id == "a1"


def test_replay_log_mode_creates_dated_commits(tmp_path: Path) -> None:
    repo = tmp_path / "mirror"
    result = replay_to_git(
        _sample_export(),
        repo,
        mode="log",
        author_name="Ada",
        author_email="ada@users.noreply.github.com",
        init_repo=True,
    )
    assert result.created == 2
    log = (repo / "GITLAB_ACTIVITY.md").read_text(encoding="utf-8")
    assert "activity-id: a1" in log
    assert "activity-id: a2" in log

    # Idempotent second run skips both.
    again = replay_to_git(
        _sample_export(),
        repo,
        mode="log",
        author_name="Ada",
        author_email="ada@users.noreply.github.com",
    )
    assert again.created == 0
    assert again.skipped == 2


def test_replay_empty_mode(tmp_path: Path) -> None:
    repo = tmp_path / "empty-mirror"
    result = replay_to_git(
        _sample_export(),
        repo,
        mode="empty",
        author_email="ada@example.com",
        init_repo=True,
    )
    assert result.created == 2
    assert not (repo / "GITLAB_ACTIVITY.md").exists()


def test_replay_dry_run(tmp_path: Path) -> None:
    repo = tmp_path / "dry"
    result = replay_to_git(
        _sample_export(),
        repo,
        mode="log",
        dry_run=True,
    )
    assert result.created == 2
    assert not repo.exists()
