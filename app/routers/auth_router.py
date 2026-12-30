"""Sign-in, first login, sign-out, the second step and single sign-on (AoN Sign-In Spec 2.2; see app/auth.py and app/signin.py)."""
import logging
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from sqlmodel import Session, select

from app import signin
from app.aon_signin import OIDC_STATE_TTL, Attempt, sso_needs_second_step, SECOND_STEP_TTL, OIDCError, PendingFullError, StepBusyError, StepEndedError, session_cookie

from app.db import get_session
from app.settings_store import get_setting, set_setting
from app.auth import (
    admin_name, authenticate, check_write, claim, ensure_setup, ensure_extension_api_key, is_configured, is_local, login_key,
    new_session, session_username, session_via, end_session, end_user_sessions, sign_out_everyone, set_session_cookie, clear_session_cookie,
    hash_password, verify_password, password_problem, client_ip as _client_ip, is_https,
    ClaimError, SetupBusyError, given_back_on_error, LIMITER, LIMIT_WAIT_SECONDS, SSO_LIMIT_NAME, SESSION_COOKIE,
)
from app.models import AppUser

router = APIRouter(prefix="/api/auth", tags=["auth"])
log = logging.getLogger("modelhub.auth")


def _too_many() -> HTTPException:
    return HTTPException(429, "Too many tries. Wait 15 minutes and try again.", headers={"Retry-After": str(LIMIT_WAIT_SECONDS)})


def _count_try(key: str) -> Attempt:
    """Count a try before its check, in one step with the limit, so tries that arrive together cannot all pass (S-RATE-5).
    A wrong answer leaves it counted, LIMITER.success clears it, and a request that ends without an answer gives it back."""
    attempt = LIMITER.attempt(key)
    if attempt is None:
        raise _too_many()
    return attempt


def _same_site(request: Request) -> None:
    """Sign-in and setup are public paths, so the gate does not check them: refuse a cross-site post here (S-CSRF-4, 1, 6, 2)."""
    if not check_write(request):
        raise HTTPException(403, "Cross-site request refused")


@router.get("/status")
def status(request: Request, session: Session = Depends(get_session)):
    unclaimed = ensure_setup(session)
    out = {"configured": not unclaimed, "sso": signin.oidc_enabled(session), "sso_name": (get_setting(session, "oidc_name", "") or "Single sign-on")[:40]}
    if unclaimed:
        out.update({"username": admin_name(session), "local": is_local(request)})    # the setup screen shows the name and says where to come from
    return out


@router.post("/setup")
def setup(payload: dict, request: Request, response: Response, session: Session = Depends(get_session)):
    """First login only: sets the administrator's password. Needs the setup code from the container log and a request from
    the local network (S-SETUP-2..9, S-NET-4). The administrator's name comes from AUTH_USERNAME and is not chosen here."""
    _same_site(request)
    if not ensure_setup(session):
        raise HTTPException(409, "Already configured")
    name = admin_name(session)
    client = _client_ip(request)
    if not is_local(request):
        signin.audit(session, name, f"First-login setup refused: {client} is not on the local network")
        raise HTTPException(403, "Set the first password from your home network: open Model Hub by its LAN address, not through a tunnel or proxy.")
    code, password, repeat = payload.get("code"), payload.get("password"), payload.get("password_repeat")
    if not all(isinstance(x, str) for x in (code, password, repeat)):
        raise HTTPException(400, "Setup code, password and the repeated password must be text")
    key = login_key(request, name)
    attempt = _count_try(key)
    try:
        with given_back_on_error(attempt):
            claimed = claim(session, code, password, repeat)
    except ClaimError as e:
        raise HTTPException(400, str(e))
    except SetupBusyError:
        raise HTTPException(409, "Another first-login is running. Try again in a moment.")
    if not claimed:
        signin.audit(session, name, f"Wrong first-login setup code from {client}")
        raise HTTPException(401, "That setup code is not right. Copy the newest one from the container log.")
    LIMITER.success(key)
    ensure_extension_api_key(session)
    set_session_cookie(request, response, new_session(session, name))
    signin.audit(session, name, f"First password set from {client}")
    return {"status": "ok"}


