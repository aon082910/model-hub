"""Signing in beyond a password, on the AoN Sign-In Spec 2.1 (vendored module: app/aon_signin): a second step
(authenticator-app codes), single sign-on (OpenID Connect) and a directory (LDAP), plus a record of sign-in events.

* **Second step (TOTP, S-2FA-1 to S-2FA-7).** A password account (the administrator, local and LDAP logins) can add an
  authenticator app (RFC 6238: 6 digits, 30 seconds). Once it is on, a correct password makes no session: the sign-in
  waits (5 minutes, `SECOND_STEPS`) for a code. A code works once (the step is saved with a compare-and-swap). Ten
  single-use backup codes of 80 bits are shown once; only their SHA-256 is kept. Backup codes from Model Hub 3.0 and
  older (8 hex characters) keep working until used or replaced by a new set. Turning it off needs the password (the
  directory password for LDAP) and a current code or a backup code. Single sign-on skips it: the provider does its own.
  The authenticator secret is stored sealed (AES-256-GCM, S-2FA-2, S-2FA-9): the key is the file `signin.key` in the
  config folder, made when the server starts, and it must be backed up with the database. A secret that does not open
  (the key file is missing) means no working authenticator: codes fail, backup codes still work.
* **Single sign-on (S-OIDC-1 to S-OIDC-10).** The authorization-code flow with PKCE (S256), a state and a nonce, and a
  cookie that ties the sign-in to the browser that started it. The token answer must carry an ID token, whose issuer,
  audience, times, nonce and subject are checked (no signature check: it comes straight from the provider's https token
  address). The callback address is a setting (`oidc_redirect_url`), never built from the request. An account is found by
  its provider identity (`<issuer>|<sub>`); an account the administrator linked by name, or one made before 2.0, is tied to
  that identity at its next sign-in. A person who signs in this way is a *member* or *viewer* (never the administrator),
  and a new account is made only if allowed (optionally only for some e-mail domains).
* **LDAP.** A password that is not a local one is tried as a directory bind (`ldap3`, loaded only when used) with a DN
  pattern you give. Never the administrator, a role you pick, a local account of the same name is never taken over, and
  accounts are made at the first sign-in only when switched on (off by default).
* Every sign-in, failed sign-in, sign-out and security change is written to the activity log (action *security*,
  visible to the administrator only), which can be exported as CSV. No code, token, state or secret is ever logged.
"""
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit

import httpx
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app import activity
from app.aon_signin import (
    OIDC,
    OIDCCallback,
    OIDCError,
    OIDCStart,
    SecondStep,
    check_discovery,
    id_token_from,
    new_backup_codes as _new_backup_set,
    new_totp_secret,
    totp_uri,
    totp_verify,
    use_backup_code,
)
from app.aon_signin.seal import Sealer, key_path
from app.config import CONFIG_PATH
from app.models import AppUser, UserSecurity
from app.settings_store import get_setting, set_setting

log = logging.getLogger("modelhub.signin")

ISSUER = "Model Hub"
ROLES_FOR_OUTSIDE = ("member", "viewer")     # an account made by single sign-on or LDAP is never the administrator or the printer login
CALLBACK_PATH = "/api/auth/oidc/callback"
OIDC_COOKIE = "modelhub_oidc"                # the browser binding of a started single sign-on (S-OIDC-3)
STEP_COOKIE = "modelhub_2fa"                 # a sign-in waiting for its second step (S-2FA-5)


class SignInError(Exception):
    """A sign-in that cannot go on; the message is safe to show."""


# ---------------------------------------------------------------- the activity record
def _clean(text_: str, limit: int = 60) -> str:
    return re.sub(r"[^\w@.\-+ ]", "?", str(text_ or ""))[:limit]


def audit(session: Session, actor: str, summary: str) -> None:
    activity.record(session, _clean(actor, 80) or "unknown", "security", summary[:500])


def admin_name(session: Session) -> str:
    from app.auth import admin_name as _admin_name           # app.auth imports this module, so the import waits
    return _admin_name(session)


def _s(session: Session, key: str) -> str:
    return (get_setting(session, key, "") or "").strip()


