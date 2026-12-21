"""Model Hub on the AoN Sign-In Spec 2.1: the authenticator secret sealed at rest (S-2FA-2, S-2FA-9), the limiter flow
(S-2FA-5), the code that every password path asks for (S-2FA-8), the address cap (S-RATE-4), and the proof that a second step,
backup codes and single sign-on accounts stored by Model Hub 3.1.1 still work."""
import base64
import hashlib
import json
import os
import stat
import uuid

import pytest
from sqlmodel import Session, select
from starlette.testclient import TestClient

from app import auth, signin
from app.aon_signin import totp_code
from app.aon_signin.seal import Sealer
from app.config import CONFIG_PATH
from app.db import engine
from app.models import ActivityLog, AppUser, UserSecurity
from tests import conftest
from tests.test_signin_v2 import PW, _app, _fresh, _login, _next_code, _security, member, tfa  # noqa: F401  (fixtures)


def _browser():
    """A new client that keeps the sign-in limiter as it is (`_fresh` forgets every failed try)."""
    return TestClient(_app())


def _row_id(name):
    return _security(name).id


def _stored_secret(name):
    return _security(name).totp_secret


# ---------------------------------------------------------------- sealed at rest (S-2FA-2, S-2FA-9)
def test_the_secret_is_stored_sealed_and_the_key_file_is_private(authed, tfa):
    name, secret, _ = tfa
    stored = _stored_secret(name)
    assert stored != secret and secret not in stored
    raw = base64.b64decode(stored, validate=True)
    assert len(raw) == 12 + 32 + 16                                    # a 12-byte nonce, the 32 characters of base32, a 16-byte tag
    key = CONFIG_PATH / "signin.key"
    assert key.is_file() and len(key.read_bytes()) == 32
    if os.name != "nt":
        assert stat.S_IMODE(key.stat().st_mode) == 0o600
    with Session(engine) as s:
        assert signin.secret_of(signin.security_row(s, name)) == secret


def test_a_sealed_secret_does_not_open_on_another_row_or_with_another_key(authed, tfa, tmp_path):
    name, secret, _ = tfa
    stored = _stored_secret(name)
    other = Sealer(tmp_path / "other.key")
    other.ensure()
    assert other.open(stored, f"user:{_row_id(name)}") is None                 # another key
    assert signin.sealer().open(stored, f"user:{_row_id(name) + 1000}") is None  # another row
    assert signin.sealer().open(stored, f"user:{_row_id(name)}") == secret


def test_a_secret_that_does_not_open_fails_codes_but_backup_codes_still_work(authed, tfa, monkeypatch, tmp_path):
    name, secret, codes = tfa
    lost = Sealer(tmp_path / "lost.key")
    lost.ensure()
    monkeypatch.setattr(signin, "_sealer", lost)                               # the key file went missing and a new one was made
    try:
        assert signin.totp_enabled(Session(engine), name) is True              # never "the second step is off" (S-2FA-9)
        c = _fresh()
        assert _login(c, name).json()["totp_required"] is True
        assert c.post("/api/auth/login/code", json={"code": _next_code(name, secret)}).status_code == 401
        assert c.post("/api/auth/login/code", json={"code": codes[0]}).status_code == 200
    finally:
        signin.reset_sealer()


def test_secrets_stored_in_the_clear_by_3_1_are_sealed_at_start(authed):
    name = "old" + uuid.uuid4().hex[:6]
    secret = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
    hashes = [hashlib.sha256(f"code{i}".encode()).hexdigest() for i in range(3)]
    with Session(engine) as s:
        s.add(UserSecurity(username=name, totp_secret=secret, totp_enabled=True, last_counter=7, backup_json=json.dumps(hashes), backup_v2=True))
        s.commit()
    try:
        with Session(engine) as s:
            row = signin.security_row(s, name)
            assert signin.secret_of(row) == secret                          # readable before it is sealed
            assert signin.seal_plain_secrets(s) >= 1
            assert signin.seal_plain_secrets(s) == 0                        # nothing left; a second run changes nothing
        row = _security(name)
        assert row.totp_secret != secret and signin.secret_of(row) == secret
        assert row.last_counter == 7 and json.loads(row.backup_json) == hashes     # nothing else changed
        with Session(engine) as s:                                          # the compare-and-swap loses to a concurrent write
            assert signin._swap(s, "UPDATE usersecurity SET totp_secret = :new WHERE id = :id AND totp_secret = :old",
                                {"new": "x", "id": row.id, "old": secret}) is False
    finally:
        with Session(engine) as s:
            signin.disable_totp(s, name)


def test_a_second_step_stored_by_3_1_1_works_after_the_update(authed):
    """A row exactly as 3.1.1 wrote it (secret in the clear, 80-bit backup codes as SHA-256, last step saved): the sign-in with
    the password, a code and a backup code still works, and a start seals the secret without a change in behaviour."""
    name = "u" + uuid.uuid4().hex[:6]
    assert authed.post("/api/users", json={"username": name, "password": PW, "role": "member"}).status_code == 200
    secret = "KRSXG5CTMVRXEZLUKRSXG5CTMVRXEZLU"
    code = "ABCD-EFGH-JKMN-PQRS"
    with Session(engine) as s:
        s.add(UserSecurity(username=name, totp_secret=secret, totp_enabled=True, last_counter=1,
                           backup_json=json.dumps([hashlib.sha256(code.replace("-", "").encode()).hexdigest()]), backup_v2=True))
        s.commit()
    try:
        c = _fresh()
        assert _login(c, name).json()["totp_required"] is True
        assert c.post("/api/auth/login/code", json={"code": totp_code(secret)}).status_code == 200
        with Session(engine) as s:
            signin.seal_plain_secrets(s)                                    # what a restart does
        assert _security(name).totp_secret != secret
        c = _fresh()
        _login(c, name)
        assert c.post("/api/auth/login/code", json={"code": totp_code(secret, (_security(name).last_counter + 1) * 30)}).status_code == 200
        c = _fresh()
        _login(c, name)
        assert c.post("/api/auth/login/code", json={"code": code}).status_code == 200      # a backup code
    finally:
        for u in authed.get("/api/users").json()["users"]:
            if u["username"] == name:
                authed.delete(f"/api/users/{u['id']}")
        auth.reset_login_limits()


