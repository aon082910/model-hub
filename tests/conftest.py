import os
import sys
import tempfile

import pytest

# pytest loads this file as "conftest"; tests import helpers from "tests.conftest". Make both names one module, so the
# captured setup codes and the test peer address are shared.
sys.modules.setdefault("tests.conftest", sys.modules[__name__])

# Must be set before app.config (and anything importing it) is ever imported --
# config.py reads these at import time to compute LIBRARY_PATH/CONFIG_PATH/DB_PATH.
_tmp = tempfile.mkdtemp(prefix="modelhub-test-")
os.environ["LIBRARY_PATH"] = os.path.join(_tmp, "data")
os.environ["CONFIG_PATH"] = os.path.join(_tmp, "config")
os.makedirs(os.environ["LIBRARY_PATH"], exist_ok=True)
os.makedirs(os.environ["CONFIG_PATH"], exist_ok=True)
# effectively disable the background scan loop firing mid-suite
os.environ["SCAN_INTERVAL_SECONDS"] = "999999"
# the scheduled jobs (backups, printer polling, designer checks) are driven by hand in tests
os.environ["MODELHUB_DISABLE_SCHEDULER"] = "1"
# the administrator's name (AoN Sign-In S-ACCT-1); no proxy is trusted unless a test says so
os.environ["AUTH_USERNAME"] = "admin"
for _name in ("TRUSTED_PROXIES", "CORS_ORIGINS", "AUTH_PASSWORD", "TRUST_PROXY_HEADERS"):
    os.environ.pop(_name, None)

ADMIN = "admin"
ADMIN_PASSWORD = "correct horse battery staple"

# ---- every TestClient looks like a browser on the LAN ------------------------------------------------------
# Starlette's TestClient reports the peer "testclient" (not an address, so never local) and sends no Sec-Fetch-Site.
# Tests change TEST_PEER[0] to act from another address (for the rate limit, or to be "not local").
from starlette.testclient import TestClient as _TestClient

TEST_PEER = ["192.168.1.50"]
_original_init = _TestClient.__init__


def _client_init(self, app, *args, headers=None, **kwargs):
    async def as_lan_browser(scope, receive, send):
        if scope.get("type") in ("http", "websocket") and (scope.get("client") or ("",))[0] == "testclient":
            scope = dict(scope, client=(TEST_PEER[0], 50000))
        await app(scope, receive, send)

    as_lan_browser.wrapped_app = app
    sent = {"Sec-Fetch-Site": "same-origin"}
    sent.update(headers or {})
    _original_init(self, as_lan_browser, *args, headers=sent, **kwargs)


_TestClient.__init__ = _client_init

# ---- setup codes go to the log only; tests read them from the announce callback (S-SETUP-8) -----------------
from app import auth as _auth  # noqa: E402  (after the environment above)

CODES = []


def _capture_code(code):
    CODES.append(code)


_auth.announce_setup_code = _capture_code


def setup_code(client) -> str:
    """The newest setup code: asking for the status makes one if none is waiting."""
    client.get("/api/auth/status")
    assert CODES, "no setup code was announced"
    return CODES[-1]


def claim_admin(client, password=ADMIN_PASSWORD):
    """Set the administrator's first password (this also signs the client in)."""
    return client.post("/api/auth/setup", json={"code": setup_code(client), "password": password, "password_repeat": password})


@pytest.fixture(scope="session")
def library_path():
    return os.environ["LIBRARY_PATH"]


@pytest.fixture(scope="session")
def client():
    from starlette.testclient import TestClient
    from app.main import app

    with TestClient(app) as c:
        yield c


# The administrator's password, however earlier tests left it (test_app.py changes it), most likely first.
KNOWN_ACCOUNTS = [
    (ADMIN, "new password long enough"),                      # test_app.py (after its password change)
    (ADMIN, ADMIN_PASSWORD),                                  # set here when nothing else has
]


def ensure_authenticated(client):
    """Log the shared client in, however the earlier tests left it: logged in,
    logged out, or not set up at all. Works for any subset of the suite."""
    if client.get("/api/settings").status_code == 200:
        return client
    _auth.reset_login_limits()
    if not client.get("/api/auth/status").json().get("configured"):
        r = claim_admin(client)
        assert r.status_code == 200, r.text
        return client
    for username, password in KNOWN_ACCOUNTS:
        if client.post("/api/auth/login", json={"username": username, "password": password}).status_code == 200:
            _auth.reset_login_limits()
            return client
    raise AssertionError("could not log in as any known test account")


def admin_password(client) -> str:
    """The administrator's current password (signs a throwaway client in to find it)."""
    from app.main import app
    ensure_authenticated(client)
    for _, password in KNOWN_ACCOUNTS:
        if _TestClient(app).post("/api/auth/login", json={"username": ADMIN, "password": password}).status_code == 200:
            _auth.reset_login_limits()
            return password
    raise AssertionError("no known administrator password")


@pytest.fixture()
def authed(client):
    return ensure_authenticated(client)
