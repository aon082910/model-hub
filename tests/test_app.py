"""End-to-end API tests against a real (temp-dir) instance of the app.

Tests run in file order against one shared TestClient/session, mirroring how
this app has actually been manually verified during development (setup ->
login -> use the authenticated session for everything else). Not isolated
unit tests -- an integration suite that exercises the real auth gate, real
SQLite DB, and real mesh parsing.
"""
import io


ADMIN_PASSWORD = "correct horse battery staple"


def _stl_bytes(size: float = 20.0) -> bytes:
    """A minimal but valid watertight-ish single ASCII STL. Not actually
    watertight (one triangle), which is intentional for some tests; the
    watertight cube fixture below is used where real volume math matters.
    """
    return f"""solid test
facet normal 0 0 1
  outer loop
    vertex 0 0 0
    vertex {size} 0 0
    vertex 0 {size} 0
  endloop
endfacet
endsolid test
""".encode()


def _watertight_cube_stl(extents: float = 20.0) -> bytes:
    import trimesh
    mesh = trimesh.creation.box(extents=(extents, extents, extents))
    return mesh.export(file_type="stl")


# ---------- health / pre-auth ----------

def test_health(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_not_configured_initially(client):
    r = client.get("/api/auth/status")
    assert r.json()["configured"] is False and r.json()["sso"] is False


def test_protected_endpoint_blocked_before_login(client):
    r = client.get("/api/settings")
    assert r.status_code == 401


# ---------- setup / login ----------
# The administrator is AUTH_USERNAME ("admin" in tests) with no password. The first login needs the setup code
# from the log (tests read it from the announce callback) and a request from the local network.

def _claim(client, code, password=ADMIN_PASSWORD, repeat=None):
    return client.post("/api/auth/setup", json={"code": code, "password": password, "password_repeat": password if repeat is None else repeat})


def test_status_names_the_administrator_but_never_shows_the_code(client):
    from tests.conftest import setup_code
    code = setup_code(client)
    r = client.get("/api/auth/status")
    body = r.json()
    assert body["configured"] is False and body["username"] == "admin" and body["local"] is True
    assert code not in r.text and code.replace("-", "") not in r.text
    assert code not in client.get("/").text


def test_setup_rejects_short_password_and_keeps_the_code(client):
    from tests.conftest import setup_code
    code = setup_code(client)
    assert _claim(client, code, "short").status_code == 400
    assert _claim(client, code, ADMIN_PASSWORD, repeat="not the same password").status_code == 400
    assert setup_code(client) == code                           # a refused password does not use the code up (S-SETUP-9)


def test_setup_needs_the_right_code_and_the_local_network(client):
    from app import auth
    from tests.conftest import TEST_PEER, setup_code
    code = setup_code(client)
    wrong = "0000-0000-0000-0000" if code != "0000-0000-0000-0000" else "1111-1111-1111-1111"
    assert _claim(client, wrong).status_code == 401
    # a Cloudflare tunnel on the same host: the peer is the Docker bridge, with forwarding headers -> not local
    r = client.post("/api/auth/setup", json={"code": code, "password": ADMIN_PASSWORD, "password_repeat": ADMIN_PASSWORD},
                    headers={"Cf-Connecting-IP": "198.51.100.7", "X-Forwarded-For": "198.51.100.7"})
    assert r.status_code == 403
    TEST_PEER[0] = "203.0.113.20"                                 # an internet address
    try:
        assert _claim(client, code).status_code == 403
        assert client.get("/api/auth/status").json()["local"] is False
    finally:
        TEST_PEER[0] = "192.168.1.50"
    auth.reset_login_limits()


def test_setup_from_another_site_is_refused(client):
    from tests.conftest import setup_code
    r = client.post("/api/auth/setup", json={"code": setup_code(client), "password": ADMIN_PASSWORD, "password_repeat": ADMIN_PASSWORD},
                    headers={"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"})
    assert r.status_code == 403


def test_setup_creates_account(client):
    from tests.conftest import setup_code
    r = _claim(client, setup_code(client))
    assert r.status_code == 200, r.text
    assert client.get("/api/auth/status").json() == {"configured": True, "sso": False, "sso_name": "Single sign-on"}
    from sqlmodel import Session
    from app.db import engine
    from app.settings_store import get_setting
    with Session(engine) as s:
        assert get_setting(s, "auth_password_hash").startswith("$argon2id$v=19$m=19456,t=2,p=1$")
    assert client.get("/api/settings").status_code == 200     # setting the password signs in
    client.post("/api/auth/logout")


def test_setup_twice_rejected(client):
    r = _claim(client, "0000-0000-0000-0000")
    assert r.status_code == 409


def test_login_wrong_password_rejected(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": "nope"})
    assert r.status_code == 401
    # still not authenticated
    assert client.get("/api/settings").status_code == 401


def test_login_success_grants_session(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD})
    assert r.status_code == 200
    assert "modelhub_session" in r.cookies
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie.replace("Lax", "lax") and "Path=/" in cookie
    # the client persists cookies across requests from here on
    assert client.get("/api/settings").status_code == 200


# ---------- login rate limiting ----------
# 10 failures in 15 minutes per client address and user name (S-RATE-1); a success clears it (S-RATE-2).
# Exercised through HTTP from addresses of their own, so the shared client is never locked out.

def test_login_rate_limit_trips_after_max_attempts():
    from starlette.testclient import TestClient
    from app import auth
    from app.main import app
    from tests.conftest import TEST_PEER
    TEST_PEER[0] = "192.168.1.61"
    try:
        c = TestClient(app)
        for _ in range(10):
            assert c.post("/api/auth/login", json={"username": "admin", "password": "wrong password"}).status_code == 401
        r = c.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD})
        assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0          # even the right password waits
        assert c.post("/api/auth/login", json={"username": "someone-else", "password": "x"}).status_code == 401   # another name is not blocked
        TEST_PEER[0] = "192.168.1.62"
        assert TestClient(app).post("/api/auth/login", json={"username": "admin", "password": "wrong password"}).status_code == 401   # nor another address
    finally:
        TEST_PEER[0] = "192.168.1.50"
        auth.reset_login_limits()


