"""Model Hub on the AoN Sign-In Spec 2.0: the pending second step (S-2FA-5), backup codes (S-2FA-4, old 3.0 codes kept
until used), turning the second step off per kind of account (S-2FA-3), single sign-on (S-OIDC-3 to S-OIDC-10),
proxy-header sign-in (S-PROXY-1, 2), the AUTH_PASSWORD check at start (S-ACCT-5), and the shared cases.json sections
for TOTP and backup codes run through the app's own code path. The module's own 2.0 tests run from app/aon_signin."""
import base64
import hashlib
import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sqlmodel import Session, select
from starlette.testclient import TestClient

from app import auth, signin
from app.aon_signin import Proxies, totp_code
from app.aon_signin import totp as totp_module
from app.db import engine
from app.models import ActivityLog, AppUser, UserSecurity
from app.settings_store import get_setting, set_setting
from tests.conftest import ADMIN, CODES, ensure_authenticated
from tests.oidc_fake import FakeProvider, begin, jwt, settings as sso_settings

PW = "a long enough password"
CASES = json.loads((Path(__file__).resolve().parent.parent / "app" / "aon_signin" / "testdata" / "cases.json").read_text(encoding="utf-8"))


def _app():
    from app.main import app
    return app


def _fresh(**kw):
    auth.reset_login_limits()
    return TestClient(_app(), **kw)


def _login(c, name, password=PW, **body):
    return c.post("/api/auth/login", json={"username": name, "password": password, **body})


def _security(name):
    with Session(engine) as s:
        return signin.security_row(s, name)


def _security_log(since: int) -> list:
    with Session(engine) as s:
        return [r.summary for r in s.exec(select(ActivityLog).where(ActivityLog.action == "security", ActivityLog.id > since)).all()]


def _last_log_id() -> int:
    with Session(engine) as s:
        row = s.exec(select(ActivityLog).order_by(ActivityLog.id.desc())).first()
        return row.id if row else 0


@pytest.fixture()
def member(authed):
    name = "v2" + uuid.uuid4().hex[:6]
    assert authed.post("/api/users", json={"username": name, "password": PW, "role": "member"}).status_code == 200
    yield name
    for u in authed.get("/api/users").json()["users"]:
        if u["username"] == name:
            authed.delete(f"/api/users/{u['id']}")
    auth.reset_login_limits()


@pytest.fixture()
def tfa(member):
    """A member with the second step on: (name, secret, backup codes)."""
    c = _fresh()
    assert _login(c, member).status_code == 200
    secret = c.post("/api/auth/2fa/begin").json()["secret"]
    codes = c.post("/api/auth/2fa/enable", json={"code": totp_code(secret)}).json()["backup_codes"]
    return member, secret, codes


def _next_code(name, secret):
    return totp_code(secret, (_security(name).last_counter + 1) * 30)