def _start_session(request: Request, response, username: str, session: Session, via: str = "password") -> str:
    token = new_session(session, username, via)
    set_session_cookie(request, response, token)
    return token


@router.post("/login")
def login(payload: dict, request: Request, response: Response, session: Session = Depends(get_session)):
    _same_site(request)
    ensure_setup(session)
    client = _client_ip(request)
    username = payload.get("username") or ""
    password = payload.get("password") or ""
    if not isinstance(username, str) or not isinstance(password, str):
        raise HTTPException(400, "Username and password must be text")
    key = login_key(request, username)
    attempt = _count_try(key)
    with given_back_on_error(attempt):
        proved = authenticate(session, username, password) is not None
        if not proved:
            member = session.exec(select(AppUser).where(AppUser.username == username)).first() if username else None
            if not (member and (member.source or "local") == "local") and username != admin_name(session):
                try:
                    proved = signin.ldap_authenticate(session, username, password) is not None     # a directory may know this person
                except signin.SignInError as e:
                    signin.audit(session, username, f"LDAP sign-in problem: {e}")
        second_step = proved and signin.totp_enabled(session, username)
    if not proved:
        signin.audit(session, username or "unknown", f"Failed sign-in as {signin._clean(username)} from {client}")
        raise HTTPException(401, "Invalid username or password")
    if second_step:
        # S-2FA-5: a right password makes no session yet. The sign-in waits (5 minutes) for a code, sent to /login/code;
        # an older client may send it with the password in this request. The right password stays counted, and only a
        # right code clears the counter: clearing it here would give anyone who knows the password 5 code guesses per
        # pending step and as many pending steps as they like.
        try:
            with given_back_on_error(attempt):
                token = signin.SECOND_STEPS.begin(username)
        except PendingFullError:
            raise HTTPException(503, "Too many sign-ins are waiting. Try again in a few minutes.")
        code = payload.get("code")
        if isinstance(code, str) and code.strip():
            return _second_step(request, session, token, code)
        out = JSONResponse(status_code=401, content={"detail": "Enter the code from your authenticator app (or a backup code)", "totp_required": True})
        _set_step_cookie(request, out, token)
        return out
    LIMITER.success(key)
    _start_session(request, response, username, session)
    signin.audit(session, username, f"Signed in from {client}")
    return {"status": "ok"}


_SSO_STEPS: dict = {}      # pending second steps that began at the provider (a hand-bound sign-in), by token: their session is an SSO session


def _set_step_cookie(request: Request, response, token: str) -> None:
    response.set_cookie(**session_cookie(signin.STEP_COOKIE, token, is_https(request), SECOND_STEP_TTL))


def _clear_cookie(request: Request, response, name: str) -> None:
    response.set_cookie(**session_cookie(name, "", is_https(request), 0))


