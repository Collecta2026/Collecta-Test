"""Brings an existing Collecta database up to date, without losing anything in it.

Runs at every start. New tables and columns are added; nothing is dropped. The data steps run once, inside one
transaction, so a failure leaves the database exactly as it was and the start stops with the reason.
"""
import json
import logging
from collections import defaultdict
from datetime import date
from decimal import Decimal

from sqlalchemy import inspect, text

from models import (db, AccountCredit, Approval, Collection, Instalment, Receipt, Setting)

log = logging.getLogger("collecta")
DATA_VERSION = 2
D0 = Decimal("0")


def run():
    on_postgres = db.engine.dialect.name == "postgresql"
    if on_postgres:                       # two web workers start together: one does the work, the other waits
        lock = db.engine.connect()
        lock.execute(text("SELECT pg_advisory_lock(726251)"))
    try:
        db.create_all()
        _add_columns()
        _data_steps()
    except Exception:
        db.session.rollback()
        raise
    finally:
        if on_postgres:
            lock.execute(text("SELECT pg_advisory_unlock(726251)"))
            lock.close()


def _add_columns():
    insp = inspect(db.engine)
    quote = db.engine.dialect.identifier_preparer.quote
    for table in db.metadata.sorted_tables:
        have = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name not in have:
                kind = col.type.compile(db.engine.dialect)
                db.session.execute(text(f"ALTER TABLE {quote(table.name)} ADD COLUMN {quote(col.name)} {kind}"))
                log.info("added %s.%s", table.name, col.name)
    db.session.commit()


def _data_steps():
    mark = db.session.get(Setting, "data_version")
    done = int(mark.value) if mark and (mark.value or "").isdigit() else 0
    if done >= DATA_VERSION:
        return
    for sql in ("UPDATE instalments SET account_type='MACHINE' WHERE account_type IS NULL",
                "UPDATE instalments SET state='open' WHERE state IS NULL",
                "UPDATE instalments SET origin='original' WHERE origin IS NULL",
                "UPDATE collections SET applied_on=collected_on WHERE applied_on IS NULL"):
        db.session.execute(text(sql))
    _group_receipts()
    _closed_instalments()
    _credits_to_receipts()
    if not mark:
        mark = Setting(key="data_version")
        db.session.add(mark)
    mark.value = str(DATA_VERSION)
    db.session.commit()


def _same_moment(a, b):
    """Rows of one receipt were saved within a moment of each other. Without a time, the reference decides."""
    if a.created_at and b.created_at:
        return abs((b.created_at - a.created_at).total_seconds()) <= 2
    return not a.created_at and not b.created_at and bool(a.txn_ref)


def _group_receipts():
    """Receipts used to be stored as one row per instalment. Rows saved together become one receipt."""
    from receipts import next_number
    groups, last = [], {}
    for c in Collection.query.filter(Collection.receipt_id.is_(None)).order_by(Collection.id).all():
        kind = (db.session.get(Instalment, c.instalment_id).account_type or "MACHINE")
        key = (c.customer_id, kind, c.currency, c.txn_ref or "", c.method or "", c.collected_on, c.received_by or "")
        rows = last.get(key)
        if rows and _same_moment(rows[-1], c):
            rows.append(c)
        else:
            last[key] = rows = [c]
            groups.append((key, rows))
    for (cid, kind, ccy, ref, method, on, by), rows in groups:
        on = on or (rows[0].created_at.date() if rows[0].created_at else date.today())
        r = Receipt(number=next_number(on.year), customer_id=cid, account_type=kind, currency=ccy,
                    amount=sum((Decimal(str(c.amount)) for c in rows), D0), method=method or "Other", received_on=on,
                    txn_ref=ref or None, received_by=by or None, comments=rows[0].comments, origin="collecta",
                    created_at=rows[0].created_at)
        db.session.add(r)
        db.session.flush()
        for c in rows:
            c.receipt_id, c.collected_on, c.applied_on = r.id, on, on
    db.session.flush()
    # An instalment could be paid more than it was worth, and the excess then vanished from every balance.
    # It now shows as money on account of the receipt it came from.
    paid = defaultdict(list)
    for c in Collection.query.order_by(Collection.id).all():
        paid[c.instalment_id].append(c)
    for iid, rows in paid.items():
        excess = sum((Decimal(str(c.amount)) for c in rows), D0) - Decimal(str(db.session.get(Instalment, iid).original_amount or 0))
        for c in reversed(rows):
            if excess <= 0:
                break
            cut = min(excess, Decimal(str(c.amount)))
            c.amount = Decimal(str(c.amount)) - cut
            excess -= cut
            if c.amount == 0:
                db.session.delete(c)
    db.session.flush()


def _closed_instalments():
    """Record when, and for how much, converted and rescheduled instalments were closed."""
    decided = {}
    for ap in Approval.query.filter_by(status="approved").all():
        try:
            for iid in json.loads(ap.payload or "{}").get("source_ids", []):
                decided[int(iid)] = (ap.decided_at or ap.ts).date()
        except (ValueError, AttributeError, TypeError):
            continue
    for i in Instalment.query.filter(Instalment.state.in_(("converted", "rescheduled")), Instalment.closed_amount.is_(None)).all():
        paid = sum((Decimal(str(c.amount)) for c in Collection.query.filter_by(instalment_id=i.id)), D0)
        i.closed_amount = max(D0, Decimal(str(i.original_amount)) - paid)
        i.closed_on = decided.get(i.id) or (i.created_at.date() if i.created_at else date.today())


def _credits_to_receipts():
    from receipts import next_number
    for c in AccountCredit.query.all():
        bal = Decimal(str(c.balance or 0))
        if bal > 0:
            on = c.updated_at.date() if c.updated_at else date.today()
            db.session.add(Receipt(number=next_number(on.year), customer_id=c.customer_id, account_type=c.account_type or "MACHINE",
                                   currency=c.currency, amount=bal, method="Other", received_on=on, origin="credit",
                                   comments="Money already on account when receipts became single records"))
            c.balance = 0
