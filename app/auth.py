"""Who may use Model Hub, on the AoN Sign-In Spec 2.2.0 (vendored module: app/aon_signin).

* **The administrator** is the first account. Its name is the setting `auth_username`, filled once from
  `AUTH_USERNAME` (default `aon0829`, S-ACCT-1); its password hash is the setting `auth_password_hash`.
  No password ships with the app (S-ACCT-2). Until the first password is set, the app prints a one-time setup
  code to its log (never to a page) and the first login needs that code **and** a local request: loopback or
  private LAN, with no forwarding header from an untrusted peer (S-SETUP-1..9, S-NET-4). cloudflared on the same
  host makes internet traffic come from 127.0.0.1 or 172.17.x, so a private address alone is never enough.
  `model-hub reset-password` (in the container) clears it again; the running server notices and logs a new code.
* **Other logins** (members, viewers, printer logins, and accounts proved by LDAP or single sign-on) are `AppUser` rows.
* **Passwords** are argon2id (S-PASS-1). Hashes from Model Hub 1.x (PBKDF2-SHA256, `salt_hex:digest_hex`) still verify
  and are replaced with argon2id at the next sign-in (S-PASS-2, S-PASS-3).
* **Browser sessions** are random tokens; the database keeps only their SHA-256 (`AuthSession`, S-SESS-1..5).
  Cookie writes pass the cross-site check (S-CSRF-4, 1, 6, 2) in that order. API tokens, the extension key and the
  slicer key are separate (S-TOK-1) and skip it (S-CSRF-3).
* **Client address**: forwarding headers count only from `TRUSTED_PROXIES` (S-NET-1..5). The old
  `TRUST_PROXY_HEADERS` switch is no longer read.
* **Proxy-header sign-in** (S-PROXY-1, 2): off by default. With `AUTH_PROXY_HEADER` (for example `Remote-User` from
  Authelia's forward auth) and `TRUSTED_PROXIES` both set, a request from a trusted proxy whose header names an existing
  account is signed in as that account. It never makes an account. Its writes pass the cross-site check like cookie writes.
* **`AUTH_PASSWORD`** from Model Hub 2.x (S-ACCT-5): while it is set, every start checks it against the administrator's
  stored hash. If they match, the password is cleared (the first-login claim opens and a setup code is logged); if not,
  the hash is kept. Either way the log says to remove the variable, and the claim refuses it as the new password.
* Second step, single sign-on and LDAP: `app/signin.py`.
"""
import hmac
import logging
import os
import re
import secrets
import sys
import threading
import time
from base64 import b64encode
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator, Optional

from fastapi import Request
from sqlmodel import Session, select

from app.aon_signin import (
    Attempt,
    SESSION_MAX_AGE,
    SSO_LIMIT_NAME,
    Limiter,
    Proxies,
    SetupBusyError,
    SetupCode,
    check_policy,
    hash_password as _argon2id,
    hash_token,
    limit_key,
    new_token,
    session_cookie,
    verify,
    verify_dummy,
)
from app.config import CONFIG_PATH
from app.settings_store import get_setting, set_setting

log = logging.getLogger("modelhub.auth")

SESSION_COOKIE = "modelhub_session"
SESSION_TTL_SECONDS = SESSION_MAX_AGE  # 30 days (S-SESS-4)
SECRET_KEY_PATH = CONFIG_PATH / "secret.key"   # signs time-limited download links (signed_links.py); not used for sessions
DEFAULT_ADMIN = "aon0829"

# Paths reachable with no session at all -- health checks, the login/setup API
# itself, static assets needed to render the login page, and the browser
# extension's own upload endpoint (which authenticates via API key instead).
PUBLIC_PATHS = {"/api/health", "/api/auth/login", "/api/auth/login/code", "/api/auth/setup", "/api/auth/status", "/manifest.webmanifest", "/sw.js", "/metrics"}
PUBLIC_PREFIXES = ("/assets/", "/share/", "/dl/", "/status/", "/wall/", "/quote/", "/hooks/", "/api/auth/oidc/")

# The extension API key is intentionally weaker than a full login session: it's
# stored in a browser extension, a lower-trust place than the server admin's own
# session cookie, so it must only ever unlock this one endpoint -- never settings,
# never account changes, never the rest of the library.
API_KEY_ALLOWED_PATHS = {"/api/library/import"}
# A slicer's "upload to OctoPrint / Moonraker" (Model Hub's virtual printer) sends an API token as X-Api-Key, on these paths only
VIRTUAL_PRINTER_PATHS = {"/api/version", "/api/files/local", "/server/info", "/printer/info", "/server/files/upload"}

