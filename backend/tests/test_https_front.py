"""
ArenaHub behind its HTTPS front (nginx on :8443, set up by use-portal.sh): the plain :8001 address must not take
Portal passwords, and per-address limits must see each browser, not nginx.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from backend.services.rate_limiter import client_ip


def _app_client(monkeypatch, front="https://hub.test:8443", host="203.0.113.9"):
    from backend.main import app
    monkeypatch.setattr("backend.main.HTTPS_FRONT", front)

    async def as_host(scope, receive, send):  # the request arrives from `host`
        if scope["type"] in ("http", "websocket"):
            scope = {**scope, "client": (host, 50000)}
        await app(scope, receive, send)

    return TestClient(as_host)


def test_plain_address_sends_browsers_to_https(monkeypatch):
    c = _app_client(monkeypatch)
    r = c.get("/streams?x=1", headers={"accept": "text/html"}, follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == "https://hub.test:8443/streams?x=1"


def test_plain_address_refuses_sign_in(monkeypatch):
    c = _app_client(monkeypatch)
    r = c.post("/api/auth/token", data={"username": "a", "password": "b"})
    assert r.status_code == 403
    assert "https://hub.test:8443" in r.json()["detail"]


def test_requests_through_the_front_and_local_tools_pass(monkeypatch):
    via_front = _app_client(monkeypatch, host="127.0.0.1")
    r = via_front.post("/api/auth/token", data={"username": "nobody", "password": "x"}, headers={"x-forwarded-proto": "https", "x-forwarded-for": "198.51.100.7"})
    assert r.status_code == 401
    local = _app_client(monkeypatch, host="127.0.0.1")
    assert local.post("/api/auth/token", data={"username": "nobody", "password": "x"}).status_code == 401
    # API calls (not pages) on the plain address still work, e.g. the WHEP and HLS proxies the players use.
    plain = _app_client(monkeypatch)
    assert plain.get("/api/auth/me").status_code == 401


def test_no_front_no_change(monkeypatch):
    c = _app_client(monkeypatch, front="")
    assert c.post("/api/auth/token", data={"username": "nobody", "password": "x"}).status_code == 401


def test_client_ip_trusts_forwarded_address_from_loopback_only():
    class Req:
        def __init__(self, host, fwd=None):
            self.client = type("C", (), {"host": host})()
            self.headers = {"x-forwarded-for": fwd} if fwd else {}
    assert client_ip(Req("127.0.0.1", "198.51.100.7")) == "198.51.100.7"
    assert client_ip(Req("127.0.0.1", "10.0.0.1, 198.51.100.7")) == "198.51.100.7"
    assert client_ip(Req("203.0.113.9", "198.51.100.7")) == "203.0.113.9"
    assert client_ip(Req("127.0.0.1")) == "127.0.0.1"
