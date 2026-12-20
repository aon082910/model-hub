"""Model Hub on the AoN Sign-In Spec 1.0.2: old hashes, reset-password, the cross-site check, proxies, retired settings,
and the paths that work without a browser sign-in. The shared conformance cases run from app/aon_signin."""
import base64
import hashlib
import json
import secrets
import uuid
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from sqlmodel import Session, select
from starlette.testclient import TestClient

from app import auth, signin
from app.db import engine
from app.models import AppUser, AuthSession, Model3D, UserSecurity
from app.settings_store import get_setting, set_setting
from tests.conftest import ADMIN, CODES, TEST_PEER, admin_password, ensure_authenticated, setup_code

PW = "a long enough password"


def _app():
    from app.main import app
    return app


def _fresh():
    auth.reset_login_limits()
    return TestClient(_app())


def _login(c, name, password, **body):
    return c.post("/api/auth/login", json={"username": name, "password": password, **body})


def _old_hash(password: str) -> str:
    """How Model Hub 1.x stored a password: PBKDF2-SHA256, 200000 rounds, salt_hex:digest_hex."""
    salt = secrets.token_bytes(16)
    return salt.hex() + ":" + hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000).hex()


@pytest.fixture()
def authed(client):
    return ensure_authenticated(client)


@pytest.fixture()
def member(authed):
    name = "sg" + uuid.uuid4().hex[:6]
    assert authed.post("/api/users", json={"username": name, "password": PW, "role": "member"}).status_code == 200
    yield name
    for u in authed.get("/api/users").json()["users"]:
        if u["username"] == name:
            authed.delete(f"/api/users/{u['id']}")
    auth.reset_login_limits()


# ---------------------------------------------------------------- passwords
def test_old_pbkdf2_hashes_still_sign_in_and_are_replaced_with_argon2id(authed, member):
    """Upgrading from 1.x: the administrator (in the settings) and other logins (AppUser) keep their passwords."""
    admin_pw = admin_password(authed)
    with Session(engine) as s:
        models_before = len(s.exec(select(Model3D)).all())
        set_setting(s, "auth_password_hash", _old_hash(admin_pw))
        row = s.exec(select(AppUser).where(AppUser.username == member)).first()
        row.password_hash = _old_hash(PW)
        s.add(row)
        s.commit()
    assert _login(_fresh(), member, "wrong password!!").status_code == 401
    assert _login(_fresh(), ADMIN, "wrong password!!").status_code == 401
    with Session(engine) as s:
        assert ":" in get_setting(s, "auth_password_hash") and not get_setting(s, "auth_password_hash").startswith("$")    # a failure changes nothing
    a, m = _fresh(), _fresh()
    assert _login(a, ADMIN, admin_pw).status_code == 200
    assert _login(m, member, PW).status_code == 200
    with Session(engine) as s:
        assert get_setting(s, "auth_password_hash").startswith("$argon2id$v=19$m=19456,t=2,p=1$")
        row = s.exec(select(AppUser).where(AppUser.username == member)).first()
        assert row.password_hash.startswith("$argon2id$v=19$m=19456,t=2,p=1$") and row.role == "member" and row.source == "local"
        assert len(s.exec(select(Model3D)).all()) == models_before
    assert _login(_fresh(), ADMIN, admin_pw).status_code == 200 and _login(_fresh(), member, PW).status_code == 200      # and again with the new hash
    assert m.get("/api/library/models").status_code == 200 and m.get("/api/settings").status_code == 403


def test_legacy_format_is_read_as_pbkdf2():
    stored = _old_hash("some password here")
    assert auth.legacy_to_phc(stored).startswith("$pbkdf2-sha256$200000$")
    assert auth.check_password("some password here", stored) == (True, True)
    assert auth.check_password("another password", stored)[0] is False
    assert auth.check_password("8charsok", _old_hash("8charsok")) == (True, True)    # 2.x allowed 8; the 12-character rule is for new passwords only
    for other in ("", "!abc123", "$argon2id$broken", "zz:yy"):
        assert auth.verify_password("x", other) is False
    assert auth.verify_password("x", "nothing") is False and isinstance(auth.verify_password("x", stored), bool)


