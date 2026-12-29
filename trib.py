"""The connection to TriB, exactly as described in TriB's docs/collecta-api.md.

Collecta always starts the conversation. Each round does the same things in the same order: send new and changed
customers and machines, send receipts and reversals, take TriB's news and confirm it, then send the balances. Every
step can be repeated safely, so a dropped connection only means the next round finishes the job.
"""
import hashlib
import json
import logging
import os
import re
import threading
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from decimal import Decimal
from urllib.parse import quote, urlsplit

from sqlalchemy import text

import receipts as rc
import services as svc
from models import (db, Customer, Instalment, MachineAccount, Receipt, Setting, TribEvent, get_setting, set_setting)

log = logging.getLogger("collecta")
D, D0 = rc.D, Decimal("0")
WHO = "TriB"
METHOD_OUT = {"Cash": "cash", "Cheque": "cheque"}                       # anything else reaches TriB as a bank receipt
METHOD_IN = {"cash": "Cash", "cheque": "Cheque", "bank": "Bank Transfer"}
AUTO_EVERY = timedelta(minutes=15)
STATUS_LABELS = {
    "queued": "Waiting to be sent", "waiting": "With treasury for approval", "approved": "Approved by treasury",
    "rejected": "Rejected by treasury", "withdrawn": "Withdrawn", "reversal": "Reversal with treasury",
    "reversed": "Reversed in TriB", "to_reverse": "Reversal waiting to be sent", "bounced": "Cheque returned",
    "error": "Not accepted, see the note"}


class TribError(Exception):
    def __init__(self, message, status=0, code=""):
        super().__init__(message)
        self.status, self.code = status, code


# ---------------- settings ----------------
def is_on():
    return get_setting("trib_on", "") == "1" and bool(get_setting("trib_url")) and bool(_key())


def _key():
    return os.environ.get("TRIB_API_KEY") or get_setting("trib_key", "")


def start_date():
    try:
        return date.fromisoformat(get_setting("trib_start", "") or "")
    except ValueError:
        return None


def clean_url(value):
    """https only (plain http is accepted for a copy running on this same computer)."""
    value = (value or "").strip().rstrip("/")
    value = re.sub(r"/api/collecta/v1$", "", value)
    parts = urlsplit(value)
    local = parts.hostname in ("localhost", "127.0.0.1")
    if not parts.hostname or parts.username or parts.query or parts.fragment or not (parts.scheme == "https" or (parts.scheme == "http" and local)):
        raise TribError("The TriB address must start with https:// and be only the address of the site.")
    return value


def new_receipt_status(received_on):
    """A receipt from before the start date is already inside TriB's opening balances, so it is never sent."""
    start = start_date()
    return "queued" if is_on() and start and received_on >= start else None


# ---------------- the call itself ----------------
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):          # the access key must never follow a redirect to another site
        return None


def call(method, path, body=None, timeout=70, url=None, key=None):
    url, key = url or get_setting("trib_url", ""), key or _key()
    req = urllib.request.Request(f"{url}/api/collecta/v1/{path}", method=method,
                                 data=None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8"))
    req.add_header("Authorization", f"Bearer {key}")
    req.add_header("Content-Type", "application/json; charset=utf-8")
    req.add_header("User-Agent", "Collecta")
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode("utf-8"))["error"]
            raise TribError(err["message"], e.code, err["code"]) from None
        except (ValueError, KeyError, TypeError):
            raise TribError(f"TriB answered with an error ({e.code}). Check the address.", e.code) from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise TribError(f"TriB could not be reached ({getattr(e, 'reason', e)}).") from None


# ---------------- sending ----------------
def _arabic(s):
    return any("\u0600" <= ch <= "\u06FF" for ch in s or "")


def customer_payload(c):
    names = {"name_ar": "", "name_en": ""}
    for n in (c.name_en, c.name):                 # the main name wins when both are in the same script
        if n:
            names["name_ar" if _arabic(n) else "name_en"] = n.strip()[:200]
    return {"code": c.cust_ref, **names, "tax_id": (c.tax_id or "")[:30], "currency": c.currency, "phone": (c.phone or "")[:40],
            "address": (c.address or "")[:1000]}