# ---------------------------------------------------------------- the pending second step (S-2FA-5)
def test_a_right_password_makes_no_session_until_the_code(authed, tfa):
    name, secret, codes = tfa
    c = _fresh()
    r = _login(c, name)
    assert r.status_code == 401 and r.json()["totp_required"] is True
    assert not c.cookies.get("modelhub_session") and c.cookies.get("modelhub_2fa")
    assert "httponly" in r.headers["set-cookie"].lower() and "max-age=300" in r.headers["set-cookie"].lower()
    assert c.get("/api/auth/me").status_code == 401                                         # a waiting step is not a session
    assert _fresh().post("/api/auth/login/code", json={"code": _next_code(name, secret)}).json()["step_ended"] is True   # no step cookie
    assert c.post("/api/auth/login/code", json={"code": "123456"}, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    r = c.post("/api/auth/login/code", json={"code": _next_code(name, secret)})
    assert r.status_code == 200 and c.cookies.get("modelhub_session") and not c.cookies.get("modelhub_2fa")
    assert c.get("/api/auth/me").json()["username"] == name
    assert c.post("/api/auth/login/code", json={"code": codes[0]}).json()["step_ended"] is True     # the step is used up


def test_five_wrong_codes_end_the_step_and_count_toward_the_limiter(authed, tfa):
    name, secret, _ = tfa
    c = _fresh()
    _login(c, name)
    for _ in range(4):
        r = c.post("/api/auth/login/code", json={"code": "000000"})
        assert r.status_code == 401 and r.json().get("totp_required") is True
    r = c.post("/api/auth/login/code", json={"code": "000000"})
    assert r.status_code == 401 and r.json().get("step_ended") is True
    assert c.post("/api/auth/login/code", json={"code": _next_code(name, secret)}).json()["step_ended"] is True   # the password is needed again
    for _ in range(5):                                                                     # 5 more wrong codes: 10 in all for this address and name
        _login(c, name)
        c.post("/api/auth/login/code", json={"code": "000000"})
    assert _login(c, name).status_code == 429                                              # S-RATE-1


def test_a_code_works_once_even_from_two_browsers(authed, tfa):
    name, secret, _ = tfa
    code = _next_code(name, secret)
    a, b = _fresh(), _fresh()
    _login(a, name)
    _login(b, name)
    assert a.post("/api/auth/login/code", json={"code": code}).status_code == 200
    assert b.post("/api/auth/login/code", json={"code": code}).status_code == 401          # replay: that step is used (S-2FA-1)


def test_an_old_client_can_still_send_the_code_with_the_password(authed, tfa):
    name, secret, codes = tfa
    c = _fresh()
    assert _login(c, name, code="000000").json()["totp_required"] is True
    assert c.post("/api/auth/login/code", json={"code": codes[0]}).status_code == 200      # ...and go on with the code alone
    assert _login(_fresh(), name, code=codes[1]).status_code == 200


# ---------------------------------------------------------------- backup codes (S-2FA-4, S-2FA-7)
def test_backup_codes_are_80_bits_used_once_and_logged_without_the_code(authed, tfa):
    name, secret, codes = tfa
    row = _security(name)
    assert len(codes) == 10 and len(json.loads(row.backup_json)) == 10 and row.backup_v2 is True
    assert all(hashlib.sha256(c.replace("-", "").encode()).hexdigest() in row.backup_json for c in codes)
    since = _last_log_id()
    c = _fresh()
    _login(c, name)
    assert c.post("/api/auth/login/code", json={"code": codes[3].lower().replace("-", " ")}).status_code == 200   # the format is forgiving
    log = _security_log(since)
    assert any("Used a backup code" in line for line in log) and not any(codes[3] in line or codes[3].replace("-", "") in line for line in log)
    me = c.get("/api/auth/me").json()
    assert me["backup_codes_left"] == 9 and me["backup_codes_old"] is False
    # a new set replaces the old one; it needs the password and a code
    assert c.post("/api/auth/2fa/backup-codes", json={"password": PW, "code": "000000"}).status_code == 401
    assert c.post("/api/auth/2fa/backup-codes", json={"password": "wrong password!", "code": codes[4]}).status_code == 401
    fresh = c.post("/api/auth/2fa/backup-codes", json={"password": PW, "code": codes[4]}).json()["backup_codes"]
    assert len(fresh) == 10 and c.get("/api/auth/me").json()["backup_codes_left"] == 10
    assert _login(_fresh(), name, code=codes[5]).status_code == 401
    assert _login(_fresh(), name, code=fresh[0]).status_code == 200


def test_backup_codes_from_model_hub_3_keep_working_until_used(authed, tfa):
    """Model Hub 3.0 made 8 codes of 8 hex characters, stored as SHA-256 of the lower-case text. Rows from then have
    backup_v2 = NULL: their codes work once each, and the page asks for a new set."""
    name, secret, _ = tfa
    old = ["ab12cd34", "ffff0000"]
    with Session(engine) as s:
        row = signin.security_row(s, name)
        row.backup_json = json.dumps([hashlib.sha256(c.encode()).hexdigest() for c in old])
        row.backup_v2 = None
        s.add(row)
        s.commit()
    c = _fresh()
    assert _login(c, name, code="AB12-CD34").status_code == 200
    me = c.get("/api/auth/me").json()
    assert me["backup_codes_old"] is True and me["backup_codes_left"] == 1
    assert _login(_fresh(), name, code="ab12-cd34").status_code == 401                    # once
    fresh = c.post("/api/auth/2fa/backup-codes", json={"password": PW, "code": "ffff-0000"}).json()["backup_codes"]
    assert len(fresh) == 10 and _security(name).backup_v2 is True and c.get("/api/auth/me").json()["backup_codes_old"] is False
    with Session(engine) as s:                                                             # a new set never accepts the old format
        row = signin.security_row(s, name)
        row.backup_json = json.dumps(json.loads(row.backup_json) + [hashlib.sha256(b"12345678").hexdigest()])
        s.add(row)
        s.commit()
    assert _login(_fresh(), name, code="1234-5678").status_code == 401


# ---------------------------------------------------------------- the shared cases, through the app's own path
def _case_row(secret, last_step, hashes, v2=True) -> str:
    name = "case" + uuid.uuid4().hex[:8]
    with Session(engine) as s:
        s.add(UserSecurity(username=name, totp_secret=secret, totp_enabled=True, last_counter=last_step, backup_json=json.dumps(hashes), backup_v2=v2))
        s.commit()
    return name


def _drop_row(name):
    with Session(engine) as s:
        signin.disable_totp(s, name)


@pytest.mark.parametrize("case", CASES["totp_verify"], ids=lambda c: c["name"])
def test_the_app_second_step_passes_the_shared_totp_cases(authed, case, monkeypatch):
    monkeypatch.setattr(totp_module, "time", SimpleNamespace(time=lambda: case["now"]))
    name = _case_row(case["secret"], case["last_step"], [])
    try:
        with Session(engine) as s:
            assert (signin.check_code(s, name, case["code"]) == "code") is case["ok"]
            if case["ok"]:
                assert signin.security_row(s, name).last_counter == case["step"]
                assert signin.check_code(s, name, case["code"]) is None                     # the saved step stops a replay
    finally:
        _drop_row(name)


@pytest.mark.parametrize("case", [c for c in CASES["backup_code"] if "hashes" in c], ids=lambda c: c["name"])
@pytest.mark.parametrize("v2", [True, None])
def test_the_app_backup_codes_pass_the_shared_cases(authed, case, v2):
    name = _case_row("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", 0, case["hashes"], v2)
    try:
        with Session(engine) as s:
            assert (signin.check_code(s, name, case["input"]) == "backup code") is case["ok"]
            assert json.loads(signin.security_row(s, name).backup_json) == case["left"]
    finally:
        _drop_row(name)


def test_the_app_hashes_backup_codes_like_the_shared_cases():
    from app.aon_signin import hash_backup_code
    for case in (c for c in CASES["backup_code"] if "hash" in c):
        assert hash_backup_code(case["input"]) == case["hash"], case["name"]


# ---------------------------------------------------------------- turning it off, per kind of account (S-2FA-3)
def test_a_directory_login_turns_it_off_with_its_directory_password(authed, monkeypatch):
    monkeypatch.setattr(signin, "_ldap_bind", lambda url, dn, password: password == "directory pass")
    authed.put("/api/settings", json={"ldap_url": "ldap://ldap.local", "ldap_dn": "uid={username},dc=ex", "ldap_role": "member", "ldap_auto_create": "true"})
    try:
        c = _fresh()
        assert _login(c, "dora", "directory pass").status_code == 200
        assert c.get("/api/auth/me").json()["can_two_step"] is True
        secret = c.post("/api/auth/2fa/begin").json()["secret"]
        codes = c.post("/api/auth/2fa/enable", json={"code": totp_code(secret)}).json()["backup_codes"]
        r = _login(_fresh(), "dora", "directory pass")
        assert r.status_code == 401 and r.json()["totp_required"] is True                  # LDAP logins get the second step too
        assert c.post("/api/auth/2fa/disable", json={"password": "", "code": codes[0]}).status_code == 401
        assert c.post("/api/auth/2fa/disable", json={"password": "wrong", "code": codes[0]}).status_code == 401
        assert c.post("/api/auth/2fa/disable", json={"password": "directory pass", "code": codes[0]}).status_code == 200
        assert _login(_fresh(), "dora", "directory pass").status_code == 200
    finally:
        authed.put("/api/settings", json={"ldap_url": "", "ldap_dn": "", "ldap_role": "", "ldap_auto_create": ""})
        for u in authed.get("/api/users").json()["users"]:
            if u["username"] == "dora":
                authed.delete(f"/api/users/{u['id']}")


# ---------------------------------------------------------------- single sign-on (S-OIDC-*)
@pytest.fixture()
def idp(authed, monkeypatch):
    provider = FakeProvider({"sub": "sub-1", "preferred_username": "ines", "email": "ines@ex.com", "email_verified": True})
    monkeypatch.setattr(httpx, "get", provider.get)
    monkeypatch.setattr(httpx, "post", provider.post)
    authed.put("/api/settings", json=sso_settings(oidc_auto_create="true", oidc_role="member"))
    yield provider
    authed.put("/api/settings", json={k: "" for k in ("oidc_issuer", "oidc_client_id", "oidc_redirect_url", "oidc_auto_create", "oidc_role")})
    for u in authed.get("/api/users").json()["users"]:
        if u["source"] == "oidc" or u["username"] in ("ines", "ines2", "jo"):
            authed.delete(f"/api/users/{u['id']}")
    signin.reset_oidc()
    auth.reset_login_limits()


def _sign_in(provider, c=None, callback_client=None, **params):
    c = c or _fresh()
    _, q = begin(c, provider)
    r = (callback_client or c).get("/api/auth/oidc/callback", params={"code": "the-code", "state": q["state"], **params}, follow_redirects=False)
    return c, r, q


def _ok(r):
    return r.status_code == 302 and r.headers["location"] == "/"


def test_the_token_answer_must_carry_a_good_id_token(authed, idp, monkeypatch):
    since = _last_log_id()
    idp.send_id_token = False
    _, r, q = _sign_in(idp)
    assert "sso_error" in r.headers["location"] and not r.headers.get("set-cookie", "").count("modelhub_session=")
    log = _security_log(since)
    assert any("(id_token)" in line for line in log)
    assert not any(q["state"] in line or q["nonce"] in line or "the-code" in line for line in log)      # S-LOG-1
    idp.send_id_token = True
    for change in ({"exp": 1000}, {"iat": 9999999999}, {"nbf": 9999999999}, {"sub": None}, {"aud": ["modelhub", "other"]}, {"azp": "other"}, {"nonce": None}):
        idp.id_claims = change
        assert "sso_error" in _sign_in(idp)[1].headers["location"], change
    idp.id_claims = {"aud": ["modelhub", "other"], "azp": "modelhub"}
    assert _ok(_sign_in(idp)[1])
    idp.id_claims = {}

    def unsigned(url, **kw):
        body = idp.post(url, **kw).json()
        payload = body["id_token"].split(".")[1]
        body["id_token"] = jwt(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))), {"alg": "none"})
        return httpx.Response(200, json=body)
    monkeypatch.setattr(httpx, "post", unsigned)
    assert "sso_error" in _sign_in(idp)[1].headers["location"]                              # alg "none" is refused


