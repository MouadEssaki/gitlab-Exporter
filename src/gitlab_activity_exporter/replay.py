from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from datetime import timezone
from pathlib import Path
from typing import Literal

from dateutil import parser as date_parser

from gitlab_activity_exporter.models import ActivityItem, ExportManifest

ReplayMode = Literal["empty", "log"]


@dataclass
class ReplayResult:
    created: int
    skipped: int
    dry_run: bool
    repo: Path


def load_export(path: Path) -> ExportManifest:
    data = json.loads(path.read_text(encoding="utf-8"))
    return ExportManifest.model_validate(data)


def _run_git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _ensure_repo(repo: Path, *, init: bool) -> None:
    git_dir = repo / ".git"
    if git_dir.exists():
        return
    if not init:
        raise RuntimeError(
            f"{repo} is not a git repository. Pass --init-repo to create one."
        )
    repo.mkdir(parents=True, exist_ok=True)
    _run_git(repo, "init")


def _activity_to_log_line(item: ActivityItem) -> str:
    project = item.project_path or "unknown"
    url = f" ({item.url})" if item.url else ""
    body = ""
    if item.body:
        indented = "\n".join(f"  > {line}" for line in item.body.splitlines()[:20])
        body = f"\n{indented}\n"
    return (
        f"### {item.timestamp} · {item.type}/{item.action} · {project}\n"
        f"**{item.title}**{url}\n"
        f"{body}\n"
        f"<!-- activity-id: {item.id} -->\n"
    )


def _already_replayed_ids(log_path: Path) -> set[str]:
    if not log_path.exists():
        return set()
    ids: set[str] = set()
    for line in log_path.read_text(encoding="utf-8").splitlines():
        marker = "<!-- activity-id: "
        if marker in line:
            ids.add(line.split(marker, 1)[1].split(" -->", 1)[0].strip())
    return ids


def _normalize_timestamp(value: str) -> str:
    dt = date_parser.isoparse(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _git_env(
    *,
    author_name: str,
    author_email: str,
    timestamp: str,
) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "GIT_AUTHOR_NAME": author_name,
            "GIT_AUTHOR_EMAIL": author_email,
            "GIT_COMMITTER_NAME": author_name,
            "GIT_COMMITTER_EMAIL": author_email,
            "GIT_AUTHOR_DATE": timestamp,
            "GIT_COMMITTER_DATE": timestamp,
        }
    )
    return env


def replay_to_git(
    export: ExportManifest,
    repo: Path,
    *,
    mode: ReplayMode = "log",
    author_name: str | None = None,
    author_email: str | None = None,
    log_file: str = "GITLAB_ACTIVITY.md",
    dry_run: bool = False,
    init_repo: bool = False,
    limit: int | None = None,
) -> ReplayResult:
    if not dry_run:
        _ensure_repo(repo, init=init_repo)

    author_name = (
        author_name
        or export.user.get("name")
        or export.user.get("username")
        or "GitLab Exporter"
    )
    author_email = author_email or "gitlab-activity@localhost"

    activities = list(export.activities)
    if limit is not None:
        activities = activities[:limit]

    log_path = repo / log_file
    seen = _already_replayed_ids(log_path) if mode == "log" else set()

    created = 0
    skipped = 0

    if mode == "log" and not dry_run and not log_path.exists():
        header = (
            f"# GitLab activity replay\n\n"
            f"Exported from `{export.gitlab_host}` "
            f"as @{export.user.get('username')} on {export.exported_at}.\n\n"
            f"Each section below corresponds to one dated git commit.\n\n"
        )
        log_path.write_text(header, encoding="utf-8")
        _run_git(repo, "add", log_file)
        try:
            _run_git(repo, "rev-parse", "HEAD")
        except subprocess.CalledProcessError:
            env = _git_env(
                author_name=author_name,
                author_email=author_email,
                timestamp=export.exported_at,
            )
            _run_git(repo, "commit", "-m", "chore: seed GitLab activity log", env=env)

    for item in activities:
        if item.id in seen:
            skipped += 1
            continue

        timestamp = _normalize_timestamp(item.timestamp)
        message = item.commit_message

        if dry_run:
            created += 1
            continue

        env = _git_env(
            author_name=author_name,
            author_email=author_email,
            timestamp=timestamp,
        )

        if mode == "log":
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(_activity_to_log_line(item))
            _run_git(repo, "add", log_file)
            _run_git(repo, "commit", "-m", message, env=env)
        else:
            _run_git(repo, "commit", "--allow-empty", "-m", message, env=env)

        created += 1
        seen.add(item.id)

    return ReplayResult(created=created, skipped=skipped, dry_run=dry_run, repo=repo)


def write_export(manifest: ExportManifest, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = manifest.model_dump(mode="json")
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
