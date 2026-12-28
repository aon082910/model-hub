"""`docker stop` with a Telegram bot set up: the bot waits up to 20 seconds for messages, and that wait (or the pause
after a failed one) must not hold up the end of the app. Python waits for running threads before the process ends, so
these tests measure a real process."""
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

HANG_SECONDS = 8                          # how long the stand-in Telegram waits; an app that waits along fails the test

APP = """
import asyncio, sys, time
from sqlmodel import Session
from app import channels, telegram_bot
from app.db import engine, init_db
from app.settings_store import set_setting

channels.TELEGRAM_API = sys.argv[1]
init_db()
with Session(engine) as session:
    set_setting(session, "telegram_token", "123:abc")
    set_setting(session, "telegram_chat_id", "111")

async def main():
    task = asyncio.create_task(telegram_bot.loop())
    await asyncio.to_thread(sys.stdin.readline)          # the test says when to stop
    print("stopping", flush=True)
    task.cancel()

asyncio.run(main())
"""


@pytest.fixture
def telegram():
    """A stand-in Telegram server. `mode` says whether it waits for messages or answers with an error."""
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length") or 0))
            self.server.asked.set()
            waits = self.server.mode == "wait"
            if waits:
                time.sleep(HANG_SECONDS)
            body = b'{"ok": true, "result": []}' if waits else b'{"ok": false, "description": "Conflict"}'
            try:
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                pass                          # the app hung up, as it should

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.block_on_close = False
    server.mode, server.asked = "wait", threading.Event()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def _seconds_to_end(server, tmp_path) -> float:
    for name in ("data", "config"):
        (tmp_path / name).mkdir()
    env = dict(os.environ, LIBRARY_PATH=str(tmp_path / "data"), CONFIG_PATH=str(tmp_path / "config"))
    app = subprocess.Popen([sys.executable, "-c", APP, f"http://127.0.0.1:{server.server_port}"], env=env, text=True,
                           cwd=Path(__file__).parent.parent, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert server.asked.wait(30), "the bot never asked for messages"
        time.sleep(0.5)                       # an error answer has been read by now
        app.stdin.write("stop\n")
        app.stdin.flush()
        assert app.stdout.readline().strip() == "stopping"
        started = time.monotonic()
        assert app.wait(30) == 0
        return time.monotonic() - started
    finally:
        app.kill()
        app.communicate()


@pytest.mark.parametrize("mode", ["wait", "error"])
def test_the_bot_does_not_hold_up_the_end_of_the_app(telegram, tmp_path, mode):
    telegram.mode = mode
    assert _seconds_to_end(telegram, tmp_path) < 4