def _second_step(request: Request, session: Session, token: str, code) -> JSONResponse:
    """Check a code for a pending second step (S-2FA-5). A right code ends the step and makes the session; a wrong one
    counts toward the limiter, and after 5 the password is needed again."""
    client = _client_ip(request)
    username = signin.SECOND_STEPS.peek(token)
    if not username:
        out = JSONResponse(status_code=401, content={"detail": "That sign-in has ended. Enter your password again.", "step_ended": True})
        _clear_cookie(request, out, signin.STEP_COOKIE)
        return out
    key = login_key(request, username)
    attempt = _count_try(key)
    used = {}

    def check(user: str) -> bool:
        used["kind"] = signin.check_code(session, user, code) if isinstance(code, str) else None
        return used["kind"] is not None

    try:
        with given_back_on_error(attempt):                 # also for a busy step and one that has ended
            _, ok = signin.SECOND_STEPS.check(token, check)
    except StepBusyError:
        raise HTTPException(409, "That code is being checked. Try again in a moment.")
    except StepEndedError:
        ok = None
    if not ok:
        if ok is False:
            signin.audit(session, username, f"Wrong second-step code for {signin._clean(username)} from {client}")
        if signin.SECOND_STEPS.peek(token) is None:
            out = JSONResponse(status_code=401, content={"detail": "Too many wrong codes, or the sign-in took too long. Enter your password again.", "step_ended": True})
            _clear_cookie(request, out, signin.STEP_COOKIE)
            return out
        out = JSONResponse(status_code=401, content={"detail": "That code is not right", "totp_required": True})
        _set_step_cookie(request, out, token)
        return out
    LIMITER.success(key)
    out = JSONResponse({"status": "ok"})
    _clear_cookie(request, out, signin.STEP_COOKIE)
    _start_session(request, out, username, session, via="sso" if _SSO_STEPS.pop(token, None) else "password")
    if used.get("kind") != "code":
        signin.audit(session, username, f"Used a {used.get('kind')} to sign in")       # S-2FA-7 (never the code itself)
    signin.audit(session, username, f"Signed in from {client} (second step: {used.get('kind')})")
    return out


@router.post("/login/code")
def login_code(payload: dict, request: Request, session: Session = Depends(get_session)):
    """The second step of a sign-in that is waiting for one (its token is in the modelhub_2fa cookie)."""
    _same_site(request)
    return _second_step(request, session, request.cookies.get(signin.STEP_COOKIE, ""), payload.get("code"))


SSO_REFUSED = {"provider": "The provider turned the sign-in down", "state": "That sign-in took too long or was not started here. Try again",
               "binding": "That sign-in was started in another browser. Try again here"}


@router.get("/oidc/start")
def oidc_start(request: Request, session: Session = Depends(get_session)):
    """Send the browser to the single sign-on provider, with a cookie that ties the answer to this browser (S-OIDC-1 to 3)."""
    if not signin.oidc_enabled(session):
        raise HTTPException(404, "Single sign-on is not set up")
    attempt = _count_try(login_key(request, SSO_LIMIT_NAME))
    try:
        begun = signin.start(session)
    except (signin.SignInError, OIDCError) as e:                                  # stays counted (S-OIDC-10)
        why = f"refused ({e.kind})" if isinstance(e, OIDCError) else str(e)
        signin.audit(session, "unknown", f"Single sign-on could not start for {_client_ip(request)}: {why}")
        raise HTTPException(502, "Single sign-on is not available right now" if isinstance(e, OIDCError) else str(e))
    except Exception:
        attempt.give_back()
        raise
    attempt.give_back()                                                           # a start that works is no failed try
    response = RedirectResponse(begun.url, status_code=302)
    response.set_cookie(**session_cookie(signin.OIDC_COOKIE, begun.binding, is_https(request), OIDC_STATE_TTL))
    return response


def _sso_failed(request: Request, session: Session, e: Exception) -> RedirectResponse:
    if isinstance(e, OIDCError):                       # the kind only: never the code, state, nonce or a token (S-LOG-1)
        shown, logged = SSO_REFUSED.get(e.kind, "Single sign-on failed. Try again"), f"refused ({e.kind})"
    else:
        shown = logged = str(e)
    signin.audit(session, "unknown", f"Failed single sign-on from {_client_ip(request)}: {logged}")
    response = RedirectResponse("/?sso_error=" + quote(shown[:200]), status_code=302)
    _clear_cookie(request, response, signin.OIDC_COOKIE)
    return response


def _remember_sso_step(token: str) -> None:
    for old in [k for k in _SSO_STEPS if signin.SECOND_STEPS.peek(k) is None]:       # steps that ended or ran out
        _SSO_STEPS.pop(old, None)
    _SSO_STEPS[token] = True