# ---------------------------------------------------------------- the limiter flow (S-2FA-5)
def test_the_right_password_counts_as_a_try_and_only_a_right_code_clears_it(authed, tfa):
    name, secret, _ = tfa
    c = _fresh()
    for _ in range(9):
        assert _login(c, name).status_code == 401                         # right password, no code: one try each
    assert _login(c, name).status_code == 401                             # the 10th
    assert _login(c, name).status_code == 429                             # blocked: 10 tries in 15 minutes (S-RATE-1)
    auth.reset_login_limits()
    _login(c, name)
    assert c.post("/api/auth/login/code", json={"code": _next_code(name, secret)}).status_code == 200
    for _ in range(9):                                                    # a right code cleared the key: 9 more are not blocked
        assert _login(_browser(), name).status_code == 401


def test_a_wrong_password_and_a_right_code_do_not_clear_other_names(authed, tfa):
    name, secret, _ = tfa
    auth.reset_login_limits()
    for _ in range(3):
        _login(_browser(), "nobody-here", "wrong password")
    assert _login(_browser(), name).status_code == 401
    assert auth.LIMITER.blocked(auth.limit_key("192.168.1.50", "nobody-here")) is False


# ---------------------------------------------------------------- the address cap (S-RATE-4)
def test_fifty_failures_from_one_address_block_every_name(authed):
    auth.reset_login_limits()
    conftest.TEST_PEER[0] = "192.168.1.99"
    try:
        for i in range(50):
            r = _login(_browser(), f"someone{i % 6}", "wrong password")
            assert r.status_code == 401                                                           # 8 or 9 tries per name: no name is blocked
        assert _login(_browser(), "a-name-never-tried", "wrong password").status_code == 429     # the address is, also for a name it has not tried
        conftest.TEST_PEER[0] = "192.168.1.98"
        assert _login(_browser(), "a-name-never-tried", "wrong password").status_code == 401     # another address is not blocked
    finally:
        conftest.TEST_PEER[0] = "192.168.1.50"
        auth.reset_login_limits()


# ---------------------------------------------------------------- other password paths (S-2FA-8)
def test_changing_the_password_needs_a_code_while_the_second_step_is_on(authed, tfa):
    name, secret, codes = tfa
    c = _fresh()
    c.post("/api/auth/login", json={"username": name, "password": PW})
    assert c.post("/api/auth/login/code", json={"code": codes[0]}).status_code == 200
    body = {"current_password": PW, "new_password": "another long password"}
    r = c.post("/api/auth/me/password", json=body)
    assert r.status_code == 401 and r.json()["code_required"] is True                        # a missing code
    assert auth.LIMITER.blocked(auth.limit_key("192.168.1.50", name)) is False
    r = c.post("/api/auth/me/password", json={**body, "code": "000000"})
    assert r.status_code == 401 and r.json()["code_required"] is True                        # a wrong code
    wrong = c.post("/api/auth/me/password", json={**body, "current_password": "wrong password", "code": codes[1]})
    assert wrong.status_code == 401 and "code_required" not in wrong.json()                  # the password is checked first
    assert _login(_fresh(), name, PW).json()["totp_required"] is True                        # still the old password
    r = c.post("/api/auth/me/password", json={**body, "code": codes[1]})                     # a backup code works
    assert r.status_code == 200
    assert _login(_fresh(), name, "another long password").json()["totp_required"] is True
    assert _login(_fresh(), name, PW).status_code == 401


def test_the_administrator_needs_a_code_to_change_the_password_with_the_second_step_on(authed):
    name = conftest.ADMIN
    c = _fresh()
    password = conftest.admin_password(authed)
    assert _login(c, name, password).status_code == 200
    secret = c.post("/api/auth/2fa/begin").json()["secret"]
    codes = c.post("/api/auth/2fa/enable", json={"code": totp_code(secret)}).json()["backup_codes"]
    try:
        body = {"current_password": password, "new_password": password}
        r = c.post("/api/auth/change-password", json=body)
        assert r.status_code == 401 and r.json()["code_required"] is True
        assert c.post("/api/auth/change-password", json={**body, "code": codes[0]}).status_code == 200
    finally:
        assert c.post("/api/auth/2fa/disable", json={"password": password, "code": codes[1]}).status_code == 200
        auth.reset_login_limits()
    assert c.post("/api/auth/change-password", json=body).status_code == 200                 # no second step: no code needed


def test_changing_the_password_needs_no_code_without_the_second_step(authed, member):
    c = _fresh()
    assert _login(c, member).status_code == 200
    assert c.post("/api/auth/me/password", json={"current_password": PW, "new_password": PW}).status_code == 200


# ---------------------------------------------------------------- single sign-on accounts stay as they are
def test_a_missing_id_token_is_the_modules_own_error():
    from app.aon_signin import OIDCError, id_token_from
    for answer in ({}, {"access_token": "a"}, {"id_token": ""}, {"id_token": 5}, None):
        with pytest.raises(OIDCError) as e:
            id_token_from(answer)
        assert e.value.kind == "id_token"
    assert id_token_from({"id_token": "a.b.c"}) == "a.b.c"
