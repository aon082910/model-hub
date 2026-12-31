import csv
import hashlib
import io
import json
import re
from datetime import date, datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlmodel import Session, select

from app import activity, costing
from app.db import get_session
from app.models import Model3D, Order, OrderItem, QueueItem

router = APIRouter(prefix="/api/orders", tags=["orders"])

STATUSES = ("quote", "accepted", "printing", "ready", "delivered", "cancelled")
MAX_ORDERS = 2000
MAX_UNITS_QUEUED = 500


def _date(value) -> Optional[str]:
    if value in (None, ""):
        return None
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise HTTPException(400, "The date must look like 2026-10-31")
    try:
        date.fromisoformat(value)
    except ValueError:
        raise HTTPException(400, "That is not a real date")
    return value


def _text(value, name: str, limit: int, required: bool = False) -> Optional[str]:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise HTTPException(400, f"{name} is needed")
        return None
    if not isinstance(value, str):
        raise HTTPException(400, f"{name} must be text")
    return value.strip()[:limit]


def _quantity(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 10000:
        raise HTTPException(400, "quantity must be a whole number from 1 to 10000")
    return value


def _price(value) -> Optional[float]:
    if value in (None, ""):
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 10_000_000:
        raise HTTPException(400, "unit_price must be an amount of money")
    return round(float(value), 2)


def _item_json(session: Session, item: OrderItem, names: dict, units: dict) -> dict:
    defaults = costing.defaults_for(session, item.model_id)
    q = None
    if defaults["grams"] is not None and defaults["minutes"] is not None:
        q = costing.quote(session, defaults["grams"], defaults["minutes"], defaults["filament_id"], item.quantity)
    suggested = q["unit"]["price"] if q else None
    used = item.unit_price if item.unit_price is not None else suggested
    queued = units.get(item.id, {"queued": 0, "done": 0})
    discount = item.discount_pct or 0
    return {"id": item.id, "model_id": item.model_id, "filename": names.get(item.model_id), "quantity": item.quantity, "unit_price": item.unit_price, "discount_pct": item.discount_pct,
            "suggested_price": suggested, "price_used": used, "line_price": round(used * item.quantity * (1 - discount / 100), 2) if used is not None else None,
            "line_cost": q["total"]["cost"] if q else None, "units_queued": queued["queued"], "units_done": queued["done"], "from_stock": item.from_stock or 0, "estimated": q is not None}


def _unit_counts(session: Session, order_id: int) -> dict:
    counts: dict = {}
    for q in session.exec(select(QueueItem).where(QueueItem.order_id == order_id)).all():
        c = counts.setdefault(q.order_item_id, {"queued": 0, "done": 0})
        if q.status != "failed":
            c["queued"] += 1
        if q.status == "done":
            c["done"] += 1
    for item in session.exec(select(OrderItem).where(OrderItem.order_id == order_id, OrderItem.from_stock.is_not(None))).all():
        if item.from_stock:                                       # units taken from the shelf count as printed and queued
            c = counts.setdefault(item.id, {"queued": 0, "done": 0})
            c["queued"] += item.from_stock
            c["done"] += item.from_stock
    return counts


def _order_json(session: Session, order: Order, with_items: bool = True) -> dict:
    items = session.exec(select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.id)).all()
    names = {m.id: m.filename for m in session.exec(select(Model3D).where(Model3D.id.in_({i.model_id for i in items} or {0}))).all()}
    units = _unit_counts(session, order.id)
    rows = [_item_json(session, i, names, units) for i in items]
    wanted = sum(r["quantity"] for r in rows)
    done = sum(r["units_done"] for r in rows)
    price = sum(r["line_price"] for r in rows if r["line_price"] is not None)
    cost = sum(r["line_cost"] for r in rows if r["line_cost"] is not None)
    suggested = order.status
    if wanted and done >= wanted and order.status in ("accepted", "printing"):
        suggested = "ready"
    elif done and order.status == "accepted":
        suggested = "printing"
    out = {"id": order.id, "customer": order.customer, "contact": order.contact, "status": order.status, "due_date": order.due_date, "notes": order.notes,
           "paid": order.paid, "cost_centre_id": order.cost_centre_id, "created_at": order.created_at.isoformat(), "quote_path": f"/quote/{order.public_token}" if order.public_token else None, "units": wanted, "units_done": done,
           "price": round(price, 2), "cost": round(cost, 2), "profit": round(price - cost, 2), "suggested_status": suggested,
           "overdue": bool(order.due_date and order.due_date < date.today().isoformat() and order.status in ("quote", "accepted", "printing"))}
    from app.models import Invoice
    live = session.exec(select(Invoice).where(Invoice.order_id == order.id, Invoice.status != "void").order_by(Invoice.id.desc())).first()
    if live:
        from app import invoices
        out["invoice"] = {"id": live.id, "number": live.number, "status": live.status, "total": live.total, "balance": invoices.balance(session, live), "due_on": live.due_on}
    else:
        out["invoice"] = None
    if with_items:
        out["items"] = rows
    return out