@router.get("/oidc/callback")
def oidc_callback(request: Request, session: Session = Depends(get_session)):
    """The provider's answer (S-OIDC-4 to S-OIDC-10). A link round-trip (the administrator's hand bind) binds a key and makes
    no session. A sign-in of the hand-bound administrator waits for the app's own second step unless the provider's is trusted
    (`oidc_provider_2fa`); every other sign-in skips it: the provider does its own."""
    client_ip = _client_ip(request)
    key = login_key(request, SSO_LIMIT_NAME)
    attempt = _count_try(key)
    try:
        answer = signin.verify_answer(session, dict(request.query_params), request.cookies.get(signin.OIDC_COOKIE, ""))
        if answer.link:
            return _finish_link(request, session, key, answer)
        who = signin.sign_in_account(session, answer)
        if who.hand_bound and sso_needs_second_step(True, signin.provider_two_factor(session)):
            if not signin.totp_enabled(session, who.username):
                raise signin.SignInError("Two-step sign-in is off for this account. Remove the single sign-on link in Settings, or turn two-step sign-in on")
    except (signin.SignInError, OIDCError) as e:                                  # stays counted (S-OIDC-10)
        return _sso_failed(request, session, e)
    except Exception:
        attempt.give_back()
        raise
    LIMITER.success(key)
    if who.hand_bound and sso_needs_second_step(True, signin.provider_two_factor(session)):
        # S-OIDC-8: no session yet. A pending second step, counted like the password step (client address and user name).
        counted = LIMITER.attempt(login_key(request, who.username))
        if counted is None:
            return _sso_failed(request, session, signin.SignInError("Too many tries. Wait 15 minutes and try again"))
        try:
            with given_back_on_error(counted):
                token = signin.SECOND_STEPS.begin(who.username)
        except PendingFullError:
            return _sso_failed(request, session, signin.SignInError("Too many sign-ins are waiting. Try again in a few minutes"))
        _remember_sso_step(token)
        response = RedirectResponse("/?sso_step=1", status_code=302)
        _clear_cookie(request, response, signin.OIDC_COOKIE)
        _set_step_cookie(request, response, token)
        signin.audit(session, who.username, f"Single sign-on from {client_ip} waits for the second step")
        return response
    response = RedirectResponse("/", status_code=302)
    _clear_cookie(request, response, signin.OIDC_COOKIE)
    _start_session(request, response, who.username, session, via="sso")
    signin.audit(session, who.username, f"Signed in with single sign-on from {client_ip}")
    return response


def _finish_link(request: Request, session: Session, key: str, answer) -> RedirectResponse:
    """The callback of a link round-trip (S-OIDC-8): the key binds only if the browser's session is a password session of the
    account the round-trip was started for. No session is made or changed."""
    token = request.cookies.get(SESSION_COOKIE)
    named = session_username(session, token)
    if not named or named != answer.link or session_via(session, token) != "password":
        raise signin.SignInError("Sign in with your password in this browser, then link single sign-on again")
    signin.bind_admin_key(session, named, answer.key)
    LIMITER.success(key)
    response = RedirectResponse("/?sso_linked=1", status_code=302)
    _clear_cookie(request, response, signin.OIDC_COOKIE)
    return response


def _admin_password_session(request: Request, session: Session) -> str:
    """The administrator's name, if this request is the administrator's own password session (S-OIDC-8: not an SSO session, not
    a proxy header, not a token)."""
    user = getattr(request.state, "user", None) or {}
    if user.get("role") != "admin" or user.get("via") != "session":
        raise HTTPException(403, "Only the administrator can link single sign-on, from a session a password sign-in made")
    if session_via(session, request.cookies.get(SESSION_COOKIE)) != "password":
        raise HTTPException(403, "Sign out and sign in again with your password to link single sign-on")
    return user["username"]


