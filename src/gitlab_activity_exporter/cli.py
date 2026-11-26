from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Optional

import httpx
import typer
from rich.console import Console
from rich.table import Table

from gitlab_activity_exporter import __version__
from gitlab_activity_exporter.client import GitLabAPIError, GitLabClient
from gitlab_activity_exporter.export import collect_activity
from gitlab_activity_exporter.replay import load_export, replay_to_git, write_export

app = typer.Typer(
    name="gitlab-activity-exporter",
    help=(
        "Export your GitLab activity across repos (MRs, commits, comments, issues) "
        "into a JSON file, then optionally replay it as dated commits in a private "
        "GitHub repo."
    ),
    no_args_is_help=True,
    add_completion=False,
)
console = Console(stderr=True)


def _token_from_env_or_option(token: Optional[str]) -> str:
    value = token or os.environ.get("GITLAB_TOKEN") or os.environ.get("GITLAB_PRIVATE_TOKEN")
    if not value:
        console.print(
            "[red]Missing GitLab token.[/red] Pass --token or set GITLAB_TOKEN."
        )
        raise typer.Exit(code=2)
    return value


def _split_csv(value: Optional[str]) -> list[str] | None:
    if not value:
        return None
    parts = [p.strip() for p in value.split(",") if p.strip()]
    return parts or None


def _resolve_ssl_verify(
    *,
    insecure: bool,
    ca_cert: Optional[Path],
) -> bool | str:
    """Return httpx verify setting: True, False, or CA bundle path."""
    env_insecure = os.environ.get("GITLAB_SSL_NO_VERIFY", "").lower() in {
        "1",
        "true",
        "yes",
    }
    env_ca = os.environ.get("GITLAB_CA_CERT") or os.environ.get("REQUESTS_CA_BUNDLE")
    if insecure or env_insecure:
        return False
    if ca_cert is not None:
        return str(ca_cert)
    if env_ca:
        return env_ca
    return True


def _handle_transport_error(exc: Exception) -> None:
    message = str(exc)
    console.print(f"[red]Connection failed:[/red] {message}")
    if "CERTIFICATE_VERIFY_FAILED" in message or "certificate" in message.lower():
        console.print(
            "[yellow]Your GitLab uses a corporate/self-signed certificate.[/yellow]\n"
            "Retry with [bold]--insecure[/bold], or pass your company CA via "
            "[bold]--ca-cert path\\to\\corp-ca.pem[/bold] "
            "(or set GITLAB_CA_CERT / GITLAB_SSL_NO_VERIFY=1)."
        )
    raise typer.Exit(code=1) from exc


@app.callback()
def main_callback() -> None:
    """GitLab activity exporter."""


@app.command("version")
def version_cmd() -> None:
    """Print the package version."""
    typer.echo(__version__)


@app.command("whoami")
def whoami(
    token: Optional[str] = typer.Option(
        None,
        "--token",
        "-t",
        help="GitLab personal access token (or set GITLAB_TOKEN).",
        envvar="GITLAB_TOKEN",
    ),
    host: str = typer.Option(
        "https://gitlab.com",
        "--host",
        help="GitLab host URL (self-managed OK).",
        envvar="GITLAB_HOST",
    ),
    insecure: bool = typer.Option(
        False,
        "--insecure",
        help="Skip TLS certificate verification (corporate/self-signed GitLab).",
    ),
    ca_cert: Optional[Path] = typer.Option(
        None,
        "--ca-cert",
        help="Path to a corporate CA / PEM bundle for TLS verification.",
        exists=True,
        dir_okay=False,
        readable=True,
    ),
) -> None:
    """Verify the token and print the authenticated user."""
    tok = _token_from_env_or_option(token)
    verify = _resolve_ssl_verify(insecure=insecure, ca_cert=ca_cert)
    try:
        with GitLabClient(tok, host=host, verify=verify) as client:
            user = client.current_user()
    except GitLabAPIError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc
    except httpx.HTTPError as exc:
        _handle_transport_error(exc)

    table = Table(title="Authenticated GitLab user")
    table.add_column("Field")
    table.add_column("Value")
    for key in ("id", "username", "name", "web_url"):
        table.add_row(key, str(user.get(key, "")))
    console.print(table)