def test_login_rate_limit_cleared_on_success():
    from app import auth
    key = "192.168.1.63|admin"
    auth.reset_login_limits()
    for _ in range(9):
        auth.LIMITER.fail(key)
    assert not auth.LIMITER.blocked(key)
    auth.LIMITER.success(key)
    auth.LIMITER.fail(key)
    assert not auth.LIMITER.blocked(key)
    auth.reset_login_limits()


# ---------- settings: reserved keys never leak ----------

def test_settings_excludes_reserved_keys(client):
    data = client.get("/api/settings").json()
    assert "auth_password_hash" not in data
    assert "auth_username" not in data
    assert "extension_api_key" not in data


def test_settings_put_ignores_reserved_keys(client):
    client.put("/api/settings", json={"auth_password_hash": "hacked", "ai_mode": "off"})
    data = client.get("/api/settings").json()
    assert data["ai_mode"] == "off"
    r = client.get("/api/settings/extension-key")
    assert r.json()["extension_api_key"] != "hacked"


# ---------- extension API key: scoped to /api/library/import only ----------

def test_extension_key_endpoint_requires_session(client):
    r = client.get("/api/settings/extension-key")
    assert r.status_code == 200
    assert len(r.json()["extension_api_key"]) > 10


def test_regenerate_extension_key_changes_value(client):
    before = client.get("/api/settings/extension-key").json()["extension_api_key"]
    after = client.post("/api/settings/regenerate-extension-key").json()["extension_api_key"]
    assert before != after


def _anon_client(client):
    """A client sharing the same running app/DB but with none of `client`'s
    session cookies -- needed to test API-key-only auth, since the shared
    `client` fixture stays logged in (via cookie) for most of this suite."""
    from starlette.testclient import TestClient
    return TestClient(client.app)