# ---------------------------------------------------------------- second step (S-2FA-*)
SECOND_STEPS = SecondStep()                  # pending second steps: in memory, 5 minutes, 5 wrong codes (S-2FA-5)
_BASE32_SECRET = re.compile(r"[A-Za-z2-7 =]{16,64}")   # a secret stored before 3.2, in the clear; a sealed one is 80 characters of base64
_sealer: Optional[Sealer] = None
_sealer_lock = threading.Lock()


def sealer() -> Sealer:
    """The key for the authenticator secrets: `signin.key` in the config folder (a setting, SIGNIN_KEY_FILE, may name another path).
    Made by `ensure_key()` when the server starts, never by a command such as reset-password (S-2FA-9)."""
    global _sealer
    with _sealer_lock:
        if _sealer is None:
            _sealer = Sealer(key_path(os.environ.get("SIGNIN_KEY_FILE"), CONFIG_PATH))
        return _sealer


def reset_sealer() -> None:
    """Forget the key read so far (tests)."""
    global _sealer
    with _sealer_lock:
        _sealer = None


def _aad(row: UserSecurity) -> str:
    return f"user:{row.id}"                  # the row's id never changes; a sealed secret copied to another row does not open


def secret_of(row: Optional[UserSecurity]) -> Optional[str]:
    """The authenticator secret of this row, or None when there is none or it does not open (no key file, another key, another
    row). A secret from before 3.2 is still readable as it is until `seal_plain_secrets` seals it."""
    stored = row.totp_secret if row else None
    if not stored:
        return None
    opened = sealer().open(stored, _aad(row))
    if opened is not None:
        return opened
    return stored if _BASE32_SECRET.fullmatch(stored) else None


def ensure_key(session: Session) -> None:
    """Server start: make the key file if it is missing, say so in the log, then seal the secrets stored in the clear."""
    s = sealer()
    made = s.ensure()
    if made and any(r.totp_secret and not _BASE32_SECRET.fullmatch(r.totp_secret) for r in session.exec(select(UserSecurity)).all()):
        log.warning("Made a new key file %s although authenticator secrets are already sealed: the old key file is missing, so "
                    "those secrets cannot be opened. Sign in with a backup code and set the second step up again, or ask the "
                    "administrator to switch it off.", s.path)
    elif made:
        log.info("Made the key file %s for the authenticator secrets. Back it up with the database.", s.path)
    seal_plain_secrets(session)


def seal_plain_secrets(session: Session) -> int:
    """Seal every secret still stored in the clear (S-2FA-2). One conditional UPDATE per row, so two workers cannot both write.
    Returns how many were sealed."""
    done = 0
    for row in session.exec(select(UserSecurity)).all():
        plain = row.totp_secret
        if plain and _BASE32_SECRET.fullmatch(plain) and sealer().open(plain, _aad(row)) is None:
            if _swap(session, "UPDATE usersecurity SET totp_secret = :new WHERE id = :id AND totp_secret = :old",
                     {"new": sealer().seal(plain, _aad(row)), "id": row.id, "old": plain}):
                done += 1
    if done:
        log.info("Sealed %d authenticator secret(s) with the key file", done)
    return done


def security_row(session: Session, username: str) -> Optional[UserSecurity]:
    return session.exec(select(UserSecurity).where(UserSecurity.username == username)).first()


def totp_enabled(session: Session, username: str) -> bool:
    row = security_row(session, username)
    return bool(row and row.totp_enabled and row.totp_secret)


def source_of(session: Session, username: str) -> str:
    """"admin", or the source of an AppUser row ("local", "ldap", "oidc"); "" for no such account."""
    if username and username == admin_name(session):
        return "admin"
    row = session.exec(select(AppUser).where(AppUser.username == username)).first() if username else None
    return (row.source or "local") if row else ""


def can_two_step(session: Session, username: str) -> bool:
    """Password accounts only (S-2FA, section 12): single sign-on skips the app's own second step (S-OIDC-10)."""
    if not username or username.startswith("token:") or username == "extension":
        return False
    return source_of(session, username) in ("admin", "local", "ldap")