@router.post("/sso-link")
def sso_link_begin(payload: dict, request: Request, session: Session = Depends(get_session)):
    """The administrator binds a single sign-on identity to their own account, by hand (S-OIDC-8): the password and a current
    code from the authenticator app (a backup code is not enough), then a round-trip at the provider."""
    name = _admin_password_session(request, session)
    if not signin.oidc_enabled(session):
        raise HTTPException(404, "Single sign-on is not set up")
    if not signin.totp_enabled(session, name):
        raise HTTPException(409, "Turn on two-step sign-in first, then link single sign-on")
    if signin.admin_link_state(session):
        raise HTTPException(409, "This account is already linked to single sign-on. Remove the link first")
    password, code = payload.get("password", ""), payload.get("code", "")
    if not isinstance(password, str) or not isinstance(code, str):
        raise HTTPException(400, "Password and code must be text")
    key = login_key(request, name)
    attempt = _count_try(key)
    with given_back_on_error(attempt):
        start_attempt = _count_try(login_key(request, SSO_LIMIT_NAME))      # too many there: the first one is given back
        with given_back_on_error(start_attempt):
            ok = verify_password(password, get_setting(session, "auth_password_hash") or "") and signin.check_code(session, name, code, only_code=True) == "code"
    if not ok:
        start_attempt.give_back()
        signin.audit(session, name, f"Wrong password or code to link single sign-on from {_client_ip(request)}")
        raise HTTPException(401, "The password or the code from your authenticator app is not right (a backup code does not work here)")
    LIMITER.success(key)
    try:
        begun = signin.start_link(session, name)
    except (signin.SignInError, OIDCError) as e:                                  # stays counted (S-OIDC-10)
        signin.audit(session, name, f"Single sign-on link could not start: {'refused (' + e.kind + ')' if isinstance(e, OIDCError) else e}")
        raise HTTPException(502, "Single sign-on is not available right now" if isinstance(e, OIDCError) else str(e))
    except Exception:
        start_attempt.give_back()
        raise
    start_attempt.give_back()
    out = JSONResponse({"url": begun.url})
    out.set_cookie(**session_cookie(signin.OIDC_COOKIE, begun.binding, is_https(request), OIDC_STATE_TTL))
    signin.audit(session, name, "Started linking single sign-on")
    return out


@router.post("/sso-link/remove")
def sso_link_remove(payload: dict, request: Request, session: Session = Depends(get_session)):
    """Take the hand-bound key away: by hand too, with the password and a current code or a backup code (S-OIDC-8)."""
    name = _admin_password_session(request, session)
    if not signin.admin_link_state(session):
        raise HTTPException(409, "This account is not linked to single sign-on")
    _prove(request, session, name, payload)
    signin.unbind_admin_key(session, name)
    return {"status": "ok"}


@router.get("/me")
def me(request: Request, session: Session = Depends(get_session)):
    """Who is signed in and what they may do (the page uses this to hide what is not theirs)."""
    user = getattr(request.state, "user", None) or {}
    named = user.get("username") or ""
    row = session.exec(select(AppUser).where(AppUser.username == named)).first() if named else None
    totp = signin.totp_enabled(session, named) if named else False
    return {"username": user.get("username"), "role": user.get("role"), "group": user.get("group"), "deny": user.get("deny") or [], "totp": totp,
            "source": (row.source or "local") if row else "local", "can_two_step": signin.can_two_step(session, named),
            "sso_available": signin.oidc_enabled(session) and (user.get("role") == "admin"),
            "sso_linked": bool(user.get("role") == "admin" and signin.admin_link_state(session)),
            "backup_codes_left": signin.backup_codes_left(session, named) if totp else 0, "backup_codes_old": signin.backup_codes_old(session, named) if totp else False}


def _own_name(request: Request) -> str:
    user = getattr(request.state, "user", None) or {}
    name = user.get("username") or ""
    if not name or name.startswith("token:") or name == "extension":
        raise HTTPException(400, "Sign in with your account to do that")
    return name


@router.post("/2fa/begin")
def two_step_begin(request: Request, session: Session = Depends(get_session)):
    """Start adding an authenticator app: a secret (and the otpauth:// address behind a QR code) to put in the app."""
    try:
        begun = signin.begin_enrolment(session, _own_name(request))
    except signin.SignInError as e:
        raise HTTPException(409, str(e))
    try:
        import segno
        # omitsize gives the picture a viewBox: without one the page cuts the code off when it sets the size
        begun["qr"] = segno.make(begun["uri"], error="m").svg_inline(border=2, dark="#000", light="#fff", omitsize=True)
    except Exception:
        begun["qr"] = None                          # the secret can still be typed into the app
    return begun