# Settings never writable/readable through the generic /api/settings blob --
# they have their own dedicated, access-controlled endpoints instead. Without
# this, anyone holding only the (lower-trust) extension API key could read the
# password hash or overwrite it outright via a plain PUT to /api/settings.
RESERVED_SETTING_KEYS = {"auth_username", "auth_password_hash", "extension_api_key", "status_token", "wall_token", "shop_hook_token"}
# Secrets for single sign-on and shops: shown as dots once saved, never put in a backup
ACCESS_SECRETS = ("oidc_client_secret", "woo_key", "woo_secret", "shipstation_key", "shipstation_secret", "shop_hook_secret")


def _secret_key() -> bytes:
    if SECRET_KEY_PATH.exists():
        return SECRET_KEY_PATH.read_bytes()
    key = secrets.token_bytes(32)
    # create owner-only, and never overwrite a key another worker wrote a moment ago
    try:
        fd = os.open(SECRET_KEY_PATH, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return SECRET_KEY_PATH.read_bytes()
    with os.fdopen(fd, "wb") as fh:
        fh.write(key)
    return key


# ---------------------------------------------------------------- client address and proxies (S-NET-*)
def _parse_proxies(text: str) -> Proxies:
    proxies, bad = Proxies.parse(text)
    for entry in bad:
        log.warning("TRUSTED_PROXIES: ignored %r (not an IP address or CIDR)", entry)
    return proxies


PROXIES = _parse_proxies(os.environ.get("TRUSTED_PROXIES", ""))
CORS_ORIGINS = tuple(o.strip() for o in os.environ.get("CORS_ORIGINS", "").split(",") if o.strip())


def peer(request: Request) -> str:
    """The socket peer. uvicorn must run with --no-proxy-headers, or it rewrites this from X-Forwarded-For."""
    return request.client.host if request.client else ""


def client_ip(request: Request) -> str:
    """The caller's address for login limits and the sign-in record (S-NET-3)."""
    return PROXIES.client(peer(request), request.headers)[0] or "unknown"


def is_local(request: Request) -> bool:
    """Loopback, private or link-local, with no forwarding header from an untrusted peer (S-NET-4)."""
    return PROXIES.client(peer(request), request.headers)[1]


def is_https(request: Request) -> bool:
    """TLS on the connection, or X-Forwarded-Proto: https from a trusted proxy (S-SESS-2)."""
    return PROXIES.is_https(peer(request), request.headers, request.url.scheme == "https")


def check_write(request: Request) -> bool:
    """The cross-site check for a write made with the session cookie (S-CSRF-4, 1, 6, 2, in that order)."""
    return PROXIES.check_write(request.method, request.headers.get("host", ""), peer(request), request.headers, CORS_ORIGINS)


def warn_retired_settings() -> None:
    """Say so in the log when the template still sets variables this version no longer reads (AUTH_PASSWORD: see
    apply_env_password)."""
    if os.environ.get("AUTH_PROXY_HEADER", "").strip() and not os.environ.get("TRUSTED_PROXIES", "").strip():
        log.warning("AUTH_PROXY_HEADER is set but TRUSTED_PROXIES is empty, so proxy-header sign-in stays off (S-PROXY-1). "
                    "Put the address of the proxy that sends the header in TRUSTED_PROXIES.")
    if os.environ.get("TRUST_PROXY_HEADERS", "").lower() in ("1", "true", "yes"):
        log.warning("TRUST_PROXY_HEADERS is no longer read. Put your reverse proxy's address in TRUSTED_PROXIES "
                    "(for example 172.17.0.1 for a proxy or Cloudflare tunnel on the Docker bridge). Until then the proxy's "
                    "own address is used for login limits and every request through it counts as not local.")


# ---------------------------------------------------------------- passwords (S-PASS-*)
_LEGACY = re.compile(r"^((?:[0-9a-f]{2})+):([0-9a-f]{64})$")


def legacy_to_phc(stored: str) -> str:
    """Model Hub 1.x stored PBKDF2-SHA256, 200000 rounds, as `salt_hex:digest_hex`. Return it in the PHC form the
    module reads (`$pbkdf2-sha256$200000$<salt>$<key>`, S-PASS-2). Other text (argon2id, `!...` for LDAP and single
    sign-on accounts) is returned as is."""
    m = _LEGACY.match(stored or "")
    if not m:
        return stored or ""
    b64 = lambda h: b64encode(bytes.fromhex(h)).decode("ascii").rstrip("=")
    return f"$pbkdf2-sha256$200000${b64(m.group(1))}${b64(m.group(2))}"


def hash_password(password: str) -> str:
    """argon2id for every new password (S-PASS-1)."""
    return _argon2id(password)


def check_password(password: str, stored: str) -> tuple:
    """(ok, needs_rehash) for any stored format, Model Hub 1.x PBKDF2 included."""
    if not isinstance(password, str) or not stored:
        return False, False
    return verify(password, legacy_to_phc(stored))


def verify_password(password: str, stored: str) -> bool:
    """True only for the right password. Returns a bool, never the (ok, rehash) pair, so `if verify_password(...)` is safe."""
    return bool(check_password(password, stored)[0])


def password_problem(password) -> Optional[str]:
    """Why this cannot be a new password (S-PASS-4: 12 to 256 bytes, no other rules), or None."""
    if not isinstance(password, str):
        return "The password must be text"
    why = check_policy(password)
    return f"The password is not allowed: {why}" if why else None


# ---------------------------------------------------------------- the administrator account and its first login (S-ACCT-*, S-SETUP-*)
def admin_name(session: Session) -> str:
    return get_setting(session, "auth_username") or ""


def needs_claim(session: Session) -> bool:
    """True while the administrator has no password (S-SETUP-1). Read from the database every time (S-SETUP-7)."""
    return not get_setting(session, "auth_password_hash")


def is_configured(session: Session) -> bool:
    return not needs_claim(session)


def apply_env_password(session: Session) -> None:
    """S-ACCT-5. Model Hub 2.x made the administrator's first password from AUTH_PASSWORD, a plain-text variable in the
    container template. While it is still set: if the stored hash matches it, clear the password (the first-login claim
    opens and a setup code is logged) and end the administrator's sessions; if it does not match (the password was
    changed), keep the hash. Never make a hash from it."""
    value = os.environ.get("AUTH_PASSWORD") or ""
    if not value:
        return
    stored = get_setting(session, "auth_password_hash") or ""
    name = admin_name(session)
    if stored and verify_password(value, stored):
        with _claim_lock:
            if get_setting(session, "auth_password_hash") == stored:
                set_setting(session, "auth_password_hash", "")
        ended = end_user_sessions(session, name) if name else 0
        log.warning("AUTH_PASSWORD matches the password of the administrator %s, so that password is cleared (%d session(s) "
                    "ended). Remove AUTH_PASSWORD from the container template, then set a new password with the setup code "
                    "printed below. Until it is removed, the same value is refused as the new password.", name, ended)
    else:
        log.warning("AUTH_PASSWORD is set but no longer used: the administrator's password was changed, so it is kept. "
                    "Remove AUTH_PASSWORD from the container template: it keeps a password in plain text.")


def seed_admin(session: Session) -> None:
    """Name the first account once, from AUTH_USERNAME (default aon0829). A name already stored is never changed."""
    wanted = (os.environ.get("AUTH_USERNAME") or "").strip() or DEFAULT_ADMIN
    stored = admin_name(session)
    if not stored:
        set_setting(session, "auth_username", wanted)
    elif os.environ.get("AUTH_USERNAME") and stored != wanted:
        log.warning("AUTH_USERNAME is %r but the administrator account is already called %r; the stored name is kept.", wanted, stored)


def announce_setup_code(code: str) -> None:
    """Write a new setup code to the container log (S-SETUP-3). Not through `logging`: Model Hub keeps its log lines in
    memory to show in Settings, and the code must never reach a page. Looked up at call time so tests can capture it (S-SETUP-8)."""
    line = "=" * 64
    when = datetime.now(timezone.utc).isoformat(timespec="seconds")
    print(f"{line}\n{when} Model Hub first-login setup code: {code}\n"
          "Open Model Hub from your home network (not through a tunnel or proxy) and enter it to set the\n"
          f"administrator's password. A new code is printed after 5 wrong tries or a restart.\n{line}",
          file=sys.__stderr__, flush=True)


SETUP = SetupCode(lambda code: announce_setup_code(code), start=False)
_claim_lock = threading.Lock()


def ensure_setup(session: Session) -> bool:
    """Make and log a setup code if the administrator has no password and none is waiting (S-SETUP-7). Returns needs_claim()."""
    unclaimed = needs_claim(session)
    if unclaimed:
        SETUP.ensure()
    return unclaimed


class ClaimError(ValueError):
    """The first password was refused (rules, repeat field, already set). Not a wrong setup code."""


def claim(session: Session, code: str, password: str, repeat: str) -> bool:
    """Set the administrator's first password with the setup code (S-SETUP-9). True when claimed, False for a wrong code
    (count it in the limiter). Raises ClaimError when the password is refused (the code stays valid) and SetupBusyError
    while another claim runs (neither is a wrong try)."""

    def save() -> None:
        why = password_problem(password)
        if why:
            raise ClaimError(why)
        if password != repeat:
            raise ClaimError("The two passwords are not the same")
        if os.environ.get("AUTH_PASSWORD") and hmac.compare_digest(password.encode(), os.environ["AUTH_PASSWORD"].encode()):
            raise ClaimError("That password is still in the AUTH_PASSWORD variable of the container. Remove the variable "
                             "and choose another password")      # S-ACCT-5: the next start would clear it again
        new_hash = hash_password(password)
        with _claim_lock:
            if not needs_claim(session):
                raise ClaimError("The password is already set. Sign in instead")
            set_setting(session, "auth_password_hash", new_hash)

    return SETUP.use(str(code or ""), save)


def reset_admin_password(session: Session) -> dict:
    """`model-hub reset-password` (S-SETUP-7): clear the administrator's password, end all of its sessions and take its
    second step away (someone who can run commands in the container can read its database anyway). The running server
    notices and logs a new setup code."""
    from app.models import UserSecurity
    name = admin_name(session)
    set_setting(session, "auth_password_hash", "")
    ended = end_user_sessions(session, name) if name else 0
    second = session.exec(select(UserSecurity).where(UserSecurity.username == name)).first() if name else None
    if second:
        session.delete(second)
        session.commit()
    return {"username": name, "sessions_ended": ended, "second_step_removed": bool(second),
            "sso_link_removed": bool(second and second.oidc_key)}      # the hand-bound key lives in that row (S-OIDC-8, S-SETUP-7)


def ensure_extension_api_key(session: Session) -> str:
    key = get_setting(session, "extension_api_key")
    if not key:
        key = secrets.token_urlsafe(24)
        set_setting(session, "extension_api_key", key)
    return key


# ---------------------------------------------------------------- signing in
def authenticate(session: Session, username: str, password: str) -> Optional[str]:
    """"admin" or "member" when this is the administrator's or a local login's right password, else None.
    An unknown name costs the same time (S-PASS-5). Old hash formats are replaced with argon2id (S-PASS-3)."""
    from app.models import AppUser
    if not isinstance(username, str) or not isinstance(password, str):
        return None
    admin, admin_hash = admin_name(session), get_setting(session, "auth_password_hash") or ""
    if admin and admin_hash and username == admin:
        ok, rehash = check_password(password, admin_hash)
        if ok and rehash:
            with _claim_lock:
                if get_setting(session, "auth_password_hash") == admin_hash:
                    set_setting(session, "auth_password_hash", hash_password(password))
                    log.info("Password hash of %s upgraded to argon2id", admin)
        return "admin" if ok else None
    row = session.exec(select(AppUser).where(AppUser.username == username)).first() if username else None
    if row and (row.source or "local") == "local" and row.password_hash:
        ok, rehash = check_password(password, row.password_hash)
        if ok and rehash:
            row.password_hash = hash_password(password)
            session.add(row)
            session.commit()
            log.info("Password hash of %s upgraded to argon2id", row.username)
        return "member" if ok else None
    verify_dummy(password)
    return None


# Failed sign-in and setup tries: 10 in 15 minutes per client address and user name (S-RATE-1, S-RATE-2)
LIMITER = Limiter(10, 15 * 60)
LIMIT_WAIT_SECONDS = 15 * 60


@contextmanager
def given_back_on_error(attempt: Attempt) -> Iterator[None]:
    """For the check of a password or code. An exception in it is no answer about them, so the counted try is taken
    back (S-RATE-5)."""
    try:
        yield
    except Exception:
        attempt.give_back()
        raise


def login_key(request: Request, username: str) -> str:
    return limit_key(client_ip(request), username or "")


def reset_login_limits() -> None:
    """Forget every failed try (tests)."""
    with LIMITER._lock:
        LIMITER._hits.clear()
        LIMITER._clients.clear()             # the per-address count of the cap (S-RATE-4)


# ---------------------------------------------------------------- sessions (S-SESS-*)
def new_session(session: Session, username: str, via: str = "password") -> str:
    """A new random token at every sign-in (S-SESS-5); only its SHA-256 is stored (S-SESS-3). `via` says how the sign-in
    was proved: "password" or "sso" (S-OIDC-8: the administrator's hand bind needs a session a password sign-in made)."""
    from app.models import AuthSession
    now = time.time()
    for old in session.exec(select(AuthSession).where(AuthSession.expires_at < now)).all():
        session.delete(old)
    token = new_token()
    session.add(AuthSession(token_hash=hash_token(token), username=username, expires_at=now + SESSION_TTL_SECONDS, via=via))
    session.commit()
    return token


def session_username(session: Session, token: Optional[str]) -> Optional[str]:
    from app.models import AuthSession
    if not token or len(token) > 200:
        return None
    row = session.exec(select(AuthSession).where(AuthSession.token_hash == hash_token(token))).first()
    if not row or row.expires_at < time.time():
        return None
    return row.username


def session_via(session: Session, token: Optional[str]) -> Optional[str]:
    """How the session with this cookie token was made ("password", "sso"), or None for none, an ended one, or one made before 3.3."""
    from app.models import AuthSession
    if not token or len(token) > 200:
        return None
    row = session.exec(select(AuthSession).where(AuthSession.token_hash == hash_token(token))).first()
    if not row or row.expires_at < time.time():
        return None
    return row.via


def end_session(session: Session, token: Optional[str]) -> None:
    from app.models import AuthSession
    if not token:
        return
    for row in session.exec(select(AuthSession).where(AuthSession.token_hash == hash_token(token))).all():
        session.delete(row)
    session.commit()


def end_user_sessions(session: Session, username: str, keep_token: Optional[str] = None) -> int:
    """End every session of this login, except the one with keep_token (the one that changed the password, S-SESS-4)."""
    from app.models import AuthSession
    keep = hash_token(keep_token) if keep_token else None
    rows = [r for r in session.exec(select(AuthSession).where(AuthSession.username == username)).all() if r.token_hash != keep]
    for row in rows:
        session.delete(row)
    session.commit()
    return len(rows)


def sign_out_everyone(session: Session) -> None:
    from app.models import AuthSession
    for row in session.exec(select(AuthSession)).all():
        session.delete(row)
    session.commit()


def set_session_cookie(request: Request, response, token: str) -> None:
    response.set_cookie(**session_cookie(SESSION_COOKIE, token, is_https(request), SESSION_TTL_SECONDS))


def clear_session_cookie(request: Request, response) -> None:
    response.set_cookie(**session_cookie(SESSION_COOKIE, "", is_https(request), 0))




ROLES = ("member", "viewer", "printer")

# Only the administrator may use these at all (reading them included)...
ADMIN_ONLY_PREFIXES = ("/api/settings", "/api/backup", "/api/users", "/api/access-groups", "/api/printers", "/api/tokens", "/api/spoolman", "/api/sensors")
# ...and these they alone may change (members can still look): they delete files from disk
ADMIN_ONLY_WRITE_PREFIXES = ("/api/duplicates",)
ADMIN_ONLY_PATHS = {"/api/auth/logout-all", "/api/library/non-model-files/remove", "/api/system/update-check", "/api/activity/export.csv", "/api/system/logs", "/api/system/support-bundle.zip"}
# Everyone signed in may manage their own sign-in (password and second step), whatever their role
SELF_SERVICE = ("/api/auth/me/password", "/api/auth/2fa/")
# Share links are secrets: viewers may not even list them
NO_VIEWER_PREFIXES = ("/api/shares",)


# Areas an access group can take away from the logins in it (a group only ever narrows what the login's role allows)
GROUP_AREAS = {
    "library_write": "Change anything in the library (models, tags, collections, projects, supplies, filament, wishlist, print history)",
    "queue": "Use the print queue, planner and calendar",
    "orders": "See or change orders and the finished parts on the shelf",
    "money": "See costs, budgets and the report",
    "control": "Start, pause, resume or cancel prints",
}
_AREA_PREFIXES = {
    "library_write": ("/api/library", "/api/nfc", "/api/tags", "/api/collections", "/api/projects", "/api/inventory", "/api/filament", "/api/wishlist", "/api/bulk", "/api/families", "/api/creators",
                      "/api/favorites", "/api/saved-searches", "/api/prints", "/api/attachments", "/api/print-files", "/api/profiles", "/api/designers", "/api/library-io", "/api/filing-rules"),
    "queue": ("/api/queue", "/api/calendar", "/api/estimates", "/api/slots"),
    "orders": ("/api/orders", "/api/stock", "/api/invoices", "/api/customers"),
    "money": ("/api/costs", "/api/budgets", "/api/analytics", "/api/purchasing"),
}
_PRINTER_PATH = re.compile(r"^/api/printers/(\d+)(/|$)")


def group_info(session: Session, row) -> dict:
    """What a login's access group takes away: {"group", "deny": [...], "printers": [ids] or None}. Empty when it has none."""
    if not getattr(row, "group_id", None):
        return {}
    from app.models import AccessGroup
    import json as _json
    group = session.get(AccessGroup, row.group_id)
    if not group:
        return {}
    try:
        deny = [a for a in _json.loads(group.deny_json or "[]") if a in GROUP_AREAS]
        printers = _json.loads(group.printers_json) if group.printers_json else None
    except ValueError:
        deny, printers = [], None
    return {"group": group.name, "deny": deny, "printers": [int(p) for p in printers] if isinstance(printers, list) and printers else None,
            "own_only": bool(group.own_only), "needs_review": bool(group.needs_review)}


def printer_allowed(user: Optional[dict], printer_id: int) -> bool:
    """False when this login's access group limits the printers it may use and this is not one of them."""
    allowed = (user or {}).get("printers")
    return allowed is None or printer_id in allowed


def group_reason(user: dict, method: str, path: str):
    deny = user.get("deny") or []
    writing = method not in ("GET", "HEAD")
    for area in deny:
        if area == "control":
            if method == "POST" and START_PRINT.match(path):
                return "Your group may not start, pause or cancel prints."
        elif path.startswith(_AREA_PREFIXES[area]) and (writing or area != "library_write"):
            return f"Your group may not {GROUP_AREAS[area][0].lower() + GROUP_AREAS[area][1:]}."
    allowed = user.get("printers")
    if allowed is not None:
        m = _PRINTER_PATH.match(path)
        if m and int(m.group(1)) not in allowed:
            return "Your group may not use that printer."
    return None


def _header_user(request: Request, session: Session):
    """A login proved by a header the browser never adds by itself: the extension key, a slicer's X-Api-Key, or a
    Bearer API token. These skip the cross-site check (S-CSRF-3): a page on another site cannot know them."""
    path = request.url.path
    if path in API_KEY_ALLOWED_PATHS:
        api_key = request.headers.get("x-model-hub-api-key")
        stored_key = get_setting(session, "extension_api_key")
        if api_key and stored_key and hmac.compare_digest(api_key, stored_key):
            return {"username": "extension", "role": "importer", "via": "key"}
    if path in VIRTUAL_PRINTER_PATHS and request.headers.get("x-api-key"):
        from app import tokens                        # a slicer sends the token as an OctoPrint/Moonraker API key
        row = tokens.lookup(session, request.headers["x-api-key"].strip())
        if row and tokens.SCOPE_ROLES.get(row.scope) in ("member", "viewer"):
            return {"username": f"token:{row.name}", "role": tokens.SCOPE_ROLES[row.scope], "via": "key"}
    bearer = request.headers.get("authorization", "")
    if bearer.lower().startswith("bearer "):
        from app import tokens
        row = tokens.lookup(session, bearer[7:].strip())
        if row:
            role = tokens.SCOPE_ROLES.get(row.scope)
            if role and (role != "importer" or path in API_KEY_ALLOWED_PATHS):
                return {"username": f"token:{row.name}", "role": role, "via": "key"}
    return None


def session_user(session: Session, username: Optional[str]):
    """{"username", "role", ...} for the login a session belongs to, or None when it is gone. Roles are looked up on
    every request, so deleting a user or changing a role takes effect at once."""
    if not username:
        return None
    if username == admin_name(session):
        return {"username": username, "role": "admin"} if is_configured(session) else None
    from app.models import AppUser
    row = session.exec(select(AppUser).where(AppUser.username == username)).first()
    if not row:
        return None
    return {"username": row.username, "role": row.role if row.role in ROLES else "viewer", **group_info(session, row)}


PROXY_HEADER = os.environ.get("AUTH_PROXY_HEADER", "").strip()
_proxy_seen: set = set()


def _proxy_user(request: Request, session: Session):
    """S-PROXY-1, 2: the account a trusted proxy names in AUTH_PROXY_HEADER (for example Remote-User from Authelia's
    forward auth). Only from a peer in TRUSTED_PROXIES, only an existing account (the administrator only once claimed),
    never a new one. The header from any other peer is ignored. A header that comes twice names nobody: a proxy that
    adds its own line leaves the visitor's in place."""
    if not PROXY_HEADER or not PROXIES.trusted(peer(request)):
        return None
    names = request.headers.getlist(PROXY_HEADER)
    name = names[0].strip() if len(names) == 1 else ""
    if not name or len(name) > 120:
        return None
    user = session_user(session, name)
    if user:
        user["via"] = "proxy"
        seen = (user["username"], client_ip(request))
        if seen not in _proxy_seen and len(_proxy_seen) < 10000:       # S-LOG-1, once per account and address
            _proxy_seen.add(seen)
            log.info("Signed in %s by the %s header from %s", user["username"], PROXY_HEADER, seen[1])
    return user


def current_user(request: Request, session: Session):
    """Who is making this request: {"username", "role", "via"} with role admin / member / viewer / printer, or
    "importer" for the browser extension's key. via is "session" for the browser cookie and "proxy" for proxy-header
    sign-in (the writes of both must pass the cross-site check: a browser sends either on its own) and "key" for a
    header credential. None when not signed in."""
    found = _header_user(request, session)
    if found:
        return found
    user = session_user(session, session_username(session, request.cookies.get(SESSION_COOKIE)))
    if user:
        user["via"] = "session"
        return user
    return _proxy_user(request, session)


def request_is_authenticated(request: Request, session: Session) -> bool:
    return current_user(request, session) is not None


PRINTER_ROLE_DENIED_READS = ("/api/settings", "/api/backup", "/api/users", "/api/tokens", "/api/spoolman", "/api/sensors", "/api/shares")
START_PRINT = re.compile(r"^/api/(queue/\d+/send|printers/\d+/(control|send|plate-cleared)|printers/bulk-control)$")


def printer_role_reason(method: str, path: str):
    """A login that may look at everything (but not the administrator's pages) and start, pause, resume and cancel prints, and nothing else."""
    if path.startswith(SELF_SERVICE):
        return None
    if method in ("GET", "HEAD"):
        return "Your account is not allowed to see that." if path.startswith(PRINTER_ROLE_DENIED_READS) else None
    if method == "POST" and START_PRINT.match(path):
        return None
    return "Your account can start and stop prints but cannot change anything else."


def forbidden_reason(user: dict, method: str, path: str):
    """Why this signed-in user may not do this, or None if they may."""
    return _role_reason(user, method, path) or (None if user["role"] in ("admin", "importer") else group_reason(user, method, path))


def _role_reason(user: dict, method: str, path: str):
    role = user["role"]
    if role in ("admin", "importer") or path == "/api/auth/logout":
        return None
    if role == "printer":
        return printer_role_reason(method, path)
    writing = method not in ("GET", "HEAD")
    sends_to_printer = (path.startswith("/api/queue/") and path.endswith("/send")      # starting a job on a real printer
                        or (path.startswith("/api/prints/") and path.endswith("/timelapse-candidates")))      # asks a printer, and shows where it is
    if (path.startswith(ADMIN_ONLY_PREFIXES) or path in ADMIN_ONLY_PATHS or sends_to_printer
            or (writing and path.startswith(ADMIN_ONLY_WRITE_PREFIXES))):
        return "Only the administrator can do that."
    if role == "viewer" and path.startswith(NO_VIEWER_PREFIXES):
        return "Your account is read-only."
    if role == "viewer" and writing and not path.startswith(SELF_SERVICE):
        return "Your account is read-only."
    return None


def path_requires_auth(path: str) -> bool:
    if path in PUBLIC_PATHS:
        return False
    if any(path.startswith(p) for p in PUBLIC_PREFIXES):
        return False
    if path == "/":
        return False  # index.html itself does an auth check client-side and redirects to /login
    return True