def test_a_wrong_password_fails_on_every_route_that_asks_for_one(authed, member):
    admin_pw = admin_password(authed)
    assert authed.post("/api/auth/change-password", json={"current_password": "wrong password!!", "new_password": "another long password"}).status_code == 401
    m = _fresh()
    assert _login(m, member, PW).status_code == 200
    assert m.post("/api/auth/me/password", json={"current_password": "wrong password!!", "new_password": "another long password"}).status_code == 401
    begun = m.post("/api/auth/2fa/begin").json()
    m.post("/api/auth/2fa/enable", json={"code": signin.code_at(begun["secret"])})
    with Session(engine) as s:
        counter = signin.security_row(s, member).last_counter
    assert m.post("/api/auth/2fa/disable", json={"password": "wrong password!!", "code": signin._code(begun["secret"], counter + 1)}).status_code == 401
    assert m.post("/api/auth/change-password", json={"current_password": admin_pw, "new_password": "another long password"}).status_code == 403   # not theirs
    assert _login(_fresh(), ADMIN, admin_pw).status_code == 200


def test_new_passwords_need_12_characters(authed, member):
    assert authed.post("/api/users", json={"username": "short" + uuid.uuid4().hex[:4], "password": "elevenchars", "role": "member"}).status_code == 400
    assert authed.post("/api/auth/change-password", json={"current_password": admin_password(authed), "new_password": "elevenchars"}).status_code == 400
    m = _fresh()
    _login(m, member, PW)
    assert m.post("/api/auth/me/password", json={"current_password": PW, "new_password": "elevenchars"}).status_code == 400
    assert m.post("/api/auth/me/password", json={"current_password": PW, "new_password": "x" * 257}).status_code == 400


# ---------------------------------------------------------------- reset-password (S-SETUP-7)
def test_reset_password_clears_the_administrator_and_the_server_prints_a_new_code(authed, capsys):
    from app.__main__ import main
    admin_pw = admin_password(authed)
    other = _fresh()
    assert _login(other, ADMIN, admin_pw).status_code == 200
    with Session(engine) as s:
        s.add(UserSecurity(username=ADMIN, totp_secret=signin.new_secret(), totp_enabled=True))
        s.commit()
    before = len(CODES)
    assert main(["reset-password"]) == 0
    out = capsys.readouterr().out
    assert "cleared" in out and "two-step" in out and "setup code" in out
    assert not any(c in out for c in CODES)                     # the command itself never prints a code
    with Session(engine) as s:
        assert get_setting(s, "auth_password_hash") == ""
        assert s.exec(select(AuthSession).where(AuthSession.username == ADMIN)).first() is None
        assert s.exec(select(UserSecurity).where(UserSecurity.username == ADMIN)).first() is None
    assert other.get("/api/settings").status_code == 401        # every session of the administrator ended
    assert authed.get("/api/settings").status_code == 401
    assert _login(_fresh(), ADMIN, admin_pw).status_code == 401
    assert _fresh().get("/api/health").status_code == 200        # the health check notices and prints a new code
    assert len(CODES) == before + 1
    st = _fresh().get("/api/auth/status").json()
    assert st["configured"] is False and st["username"] == ADMIN
    assert main(["something-else"]) == 2
    c = _fresh()
    r = c.post("/api/auth/setup", json={"code": CODES[-1], "password": admin_pw, "password_repeat": admin_pw})
    assert r.status_code == 200, r.text
    ensure_authenticated(authed)


def test_auth_password_no_longer_makes_an_account(monkeypatch, caplog):
    monkeypatch.setenv("AUTH_PASSWORD", "a password in the template")
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    with caplog.at_level("WARNING"):
        auth.warn_retired_settings()
    text = caplog.text
    assert "AUTH_PASSWORD is no longer read" in text and "TRUSTED_PROXIES" in text and "a password in the template" not in text


