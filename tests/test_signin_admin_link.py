"""The administrator's hand bind of a single sign-on key (AoN Sign-In Spec 2.1, S-OIDC-7, S-OIDC-8, S-OIDC-10, S-2FA-3).

Only by hand: inside a session a password sign-in made, with the password and a current code from the authenticator app (a backup
code is not enough), through a link round-trip at the provider. Afterwards the administrator can sign in with single sign-on, and
still gets Model Hub's own code prompt unless `oidc_provider_2fa` is on."""
import time

import pytest
from urllib.parse import parse_qs, urlparse

from sqlmodel import Session, select

from app import auth, signin
from app.aon_signin import totp_code
from app.db import engine
from app.models import ActivityLog, AppUser, AuthSession
from tests import conftest
from tests.conftest import ADMIN
from tests.oidc_fake import begin
from tests.test_signin_spec import sso  # noqa: F401  (fixture: a fake provider with single sign-on switched on)
from tests.test_signin_v2 import PW, _fresh, _login, _next_code, _security, member  # noqa: F401  (fixture)

KEY = "https://idp.example|a-1"


def _log(since):
    with Session(engine) as s:
        return [r.summary for r in s.exec(select(ActivityLog).where(ActivityLog.action == "security", ActivityLog.id > since)).all()]


def _last_log():
    with Session(engine) as s:
        row = s.exec(select(ActivityLog).order_by(ActivityLog.id.desc())).first()
        return row.id if row else 0


@pytest.fixture()
def admin(authed, sso):
    """The administrator signed in with the password in a new browser, two-step sign-in on: (client, password, secret, backup codes).
    The provider knows the administrator as "aon" (never as the administrator's own name)."""
    password = conftest.admin_password(authed)
    c = _fresh()
    assert _login(c, ADMIN, password).status_code == 200
    secret = c.post("/api/auth/2fa/begin").json()["secret"]
    codes = c.post("/api/auth/2fa/enable", json={"code": totp_code(secret)}).json()["backup_codes"]
    sso.info = {"sub": "a-1", "preferred_username": "aon"}
    yield c, password, secret, codes
    with Session(engine) as s:
        signin.disable_totp(s, ADMIN)                       # takes the bound key with it
    authed.put("/api/settings", json={"oidc_provider_2fa": ""})
    auth.reset_login_limits()


def _begin_link(c, password, secret, code=None):
    return c.post("/api/auth/sso-link", json={"password": password, "code": code if code is not None else _next_code(ADMIN, secret)})


def _come_back(c, idp, started, code="abc"):
    """The provider sends the browser back to the callback of a link round-trip."""
    q = {k: v[0] for k, v in parse_qs(urlparse(started.json()["url"]).query).items()}
    idp.nonce = q["nonce"]
    return c.get("/api/auth/oidc/callback", params={"code": code, "state": q["state"]}, follow_redirects=False)


def _link(c, idp, password, secret):
    started = _begin_link(c, password, secret)
    assert started.status_code == 200, started.text
    return _come_back(c, idp, started)


def _sign_in_with_sso(idp):
    c = _fresh()
    _, q = begin(c, idp)
    return c, c.get("/api/auth/oidc/callback", params={"code": "abc", "state": q["state"]}, follow_redirects=False)


def _bound():
    row = _security(ADMIN)
    return row.oidc_key if row else None


# ---------------------------------------------------------------- the bind
def test_the_administrator_binds_a_key_by_hand_and_the_session_is_not_touched(admin, sso):
    c, password, secret, _ = admin
    before = c.cookies.get("modelhub_session")
    since = _last_log()
    started = _begin_link(c, password, secret)
    assert started.status_code == 200 and started.json()["url"].startswith("https://idp.example/authorize")
    assert "modelhub_oidc" in started.headers["set-cookie"] and "httponly" in started.headers["set-cookie"].lower()
    assert _bound() is None                                      # nothing is bound before the provider answers
    back = _come_back(c, sso, started)
    assert back.status_code == 302 and back.headers["location"] == "/?sso_linked=1"
    assert _bound() == KEY
    assert c.cookies.get("modelhub_session") == before and c.get("/api/auth/me").json()["username"] == ADMIN     # the callback changes no session
    assert not any("Set-Cookie" in h and "modelhub_session" in v for h, v in back.headers.items())
    assert c.get("/api/auth/me").json()["sso_linked"] is True
    log = _log(since)
    assert any("bound to the administrator by hand" in line for line in log) and not any(KEY in line or "a-1" in line for line in log)


def test_a_backup_code_is_not_enough_and_the_password_must_be_right(admin):
    c, password, secret, codes = admin
    assert _begin_link(c, password, secret, code=codes[0]).status_code == 401
    assert _begin_link(c, "not the password at all", secret).status_code == 401
    assert _begin_link(c, password, secret, code="").status_code == 401
    assert _bound() is None
    assert signin.backup_codes_left(Session(engine), ADMIN) == 10                 # the refused backup code was not used up
    assert _begin_link(c, password, secret).status_code == 200


