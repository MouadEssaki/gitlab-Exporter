from __future__ import annotations

from typing import Any, Iterator
from urllib.parse import quote

import httpx


class GitLabAPIError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class GitLabClient:
    """Thin GitLab REST client with pagination helpers."""

    def __init__(
        self,
        token: str,
        host: str = "https://gitlab.com",
        timeout: float = 60.0,
        *,
        verify: bool | str = True,
    ) -> None:
        self.host = host.rstrip("/")
        self.api = f"{self.host}/api/v4"
        # verify=True (default), False (--insecure), or path to a corporate CA bundle.
        self._client = httpx.Client(
            base_url=self.api,
            headers={
                "PRIVATE-TOKEN": token,
                "User-Agent": "gitlab-activity-exporter/0.1",
            },
            timeout=timeout,
            follow_redirects=True,
            verify=verify,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> GitLabClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        response = self._client.get(path, params=params or {})
        if response.status_code >= 400:
            detail = response.text[:500]
            raise GitLabAPIError(
                f"GitLab API {response.status_code} for {path}: {detail}",
                status_code=response.status_code,
            )
        if response.status_code == 204 or not response.content:
            return None
        return response.json()

    def paginate(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        per_page: int = 100,
        max_pages: int | None = None,
    ) -> Iterator[dict[str, Any]]:
        query = dict(params or {})
        query["per_page"] = per_page
        page = 1
        while True:
            if max_pages is not None and page > max_pages:
                break
            query["page"] = page
            response = self._client.get(path, params=query)
            if response.status_code >= 400:
                detail = response.text[:500]
                raise GitLabAPIError(
                    f"GitLab API {response.status_code} for {path}: {detail}",
                    status_code=response.status_code,
                )
            items = response.json()
            if not isinstance(items, list):
                raise GitLabAPIError(f"Expected list from {path}, got {type(items)}")
            if not items:
                break
            for item in items:
                yield item
            next_page = response.headers.get("X-Next-Page")
            if not next_page:
                break
            page = int(next_page)

    def current_user(self) -> dict[str, Any]:
        return self.get("/user")

    def user_emails(self) -> list[dict[str, Any]]:
        """All emails on the authenticated account (needs read_user)."""
        try:
            data = self.get("/user/emails")
        except GitLabAPIError as exc:
            if exc.status_code in {403, 404}:
                return []
            raise
        return data if isinstance(data, list) else []

    def user_events(
        self,
        user_id: int,
        *,
        after: str | None = None,
        before: str | None = None,
        max_pages: int | None = None,
    ) -> Iterator[dict[str, Any]]:
        params: dict[str, Any] = {}
        if after:
            params["after"] = after
        if before:
            params["before"] = before
        yield from self.paginate(
            f"/users/{user_id}/events",
            params,
            max_pages=max_pages,
        )

    def membership_projects(
        self,
        *,
        membership: bool = True,
        max_pages: int | None = None,
    ) -> Iterator[dict[str, Any]]:
        params: dict[str, Any] = {
            "simple": "true",
            "order_by": "last_activity_at",
            "sort": "desc",
        }
        if membership:
            params["membership"] = "true"
        yield from self.paginate("/projects", params, max_pages=max_pages)

    def merge_requests_authored(
        self,
        author_id: int,
        *,
        updated_after: str | None = None,
        updated_before: str | None = None,
        max_pages: int | None = None,
    ) -> Iterator[dict[str, Any]]:
        params: dict[str, Any] = {
            "scope": "all",
            "state": "all",
            "author_id": author_id,
            "order_by": "updated_at",
            "sort": "desc",
        }
        if updated_after:
            params["updated_after"] = updated_after
        if updated_before:
            params["updated_before"] = updated_before
        yield from self.paginate("/merge_requests", params, max_pages=max_pages)

    def issues_authored(
        self,
        author_id: int,
        *,
        updated_after: str | None = None,
        updated_before: str | None = None,
        max_pages: int | None = None,
    ) -> Iterator[dict[str, Any]]:
        params: dict[str, Any] = {
            "scope": "all",
            "state": "all",
            "author_id": author_id,
            "order_by": "updated_at",
            "sort": "desc",
        }
        if updated_after:
            params["updated_after"] = updated_after
        if updated_before:
            params["updated_before"] = updated_before
        yield from self.paginate("/issues", params, max_pages=max_pages)

    def project_commits(
        self,
        project_id: int,
        *,
        author: str | None = None,
        since: str | None = None,
        until: str | None = None,
        ref_name: str | None = None,
        max_pages: int | None = None,
    ) -> Iterator[dict[str, Any]]:
        params: dict[str, Any] = {"with_stats": "false"}
        if author:
            params["author"] = author
        if since:
            params["since"] = since
        if until:
            params["until"] = until
        if ref_name:
            params["ref_name"] = ref_name
        path = f"/projects/{project_id}/repository/commits"
        try:
            yield from self.paginate(path, params, max_pages=max_pages)
        except GitLabAPIError as exc:
            # Empty repos / no repo access — skip quietly.
            if exc.status_code in {403, 404}:
                return
            raise

    def get_commit(self, project_id: int, sha: str) -> dict[str, Any] | None:
        path = f"/projects/{project_id}/repository/commits/{sha}"
        try:
            data = self.get(path)
        except GitLabAPIError as exc:
            if exc.status_code in {403, 404}:
                return None
            raise
        return data if isinstance(data, dict) else None

    def compare_commits(
        self,
        project_id: int,
        *,
        frm: str,
        to: str,
    ) -> list[dict[str, Any]]:
        path = f"/projects/{project_id}/repository/compare"
        try:
            data = self.get(path, params={"from": frm, "to": to, "straight": "true"})
        except GitLabAPIError as exc:
            if exc.status_code in {403, 404}:
                return []
            raise
        if not isinstance(data, dict):
            return []
        commits = data.get("commits") or []
        return commits if isinstance(commits, list) else []

    def merge_request_commits(
        self,
        project_id: int,
        mr_iid: int,
        *,
        max_pages: int | None = None,
    ) -> Iterator[dict[str, Any]]:
        path = f"/projects/{project_id}/merge_requests/{mr_iid}/commits"
        try:
            yield from self.paginate(path, max_pages=max_pages)
        except GitLabAPIError as exc:
            if exc.status_code in {403, 404}:
                return
            raise

    def merge_request_notes(
        self,
        project_id: int,
        mr_iid: int,
        *,
        max_pages: int | None = None,
    ) -> Iterator[dict[str, Any]]:
        path = f"/projects/{project_id}/merge_requests/{mr_iid}/notes"
        try:
            yield from self.paginate(path, max_pages=max_pages)
        except GitLabAPIError as exc:
            if exc.status_code in {403, 404}:
                return
            raise

    def issue_notes(
        self,
        project_id: int,
        issue_iid: int,
        *,
        max_pages: int | None = None,
    ) -> Iterator[dict[str, Any]]:
        path = f"/projects/{project_id}/issues/{issue_iid}/notes"
        try:
            yield from self.paginate(path, max_pages=max_pages)
        except GitLabAPIError as exc:
            if exc.status_code in {403, 404}:
                return
            raise


def encode_project_path(path: str) -> str:
    return quote(path, safe="")