@router.post("/2fa/enable")
def two_step_enable(payload: dict, request: Request, session: Session = Depends(get_session)):
    """Prove the app works with its first code: two-step sign-in is then on, and the single-use backup codes are shown (once)."""
    name = _own_name(request)
    try:
        codes = signin.confirm_enrolment(session, name, str(payload.get("code") or ""))
    except signin.SignInError as e:
        raise HTTPException(400, str(e))
    signin.audit(session, name, "Two-step sign-in switched on")
    return {"backup_codes": codes}


def _prove(request: Request, session: Session, name: str, payload: dict) -> str:
    """S-2FA-3: the account's password (the directory's password for an LDAP login) and a current code or a backup code,
    so a left-open browser cannot change the second step. Wrong tries count toward the sign-in limiter. Returns the kind
    of code used."""
    password, code = payload.get("password", ""), payload.get("code", "")
    if not isinstance(password, str) or not isinstance(code, str):
        raise HTTPException(400, "Password and code must be text")
    key = login_key(request, name)
    attempt = _count_try(key)
    with given_back_on_error(attempt):                     # also for a login that has no password here
        source = signin.source_of(session, name)
        if source == "admin":
            ok = verify_password(password, get_setting(session, "auth_password_hash") or "")
        elif source == "local":
            row = session.exec(select(AppUser).where(AppUser.username == name)).first()
            ok = bool(row and verify_password(password, row.password_hash))
        elif source == "ldap":
            ok = signin.ldap_password_ok(session, name, password)
        else:
            raise HTTPException(400, "This login has no password here. Ask the administrator to reset its two-step sign-in.")
        kind = signin.check_code(session, name, code) if ok else None
    if not kind:
        signin.audit(session, name, f"Wrong password or code to change two-step sign-in from {_client_ip(request)}")
        raise HTTPException(401, "The password or the code is not right")
    LIMITER.success(key)
    if kind != "code":
        signin.audit(session, name, f"Used a {kind} to change two-step sign-in")
    return kind


@router.post("/2fa/disable")
def two_step_disable(payload: dict, request: Request, session: Session = Depends(get_session)):
    """Switch it off (S-2FA-3): the password and a current code or a backup code."""
    name = _own_name(request)
    if signin.source_of(session, name) == "admin" and signin.admin_link_state(session):
        raise HTTPException(409, "Remove the single sign-on link first: the link needs two-step sign-in.")      # S-2FA-3
    _prove(request, session, name, payload)
    signin.disable_totp(session, name)
    signin.audit(session, name, "Two-step sign-in switched off")
    return {"status": "ok"}


@router.post("/2fa/backup-codes")
def two_step_new_backup_codes(payload: dict, request: Request, session: Session = Depends(get_session)):
    """A new set of 10 backup codes replaces the old one (S-2FA-4); shown once. Needs the password and a code, like turning it off."""
    name = _own_name(request)
    if not signin.totp_enabled(session, name):
        raise HTTPException(409, "Two-step sign-in is not on")
    _prove(request, session, name, payload)
    codes = signin.new_backup_codes(session, name)
    signin.audit(session, name, "New set of backup codes made")
    return {"backup_codes": codes}


def _check_change(request: Request, session: Session, name: str, stored_hash: str, payload: dict):
    """The current password, and the code while the second step is on, for a password change. The two are one try (S-RATE-5):
    a wrong password (raises 401) or a missing or wrong code leaves it counted, and a right answer gives it back, whatever
    happens to the new password. Returns the 401 answer to send when a code is needed, or None."""
    attempt = _count_try(login_key(request, name))
    with given_back_on_error(attempt):
        right = bool(stored_hash) and verify_password(payload.get("current_password") or "", stored_hash)
        needed = _need_code(request, session, name, payload) if right else None
    if not right:
        signin.audit(session, name, f"Wrong current password to change the password from {_client_ip(request)}")
        raise HTTPException(401, "Current password is incorrect")
    if needed is None:
        attempt.give_back()
    return needed