def advance_order(session: Session, order_id: int) -> None:
    """After a print of an order finished: the order is *printing* once something is done and *ready* when every unit is (nothing else is changed)."""
    order = session.get(Order, order_id)
    if not order or order.status not in ("accepted", "printing"):
        return
    wanted = sum(i.quantity for i in session.exec(select(OrderItem).where(OrderItem.order_id == order_id)).all())
    done = sum(c["done"] for c in _unit_counts(session, order_id).values())
    new = "ready" if wanted and done >= wanted else "printing" if done and order.status == "accepted" else order.status
    if new != order.status:
        order.status = new
        session.add(order)
        if new == "ready":
            from app.notify import notify_event
            notify_event(session, "print_done", "Model Hub: an order is ready", f"The order for {order.customer} has all its prints.")


@router.get("")
def list_orders(status: Optional[str] = None, session: Session = Depends(get_session)):
    stmt = select(Order).order_by(Order.id.desc())
    if status:
        if status not in STATUSES:
            raise HTTPException(400, "Unknown status")
        stmt = stmt.where(Order.status == status)
    return {"orders": [_order_json(session, o, with_items=False) for o in session.exec(stmt).all()], "statuses": list(STATUSES)}


@router.post("")
def create_order(payload: dict, request: Request, session: Session = Depends(get_session)):
    if len(session.exec(select(Order.id)).all()) >= MAX_ORDERS:
        raise HTTPException(400, f"At most {MAX_ORDERS} orders")
    order = Order(customer=_text(payload.get("customer"), "customer", 120, True), contact=_text(payload.get("contact"), "contact", 200),
                  due_date=_date(payload.get("due_date")), notes=_text(payload.get("notes"), "notes", 4000))
    items = payload.get("items") or []
    if not isinstance(items, list) or len(items) > 100:
        raise HTTPException(400, "items must be a list of at most 100 models")
    checked = []
    for row in items:
        if not isinstance(row, dict) or not isinstance(row.get("model_id"), int) or not session.get(Model3D, row["model_id"]):
            raise HTTPException(400, "Each item needs the id of a model in the library")
        checked.append((row["model_id"], _quantity(row.get("quantity", 1)), _price(row.get("unit_price"))))
    session.add(order)
    session.commit()
    session.refresh(order)
    for model_id, quantity, price in checked:
        session.add(OrderItem(order_id=order.id, model_id=model_id, quantity=quantity, unit_price=price))
    session.commit()
    activity.record(session, activity.actor_of(request), "order", f"Started an order for {order.customer}")
    return _order_json(session, order)


def _get(session: Session, order_id: int) -> Order:
    order = session.get(Order, order_id)
    if not order:
        raise HTTPException(404, "Not found")
    return order


