"""Regression tests for the public-API audit: each one is an attack that used to work."""
import pytest
from fastapi.testclient import TestClient

import app as app_mod
import auth
import push

REMOTE = ("203.0.113.9", 5000)


@pytest.fixture
def user():
    c = TestClient(app_mod.app, raise_server_exceptions=False)
    u = c.post("/user", json={"name": "Audit"}).json()
    h = {"Authorization": "Bearer " + u["token"]}
    yield c, u["user_id"], h
    c.delete(f"/daily/{u['user_id']}", headers=h)


def test_push_endpoint_parser_differential_is_refused():
    # urlparse saw fcm.googleapis.com, requests connected to the metadata IP
    assert not push._push_host_ok("https://169.254.169.254\\@fcm.googleapis.com/x")
    assert not push._push_host_ok("https://evil.com@fcm.googleapis.com/x")
    assert not push._push_host_ok("https://fcm.googleapis.com:8443/x")
    assert push._push_host_ok("https://fcm.googleapis.com/fcm/send/abc")


@pytest.mark.parametrize("route", [("POST", "/auth/swiggy/start?popup=true"), ("GET", "/auth/swiggy/status"),
                                   ("GET", "/mcp/tools"), ("GET", "/im/search?query=milk")])
def test_shared_swiggy_login_routes_are_owner_machine_only(route, monkeypatch):
    monkeypatch.setattr(app_mod, "_run_auth", lambda popup=False: None)   # never start a real login
    remote = TestClient(app_mod.app, client=REMOTE)
    assert remote.request(*route).status_code == 403
    proxied = TestClient(app_mod.app, client=("127.0.0.1", 5000))
    for h in ("X-Forwarded-For", "X-Real-IP", "Forwarded", "Via"):
        assert proxied.request(*route, headers={h: "203.0.113.9"}).status_code == 403


def test_malformed_tokens_are_403_not_500(user):
    c, uid, _ = user
    for bad in (b"Bearer 1.9999999999.\xe9", b"Bearer \xd9\xa1.9999999999." + b"a" * 64, b"Bearer 1.2"):
        assert c.get(f"/daily/{uid}/memory", headers={"Authorization": bad}).status_code == 403


def test_deeply_nested_json_is_a_client_error(user):
    c, uid, h = user
    r = c.post(f"/daily/{uid}/agent", content="[" * 100000 + "]" * 100000, headers=h)
    assert 400 <= r.status_code < 500


def test_oversized_bodies_are_refused():
    c = TestClient(app_mod.app)
    assert c.post("/user", content=b"x", headers={"Content-Length": str(auth.MAX_BODY + 1)}).status_code == 413
    assert c.post("/user", content=iter([b'{"name": "a"}'])).status_code == 413   # chunked: no length
    assert c.post("/user", json={"name": "x" * 1000}).status_code == 422          # stored per row


def test_token_response_is_not_cacheable(user):
    c, _, _ = user
    r = c.post("/user", json={"name": "N"})
    assert r.headers["Cache-Control"] == "no-store"
    u = r.json()
    c.delete(f"/daily/{u['user_id']}", headers={"Authorization": "Bearer " + u["token"]})


def test_remote_visitors_get_no_address_text(monkeypatch):
    class Swiggy:
        def call(self, tool, args):
            return {"addresses": [{"id": "9__1", "label": "12 MG Road, Bengaluru 560001"}]}
    monkeypatch.setattr(app_mod, "_live", lambda: True)
    monkeypatch.setitem(app_mod.STATE, "client", Swiggy())
    a = TestClient(app_mod.app, client=REMOTE).get("/mcp/addresses").json()["addresses"][0]
    assert "MG Road" not in str(a)
    local = TestClient(app_mod.app, client=("127.0.0.1", 5000)).get("/mcp/addresses").json()["addresses"][0]
    assert "MG Road" in local["addressLine"]


def test_empty_secret_file_fails_closed(tmp_path, monkeypatch):
    monkeypatch.delenv("FORKCAST_SECRET", raising=False)
    f = tmp_path / ".auth_secret"
    f.write_text("")
    monkeypatch.setattr(auth, "_SECRET_FILE", f)
    with pytest.raises(RuntimeError):
        auth.bearer(1)