def begin_enrolment(session: Session, username: str) -> dict:
    """A fresh secret to put in the authenticator app, not in force until a code from it is confirmed (S-2FA-2)."""
    if not can_two_step(session, username):
        raise SignInError("Your single sign-on provider asks for the second step; Model Hub does not add its own")
    row = security_row(session, username) or UserSecurity(username=username)
    if row.totp_enabled:
        raise SignInError("Two-step sign-in is already on; turn it off first to set it up again")
    if row.id is None:
        session.add(row)
        session.flush()                      # the row's id is part of what the secret is sealed with
    secret = new_totp_secret()
    row.totp_secret = sealer().seal(secret, _aad(row))
    row.totp_enabled = False
    row.last_counter = 0
    row.backup_json = None
    row.backup_v2 = True
    session.add(row)
    session.commit()
    return {"secret": secret, "uri": totp_uri(ISSUER, username, secret)}


def confirm_enrolment(session: Session, username: str, code: str) -> list:
    """Switch it on once a code from the app proves the secret was copied right; that code's step becomes the last one
    used (S-2FA-2). Returns the backup codes, shown once (S-2FA-4)."""
    row = security_row(session, username)
    secret = secret_of(row)
    if not row or not secret or row.totp_enabled:
        raise SignInError("Start the setup first")
    step = totp_verify(secret, str(code or ""), 0)
    if step is None:
        raise SignInError("That code is not right. Check the time on your phone and try the next code")
    codes, hashes = _new_backup_set()
    row.totp_enabled = True
    row.last_counter = step
    row.backup_json = json.dumps(hashes)
    row.backup_v2 = True
    session.add(row)
    session.commit()
    return codes


def _hashes(row: UserSecurity) -> list:
    try:
        value = json.loads(row.backup_json or "[]")
    except ValueError:
        return []
    return [str(h) for h in value] if isinstance(value, list) else []


def _swap(session: Session, sql: str, params: dict) -> bool:
    """One conditional UPDATE: True only if it changed the row (so two requests cannot both use one code)."""
    done = session.execute(text(sql), params).rowcount == 1
    session.commit()
    return done


def _legacy_backup(code: str) -> Optional[str]:
    """The stored hash of a backup code from Model Hub 3.0 or older (8 hex characters, lower case), or None."""
    plain = re.sub(r"[\s-]", "", str(code or "")).lower()
    return hashlib.sha256(plain.encode()).hexdigest() if re.fullmatch(r"[0-9a-f]{8}", plain) else None


def check_code(session: Session, username: str, code: str, only_code: bool = False) -> Optional[str]:
    """Check a second-step code for an account with the second step on and use it up. Returns "code" (authenticator
    app), "backup code" or "old backup code", or None for a wrong or replayed code (S-2FA-1, S-2FA-4). With only_code a
    backup code is not accepted and is not used up (the hand bind of the administrator needs a code from the app, S-OIDC-8)."""
    row = security_row(session, username)
    if not row or not row.totp_enabled or not row.totp_secret or not isinstance(code, str):
        return None
    last = row.last_counter or 0
    secret = secret_of(row)                           # None when it does not open: codes fail, backup codes still work (S-2FA-9)
    step = totp_verify(secret, code, last) if secret else None
    if step is not None:
        ok = _swap(session, "UPDATE usersecurity SET last_counter = :step WHERE id = :id AND COALESCE(last_counter, 0) < :step",
                   {"step": step, "id": row.id})
        session.refresh(row)
        return "code" if ok else None                 # no row changed: that step was used meanwhile (replay)
    if only_code:
        return None
    old = row.backup_json
    hashes = _hashes(row)
    remaining, ok = use_backup_code(code, hashes)
    kind = "backup code"
    if not ok and not row.backup_v2:                  # a set made before 2.0 (NULL on upgraded rows)
        wanted = _legacy_backup(code)
        hit = -1
        for i, h in enumerate(hashes):
            if wanted and hmac.compare_digest(wanted.encode(), h.encode()) and hit < 0:
                hit = i
        if hit >= 0:
            remaining, ok, kind = hashes[:hit] + hashes[hit + 1:], True, "old backup code"
    if not ok:
        return None
    done = _swap(session, "UPDATE usersecurity SET backup_json = :new WHERE id = :id AND backup_json = :old",
                 {"new": json.dumps(remaining), "id": row.id, "old": old})
    session.refresh(row)
    return kind if done else None


