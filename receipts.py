"""Receipts: one record each, split over instalments, with the rest held on account, and reversible.

Nothing is ever edited or deleted. A mistake is reversed with a date and a reason, which reopens the instalments
from that date, and the receipt stays on record. That is what keeps past balances true.
"""
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from models import db, Collection, Customer, Instalment, MachineAccount, Receipt, Setting

METHODS = ["Cash", "Cheque", "Bank Transfer", "Card", "Other"]
NOT_CASH = ("opening", "credit")          # what was already paid before the ledger was loaded
CENT = Decimal("0.01")
D0 = Decimal("0")


class ReceiptError(Exception):
    """The reason, in words for the person at the screen."""


def D(v):
    return Decimal(str(v if v is not None else 0))


def money(v):
    """A clean amount with two decimals, or None."""
    try:
        d = Decimal(str(v).replace(",", "").strip())
        if not d.is_finite() or abs(d) >= Decimal("1e12"):
            return None
        return d.quantize(CENT, rounding="ROUND_HALF_UP")
    except (InvalidOperation, AttributeError, ValueError):
        return None


def next_number(year=None):
    """COL-2027-00041. The counter lives in the settings, so replacing the ledger never reuses a number."""
    year = year or date.today().year
    key = f"receipt_seq_{year}"
    row = db.session.query(Setting).filter_by(key=key).with_for_update().first()
    if not row:
        row = Setting(key=key, value="0")
        db.session.add(row)
    while True:
        row.value = str(int(row.value or 0) + 1)
        number = f"COL-{year}-{int(row.value):05d}"
        db.session.flush()
        if not Receipt.query.filter_by(number=number).first():
            return number


# ---------------- figures ----------------
def _live(col, as_of):
    return (col.is_(None)) | (col > as_of)


def used(receipt_ids=None, as_of=None):
    """receipt id -> how much of it is set against instalments."""
    as_of = as_of or date.today()
    q = db.session.query(Collection.receipt_id, db.func.sum(Collection.amount)).filter(
        Collection.applied_on <= as_of, _live(Collection.reversed_on, as_of))
    if receipt_ids is not None:
        q = q.filter(Collection.receipt_id.in_(receipt_ids or [-1]))
    return {rid: D(total) for rid, total in q.group_by(Collection.receipt_id).all()}


def live_receipts(as_of=None, customer_id=None):
    as_of = as_of or date.today()
    q = Receipt.query.filter(Receipt.received_on <= as_of, _live(Receipt.reversed_on, as_of))
    if customer_id is not None:
        q = q.filter(Receipt.customer_id == customer_id)
    return q.order_by(Receipt.received_on, Receipt.id).all()


def credits(as_of=None, customer_id=None):
    """(customer, account type, currency) -> money on account. Negative only after a refund that was not matched."""
    rs = live_receipts(as_of, customer_id)
    u = used([r.id for r in rs] if customer_id is not None else None, as_of)
    out = {}
    for r in rs:
        left = D(r.amount) - u.get(r.id, D0)
        if left:
            key = (r.customer_id, r.account_type or "MACHINE", r.currency)
            out[key] = out.get(key, D0) + left
    return {k: v for k, v in out.items() if v}


def credit_for(customer_id, account_type, currency, as_of=None):
    return credits(as_of, customer_id).get((customer_id, account_type, currency), D0)


# ---------------- posting ----------------
def lock_customer(cid):
    """Two people cannot take money for the same customer at the same moment and both use the same balance."""
    return db.session.query(Customer).filter_by(id=cid).with_for_update().populate_existing().first()


def _open(customer_id, currency=None, account_type=None, machine_id=None):
    import services as svc
    return {r["id"]: r for r in svc.open_instalments(customer_id, currency, account_type, machine_id)}