HEADERS = {
    "order": ("order id", "order number", "order #", "order no", "order", "name", "id"),
    "customer": ("shipping name", "ship name", "full name", "billing name", "buyer", "customer name", "customer", "buyer name"),
    "contact": ("email", "buyer email", "customer email", "billing email"),
    "item": ("lineitem name", "item name", "product name", "title", "item", "product"),
    "sku": ("lineitem sku", "sku", "product sku", "variation sku"),
    "quantity": ("lineitem quantity", "quantity", "qty", "quantity ordered"),
    "price": ("lineitem price", "item price", "price", "item cost", "unit price", "price per item"),
}
MAX_IMPORT_BYTES = 2 * 1024 * 1024
MAX_IMPORT_ROWS = 3000


def _columns(header: list) -> dict:
    names = {h.strip().lower(): h for h in header if h}
    found = {}
    for key, options in HEADERS.items():
        for option in options:
            if option in names:
                found[key] = names[option]
                break
    return found


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def _match_model(models: list, sku: str, title: str) -> Optional[Model3D]:
    """A library model for a shop line: its SKU equal to the model's file name, else its title containing or contained in the file name (only if exactly one fits)."""
    stems = [(m, _norm(m.filename.rsplit(".", 1)[0])) for m in models]
    for wanted in (_norm(sku), _norm(title)):
        if wanted and len(wanted) >= 3:
            exact = [m for m, stem in stems if stem == wanted]
            if len(exact) == 1:
                return exact[0]
    wanted = _norm(title)
    if len(wanted) >= 4:
        near = [m for m, stem in stems if len(stem) >= 4 and (stem in wanted or wanted in stem)]
        if len(near) == 1:
            return near[0]
    return None


def _money(text) -> Optional[float]:
    match = re.search(r"\d+(?:[.,]\d{1,2})?", str(text or "").replace(" ", ""))
    return round(float(match.group(0).replace(",", ".")), 2) if match else None


def _row_key(row: dict, seen: dict) -> str:
    """The key of a line without an order number: made from everything in it, so the same export twice makes no copies and another export is not mistaken
    for it. Equal lines in one file are separate orders (the second gets "-2")."""
    text = json.dumps(sorted([str(k), str(v or "").strip()] for k, v in row.items()))
    digest = hashlib.sha256(text.encode()).hexdigest()[:16]
    seen[digest] = seen.get(digest, 0) + 1
    return f"row-{digest}" + (f"-{seen[digest]}" if seen[digest] > 1 else "")


@router.post("/import")
async def import_orders(request: Request, session: Session = Depends(get_session)):
    """Turn a shop's order export (Shopify, Etsy, WooCommerce, eBay or any spreadsheet with similar columns) into orders: one per order number (one per line if there is none),
    their lines matched to library models by SKU or title. Lines that match nothing are kept in the order's notes. ?dry=true only reports."""
    form = await request.form()
    upload = form.get("file")
    if upload is None or not hasattr(upload, "read"):
        raise HTTPException(400, "Choose the CSV file from your shop")
    raw = await upload.read(MAX_IMPORT_BYTES + 1)
    if len(raw) > MAX_IMPORT_BYTES:
        raise HTTPException(400, "That file is larger than 2 MB")
    dry = request.query_params.get("dry") == "true"
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    reader = csv.DictReader(io.StringIO(text))
    cols = _columns(reader.fieldnames or [])
    if "item" not in cols and "sku" not in cols:
        raise HTTPException(400, "No column for the item or its SKU was found. Expected headers like Lineitem name, Item Name or SKU")
    groups: dict = {}
    seen: dict = {}
    for n, row in enumerate(reader):
        if n >= MAX_IMPORT_ROWS:
            break
        get = lambda key: (row.get(cols[key]) or "").strip() if key in cols else ""
        key = get("order") or _row_key(row, seen)
        g = groups.setdefault(key, {"customer": "", "contact": "", "lines": []})
        g["customer"] = g["customer"] or get("customer")
        g["contact"] = g["contact"] or get("contact")
        qty = _money(get("quantity")) or 1
        g["lines"].append({"item": get("item"), "sku": get("sku"), "quantity": max(1, min(10000, int(qty))), "price": _money(get("price"))})
    from app import shop_orders
    report = shop_orders.create_orders(session, groups, dry)
    if not dry and report["orders"]:
        activity.record(session, activity.actor_of(request), "order", f"Imported {len(report['orders'])} order(s) from a shop export")
    return report