def new_backup_codes(session: Session, username: str) -> list:
    """A new set replaces the old one (S-2FA-4). Returns the codes, shown once."""
    row = security_row(session, username)
    if not row or not row.totp_enabled:
        raise SignInError("Two-step sign-in is not on")
    codes, hashes = _new_backup_set()
    row.backup_json = json.dumps(hashes)
    row.backup_v2 = True
    session.add(row)
    session.commit()
    return codes


def disable_totp(session: Session, username: str) -> bool:
    row = security_row(session, username)
    if not row:
        return False
    session.delete(row)
    session.commit()
    return True


def backup_codes_left(session: Session, username: str) -> int:
    row = security_row(session, username)
    return len(_hashes(row)) if row else 0


def backup_codes_old(session: Session, username: str) -> bool:
    """True when the unused backup codes are a set from Model Hub 3.0 or older (32 bits each): make a new set."""
    row = security_row(session, username)
    return bool(row and row.totp_enabled and not row.backup_v2 and _hashes(row))


# ---------------------------------------------------------------- outside accounts (single sign-on, LDAP)
LOGIN_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,39}$")          # the same shape as a local user name
LDAP_NAME = LOGIN_NAME


def outside_role(session: Session, key: str) -> str:
    role = _s(session, key)
    return role if role in ROLES_FOR_OUTSIDE else "viewer"


def _name_taken(session: Session, username: str) -> bool:
    admin = _s(session, "auth_username")
    return username.lower() == admin.lower() or any(u.lower() == username.lower() for u in session.exec(select(AppUser.username)).all())


def _make_account(session: Session, username: str, source: str, role: str, external_id: Optional[str] = None) -> AppUser:
    row = AppUser(username=username[:120], password_hash="!" + secrets.token_hex(16), role=role, source=source,
                  external_id=external_id)        # no password hash can match "!..." (S-OIDC-8, S-ACCT-2)
    session.add(row)
    try:
        session.commit()
    except IntegrityError:
        # Two first sign-ins of the same person at once, or the administrator added the name meanwhile: the database
        # refused the second row. The next sign-in finds the account that won.
        session.rollback()
        raise SignInError("Your account was just made by another sign-in. Sign in again")
    session.refresh(row)
    audit(session, username, f"Account made on first {source} sign-in as {role}")
    return row


def account_for(session: Session, username: str, source: str, role: str, create: bool) -> AppUser:
    """The account of someone a directory proved (LDAP). A local account of the same name is never used (that would let the
    directory take over a password account), and nothing is made unless creating is allowed."""
    row = session.exec(select(AppUser).where(AppUser.username == username)).first()
    if row:
        if (row.source or "local") != source:
            raise SignInError(f"A different account is already called {_clean(username)}")
        return row
    if _name_taken(session, username):
        raise SignInError("That name belongs to the administrator account")
    if not create:
        raise SignInError("There is no account for you here yet. Ask the administrator to add you")
    return _make_account(session, username, source, role)


def oidc_account(session: Session, key: str, username: str, role: str, create: bool) -> AppUser:
    """The account of a single sign-on identity (S-OIDC-7, S-OIDC-8).

    1. The account already tied to this identity (`<issuer>|<sub>`), whatever its name now.
    2. Else an account the administrator linked, or one made before 2.0: same name, single sign-on, no usable password and
       no identity yet. It is tied to this identity now (logged), and only this identity can use it from then on.
    3. Else a new member or viewer account, only if making accounts is switched on. Never the administrator, never a
       local or directory account of the same name."""
    bound = session.exec(select(AppUser).where(AppUser.external_id == key)).first()
    if bound:
        if (bound.source or "local") != "oidc":
            raise SignInError("Your provider account is tied to an account here that does not use single sign-on")
        return bound
    if not LOGIN_NAME.match(username or ""):
        raise SignInError("The provider gave no usable user name")
    row = session.exec(select(AppUser).where(AppUser.username == username)).first()
    if row:
        if (row.source or "local") != "oidc" or not (row.password_hash or "").startswith("!"):
            raise SignInError(f"A different account is already called {_clean(username)}")
        if row.external_id:
            raise SignInError(f"The account {_clean(username)} here belongs to a different person at the provider")
        if not _swap(session, "UPDATE appuser SET external_id = :key WHERE id = :id AND external_id IS NULL", {"key": key, "id": row.id}):
            raise SignInError("That account was just tied to another sign-in. Try again")
        session.refresh(row)
        audit(session, row.username, "Single sign-on login tied to its provider account")
        return row
    if _name_taken(session, username):
        raise SignInError("That name belongs to the administrator account")
    if not create:
        raise SignInError("There is no account for you here yet. Ask the administrator to add you")
    return _make_account(session, username, "oidc", role, external_id=key)