@app.command("export")
def export_cmd(
    output: Path = typer.Option(
        Path("gitlab-activity.json"),
        "--output",
        "-o",
        help="Path to write the export JSON.",
    ),
    token: Optional[str] = typer.Option(
        None,
        "--token",
        "-t",
        help="GitLab personal access token (or set GITLAB_TOKEN).",
        envvar="GITLAB_TOKEN",
    ),
    host: str = typer.Option(
        "https://gitlab.com",
        "--host",
        help="GitLab host URL (self-managed OK).",
        envvar="GITLAB_HOST",
    ),
    insecure: bool = typer.Option(
        False,
        "--insecure",
        help="Skip TLS certificate verification (corporate/self-signed GitLab).",
    ),
    ca_cert: Optional[Path] = typer.Option(
        None,
        "--ca-cert",
        help="Path to a corporate CA / PEM bundle for TLS verification.",
        exists=True,
        dir_okay=False,
        readable=True,
    ),
    after: Optional[str] = typer.Option(
        None,
        "--after",
        help="Only include activity on/after this date (YYYY-MM-DD or ISO datetime).",
    ),
    before: Optional[str] = typer.Option(
        None,
        "--before",
        help="Only include activity on/before this date (YYYY-MM-DD or ISO datetime).",
    ),
    include_projects: Optional[str] = typer.Option(
        None,
        "--include-projects",
        help="Comma-separated project path prefixes to include (e.g. group/a,group/b).",
    ),
    exclude_projects: Optional[str] = typer.Option(
        None,
        "--exclude-projects",
        help="Comma-separated project path prefixes to exclude.",
    ),
    no_commits: bool = typer.Option(
        False,
        "--no-commits",
        help="Skip scanning membership projects for authored commits.",
    ),
    no_comments: bool = typer.Option(
        False,
        "--no-comments",
        help="Skip fetching your comments on authored MRs/issues.",
    ),
    events: bool = typer.Option(
        False,
        "--events",
        help=(
            "Also include the GitLab events feed (joins, approvals, pushes, etc.). "
            "Off by default — authored MRs/commits/comments are enough for most exports."
        ),
    ),
    include_event_noise: bool = typer.Option(
        False,
        "--include-event-noise",
        help="When using --events, also keep joins/approvals/project actions.",
    ),
    no_events: bool = typer.Option(
        False,
        "--no-events",
        help="Deprecated (events are off by default). Kept for compatibility.",
        hidden=True,
    ),
    no_mrs: bool = typer.Option(
        False,
        "--no-mrs",
        help="Skip authored merge requests.",
    ),
    no_issues: bool = typer.Option(
        False,
        "--no-issues",
        help="Skip authored issues.",
    ),
    include_merge_commits: bool = typer.Option(
        False,
        "--include-merge-commits",
        help="Keep GitLab 'Merge branch … into …' commits (excluded by default).",
    ),
    no_pushes: bool = typer.Option(
        False,
        "--no-pushes",
        help="Skip resolving commits from your 'pushed to branch' events.",
    ),
    author_email: Optional[list[str]] = typer.Option(
        None,
        "--author-email",
        help=(
            "Extra commit author email to match (repeatable). "
            "Use if your commits used a work email not listed on your GitLab account."
        ),
    ),
    max_projects: Optional[int] = typer.Option(
        None,
        "--max-projects",
        help="Limit how many membership projects are scanned for commits.",
    ),
    max_pages: Optional[int] = typer.Option(
        None,
        "--max-pages",
        help="Limit API pagination depth (useful for smoke tests).",
    ),
) -> None:
    """Pull activity from all accessible GitLab projects into one JSON file."""
    tok = _token_from_env_or_option(token)
    verify = _resolve_ssl_verify(insecure=insecure, ca_cert=ca_cert)

    try:
        with GitLabClient(tok, host=host, verify=verify) as client:
            manifest = collect_activity(
                client,
                after=after,
                before=before,
                include_projects=_split_csv(include_projects),
                exclude_projects=_split_csv(exclude_projects),
                include_commits=not no_commits,
                include_comments=not no_comments,
                include_events=bool(events) and not no_events,
                include_event_noise=include_event_noise,
                include_merge_requests=not no_mrs,
                include_issues=not no_issues,
                include_merge_commits=include_merge_commits,
                include_pushes=not no_pushes,
                extra_emails=author_email,
                max_projects=max_projects,
                max_pages=max_pages,
                progress=lambda msg: console.print(f"[dim]{msg}[/dim]"),
            )
    except GitLabAPIError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc
    except httpx.HTTPError as exc:
        _handle_transport_error(exc)

    write_export(manifest, output)

    table = Table(title="Export summary")
    table.add_column("Type")
    table.add_column("Count", justify="right")
    for key, value in sorted(manifest.summary.items()):
        table.add_row(key, str(value))
    console.print(table)

    rejected_merges = (manifest.filters or {}).get("commits_rejected_merge")
    rejected_author = (manifest.filters or {}).get("commits_rejected_not_author")
    push_resolved = (manifest.filters or {}).get("push_commits_resolved")
    if rejected_merges or rejected_author or push_resolved:
        console.print(
            f"[dim]Skipped {rejected_merges or 0} merge commits, "
            f"{rejected_author or 0} non-matching authors; "
            f"resolved {push_resolved or 0} commits from your pushes.[/dim]"
        )
    samples = (manifest.filters or {}).get("rejected_author_samples") or []
    if samples:
        console.print(
            "[yellow]Sample commits skipped (email/name mismatch). "
            "If these are yours, re-run with --author-email that address:[/yellow]"
        )
        for sample in samples:
            console.print(f"  [dim]- {sample}[/dim]")

    console.print(
        f"[green]Wrote {manifest.summary.get('total', 0)} activities to[/green] {output}"
    )


