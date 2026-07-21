"""Project listing and explicit acceptance of dashboard invitations."""

import pytest

from overleaf_mcp.client import OverleafClient
from overleaf_mcp.session import _parse_json_meta


class _Response:
    def __init__(self, status_code: int, payload: dict | None = None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self) -> dict:
        return self._payload


class _Session:
    def __init__(self):
        self.accepted = False
        self.posts: list[tuple[str, dict]] = []

    def dashboard_json(self, name: str):
        assert name == "ol-notifications"
        return [
            {"templateKey": "some_other_notification", "messageOpts": {}},
            {
                "_id": "notification-id",
                "templateKey": "notification_project_invite",
                "expires": "2026-08-20T00:00:00.000Z",
                "messageOpts": {
                    "projectId": "pending-project",
                    "projectName": "New Paper",
                    "userName": "Ada",
                    "token": "secret-invite-token",
                },
            },
        ]

    def post_json(self, url: str, payload: dict) -> _Response:
        self.posts.append((url, payload))
        if url == "/api/project":
            projects = [
                {
                    "id": "joined-project",
                    "name": "Current Paper",
                    "accessLevel": "review",
                    "lastUpdated": "2026-07-19T00:00:00.000Z",
                }
            ]
            if self.accepted:
                projects.append(
                    {
                        "id": "pending-project",
                        "name": "New Paper",
                        "accessLevel": "review",
                        "lastUpdated": "2026-07-20T00:00:00.000Z",
                    }
                )
            return _Response(200, {"projects": projects})
        if url == (
            "/project/pending-project/invite/token/secret-invite-token/accept"
        ):
            self.accepted = True
            return _Response(302)
        raise AssertionError(f"unexpected POST {url}")


def _client() -> OverleafClient:
    value = OverleafClient.__new__(OverleafClient)
    value.session = _Session()
    value._project_id = "joined-project"
    value._project_meta = {}
    return value


def test_parse_dashboard_json_meta_decodes_html_entities():
    page = (
        '<meta name="ol-notifications" data-type="json" '
        'content="[{&quot;templateKey&quot;:&quot;notification_project_invite&quot;}]">'
    )
    assert _parse_json_meta(page, "ol-notifications") == [
        {"templateKey": "notification_project_invite"}
    ]


def test_list_projects_labels_joined_and_pending_without_exposing_token():
    projects = _client().list_projects(detail=True)

    assert [project["status"] for project in projects] == ["pending", "joined"]
    assert projects[0] == {
        "id": "pending-project",
        "name": "New Paper",
        "access_level": None,
        "active": False,
        "status": "pending",
        "invited_by": "Ada",
        "expires": "2026-08-20T00:00:00.000Z",
    }
    assert projects[1]["active"] is True
    assert "secret-invite-token" not in repr(projects)


def test_pending_project_cannot_be_selected_before_acceptance():
    with pytest.raises(PermissionError, match="accept_project_invite"):
        _client().set_project("pending-project")


def test_accept_project_invite_uses_token_and_confirms_joined_status():
    value = _client()
    result = value.accept_project_invite("pending-project")

    assert result["accepted"] is True
    assert result["already_joined"] is False
    assert result["status"] == "joined"
    assert result["access_level"] == "review"
    assert (
        "/project/pending-project/invite/token/secret-invite-token/accept",
        {},
    ) in value.session.posts


def test_accept_project_invite_is_idempotent_for_joined_project():
    result = _client().accept_project_invite("joined-project")
    assert result["accepted"] is False
    assert result["already_joined"] is True
    assert result["status"] == "joined"


def test_accept_project_invite_rejects_unknown_project():
    with pytest.raises(FileNotFoundError, match="No pending invitation"):
        _client().accept_project_invite("missing-project")