def oldest_first(customer_id, account_type, currency, amount, machine_id=None):
    """[(instalment id, amount)] oldest due first."""
    left, out = D(amount), []
    for iid, r in _open(customer_id, currency, account_type, machine_id).items():
        if left <= 0:
            break
        part = min(left, D(r["net"]))
        out.append((iid, part))
        left -= part
    return out


def post(customer, account_type, currency, amount, method, received_on, user, allocations=(), use_credit=D0, machine_id=None,
         txn_ref=None, cheque_number=None, cheque_bank=None, cheque_due_date=None, comments=None, origin="collecta",
         number=None, trib_key=None, trib_status=None, commit=True):
    """Save one receipt with its split. `use_credit` is money already on account that is set against instalments at the
    same time. The receipt, the split and the credit are saved together or not at all."""
    import services as svc
    customer = lock_customer(customer.id)
    amount, use_credit = D(amount), D(use_credit)
    today = date.today()
    if amount < 0 or use_credit < 0 or (amount == 0 and use_credit == 0):
        raise ReceiptError("Enter a positive amount (or use money on account).")
    if currency not in svc.CURRENCIES or account_type not in svc.ACCOUNT_TYPES:
        raise ReceiptError("Choose the account and the currency.")
    if not received_on:
        raise ReceiptError("Enter the date the money was received.")
    if received_on > today:
        raise ReceiptError("The receipt date is in the future.")
    if amount and origin == "collecta":
        if method not in METHODS:
            raise ReceiptError("Choose how the money was received.")
        if method == "Cheque" and not (cheque_number and cheque_due_date):
            raise ReceiptError("A cheque needs its number and its due date.")
        if method == "Cheque":
            same = Receipt.query.filter_by(customer_id=customer.id, cheque_number=cheque_number, cheque_bank=cheque_bank or None,
                                           reversed_on=None).first()
            if same:
                raise ReceiptError(f"Cheque {cheque_number} is already recorded on receipt {same.number}.")
    machine = db.session.get(MachineAccount, machine_id) if machine_id else None
    if machine and (machine.customer_id != customer.id or machine.currency != currency):
        raise ReceiptError("That machine account belongs to another customer or currency.")
    if use_credit > max(D0, credit_for(customer.id, account_type, currency)):
        raise ReceiptError("There is not that much money on account.")

    open_rows, wanted = _open(customer.id, currency, account_type), {}
    for iid, part in allocations:
        part = D(part)
        if part <= 0:
            continue
        if iid not in open_rows:
            raise ReceiptError("One of the instalments is no longer open on this account. Start the receipt again.")
        wanted[iid] = wanted.get(iid, D0) + part
        if wanted[iid] > D(open_rows[iid]["net"]):
            raise ReceiptError(f"{open_rows[iid]['inst_id']} owes only {open_rows[iid]['net']:,.2f} {currency}.")
    total = sum(wanted.values(), D0)
    if total > amount + use_credit:
        raise ReceiptError(f"The split ({total:,.2f}) is more than the money available ({amount + use_credit:,.2f} {currency}).")
    if amount == 0 and total == 0:
        raise ReceiptError("Choose the instalments to pay from the money on account.")

    receipt = None
    if amount:
        machines = {open_rows[iid]["machine_id"] for iid in wanted}
        if not machine_id and len(machines) == 1:
            machine_id = machines.pop()
        receipt = Receipt(number=number or next_number(received_on.year), customer_id=customer.id, machine_id=machine_id,
                          account_type=account_type, currency=currency, amount=amount, method=method, received_on=received_on,
                          txn_ref=txn_ref or None, cheque_number=cheque_number or None, cheque_bank=cheque_bank or None,
                          cheque_due_date=cheque_due_date, received_by=user, comments=comments or None, origin=origin,
                          trib_key=trib_key, trib_status=trib_status)
        db.session.add(receipt)
        db.session.flush()

    # Money on account is the older money, so it is used first; what is left over stays on the new receipt.
    sources = []
    if use_credit:
        rs = [r for r in live_receipts(None, customer.id)
              if (r.account_type or "MACHINE") == account_type and r.currency == currency and D(r.amount) > 0
              and (receipt is None or r.id != receipt.id)]
        u, left = used([r.id for r in rs]), min(use_credit, total)
        for r in rs:
            free = min(left, D(r.amount) - u.get(r.id, D0))
            if free > 0:
                sources.append([r, free, today])
                left -= free
    if receipt:
        sources.append([receipt, amount, received_on])
    for iid, part in wanted.items():
        for src in sources:
            take = min(part, src[1])
            if take > 0:
                _line(src[0], open_rows[iid], take, src[2])
                src[1] -= take
                part -= take
        if part > 0:
            raise ReceiptError("There is not that much money on account.")
    if commit:
        db.session.commit()
    return receipt