@router.post("/{order_id}/quote-link")
def quote_link(order_id: int, payload: dict, request: Request, session: Session = Depends(get_session)):
    """A link the customer can open to see the quote and accept or decline it (rotate: true makes a new one; the old one stops working)."""
    from app import quotes
    order = _get(session, order_id)
    if order.status != "quote":
        raise HTTPException(409, "Only an order that is still a quote can have a quote link")
    quotes.make_link(session, order, rotate=payload.get("rotate") is True)
    activity.record(session, activity.actor_of(request), "order", f"Made a quote link for the order of {order.customer}")
    return {"quote_path": f"/quote/{order.public_token}"}


@router.delete("/{order_id}/quote-link")
def remove_quote_link(order_id: int, request: Request, session: Session = Depends(get_session)):
    from app import quotes
    order = _get(session, order_id)
    quotes.remove_link(session, order)
    return {"quote_path": None}


@router.post("/suggest-prices")
def suggest_prices(payload: dict, request: Request, session: Session = Depends(get_session)):
    """Fill in the price of every item that has none: its cost (filament, electricity, machine time, failure allowance) plus a margin (margin_pct, else the one in Settings, Costs).
    For the orders in order_ids, or every order that is still a quote. Items whose weight or time is not known are left and listed."""
    margin = payload.get("margin_pct")
    if margin is not None and (isinstance(margin, bool) or not isinstance(margin, (int, float)) or not 0 <= margin <= 1000):
        raise HTTPException(400, "margin_pct must be a number from 0 to 1000")
    ids = payload.get("order_ids")
    if ids is not None and (not isinstance(ids, list) or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids)):
        raise HTTPException(400, "order_ids must be a list of order ids")
    stmt = select(Order).where(Order.id.in_(ids)) if ids is not None else select(Order).where(Order.status == "quote")
    from app.settings_store import get_setting
    if margin is None:
        try:
            margin = float(get_setting(session, "cost_margin_pct", "") or 0)
        except ValueError:
            margin = 0.0
    filled, skipped = 0, []
    for order in session.exec(stmt).all():
        for item in session.exec(select(OrderItem).where(OrderItem.order_id == order.id)).all():
            if item.unit_price is not None:
                continue
            defaults = costing.defaults_for(session, item.model_id)
            if defaults["grams"] is None or defaults["minutes"] is None:
                skipped.append({"order": order.id, "customer": order.customer, "model_id": item.model_id, "why": "no weight or print time is known for it"})
                continue
            q = costing.quote(session, defaults["grams"], defaults["minutes"], defaults["filament_id"], 1)
            if q["unit"]["cost"] is None or not q["unit"]["cost"]:
                skipped.append({"order": order.id, "customer": order.customer, "model_id": item.model_id, "why": "its cost is not known (give the filament a price)"})
                continue
            item.unit_price = round(q["unit"]["cost"] * (1 + margin / 100), 2)
            session.add(item)
            filled += 1
    session.commit()
    if filled:
        activity.record(session, activity.actor_of(request), "order", f"Suggested prices for {filled} item(s) at a {margin:g}% margin")
    return {"filled": filled, "skipped": skipped, "margin_pct": margin}


