"""
Sign-in through the Arena Portal (services/portal_auth.py): with PORTAL_URL
and PORTAL_APP_KEY set, ArenaHub accounts are Portal accounts, the ArenaHub
role follows the Portal's ArenaHub permissions, and a change there reaches a
signed-in user within the recheck interval. A Portal that cannot be reached
never locks the hub.
"""

from __future__ import annotations

import pytest

from backend.config import settings
from backend.models import UserRole
from backend.services import portal_auth


class FakePortal:
    def __init__(self):
        self.accounts = {}   # username -> {password, hubRole, email, name}
        self.down = False
        self.calls = []

    async def post(self, path, body):
        self.calls.append((path, body))
        if self.down:
            raise portal_auth.PortalUnreachable("connection refused")
        a = self.accounts.get(body["username"].lower())
        if path == "check":
            if not a or a["password"] != body["password"]:
                return 401, {"error": "wrong username or password"}
            return 200, {"username": a["username"], "name": a.get("name", ""), "email": a.get("email", ""), "hubRole": a["hubRole"], "remote": False}
        if path == "user":
            return 200, ({"active": True, "username": a["username"], "hubRole": a["hubRole"]} if a else {"active": False})
        return 404, {}

    def add(self, username, password, hub_role, email=""):
        self.accounts[username.lower()] = {"username": username, "password": password, "hubRole": hub_role, "email": email}


@pytest.fixture
def portal(monkeypatch):
    p = FakePortal()
    monkeypatch.setattr(settings, "PORTAL_URL", "https://portal.test")
    monkeypatch.setattr(settings, "PORTAL_APP_KEY", "k" * 64)
    monkeypatch.setattr(portal_auth, "_post", p.post)
    portal_auth.forget()
    yield p
    portal_auth.forget()


def login(client, username, password):
    return client.post("/api/auth/token", data={"username": username, "password": password})


def test_a_portal_account_signs_in_with_its_role(client, portal):
    portal.add("j.doe", "portal-password-1", "operator", email="j@example.com")
    r = login(client, "j.doe", "portal-password-1")
    assert r.status_code == 200, r.text
    me = client.get("/api/auth/me", headers={"Authorization": "Bearer " + r.json()["access_token"]}).json()
    assert (me["username"], me["role"], me["email"]) == ("j.doe", "operator", "j@example.com")
    assert portal.calls[0][0] == "check" and portal.calls[0][1]["ip"]


def test_wrong_password_and_no_hub_access_are_refused(client, portal):
    portal.add("j.doe", "portal-password-1", "operator")
    portal.add("no.hub", "portal-password-2", "")
    assert login(client, "j.doe", "wrong").status_code == 401
    r = login(client, "no.hub", "portal-password-2")
    assert r.status_code == 403 and "ArenaHub access" in r.json()["detail"]


def test_a_local_account_with_the_same_name_is_taken_over(client, portal, make_user):
    make_user(username="j.doe", password="Old-local-pw-1", role=UserRole.admin, email="j@example.com")
    portal.add("j.doe", "portal-password-1", "viewer", email="j@example.com")
    assert login(client, "j.doe", "Old-local-pw-1").status_code == 401, "only the Portal password counts"
    assert login(client, "j.doe", "portal-password-1").status_code == 200
    portal.down = True
    assert login(client, "j.doe", "Old-local-pw-1").status_code == 401, "the old local password was replaced"


def test_changes_in_the_portal_reach_a_signed_in_user(client, portal, monkeypatch):
    portal.add("j.doe", "portal-password-1", "admin")
    headers = {"Authorization": "Bearer " + login(client, "j.doe", "portal-password-1").json()["access_token"]}
    assert client.get("/api/users", headers=headers).status_code == 200

    portal.accounts["j.doe"]["hubRole"] = "viewer"
    monkeypatch.setattr(portal_auth, "RECHECK_SECONDS", 0)
    assert client.get("/api/auth/me", headers=headers).json()["role"] == "viewer"
    assert client.get("/api/users", headers=headers).status_code == 403

    del portal.accounts["j.doe"]
    assert client.get("/api/auth/me", headers=headers).status_code == 401


def test_a_portal_outage_never_locks_the_hub(client, portal, make_user, monkeypatch):
    portal.add("j.doe", "portal-password-1", "operator")
    headers = {"Authorization": "Bearer " + login(client, "j.doe", "portal-password-1").json()["access_token"]}
    make_user(username="local.admin", password="Local-pw-1234", role=UserRole.admin)
    portal.down = True
    monkeypatch.setattr(portal_auth, "RECHECK_SECONDS", 0)
    assert client.get("/api/auth/me", headers=headers).status_code == 200, "signed-in people stay signed in"
    assert login(client, "local.admin", "Local-pw-1234").status_code == 200, "local accounts work while it is down"


def test_without_the_portal_settings_local_accounts_work_as_before(client, make_user):
    assert not portal_auth.enabled()
    make_user(username="alice", password="Password123!", role=UserRole.viewer)
    assert login(client, "alice", "Password123!").status_code == 200