def test_api_key_works_for_import_but_nothing_else(client):
    key = client.get("/api/settings/extension-key").json()["extension_api_key"]
    anon = _anon_client(client)

    r = anon.post(
        "/api/library/import",
        headers={"X-Model-Hub-Api-Key": key},
        files={"file": ("keytest.stl", io.BytesIO(_stl_bytes(5)), "application/octet-stream")},
    )
    assert r.status_code == 200

    # same key must NOT work against an arbitrary other endpoint
    r = anon.get("/api/settings", headers={"X-Model-Hub-Api-Key": key})
    assert r.status_code == 401


def test_wrong_api_key_rejected(client):
    anon = _anon_client(client)
    r = anon.post(
        "/api/library/import",
        headers={"X-Model-Hub-Api-Key": "not-the-real-key"},
        files={"file": ("bad.stl", io.BytesIO(_stl_bytes(5)), "application/octet-stream")},
    )
    assert r.status_code == 401


# ---------- library scan / mesh parsing / duplicates ----------

def test_scan_parses_watertight_cube(client, library_path):
    import os
    with open(os.path.join(library_path, "cube.stl"), "wb") as f:
        f.write(_watertight_cube_stl(20.0))

    r = client.post("/api/library/scan")
    assert r.status_code == 200
    assert r.json()["added"] >= 1

    models = client.get("/api/library/models").json()
    cube = next(m for m in models if m["filename"] == "cube.stl")
    assert cube["is_watertight"] is True
    assert cube["volume_mm3"] == 8000.0  # 20mm cube


def test_duplicate_detection(client, library_path):
    import os, shutil
    shutil.copyfile(
        os.path.join(library_path, "cube.stl"),
        os.path.join(library_path, "cube_copy.stl"),
    )
    r = client.post("/api/library/scan")
    assert r.json()["duplicates"] >= 1

    models = client.get("/api/library/models").json()
    copy = next(m for m in models if m["filename"] == "cube_copy.stl")
    assert copy["is_duplicate_of"] is not None


# ---------- print estimate ----------

def test_estimate_heuristic(client):
    models = client.get("/api/library/models").json()
    cube = next(m for m in models if m["filename"] == "cube.stl")

    r = client.get(f"/api/library/models/{cube['id']}/estimate", params={"material": "PLA", "infill": 0.15})
    assert r.status_code == 200
    body = r.json()
    assert body["source"] == "heuristic"
    assert body["estimated_grams"] > 0
    assert body["estimated_minutes"] > 0


# ---------- filament + queue deduction ----------

def test_queue_done_deducts_filament_exactly_once(client):
    models = client.get("/api/library/models").json()
    cube = next(m for m in models if m["filename"] == "cube.stl")

    fil = client.post("/api/filament", json={
        "material": "PLA", "brand": "Test", "color": "Red",
        "spool_weight_g": 1000, "remaining_g": 1000,
    }).json()

    item = client.post("/api/queue", json={
        "model_id": cube["id"], "filament_id": fil["id"],
        "estimated_grams": 10.0, "estimated_minutes": 20.0,
    }).json()

    client.patch(f"/api/queue/{item['id']}", json={"status": "done"})
    remaining_after_first = next(
        f for f in client.get("/api/filament").json() if f["id"] == fil["id"]
    )["remaining_g"]
    assert remaining_after_first == 990.0

    # marking done again (already done -> done) must not deduct a second time
    client.patch(f"/api/queue/{item['id']}", json={"status": "done"})
    remaining_after_second = next(
        f for f in client.get("/api/filament").json() if f["id"] == fil["id"]
    )["remaining_g"]
    assert remaining_after_second == 990.0


# ---------- account / logout ----------

def test_change_password_wrong_current_rejected(client):
    r = client.post("/api/auth/change-password", json={
        "current_password": "wrong", "new_password": "new password long enough",
    })
    assert r.status_code == 401


def test_change_password_success(client):
    r = client.post("/api/auth/change-password", json={
        "current_password": ADMIN_PASSWORD, "new_password": "new password long enough",
    })
    assert r.status_code == 200
    # old password no longer works
    r = client.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD})
    assert r.status_code == 401
    # new password does
    r = client.post("/api/auth/login", json={"username": "admin", "password": "new password long enough"})
    assert r.status_code == 200


def test_logout_revokes_session(client):
    client.post("/api/auth/logout")
    assert client.get("/api/settings").status_code == 401