@router.get("/export.csv")
def export_csv(session: Session = Depends(get_session)):
    """Every order as a spreadsheet (cells that start like a formula are stored as text)."""
    def safe(value):
        text = "" if value is None else str(value)
        return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["order", "customer", "contact", "status", "due", "paid", "model", "quantity", "unit price", "line price", "line cost", "notes"])
    for order in session.exec(select(Order).order_by(Order.id)).all():
        detail = _order_json(session, order)
        for item in detail["items"] or [None]:
            writer.writerow([order.id, safe(order.customer), safe(order.contact), order.status, order.due_date or "", "yes" if order.paid else "no",
                             safe(item["filename"]) if item else "", item["quantity"] if item else "", item["price_used"] if item else "",
                             item["line_price"] if item else "", item["line_cost"] if item else "", safe(order.notes)])
    return Response(out.getvalue(), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="modelhub-orders.csv"'})


@router.get("/{order_id}")
def get_order(order_id: int, session: Session = Depends(get_session)):
    return _order_json(session, _get(session, order_id))


@router.patch("/{order_id}")
def update_order(order_id: int, payload: dict, request: Request, session: Session = Depends(get_session)):
    order = _get(session, order_id)
    before = order.status
    if "customer" in payload:
        order.customer = _text(payload["customer"], "customer", 120, True)
    if "contact" in payload:
        order.contact = _text(payload["contact"], "contact", 200)
    if "notes" in payload:
        order.notes = _text(payload["notes"], "notes", 4000)
    if "due_date" in payload:
        order.due_date = _date(payload["due_date"])
    if "status" in payload:
        if payload["status"] not in STATUSES:
            raise HTTPException(400, "status must be one of: " + ", ".join(STATUSES))
        order.status = payload["status"]
    if "cost_centre_id" in payload:
        from app.routers.queue import check_centre
        order.cost_centre_id = check_centre(session, payload["cost_centre_id"])
    if "paid" in payload:
        if not isinstance(payload["paid"], bool):
            raise HTTPException(400, "paid must be true or false")
        order.paid = payload["paid"]
    session.add(order)
    session.commit()
    if order.status != before:
        activity.record(session, activity.actor_of(request), "order", f"Order {order.id} for {order.customer}: {before} -> {order.status}")
    return _order_json(session, order)


@router.delete("/{order_id}")
def delete_order(order_id: int, request: Request, session: Session = Depends(get_session)):
    order = _get(session, order_id)
    for q in session.exec(select(QueueItem).where(QueueItem.order_id == order_id)).all():
        q.order_id = q.order_item_id = None                       # the prints stay; they are just not for an order any more
        session.add(q)
    for item in session.exec(select(OrderItem).where(OrderItem.order_id == order_id)).all():
        session.delete(item)
    name = order.customer
    session.delete(order)
    session.commit()
    activity.record(session, activity.actor_of(request), "order", f"Removed the order for {name}")
    return {"status": "deleted"}


@router.post("/{order_id}/items")
def add_item(order_id: int, payload: dict, session: Session = Depends(get_session)):
    order = _get(session, order_id)
    if not isinstance(payload.get("model_id"), int) or not session.get(Model3D, payload["model_id"]):
        raise HTTPException(400, "Choose a model from the library")
    if len(session.exec(select(OrderItem.id).where(OrderItem.order_id == order_id)).all()) >= 100:
        raise HTTPException(400, "At most 100 models in one order")
    session.add(OrderItem(order_id=order.id, model_id=payload["model_id"], quantity=_quantity(payload.get("quantity", 1)), unit_price=_price(payload.get("unit_price"))))
    session.commit()
    return _order_json(session, order)


@router.patch("/{order_id}/items/{item_id}")
def edit_item(order_id: int, item_id: int, payload: dict, session: Session = Depends(get_session)):
    order = _get(session, order_id)
    item = session.get(OrderItem, item_id)
    if not item or item.order_id != order_id:
        raise HTTPException(404, "Not found")
    if "quantity" in payload:
        item.quantity = _quantity(payload["quantity"])
    if "unit_price" in payload:
        item.unit_price = _price(payload["unit_price"])
    if "discount_pct" in payload:
        value = payload["discount_pct"]
        if value in (None, "", 0):
            item.discount_pct = None
        elif isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 100:
            raise HTTPException(400, "discount_pct must be a number from 0 to 100")
        else:
            item.discount_pct = round(float(value), 2)
    session.add(item)
    session.commit()
    return _order_json(session, order)


@router.delete("/{order_id}/items/{item_id}")
def remove_item(order_id: int, item_id: int, session: Session = Depends(get_session)):
    order = _get(session, order_id)
    item = session.get(OrderItem, item_id)
    if not item or item.order_id != order_id:
        raise HTTPException(404, "Not found")
    for q in session.exec(select(QueueItem).where(QueueItem.order_item_id == item_id)).all():
        q.order_id = q.order_item_id = None
        session.add(q)
    session.delete(item)
    session.commit()
    return _order_json(session, order)


@router.post("/{order_id}/take-from-stock")
def take_from_stock(order_id: int, request: Request, session: Session = Depends(get_session)):
    """Fill what the order still needs from finished parts on the shelf (never more than are there); the rest is still to be printed."""
    from app.models import StockItem
    order = _get(session, order_id)
    taken, lines = 0, []
    units = _unit_counts(session, order_id)
    for item in session.exec(select(OrderItem).where(OrderItem.order_id == order_id).order_by(OrderItem.id)).all():
        row = session.exec(select(StockItem).where(StockItem.model_id == item.model_id)).first()
        need = item.quantity - units.get(item.id, {"queued": 0})["queued"]
        if not row or need <= 0 or row.on_hand <= 0:
            continue
        take = min(row.on_hand, need)
        row.on_hand -= take
        item.from_stock = (item.from_stock or 0) + take
        session.add(row)
        session.add(item)
        taken += take
        lines.append({"model_id": item.model_id, "taken": take})
    session.commit()
    if taken:
        advance_order(session, order_id)
        session.commit()
        activity.record(session, activity.actor_of(request), "order", f"Took {taken} part(s) from the shelf for the order of {order.customer}")
        from app import stock
        stock.auto_restock(session)                   # the shelf is lower now: refill it if that is switched on
    return {"taken": taken, "lines": lines, "order": _order_json(session, order)}


@router.post("/{order_id}/queue")
def queue_order(order_id: int, payload: dict, request: Request, session: Session = Depends(get_session)):
    """Put what the order still needs into the print queue: one entry per unit that is not queued yet (a failed entry does not count).
    printer_id sends them all to one printer."""
    from app import learned
    from app.models import Printer
    order = _get(session, order_id)
    printer_id = payload.get("printer_id")
    if printer_id is not None and not session.get(Printer, printer_id):
        raise HTTPException(400, "That printer does not exist")
    units = _unit_counts(session, order_id)
    top = session.exec(select(QueueItem).order_by(QueueItem.position.desc())).first()
    position = (top.position + 1) if top else 0
    created = 0
    for item in session.exec(select(OrderItem).where(OrderItem.order_id == order_id).order_by(OrderItem.id)).all():
        for _ in range(max(0, item.quantity - units.get(item.id, {"queued": 0})["queued"])):
            if created >= MAX_UNITS_QUEUED:
                raise HTTPException(400, f"That would add more than {MAX_UNITS_QUEUED} entries at once")
            defaults = costing.defaults_for(session, item.model_id)
            suggestion = learned.suggest(session, item.model_id)
            session.add(QueueItem(model_id=item.model_id, position=position, status="queued", printer_id=printer_id, order_id=order.id, order_item_id=item.id,
                                  filament_id=defaults["filament_id"], estimated_grams=defaults["grams"], estimated_minutes=suggestion["minutes"],
                                  estimate_basis=suggestion["basis"] if suggestion["minutes"] else None, planned_date=order.due_date,
                                  notes=f"Order {order.id}: {order.customer}", cost_centre_id=order.cost_centre_id))
            position += 1
            created += 1
    if order.status in ("quote", "accepted") and created:
        order.status = "accepted" if order.status == "quote" else order.status
        session.add(order)
    session.flush()
    if order.cost_centre_id:
        from app.routers.queue import refuse_if_over
        refuse_if_over(session, order.cost_centre_id)
    session.commit()
    if created:
        activity.record(session, activity.actor_of(request), "order", f"Queued {created} print(s) for the order of {order.customer}")
    return {"queued": created, "order": _order_json(session, order)}
