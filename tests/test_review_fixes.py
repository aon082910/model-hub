"""Review of 2026-12-31: names put into the page as HTML, orders without an order number, uploads held in memory."""
import io
import json
import re
import shutil
import subprocess
import uuid
import zipfile
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parent.parent / "app" / "static" / "app.js"
EVIL = '<img src=x onerror="alert(1)">'


# ---------------------------------------------------------------- app.js: text from people is never HTML
def _function(name: str) -> str:
    """The source of one top-level function of app.js."""
    js = APP_JS.read_text(encoding="utf-8")
    start = re.search(rf"^(async )?function {name}\(", js, re.M).start()
    return js[start:js.index("\n}\n", start) + 3]


HARNESS = """
const elements = {};
const element = () => ({ innerHTML: '', textContent: '', value: '', options: [], dataset: {}, style: {},
  classList: { add() {}, remove() {}, toggle() {}, contains: () => false }, addEventListener() {}, appendChild() {}, after() {}, insertAdjacentHTML() {},
  querySelector: () => element(), querySelectorAll: () => [] });
const $ = s => (elements[s] = elements[s] || element());
const $$ = () => [];
const fetch = async url => {
  const key = Object.keys(ANSWERS).filter(k => url.startsWith(k)).sort((a, b) => b.length - a.length)[0];
  return { ok: key !== undefined, status: key === undefined ? 404 : 200, json: async () => ANSWERS[key] };
};
const document = { querySelector: () => element(), querySelectorAll: () => [], createElement: () => element() };
"""


