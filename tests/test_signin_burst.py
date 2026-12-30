"""Tries that arrive together cannot all pass the sign-in limit (AoN Sign-In S-RATE-5), and a request that ends without an
answer about the password or code does not use up a try."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from starlette.testclient import TestClient

from app import auth, signin
from app.aon_signin import PendingFullError, Proxies, StepBusyError
from app.routers import auth_router
from tests.conftest import ADMIN
from tests.test_signin_admin_link import admin  # noqa: F401  (fixture)
from tests.test_signin_spec import sso  # noqa: F401  (fixture)
from tests.test_signin_v2 import PW, _app, _fresh, _login, member, tfa  # noqa: F401  (fixtures)

N = 30
WRONG_CODE = "12345a"
NEW = "another long password"


def _browser(like=None, **cookies):
    """A new browser, with the cookies of `like`. A server error comes back as a 500, as for a real browser."""
    c = TestClient(_app(), raise_server_exceptions=False)
    if like is not None:
        c.cookies.update(like.cookies)
    for name, value in cookies.items():
        c.cookies.set(name, value)
    return c


def _together(send, browsers):
    """One request from every browser at the same moment. Returns the answers."""
    gate = threading.Barrier(len(browsers))

    def one(c):
        gate.wait(60)
        return send(c)

    with ThreadPoolExecutor(len(browsers)) as pool:
        return list(pool.map(one, browsers))


def _check_burst(answers, wrong=401):
    codes = [r.status_code for r in answers]
    assert codes.count(wrong) <= 10, f"{codes.count(wrong)} of {len(codes)} tries were checked"
    assert codes.count(wrong) + codes.count(429) == len(codes), sorted(set(codes))


def _slow(result):
    """Stands in for a check that takes a moment."""
    def check(*_args, **_kw):
        time.sleep(0.05)
        if isinstance(result, Exception):
            raise result
        return result
    return check


def _member_session(name):
    c = _fresh()
    assert _login(c, name).status_code == 200
    return c


# ---------------------------------------------------------------- 30 at once
def test_wrong_passwords_at_once(authed, member):
    _fresh()
    _check_burst(_together(lambda c: _login(c, member, "not the password"), [_browser() for _ in range(N)]))
    assert _login(_browser(), member).status_code == 429                       # then even the right one waits


def test_wrong_setup_codes_at_once(authed, monkeypatch):
    _fresh()
    monkeypatch.setattr(auth_router, "ensure_setup", lambda session: True)     # as if nobody had claimed the app
    monkeypatch.setattr(auth_router, "claim", _slow(False))
    body = {"code": "AAAA-AAAA-AAAA-AAAA", "password": NEW, "password_repeat": NEW}
    _check_burst(_together(lambda c: c.post("/api/auth/setup", json=body), [_browser() for _ in range(N)]))


def test_wrong_codes_at_once(authed, tfa):
    name, _, _ = tfa
    _fresh()
    waiting = [_browser(**{signin.STEP_COOKIE: signin.SECOND_STEPS.begin(name)}) for _ in range(N)]
    _check_burst(_together(lambda c: c.post("/api/auth/login/code", json={"code": WRONG_CODE}), waiting))


@pytest.mark.parametrize("body", [{"password": "not the password", "code": WRONG_CODE}, {"password": PW, "code": WRONG_CODE}])
def test_wrong_answers_for_the_second_step_page_at_once(authed, tfa, body):
    name, _, codes = tfa
    c = _fresh()
    assert _login(c, name, code=codes[0]).status_code == 200
    _check_burst(_together(lambda b: b.post("/api/auth/2fa/disable", json=body), [_browser(c) for _ in range(N)]))
    assert signin.totp_enabled(next(auth_router.get_session()), name)


def test_wrong_current_passwords_at_once(authed, member):
    c = _member_session(member)
    body = {"current_password": "not the password", "new_password": NEW}
    _check_burst(_together(lambda b: b.post("/api/auth/me/password", json=body), [_browser(c) for _ in range(N)]))


def test_wrong_codes_for_a_password_change_at_once(authed, tfa):
    name, _, codes = tfa
    c = _fresh()
    assert _login(c, name, code=codes[0]).status_code == 200
    body = {"current_password": PW, "new_password": NEW, "code": WRONG_CODE}
    _check_burst(_together(lambda b: b.post("/api/auth/me/password", json=body), [_browser(c) for _ in range(N)]))


def test_wrong_current_passwords_of_the_administrator_at_once(authed):
    _fresh()
    body = {"current_password": "not the password", "new_password": NEW}
    try:
        _check_burst(_together(lambda b: b.post("/api/auth/change-password", json=body), [_browser(authed) for _ in range(N)]))
    finally:
        auth.reset_login_limits()


def test_wrong_answers_to_link_single_sign_on_at_once(admin):
    c, _, _, _ = admin
    auth.reset_login_limits()
    body = {"password": "not the password", "code": WRONG_CODE}
    _check_burst(_together(lambda b: b.post("/api/auth/sso-link", json=body), [_browser(c) for _ in range(N)]))


def test_wrong_single_sign_on_answers_at_once(authed, sso, monkeypatch):
    _fresh()
    monkeypatch.setattr(signin, "verify_answer", _slow(signin.SignInError("not right")))
    _check_burst(_together(lambda c: c.get("/api/auth/oidc/callback", params={"code": "x", "state": "made-up"}, follow_redirects=False),
                           [_browser() for _ in range(N)]), wrong=302)


def test_failed_single_sign_on_starts_at_once(authed, sso, monkeypatch):
    _fresh()
    monkeypatch.setattr(signin, "start", _slow(signin.SignInError("provider is away")))
    _check_burst(_together(lambda c: c.get("/api/auth/oidc/start", follow_redirects=False), [_browser() for _ in range(N)]), wrong=502)


# ---------------------------------------------------------------- no answer, no try used up
def test_a_refused_new_password_uses_no_try(authed, member):
    c = _member_session(member)
    for _ in range(12):
        assert c.post("/api/auth/me/password", json={"current_password": PW, "new_password": "short"}).status_code == 400
    assert c.post("/api/auth/me/password", json={"current_password": PW, "new_password": NEW}).status_code == 200


def test_a_refused_new_password_of_the_administrator_uses_no_try(admin):
    c, password, _, _ = admin
    signin.disable_totp(next(auth_router.get_session()), ADMIN)
    auth.reset_login_limits()
    for _ in range(12):
        assert c.post("/api/auth/change-password", json={"current_password": password, "new_password": "short"}).status_code == 400


def test_a_refused_first_password_or_a_busy_one_uses_no_try(authed, monkeypatch):
    c = _fresh()
    monkeypatch.setattr(auth_router, "ensure_setup", lambda session: True)
    body = {"code": "AAAA-AAAA-AAAA-AAAA", "password": NEW, "password_repeat": NEW}
    for error, status in ((auth.ClaimError("too short"), 400), (auth.SetupBusyError("busy"), 409)):
        monkeypatch.setattr(auth_router, "claim", _slow(error))
        for _ in range(12):
            assert c.post("/api/auth/setup", json=body).status_code == status


def test_no_room_for_another_second_step_uses_no_try(authed, tfa, monkeypatch):
    name, _, _ = tfa
    _fresh()

    def full(user):
        raise PendingFullError("too many sign-ins are waiting")

    with monkeypatch.context() as m:
        m.setattr(signin.SECOND_STEPS, "begin", full)
        for _ in range(12):
            assert _login(_browser(), name).status_code == 503
    assert _login(_browser(), name).json()["totp_required"] is True


def test_a_busy_code_check_uses_no_try(authed, tfa, monkeypatch):
    name, _, codes = tfa
    _fresh()
    c = _browser(**{signin.STEP_COOKIE: signin.SECOND_STEPS.begin(name)})

    def busy(token, check):
        raise StepBusyError("busy")

    with monkeypatch.context() as m:
        m.setattr(signin.SECOND_STEPS, "check", busy)
        for _ in range(12):
            assert c.post("/api/auth/login/code", json={"code": codes[0]}).status_code == 409
    assert c.post("/api/auth/login/code", json={"code": codes[0]}).status_code == 200


def test_single_sign_on_starts_that_work_use_no_try(authed, sso):
    c = _fresh()
    for _ in range(12):
        assert c.get("/api/auth/oidc/start", follow_redirects=False).status_code == 302


def test_link_starts_that_work_or_break_use_no_single_sign_on_try(admin, monkeypatch):
    c, password, _, _ = admin
    auth.reset_login_limits()
    monkeypatch.setattr(signin, "check_code", lambda *_args, **_kw: "code")
    broken = _browser(c)
    body = {"password": password, "code": WRONG_CODE}
    for _ in range(12):
        assert c.post("/api/auth/sso-link", json=body).status_code == 200
    with monkeypatch.context() as m:
        m.setattr(signin, "start_link", _slow(RuntimeError("storage fault")))
        for _ in range(12):
            assert broken.post("/api/auth/sso-link", json=body).status_code == 500
    assert c.post("/api/auth/sso-link", json=body).status_code == 200


def test_a_wrong_password_for_the_link_does_not_count_against_single_sign_on(admin):
    c, _, _, _ = admin
    auth.reset_login_limits()
    for _ in range(10):
        assert c.post("/api/auth/sso-link", json={"password": "not the password", "code": WRONG_CODE}).status_code == 401
    assert c.post("/api/auth/sso-link", json={"password": "not the password", "code": WRONG_CODE}).status_code == 429
    assert _browser().get("/api/auth/oidc/start", follow_redirects=False).status_code == 302


def test_a_blocked_single_sign_on_does_not_use_up_password_tries(admin):
    c, _, _, _ = admin
    auth.reset_login_limits()
    for _ in range(10):
        c.get("/api/auth/oidc/callback", params={"code": "x", "state": "made-up"}, follow_redirects=False)
    for _ in range(12):
        assert c.post("/api/auth/sso-link", json={"password": "not the password", "code": WRONG_CODE}).status_code == 429
    assert _login(_browser(), ADMIN, "not the password").status_code == 401


def test_a_fault_during_the_check_uses_no_try(authed, sso, tfa, monkeypatch):
    name, _, codes = tfa
    c = _fresh()
    assert _login(c, name, code=codes[0]).status_code == 200
    fault = _slow(RuntimeError("storage fault"))
    waiting = _browser(**{signin.STEP_COOKIE: signin.SECOND_STEPS.begin(name)})
    calls = [
        ("authenticate", auth_router, lambda: _login(_browser(), name)),
        ("check_code", signin, lambda: waiting.post("/api/auth/login/code", json={"code": codes[1]})),
        ("verify_password", auth_router, lambda: _browser(c).post("/api/auth/2fa/disable", json={"password": PW, "code": codes[1]})),
        ("verify_password", auth_router, lambda: _browser(c).post("/api/auth/me/password", json={"current_password": PW, "new_password": NEW})),
        ("verify_answer", signin, lambda: _browser().get("/api/auth/oidc/callback", params={"code": "x", "state": "y"}, follow_redirects=False)),
        ("start", signin, lambda: _browser().get("/api/auth/oidc/start", follow_redirects=False)),
    ]
    for what, module, send in calls:
        with monkeypatch.context() as m:
            m.setattr(module, what, fault)
            assert [send().status_code for _ in range(12)] == [500] * 12, what
    assert waiting.post("/api/auth/login/code", json={"code": codes[1]}).status_code == 200
    assert _browser().get("/api/auth/oidc/start", follow_redirects=False).status_code == 302


# ---------------------------------------------------------------- the proxy's sign-in header (S-PROXY-1)
def test_a_sign_in_header_that_comes_twice_names_nobody(authed, member, monkeypatch):
    """A proxy that adds its own line keeps the visitor's: the first one would be the visitor's choice."""
    monkeypatch.setattr(auth, "PROXY_HEADER", "Remote-User")
    monkeypatch.setattr(auth, "PROXIES", Proxies.parse("192.168.1.50")[0])
    via = [("X-Forwarded-For", "203.0.113.7")]
    c = _fresh()
    assert c.get("/api/auth/me", headers=via + [("Remote-User", member)]).status_code == 200
    assert c.get("/api/auth/me", headers=via + [("Remote-User", ADMIN), ("Remote-User", member)]).status_code == 401