def test_the_answer_must_come_back_to_the_browser_that_started_it(authed, idp):
    a, r, q = _sign_in(idp, callback_client=_fresh())                                       # another browser presents the callback
    assert "sso_error" in r.headers["location"] and "another%20browser" in r.headers["location"]
    r = a.get("/api/auth/oidc/callback", params={"code": "the-code", "state": q["state"]}, follow_redirects=False)
    assert "sso_error" in r.headers["location"]                                             # the state was used up by that try
    c = _fresh()
    _, q = begin(c, idp)
    c.cookies.set("modelhub_oidc", "a-made-up-value")
    assert "sso_error" in c.get("/api/auth/oidc/callback", params={"code": "x", "state": q["state"]}, follow_redirects=False).headers["location"]
    assert idp.token_calls == []                                                            # nothing was sent to the provider
    c, r, _ = _sign_in(idp)
    assert _ok(r) and "modelhub_oidc=" in r.headers["set-cookie"] and not c.cookies.get("modelhub_oidc")


def test_an_account_is_found_by_its_provider_identity_not_its_name(authed, idp):
    c, r, _ = _sign_in(idp)
    assert _ok(r)
    with Session(engine) as s:
        row = s.exec(select(AppUser).where(AppUser.username == "ines")).first()
        assert row.external_id == "https://idp.example|sub-1" and row.password_hash.startswith("!") and row.role == "member"
    idp.info.update({"preferred_username": "ines2"})                                        # renamed at the provider: same account here
    c, r, _ = _sign_in(idp)
    assert _ok(r) and c.get("/api/auth/me").json()["username"] == "ines"
    assert not any(u["username"] == "ines2" for u in authed.get("/api/users").json()["users"])
    idp.info.update({"sub": "sub-2", "preferred_username": "ines"})                         # someone else takes the old name
    assert "sso_error" in _sign_in(idp)[1].headers["location"]


