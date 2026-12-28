import asyncio
import hashlib
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware

from app.db import init_db, engine
from app.config import SCAN_INTERVAL_SECONDS
from app.routers import library, tags, collections, filament, inventory, projects, sources, source_match, discover, wishlist, backup, prints, duplicates, designers, source_updates, users, printers, bulk, saved_searches, families, shares, labels, system, stats, tokens, print_files, activity, library_io, filing_rules, estimates, planner, slots, maintenance, slicer_links, fit, offsite_router, costs, orders, spoolman_router, share_target, creators, storage_router, favorites, profiles, status_page, budgets, sensors_router, analytics, stock_router, attachments_router, datasets_router, virtual_printer, metrics_router, shop_router, quote_router, camera_wall_router, access_router, nfc_router, invoices_router, purchasing_router, queue, settings, ai, slicer, auth_router
from app.routers import bambu_send
from app.auth import path_requires_auth, current_user, forbidden_reason, ensure_extension_api_key, ensure_setup, seed_admin, warn_retired_settings, check_write, apply_env_password

logging.basicConfig(level=logging.INFO)
from app import logbuffer
logbuffer.install()                       # the last log lines can be read in Settings and go in a support bundle
logger = logging.getLogger("modelhub")

@asynccontextmanager
async def lifespan(app):
    from app import scanner
    scanner.clear_stop()
    init_db()
    from sqlmodel import Session
    with Session(engine) as session:
        seed_admin(session)
        ensure_extension_api_key(session)
        warn_retired_settings()
        apply_env_password(session)              # S-ACCT-5: a password still in AUTH_PASSWORD is cleared
        from app import signin
        signin.upgrade_settings(session)          # the single sign-on callback address is a setting from 3.1 (S-OIDC-9)
        signin.ensure_key(session)                # the key for authenticator secrets, made here and never by reset-password (S-2FA-9)
        ensure_setup(session)                     # prints the first-login code to the log while the administrator has no password
    tasks = [asyncio.create_task(_background_scan_loop())]
    if not os.environ.get("MODELHUB_DISABLE_SCHEDULER"):          # (tests switch the timers off)
        from app import scheduler
        tasks.append(asyncio.create_task(scheduler.loop()))
        from app import telegram_bot
        tasks.append(asyncio.create_task(telegram_bot.loop()))
    yield
    scanner.request_stop()                         # first: the process waits for the scan thread before it ends
    for task in tasks:
        task.cancel()
    from app.mesh_worker import shutdown_worker_pools
    shutdown_worker_pools()


app = FastAPI(title="Model Hub", lifespan=lifespan)

# Permissive CORS: this app is meant to run on a private LAN/Unraid host, and the
# Model Hub browser extension (running as an extension background worker, on an
# origin the admin doesn't control) needs to POST imports to it.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router.router)
app.include_router(library.router)
app.include_router(tags.router)
app.include_router(collections.router)
app.include_router(filament.router)
app.include_router(projects.router)
app.include_router(inventory.router)
app.include_router(sources.router)
app.include_router(source_match.router)
app.include_router(discover.router)
app.include_router(wishlist.router)
app.include_router(backup.router)
app.include_router(prints.router)
app.include_router(duplicates.router)
app.include_router(designers.router)
app.include_router(source_updates.router)
app.include_router(users.router)
app.include_router(printers.router)
app.include_router(bambu_send.router)
app.include_router(bulk.router)
app.include_router(saved_searches.router)
app.include_router(families.router)
app.include_router(shares.router)
app.include_router(shares.public_router)
app.include_router(labels.router)
app.include_router(system.router)
app.include_router(stats.router)
app.include_router(tokens.router)
app.include_router(print_files.router)
app.include_router(activity.router)
app.include_router(library_io.router)
app.include_router(filing_rules.router)
app.include_router(estimates.router)
app.include_router(planner.router)
app.include_router(slots.router)
app.include_router(maintenance.router)
app.include_router(slicer_links.router)
app.include_router(fit.router)
app.include_router(offsite_router.router)
app.include_router(costs.router)
app.include_router(share_target.router)
app.include_router(favorites.router)
app.include_router(profiles.router)
app.include_router(budgets.router)
app.include_router(sensors_router.router)
app.include_router(analytics.router)
app.include_router(datasets_router.router)
app.include_router(virtual_printer.public_router)
app.include_router(metrics_router.router)
app.include_router(virtual_printer.router)
app.include_router(virtual_printer.settings_router)
app.include_router(stock_router.router)
app.include_router(attachments_router.router)
app.include_router(status_page.router)
app.include_router(status_page.public_router)
app.include_router(shop_router.router)
app.include_router(shop_router.public_router)
app.include_router(quote_router.public_router)
app.include_router(camera_wall_router.router)
app.include_router(camera_wall_router.public_router)
app.include_router(access_router.router)
app.include_router(nfc_router.router)
app.include_router(invoices_router.router)
app.include_router(invoices_router.customers)
app.include_router(purchasing_router.router)
app.include_router(creators.router)
app.include_router(storage_router.router)
app.include_router(orders.router)
app.include_router(spoolman_router.router)
app.include_router(slicer_links.public_router)
app.include_router(queue.router)
app.include_router(settings.router)
app.include_router(ai.router)
app.include_router(slicer.router)


