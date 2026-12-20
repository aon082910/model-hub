from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from sqlmodel import Session, select

from app import signin

from app.db import get_session
from app.settings_store import get_setting, set_setting
from app.auth import (
    admin_name, authenticate, check_write, claim, ensure_setup, ensure_extension_api_key, is_configured, is_local, login_key,
    new_session, end_session, end_user_sessions, sign_out_everyone, set_session_cookie, clear_session_cookie,
    hash_password, verify_password, password_problem, client_ip as _client_ip,
    ClaimError, SetupBusyError, LIMITER, LIMIT_WAIT_SECONDS, SSO_LIMIT_NAME, SESSION_COOKIE,
)
from app.models import AppUser

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _too_many() -> HTTPException:
    return HTTPException(429, "Too many tries. Wait 15 minutes and try again.", headers={"Retry-After": str(LIMIT_WAIT_SECONDS)})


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
    key = login_key(request, name)
    if LIMITER.blocked(key):
        raise _too_many()
    code, password, repeat = payload.get("code"), payload.get("password"), payload.get("password_repeat")
    if not all(isinstance(x, str) for x in (code, password, repeat)):
        raise HTTPException(400, "Setup code, password and the repeated password must be text")
    try:
        claimed = claim(session, code, password, repeat)
    except ClaimError as e:
        raise HTTPException(400, str(e))
    except SetupBusyError:
        raise HTTPException(409, "Another first-login is running. Try again in a moment.")
    if not claimed:
        LIMITER.fail(key)
        signin.audit(session, name, f"Wrong first-login setup code from {client}")
        raise HTTPException(401, "That setup code is not right. Copy the newest one from the container log.")
    LIMITER.success(key)
    ensure_extension_api_key(session)
    set_session_cookie(request, response, new_session(session, name))
    signin.audit(session, name, f"First password set from {client}")
    return {"status": "ok"}


def _start_session(request: Request, response, username: str, session: Session) -> str:
    token = new_session(session, username)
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
    if LIMITER.blocked(key):
        raise _too_many()
    proved = authenticate(session, username, password) is not None
    if not proved:
        member = session.exec(select(AppUser).where(AppUser.username == username)).first() if username else None
        if not (member and (member.source or "local") == "local") and username != admin_name(session):
            try:
                proved = signin.ldap_authenticate(session, username, password) is not None     # a directory may know this person
            except signin.SignInError as e:
                signin.audit(session, username, f"LDAP sign-in problem: {e}")
    if not proved:
        LIMITER.fail(key)
        signin.audit(session, username or "unknown", f"Failed sign-in as {signin._clean(username)} from {client}")
        raise HTTPException(401, "Invalid username or password")
    if signin.totp_enabled(session, username):
        code = payload.get("code")
        if not code:
            return JSONResponse(status_code=401, content={"detail": "Enter the code from your authenticator app (or a backup code)", "totp_required": True})
        if not isinstance(code, str) or not signin.check_second_step(session, username, code):
            LIMITER.fail(key)
            signin.audit(session, username, f"Wrong second-step code for {signin._clean(username)} from {client}")
            return JSONResponse(status_code=401, content={"detail": "That code is not right", "totp_required": True})
    LIMITER.success(key)
    _start_session(request, response, username, session)
    signin.audit(session, username, f"Signed in from {client}")
    return {"status": "ok"}


@router.get("/oidc/start")
def oidc_start(request: Request, session: Session = Depends(get_session)):
    """Send the browser to the single sign-on provider."""
    if not signin.oidc_enabled(session):
        raise HTTPException(404, "Single sign-on is not set up")
    if LIMITER.blocked(login_key(request, SSO_LIMIT_NAME)):
        raise _too_many()
    try:
        return RedirectResponse(signin.start(session, signin.redirect_uri(session, request)), status_code=302)
    except signin.SignInError as e:
        raise HTTPException(502, str(e))


