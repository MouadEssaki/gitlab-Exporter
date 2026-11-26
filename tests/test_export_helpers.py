from gitlab_activity_exporter.export import (
    _event_is_noise,
    _from_commit,
    _from_event,
    _from_merge_request,
    _from_note,
    _is_authored_commit,
    _is_merge_commit,
    _match_project,
    is_merge_activity,
)


def test_match_project_include_exclude() -> None:
    assert _match_project("group/a", include={"group"}, exclude=None)
    assert not _match_project("other/a", include={"group"}, exclude=None)
    assert not _match_project("group/secret", include=None, exclude={"group/secret"})
    assert _match_project("group/public", include=None, exclude={"group/secret"})


def test_from_merge_request() -> None:
    item = _from_merge_request(
        {
            "id": 9,
            "iid": 3,
            "project_id": 100,
            "title": "Ship exporter",
            "description": "Collects multi-repo activity",
            "created_at": "2025-01-01T10:00:00Z",
            "state": "merged",
            "web_url": "https://gitlab.example.com/g/r/-/merge_requests/3",
            "references": {"full": "g/r!3"},
            "labels": ["tooling"],
        }
    )
    assert item.type == "merge_request"
    assert item.project_path == "g/r"
    assert "Ship exporter" in item.commit_message
    assert item.metadata["state"] == "merged"


def test_from_commit() -> None:
    item = _from_commit(
        {
            "id": "deadbeef",
            "short_id": "deadbee",
            "title": "Tune query",
            "message": "Tune query\n\nDetails",
            "authored_date": "2025-02-01T08:00:00Z",
            "author_email": "ada@example.com",
            "author_name": "Ada",
            "web_url": "https://gitlab.example.com/g/r/-/commit/deadbeef",
        },
        project_path="g/r",
        project_id=100,
    )
    assert item.type == "commit"
    assert item.metadata["sha"] == "deadbeef"


def test_from_event_push_dedupes_by_commit_sha() -> None:
    items = _from_event(
        {
            "id": 1,
            "action_name": "pushed to",
            "created_at": "2025-03-01T12:00:00Z",
            "project": {"id": 5, "path_with_namespace": "g/r"},
            "push_data": {
                "commit_title": "Hello",
                "commit_to": "abc",
                "ref": "refs/heads/main",
                "commit_count": 1,
            },
        }
    )
    assert len(items) == 1
    assert items[0].type == "commit"
    assert items[0].project_path == "g/r"
    # Same id as a real commit with that SHA in project 5.
    real = _from_commit(
        {
            "id": "abc",
            "title": "Hello",
            "authored_date": "2025-03-01T12:00:00Z",
            "author_email": "ada@example.com",
            "author_name": "Ada",
        },
        project_path="g/r",
        project_id=5,
    )
    assert items[0].id == real.id


def test_from_note_skips_system() -> None:
    assert (
        _from_note(
            {"id": 1, "system": True, "body": "merged", "created_at": "2025-01-01T00:00:00Z"},
            kind="merge_request_comment",
            project_path="g/r",
            project_id=1,
            parent_url="https://example.com",
            parent_title="MR",
        )
        is None
    )


def test_event_noise_and_authored_commit() -> None:
    assert _event_is_noise({"action_name": "joined", "target_type": "Project"})
    assert _event_is_noise({"action_name": "accepted", "target_type": "MergeRequest"})
    assert not _event_is_noise(
        {"action_name": "opened", "target_type": "MergeRequest", "target_title": "x"}
    )

    assert _is_authored_commit(
        {"author_email": "ada@ex.com", "author_name": "Other"},
        email_keys={"ada@ex.com"},
        name_keys={"ada lovelace"},
    )
    assert not _is_authored_commit(
        {"author_email": "bob@ex.com", "author_name": "Bob"},
        email_keys={"ada@ex.com"},
        name_keys={"ada lovelace"},
    )
    assert not _is_authored_commit(
        {"author_email": "", "author_name": ""},
        email_keys={"ada@ex.com"},
        name_keys={"ada"},
    )


def test_merge_commit_detection() -> None:
    assert _is_merge_commit({"title": "Merge branch 'feature' into 'develop'"})
    assert _is_merge_commit({"title": "Fix bug", "parent_ids": ["a", "b"]})
    assert not _is_merge_commit({"title": "Improve form date inputs", "parent_ids": ["a"]})

    item = _from_commit(
        {
            "id": "abc",
            "title": "Merge branch 'x' into 'develop'",
            "authored_date": "2026-09-11T18:56:53Z",
            "author_email": "ada@ex.com",
            "author_name": "Ada",
        },
        project_path="g/r",
        project_id=1,
    )
    assert is_merge_activity(item)