def _need_code(request: Request, session: Session, name: str, payload: dict):
    """S-2FA-8: a path that takes the password also takes a current code or a backup code while the second step is on, so a
    session cookie and the password are not enough to change the password. A missing or wrong code counts as a failed try
    (S-RATE-1): _check_change leaves the try counted. Returns the 401 answer to send (it says `code_required`, so the page asks for the code), or None."""
    if not signin.totp_enabled(session, name):
        return None
    code = payload.get("code")
    kind = signin.check_code(session, name, code) if isinstance(code, str) and code.strip() else None
    if kind:
        if kind != "code":
            signin.audit(session, name, f"Used a {kind} to change the password")
        return None
    signin.audit(session, name, f"Missing or wrong code to change the password from {_client_ip(request)}")
    return JSONResponse(status_code=401, content={"detail": "Enter a current code from your authenticator app, or a backup code", "code_required": True})


@router.post("/me/password")
def change_own_password(payload: dict, request: Request, response: Response, session: Session = Depends(get_session)):
    """A member's or viewer's own password (the administrator uses /change-password). With the second step on it also needs
    a current code or a backup code (`code`)."""
    user = getattr(request.state, "user", None) or {}
    if user.get("role") not in ("member", "viewer", "printer"):
        raise HTTPException(400, "The administrator changes their password with the Account section")
    row = session.exec(select(AppUser).where(AppUser.username == user["username"])).first()
    needed = _check_change(request, session, user["username"], row.password_hash if row else "", payload)
    if needed is not None:
        return needed
    new_password = payload.get("new_password") or ""
    why = password_problem(new_password)
    if why:
        raise HTTPException(400, why)
    row.password_hash = hash_password(new_password)
    session.add(row)
    session.commit()
    end_user_sessions(session, row.username, keep_token=request.cookies.get(SESSION_COOKIE))   # other sessions end; this one carries on (S-SESS-4)
    signin.audit(session, row.username, "Password changed")
    return {"status": "ok"}


@router.post("/logout")
def logout(request: Request, response: Response, session: Session = Depends(get_session)):
    user = getattr(request.state, "user", None) or {}
    if user.get("username"):
        signin.audit(session, user["username"], "Signed out")
    end_session(session, request.cookies.get(SESSION_COOKIE))
    clear_session_cookie(request, response)
    return {"status": "ok"}


@router.post("/logout-all")
def logout_all(request: Request, response: Response, session: Session = Depends(get_session)):
    """Administrator only: ends every signed-in session (a stolen or forgotten browser), then signs this one back in."""
    user = getattr(request.state, "user", None) or {}
    sign_out_everyone(session)
    signin.audit(session, user.get("username") or "admin", "Signed out every session")
    if user.get("username") and user.get("role") == "admin":
        _start_session(request, response, user["username"], session)
    return {"status": "ok"}


@router.post("/change-password")
def change_password(payload: dict, request: Request, response: Response, session: Session = Depends(get_session)):
    """The administrator's own password. With the second step on it also needs a current code or a backup code (`code`)."""
    if (getattr(request.state, "user", None) or {}).get("role") != "admin":
        raise HTTPException(403, "Only the administrator can do that.")
    name = admin_name(session)
    needed = _check_change(request, session, name, get_setting(session, "auth_password_hash") or "", payload)      # S-2FA-8
    if needed is not None:
        return needed
    new_password = payload.get("new_password") or ""
    why = password_problem(new_password)
    if why:
        raise HTTPException(400, why)
    set_setting(session, "auth_password_hash", hash_password(new_password))
    end_user_sessions(session, name, keep_token=request.cookies.get(SESSION_COOKIE))   # other sessions end; this one carries on (S-SESS-4)
    signin.audit(session, name, "Password changed")
    return {"status": "ok"}