@app.middleware("http")
async def auth_gate(request: Request, call_next):
    # let CORS preflights through unauthenticated -- the browser never attaches
    # cookies/headers to an OPTIONS preflight, so gating it here would just
    # break cross-origin POSTs (the extension) before CORS gets to answer them
    if request.method != "OPTIONS" and path_requires_auth(request.url.path):
        from sqlmodel import Session
        with Session(engine) as session:
            user = current_user(request, session)
            if user is None:
                ensure_setup(session)             # notices a reset-password run from the command line (S-SETUP-7)
        if user is None:
            return JSONResponse({"detail": "Not authenticated"}, status_code=401)
        if user.get("via") in ("session", "proxy") and not check_write(request):
            return JSONResponse({"detail": "Cross-site request refused"}, status_code=403)    # S-CSRF-4, 1, 6, 2
        reason = forbidden_reason(user, request.method, request.url.path)
        if reason:
            return JSONResponse({"detail": reason}, status_code=403)
        request.state.user = user
    return await call_next(request)

STATIC_DIR = Path(__file__).parent / "static"

# The app's own scripts/styles (not vendor/, which only changes with a rewrite)
# get a ?v=<content hash> in index.html, so an upgrade changes their URLs and
# browsers can't keep running the previous release's JavaScript.
VERSIONED_ASSETS = ("style.css", "library-controls.js", "thumbnail-controls.js", "app.js")


def _asset_version() -> str:
    digest = hashlib.sha1()
    for name in VERSIONED_ASSETS:
        digest.update((STATIC_DIR / name).read_bytes())
    return digest.hexdigest()[:10]


def _render_index() -> str:
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    version = _asset_version()
    for name in VERSIONED_ASSETS:
        html = html.replace(f'"/assets/{name}"', f'"/assets/{name}?v={version}"')
    return html


INDEX_HTML = _render_index()


class RevalidatingStaticFiles(StaticFiles):
    """Static files that browsers must revalidate (ETag -> cheap 304) before
    reuse, so unversioned URLs such as vendor/ can't go stale either."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/assets", RevalidatingStaticFiles(directory=STATIC_DIR), name="assets")


@app.get("/")
def index():
    # no-cache: the page that carries the version tokens must itself never be stale
    return HTMLResponse(INDEX_HTML, headers={"Cache-Control": "no-cache"})


@app.get("/manifest.webmanifest")
def web_manifest():
    return FileResponse(STATIC_DIR / "pwa" / "manifest.webmanifest", media_type="application/manifest+json",
                        headers={"Cache-Control": "no-cache"})


@app.get("/sw.js")
def service_worker():
    # served from the root so it may control the whole app; never cached, so an upgrade replaces it
    return FileResponse(STATIC_DIR / "pwa" / "sw.js", media_type="text/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.get("/api/health")
def health():
    # the container's health check calls this every 30 seconds, so a reset-password run is noticed even with no visitor
    from sqlmodel import Session
    with Session(engine) as session:
        ensure_setup(session)
    return {"status": "ok"}


def _run_scan():
    """Run one library scan outside the asyncio event loop."""
    from sqlmodel import Session
    from app.scanner import scan_library
    from app.notify import notify_event

    with Session(engine) as session:
        result = scan_library(session)
        if result.get("added") and not result.get("stopped"):
            notify_event(session, "new_files", "Model Hub: new files", f"{result['added']} new model(s) added to your library.")
        return result


async def _background_scan_loop():
    from app.scanner import ScanAlreadyRunning

    while True:
        try:
            # scan_library performs blocking filesystem, hashing, mesh parsing,
            # thumbnail rendering, and SQLite work. Run it in a worker thread so
            # Uvicorn can finish startup and continue servicing HTTP requests.
            result = await asyncio.to_thread(_run_scan)
            logger.info("Background scan: %s", result)
        except ScanAlreadyRunning:
            logger.info("Background scan skipped: library scan already in progress")
        except Exception:
            logger.exception("Background scan failed")
        await asyncio.sleep(SCAN_INTERVAL_SECONDS)