def test_the_administrator_name_is_seeded_once(monkeypatch):
    with Session(engine) as s:
        name = get_setting(s, "auth_username")
        monkeypatch.setenv("AUTH_USERNAME", "someone-new")
        auth.seed_admin(s)
        assert get_setting(s, "auth_username") == name          # a stored name is never changed
    assert auth.DEFAULT_ADMIN == "aon0829"


# ---------------------------------------------------------------- the cross-site check (S-CSRF-4, 1, 6, 2, 3)
NO_MODEL = "/api/tags/models/999999999"       # passes the gate, then 404: a 403 can only come from the gate


@pytest.mark.parametrize("headers,ok", [
    ({"Sec-Fetch-Site": "same-origin"}, True),
    ({"Sec-Fetch-Site": "none"}, True),
    ({"Sec-Fetch-Site": "same-site"}, False),                   # a sibling subdomain gets the Lax cookie too
    ({"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"}, False),
    ({"Sec-Fetch-Site": "", "Origin": "https://evil.example"}, False),
    ({"Sec-Fetch-Site": "", "Origin": "http://testserver"}, True),
    ({"Sec-Fetch-Site": "same-origin", "Origin": "null"}, True),   # S-CSRF-6
    ({"Sec-Fetch-Site": "cross-site", "Origin": "null"}, False),
])
def test_cookie_writes_must_come_from_model_hub_itself(authed, headers, ok):
    r = authed.post(NO_MODEL, json={"name": "csrf"}, headers=headers)
    assert r.status_code == (404 if ok else 403), r.text
    if not ok:
        assert r.json()["detail"] == "Cross-site request refused"