@app.command("replay")
def replay_cmd(
    input_file: Path = typer.Argument(
        ...,
        exists=True,
        readable=True,
        help="Export JSON produced by the export command.",
    ),
    repo: Path = typer.Option(
        Path("."),
        "--repo",
        "-r",
        help="Target git repository (private GitHub clone).",
    ),
    mode: str = typer.Option(
        "log",
        "--mode",
        help="log = append to a markdown file per commit; empty = allow-empty commits only.",
    ),
    author_name: Optional[str] = typer.Option(
        None,
        "--author-name",
        help="Git author name (defaults to GitLab display name).",
    ),
    author_email: Optional[str] = typer.Option(
        None,
        "--author-email",
        help="Git author email (use the email tied to your GitHub account).",
    ),
    log_file: str = typer.Option(
        "GITLAB_ACTIVITY.md",
        "--log-file",
        help="Markdown log path inside the repo when --mode=log.",
    ),
    init_repo: bool = typer.Option(
        False,
        "--init-repo",
        help="git init the target path if it is not already a repository.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Count commits that would be created without writing anything.",
    ),
    limit: Optional[int] = typer.Option(
        None,
        "--limit",
        help="Only replay the first N activities (after chronological sort).",
    ),
) -> None:
    """Create dated git commits from an export file (for a private GitHub repo)."""
    if mode not in {"log", "empty"}:
        console.print("[red]--mode must be 'log' or 'empty'[/red]")
        raise typer.Exit(code=2)

    export = load_export(input_file)
    try:
        result = replay_to_git(
            export,
            repo,
            mode=mode,  # type: ignore[arg-type]
            author_name=author_name,
            author_email=author_email,
            log_file=log_file,
            dry_run=dry_run,
            init_repo=init_repo,
            limit=limit,
        )
    except (RuntimeError, subprocess.CalledProcessError) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc

    verb = "Would create" if result.dry_run else "Created"
    console.print(
        f"[green]{verb} {result.created} commits[/green] "
        f"({result.skipped} skipped) in {result.repo}"
    )
    if not result.dry_run:
        console.print(
            "Push when ready: [bold]git push -u origin main[/bold] "
            "(use your GitHub email via --author-email so the graph attributes correctly)."
        )


@app.command("inspect")
def inspect_cmd(
    input_file: Path = typer.Argument(
        ...,
        exists=True,
        readable=True,
        help="Export JSON to summarize.",
    ),
    limit: int = typer.Option(10, "--limit", help="How many sample rows to show."),
) -> None:
    """Show a quick summary of an export file."""
    from collections import Counter

    export = load_export(input_file)
    console.print(
        f"[bold]{export.user.get('username')}[/bold] @ {export.gitlab_host} · "
        f"{export.summary.get('total', 0)} activities · exported {export.exported_at}"
    )
    table = Table(title="By type")
    table.add_column("Type")
    table.add_column("Count", justify="right")
    for key, value in sorted(export.summary.items()):
        table.add_row(key, str(value))
    console.print(table)

    by_source = Counter(
        str((item.metadata or {}).get("source") or "unknown")
        for item in export.activities
    )
    source_table = Table(title="By source")
    source_table.add_column("Source")
    source_table.add_column("Count", justify="right")
    for key, value in sorted(by_source.items()):
        source_table.add_row(key, str(value))
    console.print(source_table)

    sample = Table(title=f"First {limit} activities")
    sample.add_column("When")
    sample.add_column("Type")
    sample.add_column("Source")
    sample.add_column("Project")
    sample.add_column("Title")
    for item in export.activities[:limit]:
        sample.add_row(
            item.timestamp,
            item.type,
            str((item.metadata or {}).get("source") or ""),
            item.project_path or "",
            item.title[:80],
        )
    console.print(sample)


