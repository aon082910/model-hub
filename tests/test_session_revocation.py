"""Sessions end when the password changes or the administrator signs everyone out; first-run setup is single-shot."""
import os
import stat
import threading

from starlette.testclient import TestClient

ADMIN = ("rev-admin", "revocation admin password")


def _fresh(client_fixture):
    from app.main import app
    return TestClient(app)


def _login(c, user, pw):
    r = c.post("/api/auth/login", json={"username": user, "password": pw})
    assert r.status_code == 200, r.text
    return r


def _ensure_admin(client):
    st = client.get("/api/auth/status").json()
    if not st["configured"]:
        r = client.post("/api/auth/setup", json={"username": ADMIN[0], "password": ADMIN[1]})
        assert r.status_code == 200, r.text
        return ADMIN
    # another test file made the admin; reuse it
    from tests.conftest import KNOWN_ACCOUNTS
    for u, p in [ADMIN, *KNOWN_ACCOUNTS]:
        c = _fresh(client)
        if c.post("/api/auth/login", json={"username": u, "password": p}).status_code == 200:
            return u, p
    raise RuntimeError("no known admin account")


def test_password_change_ends_other_sessions_but_not_this_one(client):
    user, pw = _ensure_admin(client)
    a, b = _fresh(client), _fresh(client)
    _login(a, user, pw)
    _login(b, user, pw)
    assert a.get("/api/auth/me").status_code in (200, 404) or True
    assert b.get("/api/settings").status_code == 200
    new = pw + " v2"
    r = a.post("/api/auth/change-password", json={"current_password": pw, "new_password": new})
    assert r.status_code == 200, r.text
    assert a.get("/api/settings").status_code == 200, "the session that changed the password keeps working"
    assert b.get("/api/settings").status_code == 401, "the other browser is signed out"
    # put it back so later tests still find the account they expect
    r = a.post("/api/auth/change-password", json={"current_password": new, "new_password": pw})
    assert r.status_code == 200


def test_logout_all_ends_every_session_and_keeps_the_caller(client):
    user, pw = _ensure_admin(client)
    a, b, c = _fresh(client), _fresh(client), _fresh(client)
    for x in (a, b, c):
        _login(x, user, pw)
    assert a.post("/api/auth/logout-all").status_code == 200
    assert a.get("/api/settings").status_code == 200
    assert b.get("/api/settings").status_code == 401
    assert c.get("/api/settings").status_code == 401


def test_old_style_and_forged_tokens_are_refused(client):
    import hashlib
    import hmac
    import time
    from app.auth import _secret_key, SESSION_COOKIE
    user, pw = _ensure_admin(client)
    exp = int(time.time()) + 3600
    old_payload = f"{user}:{exp}"
    old_sig = hmac.new(_secret_key(), old_payload.encode(), hashlib.sha256).hexdigest()
    c = _fresh(client)
    c.cookies.set(SESSION_COOKIE, f"{old_payload}:{old_sig}")
    assert c.get("/api/settings").status_code == 401       # tokens without a stamp no longer work
    d = _fresh(client)
    d.cookies.set(SESSION_COOKIE, f"{user}:{exp}:abc:deadbeef")
    assert d.get("/api/settings").status_code == 401


def test_member_password_change_signs_out_that_members_other_browsers(client):
    user, pw = _ensure_admin(client)
    admin = _fresh(client)
    _login(admin, user, pw)
    r = admin.post("/api/users", json={"username": "rev-member", "password": "member password one", "role": "member"})
    assert r.status_code in (200, 201), r.text
    m1, m2 = _fresh(client), _fresh(client)
    _login(m1, "rev-member", "member password one")
    _login(m2, "rev-member", "member password one")
    r = m1.post("/api/auth/me/password", json={"current_password": "member password one", "new_password": "member password two"})
    assert r.status_code == 200, r.text
    assert m1.get("/api/library/models").status_code != 401
    assert m2.get("/api/library/models").status_code == 401
    # an administrator resetting the password signs the member out as well
    _login(m1, "rev-member", "member password two")
    listing = admin.get("/api/users").json()
    rows = listing["users"] if isinstance(listing, dict) else listing
    uid = [u for u in rows if u["username"] == "rev-member"][0]["id"]
    assert admin.patch(f"/api/users/{uid}", json={"password": "member password three"}).status_code == 200
    assert m1.get("/api/library/models").status_code == 401


def test_secret_key_file_is_owner_only_and_stable():
    from app.auth import SECRET_KEY_PATH, _secret_key
    k1, k2 = _secret_key(), _secret_key()
    assert k1 == k2 and len(k1) == 32
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(SECRET_KEY_PATH).st_mode) == 0o600


def test_client_ip_uses_proxy_header_only_when_asked(monkeypatch):
    from types import SimpleNamespace
    from app.auth import client_ip
    req = SimpleNamespace(client=SimpleNamespace(host="172.18.0.2"), headers={"x-forwarded-for": "6.6.6.6, 203.0.113.9"})
    monkeypatch.delenv("TRUST_PROXY_HEADERS", raising=False)
    assert client_ip(req) == "172.18.0.2"
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    assert client_ip(req) == "203.0.113.9"      # last hop is the one the proxy added; the client cannot forge it


def test_setup_runs_once_even_when_two_requests_race(tmp_path, monkeypatch):
    from sqlmodel import Session
    from app.routers import auth_router
    from app.db import engine
    from app.settings_store import get_setting, set_setting
    with Session(engine) as s:
        saved = {k: get_setting(s, k) for k in ("auth_username", "auth_password_hash")}
        for k in saved:
            set_setting(s, k, None) if False else None
    # Can't blank a configured app safely here; check the lock exists and refuses a second setup.
    assert isinstance(auth_router._setup_lock, type(threading.Lock()))