def machine_payload(m, ref):
    return {"code": m.code, "customer_code": ref, "currency": m.currency, "name": (m.machine_model or m.code)[:200],
            "machine_model": m.machine_model or "", "serial_no": m.serial_no or "", "contract_ref": m.contract_ref or "",
            "active": m.active is not False}


def receipt_payload(r):
    out = {"external_id": r.number, "date": r.received_on.isoformat(), "customer_code": r.customer.cust_ref,
           "sub_account": r.machine.code if r.machine_id else "", "currency": r.currency, "amount": f"{D(r.amount):.2f}",
           "method": METHOD_OUT.get(r.method, "bank"), "reference": (r.txn_ref or "")[:60], "invoice_number": "",
           "received_by": (r.received_by or "")[:120], "notes": (r.comments or "")[:300]}
    invoices = {c.instalment.trib_invoice for c in r.lines if c.instalment.trib_invoice}
    if len(invoices) == 1:
        out["invoice_number"] = invoices.pop()[:30]
    if out["method"] == "cheque":
        out.update(cheque_number=r.cheque_number, cheque_bank=r.cheque_bank or "",
                   cheque_due_date=(r.cheque_due_date or r.received_on).isoformat())
    return out


def _print(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _send_changed(rows, path, name):
    """rows: [(record, payload)]. Only what is new or different since the last time."""
    todo = [(o, p, f) for o, p in rows for f in [_print(p)] if o.trib_synced != f]
    for i in range(0, len(todo), 500):
        part = todo[i:i + 500]
        call("POST", path, {name: [p for _o, p, _f in part]})
        for o, _p, f in part:
            o.trib_synced = f
        db.session.commit()
    return len(todo)


def send_customers():
    n = _send_changed([(c, customer_payload(c)) for c in Customer.query.order_by(Customer.id)], "customers", "customers")
    refs = {c.id: c.cust_ref for c in Customer.query.all()}
    return n + _send_changed([(m, machine_payload(m, refs[m.customer_id])) for m in MachineAccount.query.order_by(MachineAccount.id)],
                             "sub-accounts", "sub_accounts")


def send_receipts():
    sent, problems = 0, 0
    for r in Receipt.query.filter(Receipt.trib_status.in_(("queued", "error", "to_reverse"))).order_by(Receipt.id).all():
        try:
            if r.reversed_on:
                state = _send_reversal(r)
            else:
                state = call("POST", "receipts", receipt_payload(r))
            _note(r, state)
            sent += 1
        except TribError as e:
            if e.status in (0, 401, 403) or e.status >= 500:
                raise                                       # nothing wrong with the receipt: stop and try again later
            if not r.reversed_on:
                r.trib_status = "error"
            r.trib_message = str(e)[:300]
            problems += 1
        db.session.commit()
    return sent, problems


def _send_reversal(r):
    try:
        call("GET", f"receipts/{quote(r.number, safe='')}")
    except TribError as e:
        if e.status == 404:                                 # it never reached TriB, so there is nothing to undo there
            return {"status": "withdrawn"}
        raise
    try:
        return call("POST", f"receipts/{quote(r.number, safe='')}/reverse",
                    {"date": r.reversed_on.isoformat(), "reason": r.reverse_reason or "Reversed in Collecta"})
    except TribError as e:
        if e.status == 409:                                 # treasury had already rejected it
            return {"status": "rejected"}
        raise


def _note(r, state):
    r.trib_status = state["status"]
    bits = [state.get("payment_number") or "", state.get("reason") or ""]
    r.trib_message = " · ".join(b for b in bits if b)[:300] or None


# ---------------- TriB's news ----------------
def take_events():
    taken, attention = 0, 0
    while True:
        data = call("GET", "events")
        ids = []
        for e in data["events"]:
            if not db.session.get(TribEvent, e["id"]):
                try:
                    result, look = _apply(e["kind"], e["data"])
                    db.session.flush()
                except (rc.ReceiptError, KeyError, ValueError, TypeError, ArithmeticError) as exc:
                    # Never lose news and never stop the queue: keep it and put it in front of somebody.
                    db.session.rollback()
                    log.exception("TriB event %s", e.get("id"))
                    result, look = f"Not applied: {exc}", True
                db.session.add(TribEvent(id=e["id"], kind=e["kind"], data=json.dumps(e["data"], ensure_ascii=False),
                                         result=result[:300], attention=look))
                db.session.commit()
                taken += 1
                attention += bool(look)
            ids.append(e["id"])
        if ids:
            call("POST", "events/ack", {"ids": ids})
        if not data.get("more") or not ids:
            return taken, attention


def _day(value):
    return date.fromisoformat(value) if value else None


def _customer(code, payload=None):
    c = Customer.query.filter_by(cust_ref=code).first()
    if not c:
        p = payload or {}
        ccy = p.get("currency") if p.get("currency") in svc.CURRENCIES else "EGP"
        name, second = p.get("name_ar") or p.get("name_en") or code, p.get("name_en")
        c = Customer(cust_ref=code[:20], name=name, name_en=second if second != name else None, tax_id=p.get("tax_id"),
                     currency=ccy, owner_id=svc.default_owner_for(ccy), notes="Added from TriB")
        db.session.add(c)
        db.session.flush()
    return c


def _apply(kind, d):
    name, action = kind.split(".")
    ccy = d.get("currency")
    if ccy and ccy not in svc.CURRENCIES:
        return f"{ccy} is not used in Collecta. Record it by hand.", True
    if name == "invoice":
        return _invoice(d) if action == "posted" else _invoice_void(d)
    if name in ("credit_note", "refund", "payment"):
        code = d["customer"]["code"] if "customer" in d else d["customer_code"]
        amount = D(d.get("total") or d.get("amount"))
        cust = _customer(code, d.get("customer"))
        key = f"{name}:{d['number']}"
        if action == "voided":
            return _undo_key(cust, key, d)
        if name == "payment" and d["method"] == "cheque":
            return f"Cheque {d['cheque_number']} is in TriB. The debt stays open until it clears.", False
        if name == "refund":
            return _refund(cust, ccy, amount, d, key)
        method = "Credit note" if name == "credit_note" else METHOD_IN.get(d["method"], "Other")
        return _credit(cust, ccy, amount, _day(d["date"]), method, d["number"], key, d.get("invoice_number"))
    if name == "receipt":
        return _receipt_news(action, d)
    if name == "cheque":
        return _cheque_news(action, d)
    return "Unknown news from TriB.", True


def _invoice(d):
    cust = _customer(d["customer"]["code"], d["customer"])
    number, ccy, total, on = d["number"], d["currency"], D(d["total"]), _day(d["date"])
    if Instalment.query.filter_by(customer_id=cust.id, trib_invoice=number).filter(Instalment.origin == "trib").first():
        return f"Invoice {number} is already in the ledger.", False
    groups = {}
    for i in Instalment.query.filter_by(customer_id=cust.id, currency=ccy).filter(
            Instalment.origin.in_(("machine", "original")), Instalment.state == "open").all():
        if i.trib_invoice == number:
            groups.setdefault("typed", []).append(i)
        elif not i.trib_invoice and i.date_raised and start_date() and i.date_raised >= start_date() and abs((i.date_raised - on).days) <= 60:
            ref = i.agreement_ref or i.reference or i.inst_id
            groups.setdefault((ref, i.machine_id), []).append(i)
    match, exact = None, True
    if "typed" in groups:
        match = groups["typed"]
        exact = sum(D(i.original_amount) for i in match) == total
    else:
        same = [g for g in groups.values() if sum(D(i.original_amount) for i in g) == total]
        named = [g for g in same if d.get("reference") and d["reference"] in (g[0].agreement_ref, g[0].reference)]
        match = named[0] if len(named) == 1 else same[0] if len(same) == 1 else None
    if match:
        for i in match:
            i.trib_invoice, i.date_raised = number, on
        if exact:
            return f"Invoice {number} matched to {len(match)} instalment(s) already in Collecta.", False
        mine = sum(D(i.original_amount) for i in match)
        return f"Invoice {number} is {total:,.2f} {ccy} in TriB but its instalments here add up to {mine:,.2f}.", True
    serials = d.get("serials") or []
    machine = None
    what = next((l["description"] for l in d.get("lines", []) if l.get("serials")), None) or \
        next((l["description"] for l in d.get("lines", [])), "")
    if serials:
        machine = MachineAccount.query.filter_by(customer_id=cust.id, currency=ccy, serial_no=", ".join(serials)[:80]).first()
        if not machine:
            machine = MachineAccount(code=svc.next_machine_code(cust), customer_id=cust.id, currency=ccy, machine_model=what[:120],
                                     serial_no=", ".join(serials)[:80], contract_ref=(d.get("reference") or number)[:120], sold_on=on)
            db.session.add(machine)
            db.session.flush()
    iid = number[:30]
    while Instalment.query.filter_by(inst_id=iid).first():
        iid = f"{iid[:26]}-{Instalment.query.count() % 1000}"
    db.session.add(Instalment(inst_id=iid, customer_id=cust.id, currency=ccy, account_type="MACHINE" if serials else "PARTS",
                              original_amount=total, due_date=_day(d.get("due_date")) or on, date_raised=on, reference=(d.get("reference") or number)[:200],
                              description=what[:300], origin="trib", state="open", trib_invoice=number,
                              machine_id=machine.id if machine else None))
    if serials:
        return f"Invoice {number} added for machine {machine.code}. Set its instalment plan.", True
    return f"Invoice {number} added.", False


def _invoice_void(d):
    cust, number = _customer(d["customer"]["code"], d["customer"]), d["number"]
    on = _day(d.get("void_date")) or date.today()
    rows = Instalment.query.filter_by(customer_id=cust.id, trib_invoice=number).all()
    if not rows:
        return f"Invoice {number} was cancelled in TriB and has no instalments in Collecta. Check the customer.", True
    for i in rows:
        for c in i.payments:                      # what had been paid stays with the customer, on account
            if c.reversed_on is None:
                c.reversed_on = max(on, c.applied_on)
        if not i.closed_on:
            i.closed_on = on
            i.state = "cancelled"
        i.closed_amount = i.original_amount
    if any(i.origin == "conversion" for i in rows):
        return f"Invoice {number} was cancelled in TriB, but it had been converted to pounds. Check the customer.", True
    return f"Invoice {number} cancelled.", False


def _account_type(cust_id, ccy, invoice=None):
    """The account the money belongs to: the invoice's, else the one with the oldest open debt."""
    rows = svc.open_instalments(cust_id, ccy)
    for r in rows:
        if invoice and r["trib_invoice"] == invoice:
            return r["account_type"]
    return rows[0]["account_type"] if rows else "MACHINE"


def _credit(cust, ccy, amount, on, method, ref, key, invoice=None, cheque=None):
    """Money, or a credit note, that TriB recorded: set against its invoice first, then the oldest debt."""
    if Receipt.query.filter_by(customer_id=cust.id, trib_key=key, reversed_on=None).first():
        return f"{ref} is already in Collecta.", False
    kind = _account_type(cust.id, ccy, invoice)
    rows = svc.open_instalments(cust.id, ccy, kind)
    rows.sort(key=lambda r: not (invoice and r["trib_invoice"] == invoice))
    split, left = [], amount
    for r in rows:
        part = min(left, D(r["net"]))
        if part > 0:
            split.append((r["id"], part))
            left -= part
    r = rc.post(cust, kind, ccy, amount, method, on, WHO, split, txn_ref=ref[:60], origin="trib", trib_key=key[:60],
                trib_status="approved", cheque_number=cheque, commit=False)
    return f"{method} {ref} of {amount:,.2f} {ccy} recorded as {r.number}.", False


def _refund(cust, ccy, amount, d, key):
    if Receipt.query.filter_by(customer_id=cust.id, trib_key=key, reversed_on=None).first():
        return f"{d['number']} is already in Collecta.", False
    held = {k: rc.credit_for(cust.id, k, ccy) for k in svc.ACCOUNT_TYPES}
    kind = max(held, key=held.get)
    on = _day(d["date"])
    r = Receipt(number=rc.next_number(on.year), customer_id=cust.id, account_type=kind, currency=ccy, amount=-amount, method="Refund",
                received_on=on, txn_ref=d["number"], received_by=WHO, origin="trib", trib_key=key, trib_status="approved")
    db.session.add(r)
    db.session.flush()
    if amount > held[kind]:
        return f"Refund {d['number']} of {amount:,.2f} {ccy} is more than the money on account. Check the customer.", True
    return f"Refund {d['number']} of {amount:,.2f} {ccy} taken from the money on account.", False


def _undo_key(cust, key, d):
    r = Receipt.query.filter_by(customer_id=cust.id, trib_key=key[:60], reversed_on=None).first()
    if not r and d.get("method") == "cheque" and d.get("cheque_number"):
        r = _cheque_receipt(d["cheque_number"], cust, d.get("currency"))
    if not r:
        return f"{d['number']} was cancelled in TriB; it never changed anything here.", False
    over = _undo(r, _day(d.get("void_date")) or date.today(), "Cancelled in TriB")
    return f"{d['number']} cancelled, receipt {r.number} reversed.", over


def _undo(r, on, reason):
    late = max([c.applied_on for c in r.lines if c.reversed_on is None] or [on])
    return rc.reverse(r, min(date.today(), max(on, late, r.received_on)), reason, WHO, commit=False)


def _receipt_news(action, d):
    r = Receipt.query.filter_by(number=d["external_id"]).first()
    if not r:
        return f"Receipt {d['external_id']} is not in Collecta.", True
    if action == "approved":
        if r.live:
            r.trib_status = "approved"
        r.trib_message = d.get("payment_number") or None
        return f"{r.number} approved by treasury as {d.get('payment_number')}.", False
    if not r.live:
        if r.trib_status != "bounced":
            r.trib_status = "rejected" if action == "rejected" else "reversed"
        return f"{r.number} was already reversed here.", False
    reason = d.get("reason") or ("Rejected in TriB" if action == "rejected" else "Reversed in TriB")
    on = r.received_on if action == "rejected" else (_day(d.get("void_date")) or date.today())
    _undo(r, on, reason)
    r.trib_status, r.trib_message = ("rejected" if action == "rejected" else "reversed"), reason[:300]
    return f"{r.number} {action} by treasury: {reason}. The debt is open again.", True


def _cheque_receipt(number, cust, ccy):
    return Receipt.query.filter_by(customer_id=cust.id, currency=ccy, cheque_number=number, reversed_on=None).first()


def _cheque_news(action, d):
    cust, ccy, number, on = _customer(d["customer_code"]), d["currency"], d["cheque_number"], _day(d["date"])
    r = None
    if d.get("receipt_external_id"):
        r = Receipt.query.filter_by(number=d["receipt_external_id"], reversed_on=None).first()
    r = r or _cheque_receipt(number, cust, ccy)
    if action == "resubmitted":
        return f"Cheque {number} was presented to the bank again.", False
    if action == "returned":
        if not r:
            return f"Cheque {number} was returned. It had not been counted as paid.", True
        _undo(r, on, f"Cheque {number} returned by the bank. {d.get('reason') or ''}".strip())
        r.trib_status, r.trib_message = "bounced", (d.get("reason") or "Returned by the bank")[:300]
        return f"Cheque {number} was returned by the bank. {D(d['amount']):,.2f} {ccy} is owed again.", True
    if r:
        return f"Cheque {number} cleared; receipt {r.number} already counts it.", False
    again = Receipt.query.filter(Receipt.customer_id == cust.id, Receipt.trib_key.like(f"cheque:{number}:%")).count()
    return _credit(cust, ccy, D(d["amount"]), on, "Cheque", f"Cheque {number}", f"cheque:{number}:{again + 1}"[:60], cheque=number)


# ---------------- balances ----------------
def balance_rows(as_of):
    """Every customer, machine and currency: what is owed less money on account. Adds up to the aged analysis."""
    out = {}
    names = {c.id: (c.cust_ref, c.name) for c in Customer.query.all()}
    for r in svc.instalment_rows(report_date=as_of):
        key = r["customer_id"], r["machine_code"], r["currency"]
        out[key] = out.get(key, D0) + D(r["net"])
    for (cid, _kind, ccy), v in rc.credits(as_of).items():
        key = cid, "", ccy
        out[key] = out.get(key, D0) - v
    return [{"customer_code": names[cid][0], "name": names[cid][1][:200], "sub_account": code, "currency": ccy, "balance": f"{v:.2f}"}
            for (cid, code, ccy), v in sorted(out.items())]


def send_balances(as_of):
    result = call("POST", "balances", {"as_of": as_of.isoformat(), "balances": balance_rows(as_of)})
    set_setting(f"trib_balance_{as_of.isoformat()}", json.dumps(dict(
        at=datetime.now().strftime("%Y-%m-%d %H:%M"), rows=result["rows"], differences=result["differences"], totals=result["totals"])))
    set_setting("trib_last_balance", as_of.isoformat())
    return result


def balance_history(limit=8):
    rows = Setting.query.filter(Setting.key.like("trib_balance_%")).order_by(Setting.key.desc()).limit(limit).all()
    return [dict(as_of=r.key[13:], **json.loads(r.value)) for r in rows]


def _days_to_send():
    """Yesterday, and the last month end until TriB has signed it off (late news can still change it)."""
    today, start = date.today(), start_date()
    month_end = today.replace(day=1) - timedelta(days=1)
    signed = get_setting("trib_signed", "")
    days = {today - timedelta(days=1)}
    if signed != month_end.isoformat():
        days.add(month_end)
    return sorted(d for d in days if start and d >= start)


# ---------------- a full round ----------------
def _lock():
    now, old = datetime.utcnow().isoformat(), (datetime.utcnow() - timedelta(minutes=10)).isoformat()
    if not db.session.get(Setting, "trib_lock"):
        db.session.add(Setting(key="trib_lock", value=""))
        try:
            db.session.commit()
        except Exception:                          # the other web worker created it at the same moment
            db.session.rollback()
    done = db.session.execute(text("UPDATE settings SET value=:now WHERE key='trib_lock' AND (value='' OR value IS NULL OR value<:old)"),
                              {"now": now, "old": old})
    db.session.commit()
    return done.rowcount == 1


def sync(balances=True):
    """One full round. Returns a summary, or raises TribError with the reason."""
    if not is_on():
        raise TribError("The TriB link is switched off.")
    if not _lock():
        raise TribError("Another update with TriB is running. Try again in a minute.")
    set_setting("trib_last_try", datetime.utcnow().isoformat(timespec="seconds"))
    out = dict(customers=0, receipts=0, problems=0, events=0, attention=0, balances=[])
    try:
        hello = call("GET", "ping")
        set_setting("trib_start", hello["start_date"])
        set_setting("trib_company", hello["company"])
        out["customers"] = send_customers()
        out["receipts"], out["problems"] = send_receipts()
        out["events"], out["attention"] = take_events()
        if balances:
            for day in _days_to_send():
                try:
                    r = send_balances(day)
                    out["balances"].append((day.isoformat(), r["differences"]))
                except TribError as e:
                    if e.code != "signed_off":
                        raise
                    if (day + timedelta(days=1)).day == 1:
                        set_setting("trib_signed", day.isoformat())
        set_setting("trib_last_sync", datetime.utcnow().isoformat(timespec="seconds"))
        set_setting("trib_last_error", "")
        return out
    except TribError as e:
        db.session.rollback()
        set_setting("trib_last_error", f"{datetime.now():%Y-%m-%d %H:%M} · {e}")
        raise
    except Exception:
        db.session.rollback()
        set_setting("trib_last_error", f"{datetime.now():%Y-%m-%d %H:%M} · Unexpected error, see the server log.")
        raise
    finally:
        set_setting("trib_lock", "")


def sync_in_background(app):
    """After a receipt is saved, and now and then while somebody is working, without making anyone wait."""
    def work():
        with app.app_context():
            try:
                sync()
            except TribError as e:
                log.warning("TriB: %s", e)
            except Exception:
                log.exception("TriB update failed")
            finally:
                db.session.remove()
    if not app.config.get("TESTING"):
        threading.Thread(target=work, daemon=True).start()


def due():
    if not is_on():
        return False
    try:
        last = datetime.fromisoformat(get_setting("trib_last_try", "") or "2000-01-01")
    except ValueError:
        return True
    return datetime.utcnow() - last > AUTO_EVERY


def problems():
    """How many things wait for a person: receipts TriB did not accept, and news to look at."""
    return (Receipt.query.filter(Receipt.trib_status == "error").count() + TribEvent.query.filter_by(attention=True).count())