def _rendered(functions, answers: dict, call: str, extra: str = "") -> dict:
    """Run the page's own functions in Node against made-up answers; returns {selector: the HTML it was given}."""
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is not installed")
    script = (f"const ANSWERS = {json.dumps(answers)};\n" + HARNESS + extra + "\n".join(_function(f) for f in ("esc", *functions))
              + f"\n(async () => {{ await {call}; console.log(JSON.stringify(Object.fromEntries(Object.entries(elements).map(([k, v]) => [k, v.innerHTML])))); }})()"
              + ".catch(e => { console.error(e); process.exit(1); });")
    done = subprocess.run([node, "-"], input=script, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _is_text(html: str) -> None:
    assert "<img src=x" not in html, html
    assert "&lt;img src=x" in html, html          # it is shown, as text


def test_a_smart_collection_name_is_shown_as_text():
    page = _rendered(["loadCollections"], {"/api/collections": [], "/api/collections/smart": [{"id": 1, "name": EVIL}]}, "loadCollections()")
    _is_text(page["#smart-collections-list"])


@pytest.mark.parametrize("field", ["material", "brand", "color", "remaining_g", "spool_weight_g", "cost"])
def test_a_spool_is_shown_as_text(field):
    spool = {"id": 1, "material": "PLA", "brand": "Acme", "color": "red", "remaining_g": 500, "spool_weight_g": 1000, "cost": 20, field: EVIL}
    page = _rendered(["dryingText", "loadFilament"], {"/api/filament": [spool], "/api/filament/drying/overview": {}, "/api/slots": {"printers": []}},
                     "loadFilament()", "const NFC_OK = false;\n")
    _is_text(page["#filament-table tbody"])


@pytest.mark.parametrize("field", ["filename", "estimated_grams", "position"])
def test_a_queue_entry_is_shown_as_text(field):
    job = {"id": 1, "model_id": 7, "position": 0, "status": "queued", "estimated_grams": 5}
    model = {"id": 7, "filename": "cube.stl"}
    (model if field == "filename" else job)[field] = EVIL
    answers = {"/api/queue": [job], "/api/library/models": [model], "/api/queue/summary": {"printers": []}, "/api/slots": {"printers": []},
               "/api/queue/suggestions": {}, "/api/queue/holds": {}, "/api/fit/queue": {}}
    extra = """
const budgetChoices = async () => [], loadHints = async () => ({}), canRunPrinters = () => false, showQueueView = () => {}, loadPrinters = () => {}, loadSlicerInbox = () => {}, renderTimeline = () => {}, renderSlotsPanel = () => {}, loadMaintenance = () => {}, requiresText = () => '';
const currentUser = { role: 'admin' };
"""
    page = _rendered(["loadQueue"], answers, "loadQueue()", extra)
    _is_text(page["#queue-list"])


# Text typed by people, and the numbers of spools and queue entries (the API keeps whatever it is sent), as a bare ${x.field} in a template with HTML in it.
TYPED = "name|filename|title|material|brand|color|notes|label|customer|contact|designer|license|description|vendor|reference|remaining_g|spool_weight_g|estimated_grams|position|model_id"
PLAIN_TEXT = ("textContent", "fetch(", "document.title", "confirm(", "prompt(", "label:", "title:", "new Option(", "bits.push(", "problems.push(", "loadedIn[",
              "const grams = est", 'data-field="${f.name}"', "_${f.name}`]")         # the last two: the names of the sites' settings, from Model Hub itself


def test_no_template_puts_typed_text_into_the_page_unescaped():
    raw = re.compile(r"\$\{\s*(?:\w+ \? )?\w+(?:\.\w+)*\.(?:" + TYPED + r")(?: (?:\|\||\?\?) ''| : [^}]*)?\s*\}")
    found = []
    for number, line in enumerate(APP_JS.read_text(encoding="utf-8").splitlines(), 1):
        if not any(p in line for p in PLAIN_TEXT):
            found += [f"{number}: {m.group(0)}" for m in raw.finditer(line)]
    assert not found, "escape these with esc(): " + "; ".join(found)


# ---------------------------------------------------------------- orders from a sheet without an order-number column
def _import_orders(c, text: str) -> dict:
    r = c.post("/api/orders/import", files={"file": ("orders.csv", text.encode(), "text/csv")})
    assert r.status_code == 200, r.text
    return r.json()


def test_a_second_sheet_without_order_numbers_is_imported_too(authed):
    tag = uuid.uuid4().hex[:6]
    header = "Item Name,Quantity,Buyer\n"
    one = header + f"Hook {tag},1,Ann {tag}\nHook {tag},1,Ann {tag}\nVase {tag},2,Bob {tag}\n"
    two = header + f"Lamp {tag},1,Cid {tag}\n"
    try:
        first = _import_orders(authed, one)
        assert len(first["orders"]) == 3 and first["skipped"] == []           # two equal rows are two orders
        second = _import_orders(authed, two)
        assert [o["customer"] for o in second["orders"]] == [f"Cid {tag}"] and second["skipped"] == []
        again = _import_orders(authed, one)
        assert again["orders"] == [] and len(again["skipped"]) == 3           # the same sheet twice still makes no copies
        longer = _import_orders(authed, one + f"Bowl {tag},1,Dee {tag}\n")    # the sheet of a running month: only its new row
        assert [o["customer"] for o in longer["orders"]] == [f"Dee {tag}"] and len(longer["skipped"]) == 3
    finally:
        for o in authed.get("/api/orders").json()["orders"]:
            if tag in o["customer"]:
                authed.delete(f"/api/orders/{o['id']}")


# ---------------------------------------------------------------- uploads go to disk piece by piece
def _stl(size: int) -> bytes:
    return (f"solid t\nfacet normal 0 0 1\n outer loop\n  vertex 0 0 0\n  vertex {size} 0 0\n  vertex 0 {size} 0\n"
            " endloop\nendfacet\nendsolid t\n").encode()


@pytest.fixture()
def no_whole_reads(monkeypatch):
    """Reading an upload or a kept file whole is an error."""
    from starlette.datastructures import UploadFile

    real = UploadFile.read

    async def read(self, size: int = -1):
        assert size is not None and 0 <= size <= 16 * 1024 * 1024, "the whole upload was read into memory"
        return await real(self, size)

    monkeypatch.setattr(UploadFile, "read", read)


@pytest.mark.parametrize("path", ["/api/library/import", "/share-target"])
def test_an_upload_is_never_whole_in_memory(authed, library_path, no_whole_reads, path):
    tag = uuid.uuid4().hex[:6]
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("inside.stl", _stl(21))
    for name, content in ((f"stream_{tag}.stl", _stl(22)), (f"stream_{tag}.zip", archive.getvalue())):
        r = authed.post(path, files={"file": (name, content, "application/octet-stream")}, follow_redirects=False)
        assert r.status_code in (200, 303), r.text
    imported = Path(library_path) / "imported"
    assert (imported / f"stream_{tag}.stl").read_bytes() == _stl(22)
    assert (imported / f"stream_{tag}" / "inside.stl").read_bytes() == _stl(21)
    assert list(imported.rglob("*.part")) == []


def test_a_failed_upload_leaves_nothing_in_the_library(authed, library_path):
    from sqlmodel import Session

    from app.db import engine
    from app.scanner import import_uploaded_file

    class Broken(io.BytesIO):
        def read(self, *args):
            raise OSError("disk full")

    tag = uuid.uuid4().hex[:6]
    with Session(engine) as session, pytest.raises(OSError):
        import_uploaded_file(session, f"broken_{tag}.stl", Broken())
    assert [p for p in Path(library_path).rglob("*") if tag in p.name or p.suffix == ".part"] == []


def test_a_model_from_the_slicer_inbox_is_not_read_whole(authed, library_path, monkeypatch):
    from sqlmodel import Session

    from app import print_files
    from app.db import engine
    from app.models import SlicerUpload

    tag = uuid.uuid4().hex[:6]
    print_files.PRINT_DIR.mkdir(parents=True, exist_ok=True)
    stored = f"{uuid.uuid4().hex}.3mf"
    print_files.stored_path(stored).write_bytes(b"invented 3mf " + tag.encode())
    with Session(engine) as session:
        row = SlicerUpload(filename=f"inbox_{tag}.3mf", stored_name=stored, kind="3mf", size_bytes=19, sha256=tag)
        session.add(row)
        session.commit()
        upload_id = row.id

    def refuse(self):
        raise AssertionError("the whole file was read into memory")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", refuse)
        r = authed.post(f"/api/slicer-inbox/{upload_id}/new-model")
    assert r.status_code == 200, r.text
    assert (Path(library_path) / "imported" / f"inbox_{tag}.3mf").read_bytes() == b"invented 3mf " + tag.encode()