def test_a_login_from_before_2_0_is_tied_once_and_never_a_password_account(authed, idp):
    authed.put("/api/settings", json={"oidc_auto_create": ""})
    with Session(engine) as s:
        s.add(AppUser(username="jo", password_hash="!" + "0" * 32, role="viewer", source="oidc", external_id=None))
        s.commit()
    idp.info.update({"sub": "sub-jo", "preferred_username": "jo"})
    since = _last_log_id()
    c, r, _ = _sign_in(idp)
    assert _ok(r) and c.get("/api/auth/me").json()["username"] == "jo"
    assert any("tied to its provider account" in line for line in _security_log(since))
    with Session(engine) as s:
        assert s.exec(select(AppUser).where(AppUser.username == "jo")).first().external_id == "https://idp.example|sub-jo"
    # an SSO row that somehow has a usable password is never taken by name
    with Session(engine) as s:
        s.add(AppUser(username="ines", password_hash=auth.hash_password(PW), role="member", source="oidc", external_id=None))
        s.commit()
    idp.info.update({"sub": "sub-x", "preferred_username": "ines"})
    assert "sso_error" in _sign_in(idp)[1].headers["location"]


def test_single_sign_on_skips_the_apps_own_second_step(authed, idp):
    c, r, _ = _sign_in(idp)
    assert _ok(r)
    assert c.post("/api/auth/2fa/begin").status_code == 409                                  # the provider does the second step
    with Session(engine) as s:                                                             # a second step left from 3.0 is not asked for
        s.add(UserSecurity(username="ines", totp_secret="GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", totp_enabled=True, backup_json="[]"))
        s.commit()
    c, r, _ = _sign_in(idp)
    assert _ok(r) and c.get("/api/auth/me").json()["username"] == "ines"
    assert c.post("/api/auth/2fa/disable", json={"password": "", "code": totp_code("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ")}).status_code == 400   # no password: the administrator resets it
    users = authed.get("/api/users").json()["users"]
    ines = next(u for u in users if u["username"] == "ines")
    assert authed.post(f"/api/users/{ines['id']}/two-step-reset").json() == {"reset": True}