@router.get("/oidc/callback")
def oidc_callback(request: Request, code: str = "", state: str = "", error: str = "", session: Session = Depends(get_session)):
    client_ip = _client_ip(request)
    key = login_key(request, SSO_LIMIT_NAME)
    if LIMITER.blocked(key):
        raise _too_many()
    try:
        if error:
            raise signin.SignInError("The provider turned the sign-in down")
        user = signin.finish(session, code, state, signin.redirect_uri(session, request))
    except signin.SignInError as e:
        LIMITER.fail(key)
        signin.audit(session, "unknown", f"Failed single sign-on from {client_ip}: {e}")
        from urllib.parse import quote
        return RedirectResponse("/?sso_error=" + quote(str(e)[:200]), status_code=302)
    LIMITER.success(key)
    response = RedirectResponse("/", status_code=302)
    _start_session(request, response, user.username, session)
    signin.audit(session, user.username, f"Signed in with single sign-on from {client_ip}")
    return response


@router.get("/me")
def me(request: Request, session: Session = Depends(get_session)):
    """Who is signed in and what they may do (the page uses this to hide what is not theirs)."""
    user = getattr(request.state, "user", None) or {}
    named = user.get("username") or ""
    row = session.exec(select(AppUser).where(AppUser.username == named)).first() if named else None
    return {"username": user.get("username"), "role": user.get("role"), "group": user.get("group"), "deny": user.get("deny") or [], "totp": signin.totp_enabled(session, named) if named else False,
            "source": (row.source or "local") if row else "local", "can_two_step": bool(named) and not named.startswith("token:") and named != "extension"}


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
        begun["qr"] = segno.make(begun["uri"], error="m").svg_inline(scale=5, border=2, dark="#000", light="#fff")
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


@router.post("/2fa/disable")
def two_step_disable(payload: dict, request: Request, session: Session = Depends(get_session)):
    """Switch it off. It needs the account's password and a current code (or a backup code), so a left-open browser cannot do it."""
    name = _own_name(request)
    user = getattr(request.state, "user", None) or {}
    password = payload.get("password") or ""
    if user.get("role") == "admin":
        ok = verify_password(password, get_setting(session, "auth_password_hash") or "")
    else:
        row = session.exec(select(AppUser).where(AppUser.username == name)).first()
        ok = bool(row and ((row.source or "local") != "local" or verify_password(password, row.password_hash)))
    if not ok or not signin.check_second_step(session, name, str(payload.get("code") or "")):
        raise HTTPException(401, "The password or the code is not right")
    signin.disable_totp(session, name)
    signin.audit(session, name, "Two-step sign-in switched off")
    return {"status": "ok"}


@router.post("/me/password")
def change_own_password(payload: dict, request: Request, response: Response, session: Session = Depends(get_session)):
    """A member's or viewer's own password (the administrator uses /change-password)."""
    user = getattr(request.state, "user", None) or {}
    if user.get("role") not in ("member", "viewer", "printer"):
        raise HTTPException(400, "The administrator changes their password with the Account section")
    row = session.exec(select(AppUser).where(AppUser.username == user["username"])).first()
    if not row or not verify_password(payload.get("current_password") or "", row.password_hash):
        raise HTTPException(401, "Current password is incorrect")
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
    """The administrator's own password."""
    if (getattr(request.state, "user", None) or {}).get("role") != "admin":
        raise HTTPException(403, "Only the administrator can do that.")
    stored_hash = get_setting(session, "auth_password_hash")
    if not stored_hash or not verify_password(payload.get("current_password") or "", stored_hash):
        raise HTTPException(401, "Current password is incorrect")
    new_password = payload.get("new_password") or ""
    why = password_problem(new_password)
    if why:
        raise HTTPException(400, why)
    set_setting(session, "auth_password_hash", hash_password(new_password))
    name = admin_name(session)
    end_user_sessions(session, name, keep_token=request.cookies.get(SESSION_COOKIE))   # other sessions end; this one carries on (S-SESS-4)
    signin.audit(session, name, "Password changed")
    return {"status": "ok"}