@app.command("filter")
def filter_cmd(
    input_file: Path = typer.Argument(
        ...,
        exists=True,
        readable=True,
        help="Existing export JSON.",
    ),
    output: Path = typer.Option(
        Path("gitlab-activity.filtered.json"),
        "--output",
        "-o",
        help="Where to write the filtered export.",
    ),
    types: Optional[str] = typer.Option(
        "commit,merge_request,merge_request_comment,issue,issue_comment",
        "--types",
        help="Comma-separated activity types to keep.",
    ),
    drop_sources: Optional[str] = typer.Option(
        "event",
        "--drop-sources",
        help="Comma-separated metadata.source values to drop (default: event).",
    ),
    drop_merge_commits: bool = typer.Option(
        True,
        "--drop-merge-commits/--keep-merge-commits",
        help="Drop 'Merge branch …' commits (default: drop).",
    ),
) -> None:
    """Clean an existing export: keep authored types, drop event-feed noise."""
    from collections import Counter

    from gitlab_activity_exporter.export import is_merge_activity

    export = load_export(input_file)
    keep_types = set(_split_csv(types) or [])
    drop = set(_split_csv(drop_sources) or [])

    kept = []
    for item in export.activities:
        if keep_types and item.type not in keep_types:
            continue
        source = str((item.metadata or {}).get("source") or "")
        if source and source in drop:
            continue
        if drop_merge_commits and item.type == "commit" and is_merge_activity(item):
            continue
        kept.append(item)

    export.activities = kept
    export.summary = dict(Counter(a.type for a in kept))
    export.summary["total"] = len(kept)
    export.filters = {
        **(export.filters or {}),
        "filtered_types": sorted(keep_types),
        "dropped_sources": sorted(drop),
    }
    write_export(export, output)
    console.print(
        f"[green]Kept {len(kept)} activities[/green] → {output} "
        f"(from {input_file})"
    )


@app.command("sample")
def sample_cmd(
    output: Path = typer.Option(
        Path("gitlab-activity.sample.json"),
        "--output",
        "-o",
        help="Where to write the sample export.",
    ),
) -> None:
    """Write a sample export file so you can try replay without GitLab credentials."""
    sample = {
        "version": 1,
        "exported_at": "2026-03-26T12:00:00+00:00",
        "gitlab_host": "https://gitlab.example.com",
        "user": {
            "id": 42,
            "username": "ada",
            "name": "Ada Lovelace",
            "web_url": "https://gitlab.example.com/ada",
        },
        "filters": {},
        "summary": {
            "commit": 1,
            "merge_request": 1,
            "merge_request_comment": 1,
            "total": 3,
        },
        "activities": [
            {
                "id": "sample-commit-1",
                "timestamp": "2025-11-02T09:15:00+00:00",
                "type": "commit",
                "action": "authored",
                "project_path": "platform/api",
                "project_id": 11,
                "title": "Fix retry backoff on webhook delivery",
                "body": "Fix retry backoff on webhook delivery\n\nAvoid stampedes after 429s.",
                "url": "https://gitlab.example.com/platform/api/-/commit/abc123",
                "commit_message": "[gitlab] commit/authored (platform/api): Fix retry backoff on webhook delivery",
                "metadata": {"source": "commit", "sha": "abc123"},
            },
            {
                "id": "sample-mr-1",
                "timestamp": "2025-11-03T14:22:00+00:00",
                "type": "merge_request",
                "action": "opened (merged)",
                "project_path": "platform/api",
                "project_id": 11,
                "title": "Add circuit breaker around payment provider",
                "body": "Protects checkout when the provider is degraded.",
                "url": "https://gitlab.example.com/platform/api/-/merge_requests/88",
                "commit_message": "[gitlab] merge_request/opened (platform/api): Add circuit breaker around payment provider",
                "metadata": {"source": "merge_request", "iid": 88, "state": "merged"},
            },
            {
                "id": "sample-note-1",
                "timestamp": "2025-11-03T16:05:00+00:00",
                "type": "merge_request_comment",
                "action": "commented",
                "project_path": "platform/web",
                "project_id": 12,
                "title": "Comment on Align empty states",
                "body": "Looks good — please also cover the mobile breakpoint.",
                "url": "https://gitlab.example.com/platform/web/-/merge_requests/12",
                "commit_message": "[gitlab] merge_request_comment/commented (platform/web): Looks good — please also cover the mobile breakpoint.",
                "metadata": {"source": "note", "note_id": 9001},
            },
        ],
    }
    output.write_text(json.dumps(sample, indent=2) + "\n", encoding="utf-8")
    console.print(f"[green]Wrote sample export to[/green] {output}")