# ---------------------------------------------------------------- LDAP
def ldap_enabled(session: Session) -> bool:
    return bool(_s(session, "ldap_url") and "{username}" in _s(session, "ldap_dn"))


def _ldap_bind(url: str, dn: str, password: str) -> bool:
    """One bind with the person's own password (replaced in tests). ldap3 is imported only here."""
    try:
        import ssl
        from ldap3 import Connection, Server, Tls
    except ImportError:
        raise SignInError("LDAP sign-in needs the ldap3 package, which is not installed")
    tls = Tls(validate=ssl.CERT_REQUIRED) if url.lower().startswith("ldaps://") else None
    try:
        conn = Connection(Server(url, tls=tls, connect_timeout=8), user=dn, password=password, receive_timeout=10, auto_bind=True)
    except Exception:
        return False
    try:
        return bool(conn.bound)
    finally:
        try:
            conn.unbind()
        except Exception:
            pass


def ldap_password_ok(session: Session, username: str, password: str) -> bool:
    """True when the directory accepts this person's password. Makes and changes no account."""
    if not ldap_enabled(session) or not password or not LDAP_NAME.match(username or ""):
        return False                                  # an empty password must never reach the directory (many treat it as an anonymous bind)
    url = _s(session, "ldap_url")
    if urlsplit(url).scheme.lower() not in ("ldap", "ldaps") or not urlsplit(url).hostname:
        return False
    try:
        from ldap3.utils.dn import escape_rdn
    except ImportError:
        escape_rdn = lambda value: re.sub(r'([,+"\\<>;=#])', r"\\\1", value)
    return _ldap_bind(url, _s(session, "ldap_dn").replace("{username}", escape_rdn(username)), password)


def ldap_authenticate(session: Session, username: str, password: str) -> Optional[AppUser]:
    """The account for a directory user whose password the directory accepts, else None. New accounts are made only when
    `ldap_auto_create` is "true" (off by default)."""
    if not ldap_password_ok(session, username, password):
        return None
    return account_for(session, username, "ldap", outside_role(session, "ldap_role"), _s(session, "ldap_auto_create") == "true")


# ---------------------------------------------------------------- OpenID Connect (S-OIDC-*)
_discovery: dict = {}                   # issuer -> (expires, document)
DISCOVERY_SECONDS = 600
_provider_lock = threading.Lock()
_provider: dict = {"key": None, "oidc": None}


def redirect_url(session: Session) -> str:
    """The callback address registered at the provider: the setting `oidc_redirect_url`, never built from the request (S-OIDC-9)."""
    return _s(session, "oidc_redirect_url")


def oidc_enabled(session: Session) -> bool:
    return bool(_s(session, "oidc_issuer") and _s(session, "oidc_client_id") and redirect_url(session))


def upgrade_settings(session: Session) -> None:
    """Model Hub 3.0 built the callback address from `oidc_public_url` (or from the request). Keep a configured public
    address working by saving its callback address once; without either, single sign-on waits for the setting."""
    if redirect_url(session):
        return
    base = _s(session, "oidc_public_url")
    if base and urlsplit(base).scheme in ("http", "https") and urlsplit(base).netloc:
        set_setting(session, "oidc_redirect_url", base.rstrip("/") + CALLBACK_PATH)
        log.info("Single sign-on: callback address set to %s from the public address", base.rstrip("/") + CALLBACK_PATH)
    elif _s(session, "oidc_issuer") and _s(session, "oidc_client_id"):
        log.warning("Single sign-on is off until its callback address is set: Settings > Sign-in > Callback address "
                    "(the redirect URI registered at the provider, ending in %s).", CALLBACK_PATH)


