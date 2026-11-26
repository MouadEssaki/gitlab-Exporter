# GitLab Activity Exporter

Export **your** GitLab activity across **multiple projects** — merge requests, commits, comments, issues, and event feed — into one JSON file. Then replay that file as dated git commits in a **private GitHub repo** (contribution graph / personal archive).

## What it collects

| Source | What you get |
| --- | --- |
| User events | Pushes, opens/merges, comments, and other feed items |
| Authored merge requests | Titles, descriptions, state, URLs |
| Authored issues | Titles, descriptions, state, URLs |
| Your comments | Notes you left on MRs/issues you authored |
| Authored commits | Commits matching you across membership projects |

Everything lands in a single `gitlab-activity.json` with stable IDs, timestamps, project paths, and ready-made `commit_message` fields for replay.

## Setup

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone <this-repo>
cd <this-repo>
uv sync
```

Create a GitLab personal access token with at least:

- `read_api`
- `read_user`
- `read_repository`

```bash
export GITLAB_TOKEN=glpat-...
# optional for self-managed:
export GITLAB_HOST=https://gitlab.example.com
```

Or copy `.env.example` and load it yourself.

### Corporate / self-signed TLS

Company GitLab often uses an internal CA. If you see `CERTIFICATE_VERIFY_FAILED`:

```powershell
# quick workaround (OK on a trusted work laptop)
uv run gae whoami --insecure
uv run gae export -o gitlab-activity.json --insecure

# or permanently for this shell:
$env:GITLAB_SSL_NO_VERIFY = "1"

# better: point at your company CA PEM
uv run gae whoami --ca-cert C:\path\to\corp-ca.pem
# $env:GITLAB_CA_CERT = "C:\path\to\corp-ca.pem"
```

## Quick start

### 1. Verify the token

```bash
uv run gae whoami
```

### 2. Export activity from all your repos

By default this exports **only work you authored**: your commits (matched by email/name), merge requests you opened, issues you opened, and your comments on those. The noisy events feed (joined project, approved/merged others’ MRs, etc.) is **off** unless you pass `--events`.

```bash
uv run gae export -o gitlab-activity.json
```

Useful filters:

```bash
# Date window
uv run gae export --after 2024-01-01 --before 2025-12-31

# Only some groups/projects
uv run gae export --include-projects "my-group,other/group/repo"

# Skip heavy commit scanning
uv run gae export --no-commits

# Also include the broader events feed (optional)
uv run gae export --events

# Smoke test (few API pages)
uv run gae export --max-pages 1 --max-projects 5
```

### 3. Inspect / clean the file

```bash
uv run gae inspect gitlab-activity.json

# Clean an older noisy export without re-fetching:
uv run gae filter gitlab-activity.json -o gitlab-activity.clean.json
```

### 4. Replay into a private GitHub repo

Clone (or create) a private GitHub repository, then:

```bash
# Creates one dated commit per activity, appending to GITLAB_ACTIVITY.md
uv run gae replay gitlab-activity.json \
  --repo /path/to/private-github-mirror \
  --init-repo \
  --author-name "Your Name" \
  --author-email "you@users.noreply.github.com"
```

Use the **email linked to your GitHub account** so commits show on your contribution graph.

Modes:

- `--mode log` (default) — appends a markdown archive and commits the file with the original timestamps
- `--mode empty` — `git commit --allow-empty` only (no file content)

Dry run:

```bash
uv run gae replay gitlab-activity.json --repo /tmp/mirror --dry-run
```

Then push:

```bash
cd /path/to/private-github-mirror
git remote add origin git@github.com:YOU/private-activity.git   # if needed
git push -u origin main
```

## Try without GitLab credentials

```bash
uv run gae sample -o gitlab-activity.sample.json
uv run gae inspect gitlab-activity.sample.json
uv run gae replay gitlab-activity.sample.json --repo /tmp/gae-demo --init-repo --dry-run
```

## Export JSON shape

```json
{
  "version": 1,
  "exported_at": "...",
  "gitlab_host": "https://gitlab.com",
  "user": { "id": 1, "username": "you", "name": "You" },
  "summary": { "commit": 12, "merge_request": 4, "total": 20 },
  "activities": [
    {
      "id": "stable-hash",
      "timestamp": "2025-11-02T09:15:00+00:00",
      "type": "merge_request",
      "action": "opened (merged)",
      "project_path": "group/repo",
      "title": "Add feature X",
      "body": "...",
      "url": "https://gitlab.com/group/repo/-/merge_requests/42",
      "commit_message": "[gitlab] merge_request/opened (group/repo): Add feature X",
      "metadata": {}
    }
  ]
}
```

Replay is **idempotent** in `log` mode: activity IDs already present in `GITLAB_ACTIVITY.md` are skipped.

## CLI reference

```text
gae whoami          # verify token
gae export          # pull multi-repo activity → JSON
gae inspect FILE    # summarize an export
gae replay FILE     # create dated commits in a target repo
gae sample          # write a demo export
gae version
```

`gitlab-activity-exporter` is an alias for `gae`.

## Notes & limits

- Only activity **visible to your token** is exported (private projects you belong to are included; others are not).
- Commit scanning walks membership projects and can take a while on large orgs — use `--include-projects`, `--max-projects`, or `--no-commits`.
- Comments are collected from MRs/issues you authored (your notes on those threads). Broader “every comment everywhere” coverage also comes from the events feed.
- This does **not** copy proprietary source code into GitHub — only activity metadata / optional markdown log. Keep the mirror **private** if the log contains internal titles or comments.
- GitHub contribution graph attribution requires the commit author email to match your GitHub account.

## Development

```bash
uv sync
uv run pytest
```

## License

MIT