def _line(receipt, row, amount, applied_on):
    import services as svc
    db.session.add(Collection(
        customer_id=receipt.customer_id, instalment_id=row["id"], receipt_id=receipt.id, txn_ref=receipt.txn_ref, amount=amount,
        currency=receipt.currency, method=receipt.method, collected_on=receipt.received_on, applied_on=applied_on,
        received_by=receipt.received_by, comments=receipt.comments,
        bucket_at_collection=svc.bucket_at(row["due_date"], receipt.received_on)))


def reverse(receipt, on, reason, user, commit=True):
    """Undo a receipt from a date. What it paid is open again and what was on account is gone."""
    lock_customer(receipt.customer_id)
    db.session.refresh(receipt)
    if receipt.reversed_on:
        raise ReceiptError(f"Receipt {receipt.number} is already reversed.")
    if not (reason or "").strip():
        raise ReceiptError("Write the reason for the reversal.")
    if not on or on > date.today():
        raise ReceiptError("The reversal date is missing or in the future.")
    if on < receipt.received_on:
        raise ReceiptError("The reversal date is before the receipt.")
    lines = [c for c in receipt.lines if c.reversed_on is None]
    late = max([c.applied_on for c in lines] or [on])
    if on < late:
        raise ReceiptError(f"Part of this receipt was used on {late}. Choose that date or a later one.")
    left = D(receipt.amount) - sum((D(c.amount) for c in lines), D0)
    # A refund in TriB may already have paid back money that came from this receipt.
    pool = credit_for(receipt.customer_id, receipt.account_type or "MACHINE", receipt.currency)
    receipt.reversed_on, receipt.reversed_by = on, user
    receipt.reverse_reason, receipt.reversed_at = reason.strip()[:200], datetime.utcnow()
    for c in lines:
        c.reversed_on = on
    if commit:
        db.session.commit()
    return left > pool                    # True: the account is now overdrawn by a refund, tell somebody


# ---------------- cash movements for the reports ----------------
def cash_movements(date_from=None, date_to=None):
    """(date, receipt, signed amount): a receipt on its date, and a reversal as a minus on the reversal date,
    so a month that was already reported never changes afterwards."""
    out = []
    for r in Receipt.query.filter(Receipt.origin.notin_(NOT_CASH), Receipt.method.notin_(("Credit note", "Refund"))).all():
        for on, sign in ((r.received_on, 1), (r.reversed_on, -1)):
            if on and (not date_from or on >= date_from) and (not date_to or on <= date_to):
                out.append((on, r, sign * D(r.amount)))
    return out


def paid_movements(date_from=None, date_to=None):
    """The same for the parts set against instalments, which is what commission is based on."""
    out = []
    q = db.session.query(Collection, Receipt).join(Receipt, Collection.receipt_id == Receipt.id).filter(
        Receipt.origin.notin_(NOT_CASH), Receipt.method.notin_(("Credit note", "Refund")))
    for c, r in q.all():
        for on, sign in ((c.applied_on, 1), (c.reversed_on, -1)):
            if on and (not date_from or on >= date_from) and (not date_to or on <= date_to):
                out.append((on, c, r, sign * D(c.amount)))
    return out