def test_it_needs_the_second_step_to_be_on(authed, sso):
    c = _fresh()
    assert _login(c, ADMIN, conftest.admin_password(authed)).status_code == 200
    me = c.get("/api/auth/me").json()
    assert me["totp"] is False and me["sso_available"] is True and me["sso_linked"] is False
    r = c.post("/api/auth/sso-link", json={"password": conftest.admin_password(authed), "code": "123456"})
    assert r.status_code == 409 and "two-step" in r.json()["detail"].lower()


def test_only_the_administrator_may_link_and_not_from_a_token_or_a_proxy_header(admin, member, sso):
    c, password, secret, _ = admin
    m = _fresh()
    assert _login(m, member).status_code == 200
    assert m.post("/api/auth/sso-link", json={"password": PW, "code": "123456"}).status_code == 403
    assert m.post("/api/auth/sso-link/remove", json={"password": PW, "code": "123456"}).status_code == 403
    assert _fresh().post("/api/auth/sso-link", json={}).status_code == 401           # not signed in
    assert _bound() is None


def test_a_session_that_single_sign_on_made_cannot_link_or_unlink(admin, sso, authed):
    c, password, secret, codes = admin
    assert _link(c, sso, password, secret).headers["location"] == "/?sso_linked=1"
    sso_client, back = _sign_in_with_sso(sso)
    assert back.headers["location"] == "/?sso_step=1"
    assert sso_client.post("/api/auth/login/code", json={"code": codes[1]}).status_code == 200
    assert sso_client.get("/api/auth/me").json()["username"] == ADMIN
    with Session(engine) as s:
        newest = s.exec(select(AuthSession).where(AuthSession.username == ADMIN).order_by(AuthSession.id.desc())).first()
        assert newest.via == "sso"
    r = sso_client.post("/api/auth/sso-link/remove", json={"password": password, "code": codes[2]})
    assert r.status_code == 403 and _bound() == KEY                                   # the remove needs a password session too