def discover(issuer: str) -> dict:
    """The provider's discovery document, read without following redirects and checked (S-OIDC-6)."""
    cached = _discovery.get(issuer)
    if cached and cached[0] > time.time():
        return cached[1]
    try:
        r = httpx.get(issuer.rstrip("/") + "/.well-known/openid-configuration", timeout=10, follow_redirects=False)
        doc = r.json() if r.status_code == 200 else None
    except Exception as e:
        raise SignInError(f"Could not read the provider's configuration ({e.__class__.__name__})")
    if not isinstance(doc, dict):
        raise SignInError("The provider did not return its configuration")
    try:
        check_discovery(issuer, doc)
    except OIDCError:
        raise SignInError("The provider's configuration does not match its address, or one of its addresses is not https")
    _discovery[issuer] = (time.time() + DISCOVERY_SECONDS, doc)
    return doc


def _provider_for(session: Session) -> tuple:
    """The OIDC object for the current settings and its discovery document. The object keeps the started sign-ins, so it
    is made again only when the settings or the provider's sign-in address change."""
    issuer, client_id = _s(session, "oidc_issuer"), _s(session, "oidc_client_id")
    doc = discover(issuer)
    scopes = [s for s in re.split(r"[\s,]+", _s(session, "oidc_scopes")) if s] or None
    key = (issuer, client_id, redirect_url(session), doc["authorization_endpoint"], tuple(scopes or ()))
    with _provider_lock:
        if _provider["key"] != key:
            _provider.update(key=key, oidc=OIDC(issuer, client_id, redirect_url(session), doc["authorization_endpoint"], scopes=scopes))
        return _provider["oidc"], doc


def reset_oidc() -> None:
    """Forget the provider and its started sign-ins (tests)."""
    with _provider_lock:
        _provider.update(key=None, oidc=None)
    _discovery.clear()


def start(session: Session) -> OIDCStart:
    """A new sign-in: the address to send the browser to and the binding value for its cookie (S-OIDC-1 to S-OIDC-3).
    Raises SignInError or OIDCError."""
    oidc, _ = _provider_for(session)
    return oidc.start()


class Answer:
    """What a checked provider answer says: who it is (`key`, `name`), and, for a link round-trip, the account it was started for."""
    def __init__(self, key: str, name: str, link: str, subject: str):
        self.key, self.name, self.link, self.subject = key, name, link, subject


class Who:
    """The login a single sign-on answer belongs to. `hand_bound` is true for the administrator's hand-bound key (S-OIDC-8): that
    sign-in still gets the app's own second step unless `oidc_provider_2fa` is on (S-OIDC-10)."""
    def __init__(self, username: str, hand_bound: bool = False):
        self.username, self.hand_bound = username, hand_bound


def verify_answer(session: Session, query: Mapping[str, Any], binding: str) -> Answer:
    """Check the provider's answer (S-OIDC-4), exchange the code, check the ID token (S-OIDC-5) and ask who signed in. It
    does not look for an account: `sign_in_account` does that for a sign-in, `bind_admin_key` for a link round-trip.
    Raises SignInError or OIDCError."""
    if not oidc_enabled(session):
        raise SignInError("Single sign-on is not set up")
    oidc, doc = _provider_for(session)
    cb: OIDCCallback = oidc.callback(query, binding)
    form = oidc.token_form(cb)
    if _s(session, "oidc_client_secret"):
        form["client_secret"] = _s(session, "oidc_client_secret")       # client_secret_post
    try:
        token = httpx.post(doc["token_endpoint"], data=form, headers={"Accept": "application/json"}, timeout=15, follow_redirects=False)
        answer = token.json() if token.status_code == 200 else {}
    except Exception as e:
        raise SignInError(f"The provider could not be reached ({e.__class__.__name__})")
    if not isinstance(answer, dict) or not (answer.get("access_token") or answer.get("id_token")):
        raise SignInError("The provider refused the sign-in")
    id_token = id_token_from(answer)                  # an ID token is required, so the nonce is always checked (S-OIDC-5)
    claims = oidc.check_id_token(id_token, cb)
    info = dict(claims.claims)
    access = answer.get("access_token")
    if doc.get("userinfo_endpoint") and isinstance(access, str) and access:
        try:
            more = httpx.get(doc["userinfo_endpoint"], headers={"Authorization": f"Bearer {access}"}, timeout=15, follow_redirects=False).json()
        except Exception as e:
            raise SignInError(f"The provider did not say who you are ({e.__class__.__name__})")
        if not isinstance(more, dict) or more.get("sub") != claims.subject:
            raise SignInError("The provider's answers do not agree about who you are")      # S-OIDC-6
        info.update(more)
    email = str(info.get("email") or "")
    name = str(info.get("preferred_username") or "").strip()
    if not name and email:
        if info.get("email_verified") is False:
            raise SignInError("The provider says your e-mail address is not verified")
        name = email
    domains = [d.strip().lower().lstrip("@") for d in re.split(r"[,\s;]+", _s(session, "oidc_allowed_domains")) if d.strip()]
    if domains and (info.get("email_verified") is False or email.rpartition("@")[2].lower() not in domains):
        raise SignInError("Your e-mail address is not from a domain that may sign in here")
    return Answer(claims.key, name, cb.link, claims.subject)