def test_without_a_userinfo_address_the_id_token_names_the_person(authed, idp):
    del idp.discovery["userinfo_endpoint"]
    idp.id_claims = {"preferred_username": "ines", "email": "ines@ex.com"}
    c, r, _ = _sign_in(idp)
    assert _ok(r) and idp.userinfo_calls == 0 and c.get("/api/auth/me").json()["username"] == "ines"


def test_start_and_callback_count_toward_the_sign_in_limiter(authed, idp):
    c = _fresh()
    for _ in range(10):
        c.get("/api/auth/oidc/callback", params={"code": "x", "state": "made-up"}, follow_redirects=False)
    assert c.get("/api/auth/oidc/start", follow_redirects=False).status_code == 429
    assert c.get("/api/auth/oidc/callback", params={"code": "x", "state": "made-up"}, follow_redirects=False).status_code == 429


# ---------------------------------------------------------------- proxy-header sign-in (S-PROXY-1, S-PROXY-2)
def test_a_trusted_proxy_can_name_an_existing_account(authed, member, monkeypatch):
    monkeypatch.setattr(auth, "PROXY_HEADER", "Remote-User")
    monkeypatch.setattr(auth, "PROXIES", Proxies.parse("192.168.1.50")[0])              # the test client's peer
    via = {"X-Forwarded-For": "203.0.113.7"}
    c = _fresh(headers={**via, "Remote-User": member})
    me = c.get("/api/auth/me").json()
    assert me["username"] == member and me["role"] == "member"
    assert _fresh(headers={**via, "Remote-User": ADMIN}).get("/api/auth/me").json()["role"] == "admin"
    assert _fresh(headers={**via, "Remote-User": "nobody-here"}).get("/api/auth/me").status_code == 401   # never makes an account
    assert not any(u["username"] == "nobody-here" for u in authed.get("/api/users").json()["users"])
    assert c.post("/api/auth/logout", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403          # the proxy adds it to any request: cross-site writes fail
    assert c.post("/api/favorites/0", headers={"Sec-Fetch-Site": "same-site"}).status_code == 403
    monkeypatch.setattr(auth, "PROXIES", Proxies())                                        # from a peer that is not trusted, the header is ignored
    assert _fresh(headers={**via, "Remote-User": member}).get("/api/auth/me").status_code == 401
    monkeypatch.setattr(auth, "PROXIES", Proxies.parse("192.168.1.50")[0])
    monkeypatch.setattr(auth, "PROXY_HEADER", "")                                          # off by default
    assert _fresh(headers={**via, "Remote-User": member}).get("/api/auth/me").status_code == 401


# ---------------------------------------------------------------- AUTH_PASSWORD from Model Hub 2.x (S-ACCT-5)
def test_a_password_still_in_auth_password_is_cleared_at_start(authed, monkeypatch, caplog):
    with Session(engine) as s:
        original = get_setting(s, "auth_password_hash")
    value = "the template password"
    try:
        with Session(engine) as s:
            set_setting(s, "auth_password_hash", auth.hash_password(value))
        monkeypatch.setenv("AUTH_PASSWORD", value)
        with caplog.at_level("WARNING"), Session(engine) as s:
            auth.apply_env_password(s)
            assert auth.needs_claim(s)
        assert "matches the password" in caplog.text and value not in caplog.text
        assert _fresh().get("/api/auth/status").json()["configured"] is False
        code = CODES[-1]
        with Session(engine) as s:
            with pytest.raises(auth.ClaimError, match="AUTH_PASSWORD"):
                auth.claim(s, code, value, value)                                         # the next start would clear it again
            assert auth.needs_claim(s)
        # a password changed since then is kept
        caplog.clear()
        with Session(engine) as s:
            set_setting(s, "auth_password_hash", original)
        with caplog.at_level("WARNING"), Session(engine) as s:
            auth.apply_env_password(s)
            assert get_setting(s, "auth_password_hash") == original
        assert "no longer used" in caplog.text
    finally:
        monkeypatch.delenv("AUTH_PASSWORD", raising=False)
        with Session(engine) as s:
            set_setting(s, "auth_password_hash", original)
        auth.reset_login_limits()
        ensure_authenticated(authed)
