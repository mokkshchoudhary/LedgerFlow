"""Signing out ends the session on the server, not only in the browser that signed out."""

import pytest
from fastapi.testclient import TestClient
from tests.integration.test_milestone_three_required import _login, _user

from ledgerflow.api.app import create_app
from ledgerflow.auth.users import _CLIENT_LIMIT

pytestmark = pytest.mark.integration


def test_copied_cookie_stops_working_after_logout(db):
    _user(db, "leaver")
    app = create_app(db["settings"], db["factory"])
    client = TestClient(app)
    headers = _login(client, "leaver")
    token = client.cookies["lf_session"]
    copied = TestClient(app, cookies={"lf_session": token})
    assert copied.get("/v1/auth/me").status_code == 200
    assert client.post("/v1/auth/logout", headers=headers).status_code == 200
    assert copied.get("/v1/auth/me").status_code == 401


def test_own_login_does_not_clear_the_client_limit(db):
    _user(db, "attacker")
    client = TestClient(create_app(db["settings"], db["factory"]))

    def guess(name: str) -> int:
        body = {"username": name, "password": "wrong-password"}
        return client.post("/v1/auth/login", json=body).status_code

    for index in range(_CLIENT_LIMIT - 1):
        assert guess(f"victim-{index}") == 401
    _login(client, "attacker")
    client.cookies.clear()
    assert guess("victim-last") == 429