def sign_in_account(session: Session, answer: Answer) -> Who:
    """The login of a single sign-on identity (S-OIDC-7, S-OIDC-8): the administrator's hand-bound key first, then the
    accounts `oidc_account` knows. Raises SignInError."""
    holder = session.exec(select(UserSecurity).where(UserSecurity.oidc_key == answer.key)).first()
    if holder:
        if holder.username != admin_name(session):
            raise SignInError("Your provider account is tied to an account here that does not use single sign-on")
        return Who(holder.username, hand_bound=True)
    return Who(oidc_account(session, answer.key, answer.name, outside_role(session, "oidc_role"), _s(session, "oidc_auto_create") == "true").username)


def provider_two_factor(session: Session) -> bool:
    """The app setting `oidc_provider_2fa` (off by default): this app's client at the provider requires the provider's own second
    factor, so a hand-bound sign-in skips the app's second step (S-OIDC-10)."""
    return _s(session, "oidc_provider_2fa") == "true"


# ---------------------------------------------------------------- the administrator's hand bind (S-OIDC-8)
def admin_link_state(session: Session) -> bool:
    """True while a single sign-on key is bound by hand to the administrator."""
    row = security_row(session, admin_name(session))
    return bool(row and row.oidc_key)


def start_link(session: Session, username: str) -> OIDCStart:
    """A link round-trip at the provider for this account: its callback says which account it was started for."""
    if not oidc_enabled(session):
        raise SignInError("Single sign-on is not set up")
    oidc, _ = _provider_for(session)
    return oidc.start_link(username)


def bind_admin_key(session: Session, username: str, key: str) -> None:
    """Bind the provider identity to the administrator (S-OIDC-8). Only with the second step on and no key yet, and only
    when no other account has this key (a compare-and-swap, S-OIDC-7). Logged. Raises SignInError."""
    if username != admin_name(session):
        raise SignInError("Only the administrator account can be linked by hand")
    row = security_row(session, username)
    if not row or not row.totp_enabled:
        raise SignInError("Turn on two-step sign-in first, then link single sign-on")
    if row.oidc_key:
        raise SignInError("This account is already linked to single sign-on")
    if session.exec(select(AppUser).where(AppUser.external_id == key)).first() or \
            session.exec(select(UserSecurity).where(UserSecurity.oidc_key == key)).first():
        raise SignInError("That provider account is already tied to an account here")
    if not _swap(session, "UPDATE usersecurity SET oidc_key = :key WHERE id = :id AND oidc_key IS NULL AND totp_enabled = 1",
                 {"key": key, "id": row.id}):
        raise SignInError("The account changed while linking. Try again")
    audit(session, username, "Single sign-on key bound to the administrator by hand")


def unbind_admin_key(session: Session, username: str) -> bool:
    """Take the hand-bound key away (S-OIDC-8). Logged."""
    row = security_row(session, username)
    if not row or not row.oidc_key:
        return False
    if not _swap(session, "UPDATE usersecurity SET oidc_key = NULL WHERE id = :id AND oidc_key IS NOT NULL", {"id": row.id}):
        return False
    audit(session, username, "Single sign-on key removed from the administrator")
    return True
