"""`docker stop` during a library scan: the scan must end after the current file, keep what it has, and never
treat the files it did not reach as missing."""
import time

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app import scanner
from app.db import engine, init_db
from app.mesh_worker import MeshWorkerError
from app.models import Model3D


@pytest.fixture(autouse=True)
def _no_stop_left_behind():
    yield
    scanner.clear_stop()


@pytest.fixture
def library(monkeypatch, tmp_path):
    init_db()
    folder = tmp_path / "library"
    folder.mkdir()
    for i in range(20):
        (folder / f"stop-{i}.stl").write_bytes(b"solid test\nendsolid test\n" * (i + 1))
    monkeypatch.setattr(scanner, "LIBRARY_PATH", folder)
    monkeypatch.setattr(scanner, "INFLIGHT_MARKER", tmp_path / "scan_inflight.json")
    return folder


def test_scan_ends_after_the_current_file_and_removes_nothing(monkeypatch, library):
    seen, removed = [], []

    def upsert(session, path, rel_path, counters, **kwargs):
        seen.append(rel_path)
        if len(seen) == 3:
            scanner.request_stop()

    monkeypatch.setattr(scanner, "_upsert_path", upsert)
    monkeypatch.setattr(scanner, "_remove_missing_models", lambda session: removed.append(1))
    with Session(engine) as session:
        result = scanner.scan_library(session)

    assert len(seen) == 3
    assert removed == []
    assert result["stopped"] is True
    assert scanner.scan_is_running() is False


def test_file_whose_worker_was_stopped_is_left_for_the_next_scan(monkeypatch, library):
    calls = []

    class StoppedPool:
        budget_bytes = 1

        def run(self, fn, *args, **kwargs):          # what shutdown_worker_pools() does to a running analysis
            calls.append(fn.__name__)
            scanner.request_stop()
            raise MeshWorkerError("mesh worker process died")

    monkeypatch.setattr(scanner, "scan_worker_pool", lambda: StoppedPool())
    with Session(engine) as session:
        result = scanner.scan_library(session)
        rows = session.exec(select(Model3D).where(Model3D.path.like("stop-%"))).all()

    assert calls == ["analyze_file"]                 # no fallback, which would start a new worker
    assert rows == []                                # indexed without its measurements it would never be read again
    assert result["stopped"] is True
    assert not scanner.INFLIGHT_MARKER.exists()      # an ordinary stop is no strike against the file


def test_hashing_a_big_file_ends_early(library):
    scanner.request_stop()
    with pytest.raises(scanner.ScanStopped):
        scanner.hash_file(library / "stop-1.stl", stop=scanner.stop_requested)
    assert scanner.hash_file(library / "stop-1.stl")  # an import that is still running may finish


def test_cleanup_of_missing_models_ends_early(library):
    with Session(engine) as session:
        session.add(Model3D(filename="gone.stl", path="stop-gone.stl", extension=".stl", size_bytes=1, content_hash="x"))
        session.commit()
        scanner.request_stop()
        scanner._remove_missing_models(session)
        row = session.exec(select(Model3D).where(Model3D.path == "stop-gone.stl")).one()
        session.delete(row)
        session.commit()


def test_app_shutdown_stops_a_running_scan(monkeypatch, library):
    import app.main as main

    def slow_upsert(session, path, rel_path, counters, **kwargs):
        time.sleep(1)                                 # 20 files: 20 s when nothing stops the scan

    monkeypatch.setattr(scanner, "_upsert_path", slow_upsert)
    with TestClient(main.app):
        for _ in range(50):
            if scanner.scan_is_running():
                break
            time.sleep(0.05)
        assert scanner.scan_is_running()
        t0 = time.monotonic()
    for _ in range(100):
        if not scanner.scan_is_running():
            break
        time.sleep(0.05)
    assert time.monotonic() - t0 < 5
    assert not scanner.scan_is_running()

    scanner.clear_stop()
    monkeypatch.setattr(scanner, "_upsert_path", lambda *a, **k: None)
    scanner.request_stop()
    with TestClient(main.app):                        # a new start clears the stop
        assert scanner.stop_requested() is False
