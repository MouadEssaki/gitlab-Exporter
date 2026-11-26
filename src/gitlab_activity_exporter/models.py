from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

ActivityType = Literal[
    "commit",
    "merge_request",
    "merge_request_comment",
    "issue",
    "issue_comment",
    "note",
    "wiki",
    "snippet",
    "milestone",
    "project",
    "other",
]


class ActivityItem(BaseModel):
    """One unit of GitLab activity, shaped for later commit replay."""

    id: str
    timestamp: str
    type: ActivityType
    action: str
    project_path: str | None = None
    project_id: int | None = None
    title: str
    body: str | None = None
    url: str | None = None
    commit_message: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class ExportManifest(BaseModel):
    version: int = 1
    exported_at: str
    gitlab_host: str
    user: dict[str, Any]
    filters: dict[str, Any] = Field(default_factory=dict)
    summary: dict[str, int] = Field(default_factory=dict)
    activities: list[ActivityItem] = Field(default_factory=list)
