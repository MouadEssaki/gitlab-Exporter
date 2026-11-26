from __future__ import annotations

import hashlib
import re
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Callable

from dateutil import parser as date_parser

from gitlab_activity_exporter.client import GitLabClient
from gitlab_activity_exporter.models import ActivityItem, ActivityType, ExportManifest

ProgressCallback = Callable[[str], None]

# Event actions that are "you clicked something" but not authored work.
_NOISE_EVENT_ACTIONS = {
    "joined",
    "left",
    "created",
    "destroyed",
    "removed",
    "imported",
    "accepted",  # merging someone else's MR
    "approved",
    "unapproved",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _stable_id(*parts: object) -> str:
    raw = "|".join("" if p is None else str(p) for p in parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = date_parser.isoparse(value)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _in_range(
    value: str | None,
    *,
    after: datetime | None,
    before: datetime | None,
) -> bool:
    dt = _parse_dt(value)
    if dt is None:
        return True
    if after and dt < after:
        return False
    if before and dt > before:
        return False
    return True


def _clip(text: str | None, limit: int = 4000) -> str | None:
    if text is None:
        return None
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _one_line(text: str | None, limit: int = 72) -> str:
    if not text:
        return ""
    line = re.sub(r"\s+", " ", text).strip()
    if len(line) <= limit:
        return line
    return line[: limit - 1] + "…"


def _project_path(item: dict[str, Any]) -> str | None:
    refs = item.get("references") or {}
    full = refs.get("full")
    if isinstance(full, str) and "!" in full:
        return full.rsplit("!", 1)[0]
    if isinstance(full, str) and "#" in full:
        return full.rsplit("#", 1)[0]
    project = item.get("project") or {}
    if isinstance(project, dict):
        return project.get("path_with_namespace")
    return item.get("path_with_namespace") or item.get("project_path")


def _commit_message(kind: str, action: str, project: str | None, title: str) -> str:
    project_bit = f" ({project})" if project else ""
    subject = _one_line(title) or action
    return f"[gitlab] {kind}/{action}{project_bit}: {subject}"


def _map_event_type(action_name: str, target_type: str | None) -> ActivityType:
    action = (action_name or "").lower()
    target = (target_type or "").lower()
    if action == "pushed" or "push" in action:
        return "commit"
    if target in {"mergerequest", "merge_request"}:
        if "comment" in action or action == "commented on":
            return "merge_request_comment"
        return "merge_request"
    if target == "issue":
        if "comment" in action or action == "commented on":
            return "issue_comment"
        return "issue"
    if target in {"note", "diffnote"}:
        return "note"
    if target == "wiki":
        return "wiki"
    if target == "snippet":
        return "snippet"
    if target == "milestone":
        return "milestone"
    if target == "project":
        return "project"
    return "other"


def _event_is_noise(event: dict[str, Any]) -> bool:
    action = (event.get("action_name") or "").lower().strip()
    target = (event.get("target_type") or "").lower()
    if action in _NOISE_EVENT_ACTIONS:
        return True
    if target == "project":
        return True
    kind = _map_event_type(action, target)
    if kind in {"project", "other", "wiki", "snippet", "milestone"}:
        return True
    return False


def _from_event(event: dict[str, Any]) -> list[ActivityItem]:
    action = event.get("action_name") or "activity"
    target_type = event.get("target_type")
    project = (event.get("project") or {}).get("path_with_namespace")
    project_id = (event.get("project") or {}).get("id") or event.get("project_id")
    created = event.get("created_at") or _now_iso()
    target_title = event.get("target_title") or ""
    target_iid = event.get("target_iid")
    url = None
    if project and target_iid and target_type:
        t = (target_type or "").lower()
        if t in {"mergerequest", "merge_request"}:
            url = f"/{project}/-/merge_requests/{target_iid}"
        elif t == "issue":
            url = f"/{project}/-/issues/{target_iid}"

    items: list[ActivityItem] = []
    push = event.get("push_data") or {}
    if push and (action or "").lower().startswith("pushed"):
        # Pushes are noisy (can include others' commits). Prefer repository
        # commit scan for authorship; keep push events only as metadata-ish
        # "commit" entries keyed by tip SHA so they dedupe with real commits.
        commit_to = push.get("commit_to")
        ref = push.get("ref")
        title = push.get("commit_title") or target_title or f"push to {ref}"
        kind: ActivityType = "commit"
        item_id = (
            _stable_id("commit", project_id, commit_to)
            if project_id and commit_to
            else _stable_id("event", event.get("id"), commit_to or title)
        )
        items.append(
            ActivityItem(
                id=item_id,
                timestamp=created,
                type=kind,
                action=action,
                project_path=project,
                project_id=project_id,
                title=title,
                body=_clip(
                    "\n".join(
                        p
                        for p in [
                            f"ref: {ref}" if ref else None,
                            f"to: {commit_to}" if commit_to else None,
                            f"commits: {push.get('commit_count')}"
                            if push.get("commit_count")
                            else None,
                        ]
                        if p
                    )
                ),
                url=f"/{project}/-/commit/{commit_to}" if project and commit_to else url,
                commit_message=_commit_message("commit", action, project, title),
                metadata={
                    "source": "event",
                    "event_id": event.get("id"),
                    "push_data": push,
                },
            )
        )
        return items

    kind = _map_event_type(action, target_type)
    title = target_title or f"{action} {target_type or 'activity'}"
    # Semantic IDs so events dedupe against authored MR/issue records.
    t = (target_type or "").lower()
    if project_id and target_iid and t in {"mergerequest", "merge_request"}:
        item_id = _stable_id("mr", project_id, target_iid)
    elif project_id and target_iid and t == "issue":
        item_id = _stable_id("issue", project_id, target_iid)
    else:
        item_id = _stable_id("event", event.get("id"))

    items.append(
        ActivityItem(
            id=item_id,
            timestamp=created,
            type=kind,
            action=action,
            project_path=project,
            project_id=project_id,
            title=title,
            body=None,
            url=url,
            commit_message=_commit_message(kind, action, project, title),
            metadata={
                "source": "event",
                "event_id": event.get("id"),
                "target_type": target_type,
                "target_iid": target_iid,
            },
        )
    )
    return items


def _from_merge_request(mr: dict[str, Any]) -> ActivityItem:
    project = _project_path(mr)
    project_id = mr.get("project_id")
    title = mr.get("title") or f"MR !{mr.get('iid')}"
    created = mr.get("created_at") or _now_iso()
    action = f"opened ({mr.get('state', 'unknown')})"
    return ActivityItem(
        id=_stable_id("mr", project_id, mr.get("iid")),
        timestamp=created,
        type="merge_request",
        action=action,
        project_path=project,
        project_id=project_id,
        title=title,
        body=_clip(mr.get("description")),
        url=mr.get("web_url"),
        commit_message=_commit_message("merge_request", "opened", project, title),
        metadata={
            "source": "merge_request",
            "iid": mr.get("iid"),
            "state": mr.get("state"),
            "merged_at": mr.get("merged_at"),
            "labels": mr.get("labels") or [],
        },
    )


def _from_issue(issue: dict[str, Any]) -> ActivityItem:
    project = _project_path(issue)
    project_id = issue.get("project_id")
    title = issue.get("title") or f"Issue #{issue.get('iid')}"
    created = issue.get("created_at") or _now_iso()
    return ActivityItem(
        id=_stable_id("issue", project_id, issue.get("iid")),
        timestamp=created,
        type="issue",
        action=f"opened ({issue.get('state', 'unknown')})",
        project_path=project,
        project_id=project_id,
        title=title,
        body=_clip(issue.get("description")),
        url=issue.get("web_url"),
        commit_message=_commit_message("issue", "opened", project, title),
        metadata={
            "source": "issue",
            "iid": issue.get("iid"),
            "state": issue.get("state"),
            "labels": issue.get("labels") or [],
        },
    )


def _from_commit(
    commit: dict[str, Any],
    *,
    project_path: str,
    project_id: int,
) -> ActivityItem:
    title = commit.get("title") or commit.get("message") or commit.get("id", "commit")
    created = commit.get("authored_date") or commit.get("created_at") or _now_iso()
    sha = commit.get("id") or commit.get("short_id")
    return ActivityItem(
        id=_stable_id("commit", project_id, sha),
        timestamp=created,
        type="commit",
        action="authored",
        project_path=project_path,
        project_id=project_id,
        title=_one_line(title, 200),
        body=_clip(commit.get("message")),
        url=commit.get("web_url"),
        commit_message=_commit_message("commit", "authored", project_path, title),
        metadata={
            "source": "commit",
            "sha": sha,
            "short_id": commit.get("short_id"),
            "author_email": commit.get("author_email"),
            "author_name": commit.get("author_name"),
        },
    )


def _from_note(
    note: dict[str, Any],
    *,
    kind: ActivityType,
    project_path: str | None,
    project_id: int | None,
    parent_url: str | None,
    parent_title: str,
) -> ActivityItem | None:
    if note.get("system"):
        return None
    body = note.get("body") or ""
    created = note.get("created_at") or _now_iso()
    title = f"Comment on {parent_title}"
    return ActivityItem(
        id=_stable_id("note", note.get("id")),
        timestamp=created,
        type=kind,
        action="commented",
        project_path=project_path,
        project_id=project_id,
        title=title,
        body=_clip(body),
        url=parent_url,
        commit_message=_commit_message(kind, "commented", project_path, _one_line(body) or title),
        metadata={
            "source": "note",
            "note_id": note.get("id"),
            "resolvable": note.get("resolvable"),
            "resolved": note.get("resolved"),
        },
    )


def _match_project(
    path: str | None,
    *,
    include: set[str] | None,
    exclude: set[str] | None,
) -> bool:
    if not path:
        return include is None
    if exclude and any(path == e or path.startswith(e.rstrip("/") + "/") for e in exclude):
        return False
    if include is None:
        return True
    return any(path == i or path.startswith(i.rstrip("/") + "/") for i in include)


def _identity_sets(user: dict[str, Any], emails: list[dict[str, Any]]) -> tuple[set[str], set[str]]:
    email_keys = {
        (user.get("email") or "").lower(),
        (user.get("public_email") or "").lower(),
        (user.get("commit_email") or "").lower(),
    }
    for row in emails:
        email_keys.add((row.get("email") or "").lower())
    email_keys.discard("")

    name_keys = {
        (user.get("name") or "").lower().strip(),
    }
    name_keys.discard("")
    return email_keys, name_keys


def _is_authored_commit(
    commit: dict[str, Any],
    *,
    email_keys: set[str],
    name_keys: set[str],
) -> bool:
    """Strict: commit author email or exact author name must match the user."""
    email = (commit.get("author_email") or "").lower().strip()
    name = (commit.get("author_name") or "").lower().strip()
    if email and email in email_keys:
        return True
    if name and name in name_keys:
        return True
    return False


def _is_merge_commit(commit: dict[str, Any]) -> bool:
    """GitLab UI merges usually create 'Merge branch …' commits."""
    title = (commit.get("title") or commit.get("message") or "").strip()
    if title.startswith("Merge branch "):
        return True
    if title.startswith("Merge remote-tracking branch "):
        return True
    # Second parent indicates a merge commit.
    parents = commit.get("parent_ids") or []
    return isinstance(parents, list) and len(parents) > 1


def is_merge_activity(item: ActivityItem) -> bool:
    """True for merge commits already stored in an export."""
    title = (item.title or "").strip()
    if title.startswith("Merge branch ") or title.startswith("Merge remote-tracking branch "):
        return True
    parents = (item.metadata or {}).get("parent_ids") or []
    return isinstance(parents, list) and len(parents) > 1


def collect_activity(
    client: GitLabClient,
    *,
    after: str | None = None,
    before: str | None = None,
    include_projects: list[str] | None = None,
    exclude_projects: list[str] | None = None,
    include_commits: bool = True,
    include_comments: bool = True,
    include_events: bool = False,
    include_event_noise: bool = False,
    include_pushes: bool = True,
    include_merge_requests: bool = True,
    include_issues: bool = True,
    include_merge_commits: bool = False,
    extra_emails: list[str] | None = None,
    max_projects: int | None = None,
    max_pages: int | None = None,
    progress: ProgressCallback | None = None,
) -> ExportManifest:
    def log(message: str) -> None:
        if progress:
            progress(message)

    user = client.current_user()
    user_id = int(user["id"])
    emails = client.user_emails()
    email_keys, name_keys = _identity_sets(user, emails)
    for extra in extra_emails or []:
        cleaned = extra.lower().strip()
        if cleaned:
            email_keys.add(cleaned)
    log(
        f"Author match: {len(email_keys)} email(s), "
        f"name={user.get('name')!r}"
    )

    after_dt = _parse_dt(after)
    before_dt = _parse_dt(before)
    include_set = set(include_projects) if include_projects else None
    exclude_set = set(exclude_projects) if exclude_projects else None

    by_id: dict[str, ActivityItem] = {}

    def _source_rank(item: ActivityItem) -> int:
        # Prefer concrete API records over event-feed stubs.
        source = (item.metadata or {}).get("source")
        order = {
            "commit": 40,
            "mr_commit": 45,
            "push": 35,
            "merge_request": 40,
            "issue": 40,
            "note": 30,
            "event": 10,
        }
        return order.get(str(source), 0) + len(item.body or "") + len(item.url or "")

    def add(item: ActivityItem | None) -> None:
        if item is None:
            return
        if not _in_range(item.timestamp, after=after_dt, before=before_dt):
            return
        if not _match_project(
            item.project_path,
            include=include_set,
            exclude=exclude_set,
        ):
            return
        existing = by_id.get(item.id)
        if existing is None or _source_rank(item) > _source_rank(existing):
            by_id[item.id] = item

    skipped_commits = 0
    skipped_merge_commits = 0
    rejected_author_samples: list[str] = []
    seen_sha: set[str] = set()
    pushes_resolved = 0

    def consider_commit(
        commit: dict[str, Any],
        *,
        project_path: str,
        project_id: int,
        source: str,
        require_author: bool,
        action: str | None = None,
    ) -> None:
        nonlocal skipped_commits, skipped_merge_commits
        sha = str(commit.get("id") or commit.get("short_id") or "")
        dedupe_key = f"{project_id}:{sha}"
        if sha and dedupe_key in seen_sha:
            # Still allow richer source to replace via add()/rank.
            pass
        if not include_merge_commits and _is_merge_commit(commit):
            skipped_merge_commits += 1
            if sha:
                seen_sha.add(dedupe_key)
            return
        if require_author and not _is_authored_commit(
            commit,
            email_keys=email_keys,
            name_keys=name_keys,
        ):
            skipped_commits += 1
            if len(rejected_author_samples) < 8:
                rejected_author_samples.append(
                    f"{commit.get('author_email')!r} / "
                    f"{commit.get('author_name')!r} · "
                    f"{(commit.get('title') or '')[:60]}"
                )
            return
        if sha:
            seen_sha.add(dedupe_key)
        item = _from_commit(
            commit,
            project_path=project_path,
            project_id=project_id,
        )
        if action:
            item.action = action
        item.metadata["parent_ids"] = commit.get("parent_ids") or []
        item.metadata["source"] = source
        add(item)

    if include_events:
        log("Fetching user events…")
        for event in client.user_events(
            user_id,
            after=after,
            before=before,
            max_pages=max_pages,
        ):
            if not include_event_noise and _event_is_noise(event):
                continue
            for item in _from_event(event):
                if item.url and item.url.startswith("/"):
                    item.url = f"{client.host}{item.url}"
                add(item)

    authored_mrs: list[dict[str, Any]] = []
    if include_merge_requests or include_comments or include_commits:
        log("Fetching authored merge requests…")
        for mr in client.merge_requests_authored(
            user_id,
            updated_after=after,
            updated_before=before,
            max_pages=max_pages,
        ):
            authored_mrs.append(mr)
            if include_merge_requests:
                add(_from_merge_request(mr))

    authored_issues: list[dict[str, Any]] = []
    if include_issues or include_comments:
        log("Fetching authored issues…")
        for issue in client.issues_authored(
            user_id,
            updated_after=after,
            updated_before=before,
            max_pages=max_pages,
        ):
            authored_issues.append(issue)
            if include_issues:
                add(_from_issue(issue))

    projects: list[dict[str, Any]] = []
    log("Listing membership projects…")
    for project in client.membership_projects(max_pages=max_pages):
        path = project.get("path_with_namespace")
        if not _match_project(path, include=include_set, exclude=exclude_set):
            continue
        projects.append(project)
        if max_projects is not None and len(projects) >= max_projects:
            break

    if include_commits:
        # 1) Default-branch / author search (misses feature-branch-only SHAs).
        author_filters: list[str | None] = []
        if email_keys:
            author_filters.extend(sorted(email_keys))
        elif user.get("name"):
            author_filters.append(str(user["name"]))
        elif user.get("username"):
            author_filters.append(str(user["username"]))
        else:
            author_filters.append(None)

        for idx, project in enumerate(projects, start=1):
            path = project["path_with_namespace"]
            project_id = int(project["id"])
            log(f"Fetching commits [{idx}/{len(projects)}]: {path}")
            for author_filter in author_filters:
                for commit in client.project_commits(
                    project_id,
                    author=author_filter,
                    since=after,
                    until=before,
                    max_pages=max_pages,
                ):
                    consider_commit(
                        commit,
                        project_path=path,
                        project_id=project_id,
                        source="commit",
                        require_author=True,
                    )

        # 2) Commits on MRs you authored (includes feature-branch commits).
        for idx, mr in enumerate(authored_mrs, start=1):
            project_id = mr.get("project_id")
            iid = mr.get("iid")
            if project_id is None or iid is None:
                continue
            path = _project_path(mr) or "unknown"
            log(f"Fetching MR commits [{idx}/{len(authored_mrs)}]: {path}!{iid}")
            for commit in client.merge_request_commits(
                int(project_id),
                int(iid),
                max_pages=max_pages,
            ):
                consider_commit(
                    commit,
                    project_path=path,
                    project_id=int(project_id),
                    source="mr_commit",
                    require_author=True,
                )

    # 3) Your push events → resolve real commit objects (profile "pushed to branch").
    if include_pushes or include_commits:
        log("Fetching push events for feature-branch commits…")
        for event in client.user_events(
            user_id,
            after=after,
            before=before,
            max_pages=max_pages,
        ):
            action = (event.get("action_name") or "").lower()
            if not action.startswith("pushed"):
                continue
            push = event.get("push_data") or {}
            project = event.get("project") or {}
            project_id = project.get("id") or event.get("project_id")
            path = project.get("path_with_namespace")
            if project_id is None or not path:
                continue
            if not _match_project(path, include=include_set, exclude=exclude_set):
                continue

            commit_to = push.get("commit_to")
            commit_from = push.get("commit_from")
            ref = push.get("ref") or ""
            branch = ref.removeprefix("refs/heads/") if ref else None
            commits: list[dict[str, Any]] = []

            if commit_from and commit_to and commit_from != "0000000000000000000000000000000000000000":
                commits = client.compare_commits(
                    int(project_id),
                    frm=str(commit_from),
                    to=str(commit_to),
                )
            if not commits and commit_to:
                tip = client.get_commit(int(project_id), str(commit_to))
                if tip:
                    commits = [tip]
            if not commits and branch:
                # New branch / compare failed — walk commits on that branch tip.
                for commit in client.project_commits(
                    int(project_id),
                    ref_name=branch,
                    since=after,
                    until=before,
                    max_pages=1,
                ):
                    commits.append(commit)
                    break

            for commit in commits:
                # Trust push events on your feed: this is your contribution activity.
                consider_commit(
                    commit,
                    project_path=path,
                    project_id=int(project_id),
                    source="push",
                    require_author=False,
                    action="pushed",
                )
                pushes_resolved += 1

    if include_comments:
        for idx, mr in enumerate(authored_mrs, start=1):
            project_id = mr.get("project_id")
            iid = mr.get("iid")
            if project_id is None or iid is None:
                continue
            path = _project_path(mr)
            log(f"Fetching MR comments [{idx}/{len(authored_mrs)}]: {path}!{iid}")
            for note in client.merge_request_notes(
                int(project_id),
                int(iid),
                max_pages=max_pages,
            ):
                author = (note.get("author") or {}).get("id")
                if author != user_id:
                    continue
                add(
                    _from_note(
                        note,
                        kind="merge_request_comment",
                        project_path=path,
                        project_id=project_id,
                        parent_url=mr.get("web_url"),
                        parent_title=mr.get("title") or f"!{iid}",
                    )
                )

        for idx, issue in enumerate(authored_issues, start=1):
            project_id = issue.get("project_id")
            iid = issue.get("iid")
            if project_id is None or iid is None:
                continue
            path = _project_path(issue)
            log(f"Fetching issue comments [{idx}/{len(authored_issues)}]: {path}#{iid}")
            for note in client.issue_notes(
                int(project_id),
                int(iid),
                max_pages=max_pages,
            ):
                author = (note.get("author") or {}).get("id")
                if author != user_id:
                    continue
                add(
                    _from_note(
                        note,
                        kind="issue_comment",
                        project_path=path,
                        project_id=project_id,
                        parent_url=issue.get("web_url"),
                        parent_title=issue.get("title") or f"#{iid}",
                    )
                )

    activities = sorted(
        by_id.values(),
        key=lambda a: (_parse_dt(a.timestamp) or datetime.min.replace(tzinfo=timezone.utc)),
    )
    summary = dict(Counter(a.type for a in activities))
    summary["total"] = len(activities)
    source_summary = dict(
        Counter(str((a.metadata or {}).get("source") or "unknown") for a in activities)
    )

    return ExportManifest(
        version=1,
        exported_at=_now_iso(),
        gitlab_host=client.host,
        user={
            "id": user.get("id"),
            "username": user.get("username"),
            "name": user.get("name"),
            "web_url": user.get("web_url"),
        },
        filters={
            "after": after,
            "before": before,
            "include_projects": include_projects,
            "exclude_projects": exclude_projects,
            "include_commits": include_commits,
            "include_comments": include_comments,
            "include_events": include_events,
            "include_event_noise": include_event_noise,
            "include_merge_requests": include_merge_requests,
            "include_issues": include_issues,
            "max_projects": max_projects,
            "projects_scanned": [p.get("path_with_namespace") for p in projects],
            "author_emails_used": sorted(email_keys),
            "include_merge_commits": include_merge_commits,
            "include_pushes": include_pushes,
            "commits_rejected_not_author": skipped_commits,
            "commits_rejected_merge": skipped_merge_commits,
            "push_commits_resolved": pushes_resolved,
            "rejected_author_samples": rejected_author_samples,
            "by_source": source_summary,
        },
        summary=summary,
        activities=activities,
    )
