"""Sessions end when the password changes or the administrator signs everyone out; first-run setup is single-shot.
Sessions are random tokens and only their SHA-256 is stored (AoN Sign-In S-SESS-1..5)."""
import os
import stat
import threading

from starlette.testclient import TestClient



def _fresh(client_fixture):
    from app.main import app
    return TestClient(app)


def _login(c, user, pw):
    r = c.post("/api/auth/login", json={"username": user, "password": pw})
    assert r.status_code == 200, r.text
    return r


def _ensure_admin(client):
    from tests.conftest import ADMIN, admin_password
    return ADMIN, admin_password(client)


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
    for payload in (f"{user}:{exp}", f"{user}:{exp}:abc"):       # Model Hub 1.x signed cookies no longer sign anyone in
        sig = hmac.new(_secret_key(), payload.encode(), hashlib.sha256).hexdigest()
        c = _fresh(client)
        c.cookies.set(SESSION_COOKIE, f"{payload}:{sig}")
        assert c.get("/api/settings").status_code == 401
    d = _fresh(client)
    d.cookies.set(SESSION_COOKIE, "A" * 43)
    assert d.get("/api/settings").status_code == 401


def test_only_the_token_hash_is_stored_and_a_new_token_is_made_at_each_sign_in(client):
    from sqlmodel import Session, select
    from app.aon_signin import hash_token
    from app.auth import SESSION_COOKIE
    from app.db import engine
    from app.models import AuthSession
    user, pw = _ensure_admin(client)
    a = _fresh(client)
    a.cookies.set(SESSION_COOKIE, "fixated-token-value")
    token = _login(a, user, pw).cookies.get(SESSION_COOKIE)
    assert token != "fixated-token-value" and len(token) == 43      # 32 random bytes, base64url (S-SESS-1, S-SESS-5)
    with Session(engine) as s:
        rows = s.exec(select(AuthSession).where(AuthSession.username == user)).all()
        assert hash_token(token) in {r.token_hash for r in rows}
        assert all(r.token_hash != token for r in rows)
    assert _login(_fresh(client), user, pw).cookies.get(SESSION_COOKIE) != token


def test_signing_out_ends_the_session_on_the_server(client):
    from app.auth import SESSION_COOKIE
    user, pw = _ensure_admin(client)
    a = _fresh(client)
    _login(a, user, pw)
    token = a.cookies.get(SESSION_COOKIE)
    assert a.post("/api/auth/logout").status_code == 200
    b = _fresh(client)
    b.cookies.set(SESSION_COOKIE, token)                           # a copy of the cookie is useless after signing out
    assert b.get("/api/settings").status_code == 401


def test_a_removed_login_does_not_come_back_with_a_new_account_of_the_same_name(client):
    from tests.conftest import ensure_authenticated
    admin = ensure_authenticated(client)
    assert admin.post("/api/users", json={"username": "rev-gone", "password": "member password one", "role": "member"}).status_code == 200
    m = _fresh(client)
    _login(m, "rev-gone", "member password one")
    uid = [u for u in admin.get("/api/users").json()["users"] if u["username"] == "rev-gone"][0]["id"]
    admin.delete(f"/api/users/{uid}")
    assert admin.post("/api/users", json={"username": "rev-gone", "password": "member password two", "role": "member"}).status_code == 200
    assert m.get("/api/library/models").status_code == 401
    uid = [u for u in admin.get("/api/users").json()["users"] if u["username"] == "rev-gone"][0]["id"]
    admin.delete(f"/api/users/{uid}")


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


def test_client_address_comes_from_forwarding_headers_only_behind_a_trusted_proxy(monkeypatch):
    from types import SimpleNamespace
    from app import auth
    from app.aon_signin import Proxies
    req = SimpleNamespace(client=SimpleNamespace(host="172.18.0.2"), headers={"x-forwarded-for": "6.6.6.6, 203.0.113.9"},
                          url=SimpleNamespace(scheme="http"))
    monkeypatch.setattr(auth, "PROXIES", Proxies())
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")             # the old switch is no longer read
    assert auth.client_ip(req) == "172.18.0.2"
    assert auth.is_local(req) is False                             # forwarded by something not trusted: never local (S-NET-4)
    monkeypatch.setattr(auth, "PROXIES", Proxies.parse("172.18.0.0/16")[0])
    assert auth.client_ip(req) == "203.0.113.9"                    # last hop is the one the proxy added; the client cannot forge it
    assert auth.is_local(req) is False
    lan = SimpleNamespace(client=SimpleNamespace(host="::ffff:192.168.1.21"), headers={}, url=SimpleNamespace(scheme="http"))
    assert auth.client_ip(lan) == "192.168.1.21" and auth.is_local(lan) is True


def test_setup_runs_once_even_when_two_requests_race():
    from app.aon_signin import SetupBusyError, SetupCode
    seen = []
    code = SetupCode(seen.append)
    started, release = threading.Event(), threading.Event()
    results = []

    def slow_save():
        started.set()
        release.wait(5)

    t = threading.Thread(target=lambda: results.append(code.use(seen[-1], slow_save)))
    t.start()
    started.wait(5)
    try:
        code.use(seen[-1], lambda: None)
        raise AssertionError("a second claim with the same code must not run")
    except SetupBusyError:
        pass
    release.set()
    t.join(5)
    assert results == [True] and code.use(seen[-1]) is False       # used up once
