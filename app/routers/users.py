"""The administrator's list of other logins."""
import re

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app import activity
import secrets

from app.auth import ROLES, end_user_sessions, hash_password, password_problem
from app.db import get_session
from app.models import AppUser
from app.settings_store import get_setting

router = APIRouter(prefix="/api/users", tags=["users"])

MAX_USERS = 50
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,39}")


def _json(user: AppUser, session: Session = None) -> dict:
    from app import signin
    return {"id": user.id, "username": user.username, "role": user.role, "created_at": user.created_at, "source": user.source or "local", "group_id": user.group_id,
            "two_step": bool(session is not None and signin.totp_enabled(session, user.username))}


def _role(value) -> str:
    if value not in ROLES:
        raise HTTPException(400, "role must be one of: " + ", ".join(ROLES))
    return value


def _password(value) -> str:
    why = password_problem(value)
    if why:
        raise HTTPException(400, why)
    return value


SOURCES = ("local", "oidc", "ldap")


def _taken(session: Session, username: str) -> bool:
    """Names are compared without case: "Casey" and "casey" would be two logins a person cannot tell apart."""
    admin = (get_setting(session, "auth_username") or "").lower()
    return username.lower() == admin or any(u.lower() == username.lower() for u in session.exec(select(AppUser.username)).all())


@router.get("")
def list_users(session: Session = Depends(get_session)):
    admin = get_setting(session, "auth_username")
    users = session.exec(select(AppUser).order_by(AppUser.username)).all()
    return {"admin": admin, "users": [_json(u, session) for u in users], "roles": list(ROLES)}


@router.post("")
def create_user(payload: dict, request: Request, session: Session = Depends(get_session)):
    username = payload.get("username")
    if not isinstance(username, str) or not _NAME.fullmatch(username.strip()):
        raise HTTPException(400, "The user name must be 1-40 letters, numbers or . _ @ - (starting with a letter or number)")
    username = username.strip()
    if _taken(session, username):
        raise HTTPException(409, f"There is already a login called {username}")
    if len(session.exec(select(AppUser.id)).all()) >= MAX_USERS:
        raise HTTPException(400, f"At most {MAX_USERS} extra users")
    source = payload.get("source") or "local"
    if source not in SOURCES:
        raise HTTPException(400, "source must be one of: " + ", ".join(SOURCES))
    if source == "local":
        password_hash = hash_password(_password(payload.get("password")))
    else:
        # The administrator links a person who signs in with single sign-on or the directory: the account has no
        # password here ("!..." never matches a hash), and single sign-on binds it to the provider's subject at first use.
        password_hash = "!" + secrets.token_hex(16)
    user = AppUser(username=username, password_hash=password_hash, role=_role(payload.get("role", "member")), source=source)
    session.add(user)
    try:
        session.commit()
    except IntegrityError:
        # Two adds of the same name at once (a double click): both passed the check above, the database refused the
        # second. Same answer as the check, not a server error.
        session.rollback()
        raise HTTPException(409, f"There is already a login called {username}")
    session.refresh(user)
    activity.record(session, activity.actor_of(request), "user", f"Added the {user.role} login {user.username}")
    return _json(user)


@router.patch("/{user_id}")
def update_user(user_id: int, payload: dict, request: Request, session: Session = Depends(get_session)):
    user = session.get(AppUser, user_id)
    if not user:
        raise HTTPException(404, "Not found")
    if "role" in payload:
        user.role = _role(payload["role"])
    if "group_id" in payload:
        from app.models import AccessGroup
        gid = payload["group_id"]
        if gid is not None and (isinstance(gid, bool) or not isinstance(gid, int) or not session.get(AccessGroup, gid)):
            raise HTTPException(400, "That access group does not exist")
        user.group_id = gid
    if "password" in payload:
        if (user.source or "local") != "local":
            raise HTTPException(400, f"This login is proved by {user.source}; it has no password here")
        user.password_hash = hash_password(_password(payload["password"]))
    session.add(user)
    session.commit()
    if "password" in payload:
        end_user_sessions(session, user.username)      # a password set by the administrator signs that person out everywhere (S-SESS-4)
    session.refresh(user)
    changes = [x for x, k in (("role to " + user.role, "role"), ("password reset", "password"), ("access group", "group_id")) if k in payload]
    activity.record(session, activity.actor_of(request), "user", f"Changed the login {user.username}: {', '.join(changes) or 'nothing'}")
    return _json(user)


@router.delete("/{user_id}")
def delete_user(user_id: int, request: Request, session: Session = Depends(get_session)):
    user = session.get(AppUser, user_id)
    if not user:
        raise HTTPException(404, "Not found")
    name = user.username
    from app.models import Favorite
    for star in session.exec(select(Favorite).where(Favorite.owner == name)).all():
        session.delete(star)                          # a later login with the same name must not inherit them
    from app import signin
    signin.disable_totp(session, name)                # a later login with the same name must not inherit the second step
    session.delete(user)
    session.commit()
    end_user_sessions(session, name)                  # ...nor its sessions
    activity.record(session, activity.actor_of(request), "user", f"Removed the login {name}")
    return {"status": "deleted"}


@router.post("/{user_id}/two-step-reset")
def reset_two_step(user_id: int, request: Request, session: Session = Depends(get_session)):
    """Someone lost their phone and their backup codes: take their second step away (they can set it up again after signing in)."""
    from app import signin
    user = session.get(AppUser, user_id)
    if not user:
        raise HTTPException(404, "Not found")
    had = signin.disable_totp(session, user.username)
    signin.audit(session, activity.actor_of(request), f"Two-step sign-in reset for {user.username}")
    return {"reset": had}