def test_with_neither_header_a_write_needs_json_or_the_aon_header(authed):
    no_headers = {"Sec-Fetch-Site": ""}
    assert authed.post("/api/library/scan", headers=no_headers).status_code == 403
    assert authed.post("/api/library/scan", headers={**no_headers, "X-AoN-Request": "1"}).status_code != 403
    assert authed.post(NO_MODEL, json={"name": "csrf"}, headers=no_headers).status_code == 404
    assert authed.get("/api/settings", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 200      # reads are not writes


def test_sign_in_from_another_site_is_refused(authed):
    r = _fresh().post("/api/auth/login", json={"username": ADMIN, "password": admin_password(authed)}, headers={"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"})
    assert r.status_code == 403


def test_header_credentials_skip_the_cross_site_check(authed):
    """The extension key, API tokens and the slicer's key are not sent by a browser on its own (S-CSRF-3)."""
    with Session(engine) as s:
        key = get_setting(s, "extension_api_key")
    stl = b"solid t\nfacet normal 0 0 1\n outer loop\n  vertex 0 0 0\n  vertex 9 0 0\n  vertex 0 9 0\n endloop\nendfacet\nendsolid t\n" + uuid.uuid4().hex.encode()
    ext = TestClient(_app(), headers={"Sec-Fetch-Site": "cross-site", "Origin": "chrome-extension://abcdefghijklmnop"})
    r = ext.post("/api/library/import", files={"file": (f"ext_{uuid.uuid4().hex[:6]}.stl", stl, "application/octet-stream")}, headers={"X-Model-Hub-Api-Key": key})
    assert r.status_code == 200, r.text
    assert ext.post("/api/library/import", files={"file": ("x.stl", stl, "application/octet-stream")}, headers={"X-Model-Hub-Api-Key": "wrong"}).status_code == 401
    token = authed.post("/api/tokens", json={"name": "csrf-test", "scope": "write"}).json()["token"]
    script = TestClient(_app(), headers={"Sec-Fetch-Site": "cross-site", "Authorization": f"Bearer {token}"})
    assert script.post(NO_MODEL, json={"name": "bearer"}).status_code == 404


def test_token_pages_and_hooks_work_with_no_sign_in_from_anywhere():
    """The quote page and shop hooks are opened from e-mail and other sites; their own secret address is the credential."""
    anon = TestClient(_app(), headers={"Sec-Fetch-Site": "cross-site", "Origin": "https://shop.example"})
    assert anon.post("/hooks/shop/not-the-token", content=b"{}").status_code == 404
    assert anon.get("/quote/not-a-real-quote-token-at-all").status_code == 404
    assert anon.post("/quote/not-a-real-quote-token-at-all/respond", json={"accept": True}).status_code == 404


# ---------------------------------------------------------------- proxies, cookies
def test_secure_cookie_and_client_address_only_from_a_trusted_proxy(authed, monkeypatch):
    from app.aon_signin import Proxies
    admin_pw = admin_password(authed)
    forwarded = {"X-Forwarded-Proto": "https", "X-Forwarded-For": "198.51.100.9"}
    r = _login(TestClient(_app(), headers=forwarded), ADMIN, admin_pw)
    assert r.status_code == 200 and "secure" not in r.headers["set-cookie"].lower()      # not trusted: header ignored
    monkeypatch.setattr(auth, "PROXIES", Proxies.parse("192.168.1.50")[0])
    r = _login(TestClient(_app(), headers=forwarded), ADMIN, admin_pw)
    assert r.status_code == 200 and "secure" in r.headers["set-cookie"].lower()
    with Session(engine) as s:
        from app.models import ActivityLog
        last = s.exec(select(ActivityLog).where(ActivityLog.action == "security").order_by(ActivityLog.id.desc())).first()
        assert "198.51.100.9" in last.summary                                              # the address the proxy reports


def test_the_single_sign_on_return_address_ignores_untrusted_forwarding_headers(authed, monkeypatch):
    from types import SimpleNamespace
    from app.aon_signin import Proxies
    req = SimpleNamespace(client=SimpleNamespace(host="192.168.1.50"), headers={"x-forwarded-host": "evil.example", "x-forwarded-proto": "https", "host": "hub.lan:8420"},
                          url=SimpleNamespace(scheme="http", netloc="hub.lan:8420"))
    with Session(engine) as s:
        set_setting(s, "oidc_public_url", "")
        monkeypatch.setattr(auth, "PROXIES", Proxies())
        assert signin.redirect_uri(s, req) == "http://hub.lan:8420/api/auth/oidc/callback"
        monkeypatch.setattr(auth, "PROXIES", Proxies.parse("192.168.1.0/24")[0])
        assert signin.redirect_uri(s, req) == "https://evil.example/api/auth/oidc/callback"


# ---------------------------------------------------------------- single sign-on: no takeover, nonce (spec item 10, S-OIDC-1)
DISCOVERY = {"issuer": "https://idp.example", "authorization_endpoint": "https://idp.example/authorize", "token_endpoint": "https://idp.example/token", "userinfo_endpoint": "https://idp.example/userinfo"}


def _jwt(claims: dict) -> str:
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{enc({'alg': 'RS256'})}.{enc(claims)}.c2ln"


class Idp:
    def __init__(self, info):
        self.info, self.id_claims = info, None

    def get(self, url, **kw):
        if url.endswith("/.well-known/openid-configuration"):
            return httpx.Response(200, json=DISCOVERY)
        return httpx.Response(200, json=self.info)

    def post(self, url, **kw):
        body = {"access_token": "at-1", "token_type": "Bearer"}
        if self.id_claims is not None:
            body["id_token"] = _jwt(self.id_claims)
        return httpx.Response(200, json=body)


@pytest.fixture()
def sso(authed, monkeypatch):
    idp = Idp({"sub": "s-1", "preferred_username": "olga"})
    monkeypatch.setattr(httpx, "get", idp.get)
    monkeypatch.setattr(httpx, "post", idp.post)
    authed.put("/api/settings", json={"oidc_issuer": "https://idp.example", "oidc_client_id": "modelhub", "oidc_auto_create": "", "oidc_role": "member"})
    yield idp
    authed.put("/api/settings", json={"oidc_issuer": "", "oidc_client_id": "", "oidc_auto_create": "", "oidc_role": ""})
    for u in authed.get("/api/users").json()["users"]:
        if u["username"] in ("olga", "olga2"):
            authed.delete(f"/api/users/{u['id']}")
    signin._states.clear()
    signin._discovery.clear()
    auth.reset_login_limits()


def _sso_sign_in(idp=None, nonce_ok=True):
    c = _fresh()
    r = c.get("/api/auth/oidc/start", follow_redirects=False)
    q = {k: v[0] for k, v in parse_qs(urlparse(r.headers["location"]).query).items()}
    if idp is not None and idp.id_claims is not None:
        idp.id_claims["nonce"] = q["nonce"] if nonce_ok else "another-nonce"
    r = c.get("/api/auth/oidc/callback", params={"code": "abc", "state": q["state"]}, follow_redirects=False)
    return c, r, q


def test_an_administrator_links_a_single_sign_on_login_and_it_is_tied_to_one_outside_account(authed, sso):
    _, r, q = _sso_sign_in()
    assert "sso_error" in r.headers["location"] and len(q["nonce"]) >= 20             # no account and none may be made
    assert authed.post("/api/users", json={"username": "olga", "source": "oidc", "role": "viewer"}).status_code == 200   # the administrator links her
    c, r, _ = _sso_sign_in()
    assert r.headers["location"] == "/" and c.get("/api/auth/me").json()["source"] == "oidc"
    assert c.get("/api/settings").status_code == 403
    with Session(engine) as s:
        assert s.exec(select(AppUser).where(AppUser.username == "olga")).first().external_id == "https://idp.example|s-1"
    sso.info = {"sub": "s-2", "preferred_username": "olga"}                              # another person renamed themselves "olga" at the provider
    _, r, _ = _sso_sign_in()
    assert "sso_error" in r.headers["location"]
    assert _login(_fresh(), "olga", "").status_code == 401                               # no password here


def test_the_id_token_must_carry_the_nonce_this_sign_in_sent(authed, sso):
    authed.post("/api/users", json={"username": "olga", "source": "oidc", "role": "member"})
    sso.id_claims = {"iss": "https://idp.example", "aud": "modelhub", "sub": "s-1"}
    _, r, _ = _sso_sign_in(sso, nonce_ok=False)
    assert "sso_error" in r.headers["location"]
    _, r, _ = _sso_sign_in(sso)
    assert r.headers["location"] == "/"
    sso.id_claims = {"iss": "https://other.example", "aud": "modelhub", "sub": "s-1"}
    assert "sso_error" in _sso_sign_in(sso)[1].headers["location"]
    sso.id_claims = {"iss": "https://idp.example", "aud": "someone-else", "sub": "s-1"}
    assert "sso_error" in _sso_sign_in(sso)[1].headers["location"]
    sso.id_claims = {"iss": "https://idp.example", "aud": ["modelhub"], "sub": "s-9"}  # the ID token and user info disagree
    assert "sso_error" in _sso_sign_in(sso)[1].headers["location"]


def test_admin_linked_logins_never_get_a_password_or_the_admin_role(authed):
    r = authed.post("/api/users", json={"username": "olga2", "source": "ldap", "role": "admin"})
    assert r.status_code == 400
    r = authed.post("/api/users", json={"username": "olga2", "source": "elsewhere", "role": "viewer"})
    assert r.status_code == 400
    r = authed.post("/api/users", json={"username": "olga2", "source": "ldap", "role": "viewer", "password": "ignored password!"})
    assert r.status_code == 200
    with Session(engine) as s:
        assert s.exec(select(AppUser).where(AppUser.username == "olga2")).first().password_hash.startswith("!")
    authed.delete(f"/api/users/{r.json()['id']}")