def test_the_callback_binds_only_for_the_session_it_was_started_for(admin, sso, member):
    c, password, secret, _ = admin
    started = _begin_link(c, password, secret)
    q = {k: v[0] for k, v in parse_qs(urlparse(started.json()["url"]).query).items()}
    sso.nonce = q["nonce"]
    cookie = c.cookies.get("modelhub_oidc")
    # a browser with no session at all (the link was sent to someone else)
    other = _fresh()
    other.cookies.set("modelhub_oidc", cookie)
    r = other.get("/api/auth/oidc/callback", params={"code": "abc", "state": q["state"]}, follow_redirects=False)
    assert "sso_error" in r.headers["location"] and _bound() is None
    # a browser signed in as another account
    with Session(engine) as s:                                   # a code from the app works once per step: let the test use the next one
        row = signin.security_row(s, ADMIN)
        row.last_counter = int(time.time() // 30) - 1
        s.add(row)
        s.commit()
    started = _begin_link(c, password, secret)
    q = {k: v[0] for k, v in parse_qs(urlparse(started.json()["url"]).query).items()}
    sso.nonce = q["nonce"]
    m = _fresh()
    assert _login(m, member, PW).status_code == 200
    m.cookies.set("modelhub_oidc", c.cookies.get("modelhub_oidc"))
    r = m.get("/api/auth/oidc/callback", params={"code": "abc", "state": q["state"]}, follow_redirects=False)
    assert "sso_error" in r.headers["location"] and _bound() is None


def test_a_sign_in_started_with_start_never_binds(admin, sso):
    c, password, secret, _ = admin
    _, q = begin(c, sso)                                         # the administrator's own browser, but a plain sign-in
    r = c.get("/api/auth/oidc/callback", params={"code": "abc", "state": q["state"]}, follow_redirects=False)
    assert "sso_error" in r.headers["location"] and _bound() is None


def test_a_key_another_account_has_is_refused(admin, sso, authed):
    c, password, secret, _ = admin
    assert authed.post("/api/users", json={"username": "olga", "source": "oidc", "role": "viewer"}).status_code == 200
    with Session(engine) as s:
        row = s.exec(select(AppUser).where(AppUser.username == "olga")).first()
        row.external_id = KEY
        s.add(row)
        s.commit()
    r = _link(c, sso, password, secret)
    assert "sso_error" in r.headers["location"] and _bound() is None


def test_a_second_key_never_replaces_the_first(admin, sso, authed):
    c, password, secret, _ = admin
    assert _link(c, sso, password, secret).headers["location"] == "/?sso_linked=1"
    again = _begin_link(c, password, secret)
    assert again.status_code == 409 and "already linked" in again.json()["detail"]
    sso.info = {"sub": "a-2", "preferred_username": "aon"}
    assert _bound() == KEY                                       # a second key never replaces the first


# ---------------------------------------------------------------- signing in afterwards (S-OIDC-8, S-OIDC-10)
def test_the_linked_administrator_signs_in_with_single_sign_on_and_still_gets_the_apps_code_prompt(admin, sso):
    c, password, secret, codes = admin
    _link(c, sso, password, secret)
    fresh, back = _sign_in_with_sso(sso)
    assert back.headers["location"] == "/?sso_step=1"
    assert not fresh.cookies.get("modelhub_session") and fresh.cookies.get("modelhub_2fa")      # a pending step, no session
    assert fresh.get("/api/auth/me").status_code == 401
    wrong = fresh.post("/api/auth/login/code", json={"code": "000000"})
    assert wrong.status_code == 401 and wrong.json()["totp_required"] is True
    ok = fresh.post("/api/auth/login/code", json={"code": codes[0]})                  # a backup code does for the sign-in (S-2FA-5)
    assert ok.status_code == 200
    assert fresh.get("/api/auth/me").json()["role"] == "admin"


def test_a_provider_that_asks_for_its_own_second_factor_skips_the_apps_step(admin, sso, authed):
    c, password, secret, _ = admin
    _link(c, sso, password, secret)
    assert authed.put("/api/settings", json={"oidc_provider_2fa": "true"}).status_code == 200
    fresh, back = _sign_in_with_sso(sso)
    assert back.headers["location"] == "/" and fresh.get("/api/auth/me").json()["username"] == ADMIN
    with Session(engine) as s:
        assert s.exec(select(AuthSession).where(AuthSession.username == ADMIN).order_by(AuthSession.id.desc())).first().via == "sso"


def test_the_pending_step_after_single_sign_on_counts_toward_the_limiter(admin, sso, monkeypatch):
    c, password, secret, _ = admin
    _link(c, sso, password, secret)
    failed = []
    real = auth.LIMITER.fail
    monkeypatch.setattr(auth.LIMITER, "fail", lambda key, *a, **k: (failed.append(key), real(key, *a, **k))[1])
    _, back = _sign_in_with_sso(sso)
    assert back.headers["location"] == "/?sso_step=1"
    assert any(ADMIN in key for key in failed)                   # counted under the client address and the administrator's name, like the password step


def test_the_administrators_name_at_the_provider_is_not_a_way_in_without_a_key(admin, sso):
    sso.info = {"sub": "x-9", "preferred_username": ADMIN}       # someone at the provider is called what the administrator is called
    _, back = _sign_in_with_sso(sso)
    assert "sso_error" in back.headers["location"] and _bound() is None


def test_a_linked_login_with_the_second_step_gone_is_refused_not_let_in(admin, sso):
    c, password, secret, _ = admin
    _link(c, sso, password, secret)
    with Session(engine) as s:
        row = signin.security_row(s, ADMIN)
        row.totp_enabled = False                                 # damaged state: the key outlived the second step
        s.add(row)
        s.commit()
    _, back = _sign_in_with_sso(sso)
    assert "sso_error" in back.headers["location"]
    with Session(engine) as s:
        row = signin.security_row(s, ADMIN)
        row.totp_enabled = True
        s.add(row)
        s.commit()


# ---------------------------------------------------------------- removing it, and the second step (S-2FA-3)
def test_the_second_step_cannot_be_turned_off_while_the_link_exists(admin, sso):
    c, password, secret, codes = admin
    _link(c, sso, password, secret)
    r = c.post("/api/auth/2fa/disable", json={"password": password, "code": codes[1]})
    assert r.status_code == 409 and "single sign-on link" in r.json()["detail"]
    assert signin.totp_enabled(Session(engine), ADMIN) is True and _bound() == KEY


def test_removing_the_link_needs_the_password_and_a_code_and_is_logged(admin, sso):
    c, password, secret, codes = admin
    _link(c, sso, password, secret)
    since = _last_log()
    assert c.post("/api/auth/sso-link/remove", json={"password": "wrong password here", "code": codes[1]}).status_code == 401      # a wrong password does not use the code up
    assert c.post("/api/auth/sso-link/remove", json={"password": password, "code": "000000"}).status_code == 401
    assert _bound() == KEY
    assert c.post("/api/auth/sso-link/remove", json={"password": password, "code": codes[0]}).status_code == 200      # a backup code is enough to remove it
    assert _bound() is None and c.get("/api/auth/me").json()["sso_linked"] is False
    assert any("removed from the administrator" in line for line in _log(since))
    _, back = _sign_in_with_sso(sso)
    assert "sso_error" in back.headers["location"]               # the key no longer opens the administrator
    off = c.post("/api/auth/2fa/disable", json={"password": password, "code": codes[1]})
    assert off.status_code == 200                                # and the second step can be turned off again


def test_the_key_goes_with_the_second_steps_row_so_reset_password_removes_it(admin, sso):
    c, password, secret, _ = admin
    _link(c, sso, password, secret)
    with Session(engine) as s:
        assert signin.admin_link_state(s) is True
        signin.disable_totp(s, ADMIN)                            # what `reset-password` does to this row (auth.reset_admin_password)
        assert signin.admin_link_state(s) is False
    assert _bound() is None


# ---------------------------------------------------------------- nothing changes for everyone else
def test_the_setting_and_the_link_are_not_in_the_settings_or_a_backup(admin, sso, authed):
    c, password, secret, _ = admin
    _link(c, sso, password, secret)
    body = authed.get("/api/settings").text
    assert KEY not in body and "a-1" not in body
