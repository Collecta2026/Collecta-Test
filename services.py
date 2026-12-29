"""Business logic: net balances, ageing buckets, KPIs, reminder levels.

The ageing convention matches the Excel system exactly:
  * Overdue = strictly past the due date (an instalment due today is 'Current').
  * Buckets: Current, 1-30, 31-60, 61-90, 91-180, 181-365, 365+ Days, No Due Date.
Currencies are never mixed.
"""
from datetime import date
from decimal import Decimal
from sqlalchemy import func
from models import db, Customer, Instalment, Collection

BUCKETS = ["Current", "1-30 Days", "31-60 Days", "61-90 Days",
           "91-180 Days", "181-365 Days", "365+ Days", "No Due Date"]
OVERDUE_BUCKETS = ["1-30 Days", "31-60 Days", "61-90 Days",
                   "91-180 Days", "181-365 Days", "365+ Days"]


def bucket_for(days_overdue):
    if days_overdue is None:
        return "No Due Date"
    if days_overdue <= 0:
        return "Current"
    if days_overdue <= 30:
        return "1-30 Days"
    if days_overdue <= 60:
        return "31-60 Days"
    if days_overdue <= 90:
        return "61-90 Days"
    if days_overdue <= 180:
        return "91-180 Days"
    if days_overdue <= 365:
        return "181-365 Days"
    return "365+ Days"


CURRENCIES = ("EGP", "USD")
CLOSED = {"converted": "Converted", "rescheduled": "Rescheduled", "cancelled": "Cancelled"}


def _received_map(as_of, customer_id=None):
    """instalment_id -> total paid by that date (Decimal). A reversed receipt counts until the day it was reversed."""
    q = db.session.query(Collection.instalment_id, func.coalesce(func.sum(Collection.amount), 0)).filter(
        Collection.applied_on <= as_of, (Collection.reversed_on.is_(None)) | (Collection.reversed_on > as_of))
    if customer_id is not None:
        q = q.filter(Collection.customer_id == customer_id)
    return {iid: Decimal(str(total)) for iid, total in q.group_by(Collection.instalment_id).all()}


def instalment_rows(report_date=None, currency=None, account_type=None, customer_id=None):
    """Every instalment as it stood on the report date: what was paid by then, what is left, and its age.
    An instalment raised later is left out, and one converted or rescheduled later is still open."""
    today = date.today()
    report_date = report_date or today
    rec = _received_map(report_date, customer_id)
    q = db.session.query(Instalment, Customer).join(Customer, Instalment.customer_id == Customer.id)
    if currency:
        q = q.filter(Instalment.currency == currency)
    if account_type:
        q = q.filter(Instalment.account_type == account_type)
    if customer_id is not None:
        q = q.filter(Instalment.customer_id == customer_id)
    if report_date < today:
        q = q.filter((Instalment.date_raised.is_(None)) | (Instalment.date_raised <= report_date))
    from models import MachineAccount
    machines = {m.id: m for m in MachineAccount.query.all()}
    out = []
    for inst, cust in q.all():
        received = rec.get(inst.id, Decimal("0"))
        closed = Decimal(str(inst.closed_amount or 0)) if inst.closed_on and inst.closed_on <= report_date else Decimal("0")
        # What was converted or rescheduled is settled by that, not by cash. If a receipt behind the paid part is
        # reversed later, that part is owed again and shows here.
        net = max(Decimal("0"), Decimal(str(inst.original_amount or 0)) - received - closed)
        dov = (report_date - inst.due_date).days if inst.due_date else None
        state = "open"
        if net <= 0:
            if closed and inst.state in CLOSED:
                state = inst.state
                bucket, status = CLOSED[state], state.upper()
            else:
                bucket, status = "Settled", "SETTLED"
        elif inst.due_date is None:
            bucket, status = "No Due Date", "NO DATE"
        else:
            bucket = bucket_for(dov)
            status = "OVERDUE" if dov > 0 else "CURRENT"
        m = machines.get(inst.machine_id)
        out.append(dict(
            inst_id=inst.inst_id, cust_ref=cust.cust_ref, account_no=cust.account_no,
            customer=cust.name, currency=inst.currency,
            account_type=(inst.account_type or "MACHINE"),
            original=float(inst.original_amount or 0), received=float(received), closed=float(closed),
            net=float(net), due_date=inst.due_date, days_overdue=dov,
            bucket=bucket, status=status, security=inst.security,
            reference=inst.reference, customer_id=cust.id,
            state=state, origin=(inst.origin or "original"),
            orig_fx_rate=(float(inst.orig_fx_rate) if inst.orig_fx_rate is not None else None),
            id=inst.id, date_raised=inst.date_raised, trib_invoice=inst.trib_invoice,
            machine_id=inst.machine_id, machine_code=(m.code if m else ""), machine=(m.label if m else ""),
            legal=(cust.legal_status == "legal"),
        ))
    return out


ACCOUNT_TYPES = ["MACHINE", "PARTS"]
ACCOUNT_TYPE_LABELS = {"MACHINE": "Machine", "PARTS": "Parts & Accessories"}


def dashboard_kpis_by_type(report_date=None):
    """Per currency, split into Machine and Parts, each with its own totals, plus a combined line.
    EGP and USD are always kept separate."""
    rows = instalment_rows(report_date=report_date)
    out = {}
    for ccy in ("EGP", "USD"):
        sub = [r for r in rows if r["currency"] == ccy]
        block = {}
        for atype in ("MACHINE", "PARTS", "ALL"):
            s = sub if atype == "ALL" else [r for r in sub if r["account_type"] == atype]
            total = sum(r["net"] for r in s)
            overdue = sum(r["net"] for r in s if r["bucket"] in OVERDUE_BUCKETS)
            custs = {r["customer_id"] for r in s if r["net"] > 0}
            block[atype] = dict(total=total, overdue=overdue,
                                overdue_pct=(overdue / total * 100 if total else 0),
                                customers=len(custs))
        out[ccy] = block
    return out


def next_parts_inst_id(customer):
    """Next Parts invoice/instalment id for a customer, e.g. SP-EGP012-03."""
    from models import Instalment
    prefix = f"SP-{customer.cust_ref}-"
    nums = []
    for i in Instalment.query.filter_by(customer_id=customer.id, account_type="PARTS").all():
        if (i.inst_id or "").startswith(prefix):
            tail = i.inst_id[len(prefix):]
            if tail.isdigit():
                nums.append(int(tail))
    n = (max(nums) + 1) if nums else 1
    return f"{prefix}{n:02d}"


# ---------------- Upload 3: reschedule / add-machine / currency conversion ----------------
def next_deal_inst_id(customer, tag):
    """Next id for an instalment created by a deal action. tag e.g. 'CV' (conversion),
    'RS' (reschedule), 'MC' (machine). Produces CV-EGP012-01 etc."""
    from models import Instalment
    prefix = f"{tag}-{customer.cust_ref}-"
    nums = []
    for i in Instalment.query.filter_by(customer_id=customer.id).all():
        if (i.inst_id or "").startswith(prefix):
            t = i.inst_id[len(prefix):]
            if t.isdigit():
                nums.append(int(t))
    n = (max(nums) + 1) if nums else 1
    return f"{prefix}{n:02d}"


def open_instalments(customer_id, currency=None, account_type=None, machine_id=None):
    """Open (not converted/rescheduled/settled) instalment rows with net > 0 for a customer, oldest due first."""
    rows = [r for r in instalment_rows(currency=currency, account_type=account_type, customer_id=customer_id) if r["net"] > 0]
    if machine_id:
        rows = [r for r in rows if r["machine_id"] == machine_id]
    rows.sort(key=lambda r: (r["due_date"] or date.max, r["inst_id"]))
    return rows


def compute_conversion(items, agreed_rate):
    """FX conversion maths for the warning banner. items: dicts with net (USD outstanding),
    orig_fx_rate, inst_id. Compares agreed rate to each instalment's original contract rate.
    Returns per-line and totals: original EGP value, new EGP value, FX gain/loss, total deal value."""
    agreed = Decimal(str(agreed_rate))
    rows = []
    tot_usd = Decimal("0"); tot_orig = Decimal("0"); tot_new = Decimal("0"); have_orig = bool(items)
    for it in items:
        usd = Decimal(str(it["net"]))
        orig = Decimal(str(it["orig_fx_rate"])) if it.get("orig_fx_rate") else None
        orig_egp = (usd * orig) if orig is not None else None
        new_egp = (usd * agreed)
        diff = (new_egp - orig_egp) if orig_egp is not None else None
        rows.append(dict(inst_id=it["inst_id"], net_usd=float(usd),
                         orig_rate=(float(orig) if orig is not None else None),
                         orig_egp=(float(orig_egp) if orig_egp is not None else None),
                         new_egp=float(new_egp),
                         fx_diff=(float(diff) if diff is not None else None)))
        tot_usd += usd; tot_new += new_egp
        if orig_egp is not None:
            tot_orig += orig_egp
        else:
            have_orig = False          # one unknown rate makes the whole comparison meaningless
    fx_diff = float(tot_new - tot_orig) if have_orig else None
    return dict(rows=rows, agreed_rate=float(agreed),
                total_usd=float(tot_usd),
                total_orig_egp=(float(tot_orig) if have_orig else None),
                total_new_egp=float(tot_new),
                fx_diff=fx_diff,
                is_loss=(fx_diff is not None and fx_diff < -0.005),
                is_gain=(fx_diff is not None and fx_diff > 0.005))


def build_schedule(total, count, first_date, freq_days=30):
    """Split a total into `count` equal instalments (last absorbs rounding), dated from
    first_date every freq_days. Returns list of dict(amount, due_date)."""
    from datetime import timedelta
    total = Decimal(str(total)); count = max(1, min(360, int(count)))
    freq_days = max(1, min(3650, int(freq_days)))
    base = (total / count).quantize(Decimal("0.01"), rounding="ROUND_DOWN")
    amounts = [base] * (count - 1)
    amounts.append(total - base * (count - 1))
    out = []
    for n, a in enumerate(amounts):
        if freq_days in (30, 60, 90, 120, 180, 360):       # months: the same day of every month, not a day earlier each time
            due = add_months(first_date, n * freq_days // 30)
        else:
            due = first_date + timedelta(days=freq_days * n)
        out.append(dict(amount=float(a), due_date=due))
    return out


def add_months(d, months):
    import calendar
    y, m = divmod(d.month - 1 + months, 12)
    y, m = d.year + y, m + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def clearance_threshold_days():
    from models import get_setting
    try:
        return int(get_setting("clearance_overdue_days", "190"))
    except Exception:
        return 190


def customer_max_overdue(customer_id, report_date=None):
    """Highest days-overdue across a customer's open instalments (0 if none overdue)."""
    rows = [r for r in instalment_rows(report_date=report_date, customer_id=customer_id) if r["net"] > 0]
    days = [r["days_overdue"] for r in rows if r["days_overdue"] and r["days_overdue"] > 0]
    return max(days) if days else 0


def clearance_status(customer, report_date=None):
    """NO-GO if the customer is in legal OR more than the configured days overdue.
    Returns dict(ok, reasons, max_overdue, threshold)."""
    threshold = clearance_threshold_days()
    reasons = []
    if getattr(customer, "legal_status", "") == "legal":
        reasons.append("Account is in legal")
    mx = customer_max_overdue(customer.id, report_date)
    if mx > threshold:
        reasons.append(f"Overdue {mx} days (over {threshold}-day limit)")
    return dict(ok=(len(reasons) == 0), reasons=reasons, max_overdue=mx, threshold=threshold)


# ---- Guarantees ----
GUARANTEE_STATUSES = ["held", "due", "cleared", "bounced", "returned"]
INSTRUMENTS = {"CHEQUE": "Cheque", "PN": "Promissory Note"}


def guarantees_for(customer_id):
    from models import Guarantee
    return Guarantee.query.filter_by(customer_id=customer_id).order_by(Guarantee.due_date).all()


def guaranteed_instalment_ids():
    """Set of instalment ids that have at least one live guarantee (not bounced/returned)."""
    from models import Guarantee
    ids = set()
    for g in Guarantee.query.filter(Guarantee.status.in_(["held", "due", "cleared"])).all():
        if g.instalment_id:
            ids.add(g.instalment_id)
    return ids


def unguaranteed_exposure(report_date=None, currency=None):
    """Open MACHINE instalments with no live guarantee instrument, grouped for the report.
    Parts are excluded by design (they carry no guarantee)."""
    gids = guaranteed_instalment_ids()
    rows = [r for r in instalment_rows(report_date=report_date, currency=currency,
                                       account_type="MACHINE")
            if r["state"] == "open" and r["net"] > 0 and r["id"] not in gids]
    rows.sort(key=lambda r: (r["currency"], -r["net"]))
    return rows


def propose_allocation(customer_id, account_type, currency, amount, machine_id=None):
    """Oldest-due-date-first allocation within one account and currency, or within one machine.
    Legal-customer instalments are skipped in the auto-suggestion (0), but still listed so the
    controller can deliberately allocate to them on override. Ties broken by instalment ID;
    instalments with no due date come last. Any surplus stays on the receipt as money on account."""
    remaining = Decimal(str(amount))
    amount = remaining
    out = []
    for r in open_instalments(customer_id, currency, account_type):
        net = Decimal(str(r["net"]))
        sugg = Decimal("0")
        if not r["legal"] and (not machine_id or r["machine_id"] == machine_id):
            sugg = min(remaining, net)
            remaining -= sugg
        out.append(dict(id=r["id"], inst_id=r["inst_id"], due_date=r["due_date"], machine=r["machine"],
                        bucket=r["bucket"], net=float(net), suggested=float(sugg), legal=r["legal"]))
    return dict(rows=out, amount=float(amount), allocated=float(amount - remaining), surplus=float(remaining))


def account_credits_for(customer_id, report_date=None):
    """Money on account for a customer, for display on the customer page."""
    from receipts import credits
    return [dict(account_type=t, currency=ccy, balance=float(v)) for (_c, t, ccy), v in sorted(credits(report_date, customer_id).items())]


def ageing_impact(pairs):
    """pairs: list of (bucket, amount). Returns {bucket: total} in ageing order."""
    order = ["Current", "1-30 Days", "31-60 Days", "61-90 Days", "91-180 Days",
             "181-365 Days", "365+ Days", "No Due Date"]
    d = {}
    for bucket, amt in pairs:
        d[bucket] = d.get(bucket, 0) + amt
    return [(b, d[b]) for b in order if b in d] + [(b, v) for b, v in d.items() if b not in order]


def conversion_report_rows():
    """All currency conversions (source USD instalments closed as converted), for the report."""
    from models import Instalment, Customer
    out = []
    q = (db.session.query(Instalment, Customer)
         .join(Customer, Instalment.customer_id == Customer.id)
         .filter(Instalment.state == "converted"))
    for inst, cust in q.all():
        usd = float(inst.closed_amount if inst.closed_amount is not None else inst.original_amount or 0)
        orig = float(inst.orig_fx_rate) if inst.orig_fx_rate is not None else None
        rate = float(inst.converted_rate) if inst.converted_rate is not None else None
        orig_egp = (usd * orig) if orig is not None else None
        new_egp = (usd * rate) if rate is not None else None
        diff = (new_egp - orig_egp) if (orig_egp is not None and new_egp is not None) else None
        out.append(dict(inst_id=inst.inst_id, customer=cust.name, cust_ref=cust.cust_ref,
                        usd=usd, orig_rate=orig, agreed_rate=rate,
                        orig_egp=orig_egp, new_egp=new_egp, fx_diff=diff,
                        agreement_ref=inst.agreement_ref, linked_id=inst.linked_id,
                        when=inst.closed_on))
    out.sort(key=lambda r: (r["when"] or date.min), reverse=True)
    return out


def customer_balances(report_date=None, customer_id=None):
    """One row per customer and currency: total still owed, overdue, bucket split, oldest days, money on
    account, and the balance after that money. A customer who buys in two currencies has two rows."""
    from receipts import credits
    agg = {}

    def row(cid, ref, acct, name, ccy, legal):
        return agg.setdefault((cid, ccy), dict(
            customer_id=cid, cust_ref=ref, account_no=acct, customer=name, currency=ccy, total=0.0, overdue=0.0,
            credit=0.0, balance=0.0, oldest=0, legal=legal, buckets={b: 0.0 for b in BUCKETS}))
    for r in instalment_rows(report_date=report_date, customer_id=customer_id):
        c = row(r["customer_id"], r["cust_ref"], r["account_no"], r["customer"], r["currency"], r["legal"])
        c["total"] += r["net"]
        if r["net"]:
            c["buckets"][r["bucket"]] = c["buckets"].get(r["bucket"], 0.0) + r["net"]
        if r["bucket"] in OVERDUE_BUCKETS:
            c["overdue"] += r["net"]
            if r["days_overdue"] and r["days_overdue"] > c["oldest"]:
                c["oldest"] = r["days_overdue"]
    held = credits(report_date, customer_id)
    if held:
        custs = {c.id: c for c in Customer.query.all()}
        for (cid, _type, ccy), v in held.items():
            k = custs[cid]
            row(cid, k.cust_ref, k.account_no, k.name, ccy, k.legal_status == "legal")["credit"] += float(v)
    for c in agg.values():
        for f in ("total", "overdue", "credit"):
            c[f] = round(c[f], 2)
        c["buckets"] = {b: round(v, 2) for b, v in c["buckets"].items()}
        c["balance"] = round(c["total"] - c["credit"], 2)
    return list(agg.values())


def balances_map(report_date=None, customer_id=None):
    """customer_id -> its rows, main currency first."""
    main = {c.id: c.currency for c in Customer.query.all()}
    out = {}
    for b in customer_balances(report_date, customer_id):
        out.setdefault(b["customer_id"], []).append(b)
    for cid, rows in out.items():
        rows.sort(key=lambda b: (b["currency"] != main.get(cid), b["currency"]))
    return out


def in_currency(amount, ccy, target):
    """Only to weigh a debt in one currency against a limit in another, at the rate in Settings."""
    if ccy == target:
        return amount
    fx = get_fx()
    return amount * fx if target == "EGP" else amount / fx


def limit_positions(report_date=None):
    """(customer_id, account type) -> everything owed on that account in the customer's main currency, the currency
    its credit limit is set in. Debts in the other currency count at the rate in Settings."""
    main = {c.id: c.currency for c in Customer.query.all()}
    out = {}
    for r in instalment_rows(report_date=report_date):
        if r["net"] > 0:
            key = (r["customer_id"], r["account_type"])
            out[key] = round(out.get(key, 0.0) + in_currency(r["net"], r["currency"], main[r["customer_id"]]), 2)
    return out


def dashboard_kpis(report_date=None):
    """KPIs per currency (never combined)."""
    from receipts import credits
    rows = instalment_rows(report_date=report_date)
    held = {ccy: float(sum(v for (_c, _t, cur), v in credits(report_date).items() if cur == ccy)) for ccy in CURRENCIES}
    k = {}
    for ccy in CURRENCIES:
        sub = [r for r in rows if r["currency"] == ccy]
        total = sum(r["net"] for r in sub)
        overdue = sum(r["net"] for r in sub if r["bucket"] in OVERDUE_BUCKETS)
        custs = {r["customer_id"] for r in sub if r["net"] > 0}
        cust_overdue = {r["customer_id"] for r in sub if r["bucket"] in OVERDUE_BUCKETS}
        total, overdue = round(total, 2), round(overdue, 2)
        k[ccy] = dict(total=total, overdue=overdue, credit=held[ccy], balance=round(total - held[ccy], 2),
                      overdue_pct=(overdue / total * 100 if total else 0),
                      customers=len(custs), customers_overdue=len(cust_overdue))
    return k


def aged_matrix(currency, report_date=None):
    """Customer x bucket matrix for one currency, sorted by total desc, with totals."""
    custs = [c for c in customer_balances(report_date=report_date)
             if c["currency"] == currency and (c["total"] or c["credit"])]
    custs.sort(key=lambda c: c["total"], reverse=True)
    show_buckets = [b for b in BUCKETS if b != "No Due Date"] + \
                   (["No Due Date"] if any(c["buckets"].get("No Due Date") for c in custs) else [])
    totals = {b: round(sum(c["buckets"].get(b, 0.0) for c in custs), 2) for b in show_buckets}
    grand = round(sum(c["total"] for c in custs), 2)
    overdue = round(sum(c["overdue"] for c in custs), 2)
    credit = round(sum(c["credit"] for c in custs), 2)
    return dict(customers=custs, buckets=show_buckets, totals=totals,
                grand=grand, overdue=overdue, credit=credit, balance=round(grand - credit, 2))


def ageing_summary(report_date=None):
    """Bucket totals per currency for the dashboard."""
    rows = instalment_rows(report_date=report_date)
    out = {}
    for ccy in ("EGP", "USD"):
        sub = [r for r in rows if r["currency"] == ccy]
        out[ccy] = {b: round(sum(r["net"] for r in sub if r["bucket"] == b), 2) for b in BUCKETS}
        out[ccy]["_total"] = round(sum(r["net"] for r in sub), 2)
    return out


def collections_summary(report_date=None):
    """Money collected up to a date and how many receipts brought it in (reversed receipts are taken out)."""
    from receipts import cash_movements
    m = {ccy: dict(amount=0.0, count=0) for ccy in CURRENCIES}
    for _on, r, amt in cash_movements(None, report_date or date.today()):
        if r.currency in m:
            m[r.currency]["amount"] = round(m[r.currency]["amount"] + float(amt), 2)
            m[r.currency]["count"] += 1 if amt > 0 else -1
    return m


# ---------------- Reminder-letter logic (4 levels) ----------------
REMINDER_LEVELS = {
    1: dict(name="Reminder (Level 1)", tone="courtesy",
            trigger="1–30 days overdue",
            heading="Payment Reminder",
            body=("We note that the following amount on your account is now overdue. "
                  "This may simply be an oversight. We would be grateful if you could "
                  "arrange settlement at your earliest convenience.")),
    2: dict(name="Second Reminder (Level 2)", tone="firm",
            trigger="31–60 days overdue",
            heading="Second Payment Reminder",
            body=("Our records show the amount below remains outstanding despite our "
                  "earlier reminder. Please arrange payment within 7 days to keep your "
                  "account in good standing.")),
    3: dict(name="Urgent Notice (Level 3)", tone="urgent",
            trigger="61–90 days overdue",
            heading="Urgent — Overdue Account",
            body=("The amount below is now significantly overdue. Immediate payment is "
                  "required. Should we not receive payment or hear from you within 7 days, "
                  "your account may be placed on stop and further supplies suspended.")),
    4: dict(name="Final Demand (Level 4)", tone="final",
            trigger="over 90 days overdue",
            heading="FINAL DEMAND",
            body=("This is our final demand for payment of the overdue amount below. "
                  "Unless payment is received in full within 7 days, we will refer the "
                  "matter for recovery/legal action without further notice, and any "
                  "additional costs may be added to your account.")),
}


def reminder_level_for_days(oldest_days):
    """Map the oldest overdue age to a reminder level (0 = nothing due)."""
    if not oldest_days or oldest_days <= 0:
        return 0
    if oldest_days <= 30:
        return 1
    if oldest_days <= 60:
        return 2
    if oldest_days <= 90:
        return 3
    return 4


def reminder_candidates(report_date=None):
    """Customers with overdue balances and their suggested reminder level."""
    out = []
    for c in customer_balances(report_date=report_date):
        if c.get("legal"):
            continue
        lvl = reminder_level_for_days(c["oldest"])
        if lvl > 0 and c["overdue"] > 0:
            c = dict(c)
            c["level"] = lvl
            c["level_name"] = REMINDER_LEVELS[lvl]["name"]
            out.append(c)
    out.sort(key=lambda c: (-c["level"], -c["overdue"]))
    return out


# ---------------- FX & EGP-equivalent ----------------
def get_fx():
    """USD -> EGP rate (editable in Settings). Default 50.5."""
    from models import get_setting
    try:
        return float(get_setting("fx_rate", "50.5"))
    except (TypeError, ValueError):
        return 50.5


def egp_equivalent(report_date=None):
    """Combined book value expressed in EGP using the current FX rate.
    Currencies remain separate in every report; this is a memo total only."""
    k = dashboard_kpis(report_date)
    fx = get_fx()
    return dict(fx=fx,
                total=k["EGP"]["total"] + k["USD"]["total"] * fx,
                overdue=k["EGP"]["overdue"] + k["USD"]["overdue"] * fx)


# ---------------- Monthly collections by method ----------------
def collections_by_month():
    """Return per-currency {month: {method: amount, _total: amount}} plus method list. Full receipts, money on
    account included; a reversal is a minus in the month it was reversed."""
    from receipts import METHODS, cash_movements
    methods = list(METHODS)
    out = {ccy: {} for ccy in CURRENCIES}
    for on, r, amt in cash_movements():
        if r.currency not in out:
            continue
        meth = r.method if r.method in methods else "Other"
        bucket = out[r.currency].setdefault(on.strftime("%Y-%m"), {mm: 0.0 for mm in methods})
        bucket[meth] = round(bucket[meth] + float(amt), 2)
    # add totals per month
    totals = {ccy: {mm: 0.0 for mm in methods} for ccy in CURRENCIES}
    for ccy in out:
        for m, d in out[ccy].items():
            d["_total"] = round(sum(d[mm] for mm in methods), 2)
            for mm in methods:
                totals[ccy][mm] = round(totals[ccy][mm] + d[mm], 2)
        totals[ccy]["_total"] = round(sum(totals[ccy][mm] for mm in methods), 2)
    return dict(data=out, methods=methods, totals=totals)


# ==================== Credit-controller call scheduler ====================
# Prioritises which overdue customers to call, driven by aged debt: a
# transparent score combining amount, age, security and escalation, tuned by a
# selectable collection strategy. Currencies are ranked on an EGP-equivalent
# basis (using the FX rate) purely so one call list can span both books.

from datetime import timedelta, datetime

CALL_STRATEGIES = {
    "balanced": dict(label="Balanced", amount=.35, age=.30, security=.15, escalation=.15, promise=.05),
    "cash":     dict(label="Maximise cash recovery", amount=.55, age=.20, security=.10, escalation=.10, promise=.05),
    "oldest":   dict(label="Reduce oldest debt", amount=.25, age=.50, security=.10, escalation=.10, promise=.05),
    "risk":     dict(label="Risk-based (unsecured first)", amount=.20, age=.30, security=.35, escalation=.10, promise=.05),
}
OUTCOMES = ["promise_to_pay", "no_answer", "callback", "dispute", "paid", "refused"]


def get_call_setting(key, default):
    from models import get_setting
    return get_setting(key, default)


def get_strategy():
    s = get_call_setting("call_strategy", "balanced")
    return s if s in CALL_STRATEGIES else "balanced"


def _last_contact_map():
    """customer_id -> most recent contact date (completed call or sent reminder)."""
    from models import CallTask, Reminder
    m = {}
    for t in CallTask.query.filter(CallTask.last_contact.isnot(None)).all():
        d = t.last_contact
        if d and (t.customer_id not in m or d > m[t.customer_id]):
            m[t.customer_id] = d
    for r in Reminder.query.all():
        if r.sent_on and (r.customer_id not in m or r.sent_on > m[r.customer_id]):
            m[r.customer_id] = r.sent_on
    return m


def _payments_by_customer():
    from receipts import live_receipts, NOT_CASH
    out = {}
    for r in live_receipts():
        if r.origin not in NOT_CASH and r.amount > 0:
            out.setdefault(r.customer_id, []).append((r.received_on, float(r.amount)))
    return out


def promise_kept(task, payments):
    """Kept: at least 95% of the promised amount (any payment, where no amount was given) came in between the call
    and three days after the promised date."""
    if not task.promise_date:
        return False
    start = task.last_contact or (task.created_at.date() if task.created_at else task.promise_date)
    paid = sum(a for on, a in payments.get(task.customer_id, []) if start <= on <= task.promise_date + timedelta(days=3))
    return paid > 0 and paid >= 0.95 * float(task.promise_amount or 0)


def _broken_promises(report_date=None):
    """customer_ids whose latest promise to pay has passed without the money coming in."""
    from models import CallTask
    today = report_date or date.today()
    latest = {}
    for t in CallTask.query.filter(CallTask.outcome == "promise_to_pay", CallTask.promise_date.isnot(None)).order_by(CallTask.id).all():
        latest[t.customer_id] = t
    payments = _payments_by_customer()
    return {cid for cid, t in latest.items() if t.promise_date < today and not promise_kept(t, payments)}


def _over_limit_customers(report_date=None):
    """customer_ids whose machine or parts debt exceeds their credit limit."""
    owed = limit_positions(report_date)
    out = set()
    for c in Customer.query.all():
        for kind, limit in (("MACHINE", c.credit_limit), ("PARTS", c.parts_credit_limit)):
            if limit is not None and owed.get((c.id, kind), 0) > float(limit):
                out.add(c.id)
    return out


def _guarantee_due_soon(within_days=14):
    """customer_ids with a live cheque/PN due within N days or already past due."""
    from models import Guarantee
    today = date.today()
    horizon = today + timedelta(days=within_days)
    out = set()
    for g in Guarantee.query.filter(Guarantee.status.in_(["held", "due"])).all():
        if g.due_date and g.due_date <= horizon:
            out.add(g.customer_id)
    return out


def _broken_reschedule(report_date=None):
    """customer_ids with a rescheduled instalment that is now overdue (missed new terms)."""
    rows = instalment_rows(report_date=report_date)
    out = set()
    for r in rows:
        if (r.get("origin") == "reschedule" and r["state"] == "open"
                and r["net"] > 0 and r["days_overdue"] and r["days_overdue"] > 0):
            out.add(r["customer_id"])
    return out


def collection_priority(report_date=None, strategy=None, owner_id=None):
    """Score every customer with overdue debt. Returns list sorted by score desc.
    If owner_id is given, only that ledger owner's customers are considered."""
    report_date = report_date or date.today()
    w = CALL_STRATEGIES[strategy or get_strategy()]
    rows = instalment_rows(report_date=report_date)

    from models import Customer
    owner_of = {c.id: c.owner_id for c in Customer.query.all()}

    agg = {}
    for r in rows:
        if r["bucket"] not in OVERDUE_BUCKETS:
            continue
        if r.get("legal"):          # legal accounts are handled by the legal team, not chased
            continue
        if owner_id is not None and owner_of.get(r["customer_id"]) != owner_id:
            continue
        a = agg.setdefault(r["customer_id"], dict(
            customer_id=r["customer_id"], cust_ref=r["cust_ref"], customer=r["customer"],
            account_no=r["account_no"], amounts={}, phone=None,
            overdue=0.0, unsecured=0.0, oldest=0))
        a["amounts"][r["currency"]] = round(a["amounts"].get(r["currency"], 0.0) + r["net"], 2)
        value = in_currency(r["net"], r["currency"], "EGP")      # only to rank customers against each other
        a["overdue"] += value
        if (r["security"] or "").lower().startswith("unsec"):
            a["unsecured"] += value
        if r["days_overdue"] and r["days_overdue"] > a["oldest"]:
            a["oldest"] = r["days_overdue"]

    if not agg:
        return []
    last = _last_contact_map()
    broken = _broken_promises(report_date)
    over_limit = _over_limit_customers(report_date)
    guar_due = _guarantee_due_soon()
    broken_resched = _broken_reschedule(report_date)
    threshold = clearance_threshold_days()
    # phone numbers
    from models import Customer
    phones = {c.id: c.phone for c in Customer.query.all()}

    def egp_eq(a):
        return a["overdue"]

    max_amt = max(egp_eq(a) for a in agg.values()) or 1
    out = []
    for a in agg.values():
        amt_f = egp_eq(a) / max_amt                     # 0..1
        age_f = min(a["oldest"] / 365.0, 1.0)           # 0..1
        sec_f = (a["unsecured"] / a["overdue"]) if a["overdue"] else 0
        lvl = reminder_level_for_days(a["oldest"])      # 1..4
        esc_f = lvl / 4.0
        prom_f = 1.0 if a["customer_id"] in broken else 0.0
        score = 100 * (w["amount"] * amt_f + w["age"] * age_f + w["security"] * sec_f
                       + w["escalation"] * esc_f + w["promise"] * prom_f)
        # --- transparent signal bonuses (Upload 4 aware) with reason chips ---
        cid = a["customer_id"]
        reasons = []
        if a["oldest"] >= 1:
            reasons.append(f"{a['oldest']}d overdue")
        approaching_legal = (not a.get("legal")) and threshold - 30 <= a["oldest"] < threshold
        if cid in broken:
            score += 10; reasons.append("broken promise")
        if cid in broken_resched:
            score += 10; reasons.append("broken reschedule")
        if approaching_legal:
            score += 10; reasons.append(f"nearing legal ({threshold}d)")
        if cid in guar_due:
            score += 12; reasons.append("cheque/PN due")
        if cid in over_limit:
            score += 8; reasons.append("over limit")
        lc = last.get(cid)
        if lc:
            dsc = (report_date - lc).days
            if dsc >= 30:
                score += 5; reasons.append(f"no contact {dsc}d")
        else:
            reasons.append("never contacted")
        a = dict(a)
        a.update(phone=phones.get(cid), score=round(score, 1), level=lvl,
                 unsecured_pct=round(100 * sec_f), broken_promise=bool(prom_f),
                 over_limit=(cid in over_limit), guarantee_due=(cid in guar_due),
                 broken_reschedule=(cid in broken_resched), approaching_legal=approaching_legal,
                 reasons=reasons, last_contact=lc)
        out.append(a)
    out.sort(key=lambda x: x["score"], reverse=True)
    return out


WEEKENDS = {"fri_sat": ("Friday and Saturday", (4, 5)), "fri": ("Friday only", (4,)), "sat_sun": ("Saturday and Sunday", (5, 6))}


def is_working_day(d):
    """The working week set in Settings: Sunday to Thursday unless changed."""
    return d.weekday() not in WEEKENDS.get(get_call_setting("weekend", "fri_sat"), WEEKENDS["fri_sat"])[1]


def _business_days(start, n):
    days, d = [], start
    while len(days) < n:
        if is_working_day(d):
            days.append(d)
        d += timedelta(days=1)
    return days


def generate_call_plan(start_date=None, days=5, capacity=15, cooldown=5, assigned_to=None,
                       strategy=None, replace_pending=True, owner_id=None):
    """Create prioritised CallTask rows across working days. Returns count created.
    If owner_id is set, the plan covers only that controller's allocated ledger."""
    from models import db, CallTask
    start_date = start_date or date.today()
    today = date.today()
    if replace_pending:
        dq = CallTask.query.filter(CallTask.status == "pending",
                                   CallTask.scheduled_for >= start_date)
        if owner_id is not None:
            from models import Customer
            ids = [c.id for c in Customer.query.filter_by(owner_id=owner_id).all()]
            dq = dq.filter(CallTask.customer_id.in_(ids or [-1]))
        dq.delete(synchronize_session=False)
        db.session.commit()

    pending_future = {t.customer_id for t in CallTask.query.filter(
        CallTask.status == "pending", CallTask.scheduled_for >= start_date).all()}

    pri = collection_priority(strategy=strategy, owner_id=owner_id)
    eligible = []
    for p in pri:
        if p["customer_id"] in pending_future:
            continue
        lc = p["last_contact"]
        if lc and (today - lc).days < cooldown:
            continue
        eligible.append(p)

    slots = _business_days(start_date, days)
    created = 0
    idx = 0
    for day in slots:
        for rank in range(1, capacity + 1):
            if idx >= len(eligible):
                break
            p = eligible[idx]; idx += 1
            db.session.add(CallTask(customer_id=p["customer_id"], scheduled_for=day,
                                    priority_score=p["score"], rank=rank, status="pending",
                                    assigned_to=assigned_to))
            created += 1
        if idx >= len(eligible):
            break
    db.session.commit()
    return created


def controller_scorecard(start=None, end=None):
    """Per-controller activity & effectiveness over a date window.
    Activity: calls assigned vs completed (coverage). Effectiveness: promises obtained,
    promises kept, cash collected in the window. Normalised so it can gate commission later."""
    from models import CallTask, User
    from receipts import cash_movements
    payments = _payments_by_customer()
    end = end or date.today()
    start = start or (end - timedelta(days=30))

    # map a controller display name -> user
    users = User.query.all()
    name_of = {}
    for u in users:
        name_of[u.username] = u
        if u.full_name:
            name_of[u.full_name] = u

    stats = {}

    def row(key):
        return stats.setdefault(key, dict(controller=key, assigned=0, completed=0,
                                          contacted=0, promises=0, promises_kept=0,
                                          collected=0.0, collected_ccy={}))

    # calls assigned/completed in window
    for t in CallTask.query.filter(CallTask.scheduled_for >= start,
                                   CallTask.scheduled_for <= end).all():
        who = t.assigned_to or "(unassigned)"
        r = row(who)
        r["assigned"] += 1
        if t.status == "completed":
            r["completed"] += 1
        if t.outcome and t.outcome not in ("no_answer",):
            r["contacted"] += 1
        if t.outcome == "promise_to_pay":
            r["promises"] += 1
            if promise_kept(t, payments):
                r["promises_kept"] += 1

    # cash collected in window, attributed to the receiver; each currency on its own
    for _on, c, amt in cash_movements(start, end):
        r = row(c.received_by or "(unknown)")
        r["collected"] += in_currency(float(amt), c.currency, "EGP")     # only for the order of the list
        r["collected_ccy"][c.currency] = round(r["collected_ccy"].get(c.currency, 0) + float(amt), 2)

    out = []
    for key, r in stats.items():
        cov = (r["completed"] / r["assigned"] * 100) if r["assigned"] else 0
        keep = (r["promises_kept"] / r["promises"] * 100) if r["promises"] else 0
        r["coverage_pct"] = round(cov)
        r["promise_keep_pct"] = round(keep)
        out.append(r)
    out.sort(key=lambda x: (x["coverage_pct"], x["collected"]), reverse=True)
    return dict(rows=out, start=start, end=end)


def call_list_for(day, assigned_to=None, owner_id=None):
    """Pending calls scheduled for a day, enriched with current overdue + score, ordered.
    owner_id restricts to a controller's allocated ledger."""
    from models import CallTask, Customer
    today = date.today()
    when = CallTask.scheduled_for <= day if day == today else CallTask.scheduled_for == day     # missed calls stay on today's list
    q = CallTask.query.filter(when, CallTask.status == "pending")
    if assigned_to:
        q = q.filter(CallTask.assigned_to == assigned_to)
    tasks = q.all()
    if owner_id is not None:
        owned = {c.id for c in Customer.query.filter_by(owner_id=owner_id).all()}
        tasks = [t for t in tasks if t.customer_id in owned]
    pri = {p["customer_id"]: p for p in collection_priority()}
    out = []
    for t in tasks:
        p = pri.get(t.customer_id, {})
        out.append(dict(task=t, cust=t.customer, amounts=p.get("amounts", {}), score=t.priority_score or 0,
                        level=p.get("level", 0), oldest=p.get("oldest", 0),
                        phone=t.customer.phone, broken=p.get("broken_promise", False),
                        reasons=p.get("reasons", []), over_limit=p.get("over_limit", False),
                        guarantee_due=p.get("guarantee_due", False),
                        approaching_legal=p.get("approaching_legal", False)))
    out.sort(key=lambda x: x["score"], reverse=True)
    return out


def log_call_outcome(task_id, outcome, user, promise_amount=None, promise_date=None, notes=None):
    """Record a call result and auto-schedule the appropriate follow-up."""
    from models import db, CallTask
    t = db.session.get(CallTask, task_id)
    if not t or t.status != "pending" or outcome not in OUTCOMES:
        return None
    today = date.today()
    t.status = "completed"
    t.outcome = outcome
    t.completed_at = datetime.utcnow()
    t.last_contact = today
    t.assigned_to = t.assigned_to or user
    t.notes = notes
    follow = None
    if outcome == "promise_to_pay":
        t.promise_amount = promise_amount
        t.promise_date = promise_date
        follow = (promise_date + timedelta(days=1)) if promise_date else today + timedelta(days=7)
    elif outcome in ("no_answer", "callback"):
        follow = today + timedelta(days=2)
    elif outcome == "dispute":
        follow = today + timedelta(days=3)
    elif outcome == "refused":
        follow = today + timedelta(days=7)
    # 'paid' -> no follow-up
    if follow:
        while not is_working_day(follow):
            follow += timedelta(days=1)
        db.session.add(CallTask(customer_id=t.customer_id, scheduled_for=follow,
                                priority_score=t.priority_score, status="pending",
                                assigned_to=t.assigned_to, notes=f"Follow-up: {outcome}"))
    db.session.commit()
    return t


def call_stats():
    from models import CallTask
    today = date.today()
    pending = CallTask.query.filter(CallTask.status == "pending").count()
    due_today = CallTask.query.filter(CallTask.status == "pending",
                                      CallTask.scheduled_for <= today).count()
    completed = CallTask.query.filter(CallTask.status == "completed").count()
    promises = CallTask.query.filter(CallTask.outcome == "promise_to_pay").count()
    return dict(pending=pending, due_today=due_today, completed=completed, promises=promises)


# ==================== Contact notes / comments trail ====================
def bucket_at(due_date, on_date):
    """Ageing bucket of an instalment on a given date (used to snapshot at collection)."""
    if not due_date:
        return "No Due Date"
    return bucket_for((on_date - due_date).days)


def add_note(customer_id, author, text, kind="note", call_task_id=None):
    from models import db, CallNote
    if not text:
        return None
    n = CallNote(customer_id=customer_id, author=author, text=text, kind=kind,
                 call_task_id=call_task_id)
    db.session.add(n)
    db.session.commit()
    return n


def customer_notes(customer_id, limit=100):
    from models import CallNote
    return (CallNote.query.filter_by(customer_id=customer_id)
            .order_by(CallNote.created_at.desc()).limit(limit).all())


# ==================== Commission (weighted by ageing bucket) ====================
# Controllers earn commission on collections, weighted by the ageing bucket the
# money was collected from (older debt is harder, so it carries a higher rate).
# Rates are editable in Settings; targets are optional (per controller/currency/bucket).

COMMISSION_ORDER = ["Current", "1-30 Days", "31-60 Days", "61-90 Days",
                    "91-180 Days", "181-365 Days", "365+ Days", "No Due Date"]
DEFAULT_COMMISSION = {"Current": 0.5, "1-30 Days": 1.0, "31-60 Days": 1.5,
                      "61-90 Days": 2.0, "91-180 Days": 3.0, "181-365 Days": 4.0,
                      "365+ Days": 5.0, "No Due Date": 1.0}


def _bkt_suffix(b):
    return b.lower().replace(" ", "_").replace("-", "_").replace("+", "plus")


def _bucket_key(b):
    return "comm_rate_" + _bkt_suffix(b)


def _owner_key(b):
    return "comm_owner_" + _bkt_suffix(b)


def get_commission_rates():
    from models import get_setting
    out = {}
    for b in COMMISSION_ORDER:
        v = get_setting(_bucket_key(b), None)
        try:
            out[b] = float(v) if v not in (None, "") else DEFAULT_COMMISSION[b]
        except (TypeError, ValueError):
            out[b] = DEFAULT_COMMISSION[b]
    return out


def set_commission_rates(form):
    from models import set_setting
    for b in COMMISSION_ORDER:
        key = _bucket_key(b)
        if key in form:
            set_setting(key, form.get(key) or DEFAULT_COMMISSION[b])
        okey = _owner_key(b)
        if okey in form and form.get(okey) not in (None, ""):
            set_setting(okey, form.get(okey))


def get_targets():
    """(controller, currency, bucket) -> target amount."""
    from models import CommissionTarget
    return {(t.controller, t.currency, t.bucket): float(t.target_amount or 0)
            for t in CommissionTarget.query.all()}


def get_owner_share(bucket=None):
    """Percent of commission going to the ledger owner; the rest goes to whoever
    recorded the collection. Can be set per ageing bucket, else the global default
    (70) applies."""
    from models import get_setting
    try:
        g = float(get_setting("commission_owner_share", "70"))
    except (TypeError, ValueError):
        g = 70.0
    g = max(0.0, min(100.0, g))
    if bucket is None:
        return g
    v = get_setting(_owner_key(bucket))
    if v not in (None, ""):
        try:
            return max(0.0, min(100.0, float(v)))
        except (TypeError, ValueError):
            return g
    return g


def owner_shares_by_bucket():
    return {b: get_owner_share(b) for b in COMMISSION_ORDER}


def _new_role_block(rates):
    return dict(buckets={b: dict(collected=0.0, rate=rates.get(b, 0), commission=0.0,
                                 target=0.0) for b in COMMISSION_ORDER},
                collected=0.0, commission=0.0, target=0.0, weighted_ach=None)


def commission_report(date_from=None, date_to=None, controller=None, group_by="owner"):
    """Per-controller commission, weighted by ageing bucket, SPLIT between the
    ledger owner and the person who recorded the collection. Each controller's
    total = their owner-share (collections from their ledger) + their collector-
    share (collections they recorded). Currencies never combined."""
    from models import Customer
    from receipts import paid_movements
    rates = get_commission_rates()
    targets = get_targets()
    names = owner_name_map()
    owner_of = {c.id: c.owner_id for c in Customer.query.all()}

    rep = {}   # name -> ccy -> {'owner':block, 'collector':block, 'total_commission'}

    def block(name, ccy):
        r = rep.setdefault(name, {})
        cc = r.setdefault(ccy, dict(owner=_new_role_block(rates),
                                    collector=_new_role_block(rates),
                                    total_commission=0.0))
        return cc

    for _on, c, r, paid in paid_movements(date_from, date_to):      # a reversed receipt takes its commission back
        ccy = c.currency
        bucket = c.bucket_at_collection if c.bucket_at_collection in rates else "No Due Date"
        amt = float(paid)
        rate = rates.get(bucket, 0)
        comm = amt * rate / 100.0
        owner_share = get_owner_share(bucket) / 100.0
        collector_share = 1.0 - owner_share
        oid = owner_of.get(c.customer_id)
        owner_name = names.get(oid, "(unallocated)") if oid else "(unallocated)"
        collector_name = c.received_by or "(unattributed)"
        # owner share
        cc = block(owner_name, ccy)
        cc["owner"]["buckets"][bucket]["collected"] += amt
        cc["owner"]["buckets"][bucket]["commission"] += comm * owner_share
        cc["owner"]["collected"] += amt
        cc["owner"]["commission"] += comm * owner_share
        cc["total_commission"] += comm * owner_share
        # collector share
        cc2 = block(collector_name, ccy)
        cc2["collector"]["buckets"][bucket]["collected"] += amt
        cc2["collector"]["buckets"][bucket]["commission"] += comm * collector_share
        cc2["collector"]["collected"] += amt
        cc2["collector"]["commission"] += comm * collector_share
        cc2["total_commission"] += comm * collector_share

    # targets + achievement on the OWNER ledger
    for who, byccy in rep.items():
        for ccy, cc in byccy.items():
            ob = cc["owner"]
            tgt_total = 0.0
            ach_num = 0.0
            wsum = 0.0
            for b in COMMISSION_ORDER:
                t = targets.get((who, ccy, b), 0.0)
                ob["buckets"][b]["target"] = t
                tgt_total += t
                if t > 0:
                    ach_num += min(ob["buckets"][b]["collected"] / t, 2.0) * ob["buckets"][b]["rate"]
                    wsum += ob["buckets"][b]["rate"]
            ob["target"] = tgt_total
            ob["weighted_ach"] = (ach_num / wsum * 100) if wsum else None

    if controller:
        rep = {controller: rep.get(controller, {})}
    rep = {who: byccy for who, byccy in rep.items() if byccy or controller}
    return dict(report=rep, rates=rates, order=COMMISSION_ORDER,
                owner_share=get_owner_share(), collector_share=100.0 - get_owner_share(),
                splits=owner_shares_by_bucket())


def controllers_list():
    """Distinct collectors seen on receipts, plus all users."""
    from models import Receipt, User
    a = {r[0] for r in db.session.query(Receipt.received_by).distinct() if r[0]}
    b = {(u.full_name or u.username) for u in User.query.all()}
    return sorted(a | b)


# ==================== Ledger ownership / customer allocation ====================
# A manager allocates a range of customers to a credit controller, who becomes
# the "ledger owner". New customers are allocated too (explicitly at creation, or
# via a per-currency default owner). Performance and commission follow the owner.

def owner_name_map():
    """user_id -> display name."""
    from models import User
    return {u.id: (u.full_name or u.username) for u in User.query.all()}


def default_owner_for(currency):
    from models import get_setting
    v = get_setting(f"default_owner_{currency}")
    try:
        return int(v) if v else None
    except (TypeError, ValueError):
        return None


def _acct_num(x):
    digits = "".join(ch for ch in (x or "") if ch.isdigit())
    return int(digits) if digits else None


def allocate_range(owner_id, kind, frm, to):
    """Assign customers in a Cust Ref range ('ref') or account-number range ('account')."""
    from models import db, Customer
    frm = (frm or "").strip()
    to = (to or "").strip()
    changed = 0
    custs = Customer.query.all()
    if kind == "ref":
        lo, hi = frm.upper(), to.upper()
        for c in custs:
            r = (c.cust_ref or "").upper()
            if r and lo <= r <= hi:
                c.owner_id = owner_id; changed += 1
    else:
        lo, hi = _acct_num(frm), _acct_num(to)
        if lo is None or hi is None:
            return 0
        if lo > hi:
            lo, hi = hi, lo
        for c in custs:
            n = _acct_num(c.account_no)
            if n is not None and lo <= n <= hi:
                c.owner_id = owner_id; changed += 1
    db.session.commit()
    return changed


def allocation_summary(report_date=None):
    """Per-owner ledger: customers, outstanding, overdue (both currencies separate)."""
    names = owner_name_map()
    bals = customer_balances(report_date=report_date)
    from models import Customer
    owners = {c.id: c.owner_id for c in Customer.query.all()}
    out = {}
    for b in bals:
        if not (b["total"] or b["credit"]):
            continue
        oid = owners.get(b["customer_id"])
        key = names.get(oid, "(unallocated)") if oid else "(unallocated)"
        o = out.setdefault(key, dict(owner_id=oid, EGP=dict(n=0, total=0.0, overdue=0.0),
                                     USD=dict(n=0, total=0.0, overdue=0.0)))
        ccy = b["currency"]
        o[ccy]["n"] += 1
        o[ccy]["total"] += b["total"]
        o[ccy]["overdue"] += b["overdue"]
    return out


def controller_performance(date_from=None, date_to=None, report_date=None):
    """Per ledger owner: ledger size (outstanding/overdue), collections in the
    period from OWNED customers, recovery rate and commission. Per currency."""
    from models import Customer
    names = owner_name_map()
    owner_of = {c.id: c.owner_id for c in Customer.query.all()}
    comm = commission_report(date_from, date_to, group_by="owner")["report"]

    # ledger balances per owner
    perf = {}
    for b in customer_balances(report_date=report_date):
        oid = owner_of.get(b["customer_id"])
        who = names.get(oid, "(unallocated)") if oid else "(unallocated)"
        if not (b["total"] or b["credit"]):
            continue
        p = perf.setdefault(who, {"EGP": dict(customers=0, outstanding=0.0, overdue=0.0,
                                              collected=0.0, commission=0.0),
                                  "USD": dict(customers=0, outstanding=0.0, overdue=0.0,
                                              collected=0.0, commission=0.0)})
        ccy = b["currency"]
        p[ccy]["customers"] += 1
        p[ccy]["outstanding"] += b["total"]
        p[ccy]["overdue"] += b["overdue"]
    # collections/commission in period (owner-ledger collections + total commission incl. split)
    for who, byccy in comm.items():
        perf.setdefault(who, {"EGP": dict(customers=0, outstanding=0.0, overdue=0.0, collected=0.0, commission=0.0),
                              "USD": dict(customers=0, outstanding=0.0, overdue=0.0, collected=0.0, commission=0.0)})
        for ccy, cc in byccy.items():
            perf[who][ccy]["collected"] += cc["owner"]["collected"]
            perf[who][ccy]["commission"] += cc["total_commission"]
    # recovery rate = collected / (collected + current overdue)
    for who, byccy in perf.items():
        for ccy, p in byccy.items():
            denom = p["collected"] + p["overdue"]
            p["recovery_pct"] = (p["collected"] / denom * 100) if denom else None
    return perf


# ==================== Branding (white-label) & month helpers ====================
DEFAULT_PRODUCT = "Collecta"
DEFAULT_ORG = "Scientific Gate"
VERSION = "2.0"


def get_brand():
    from models import get_setting
    return dict(product=get_setting("product_name", DEFAULT_PRODUCT) or DEFAULT_PRODUCT,
                org=get_setting("org_name", DEFAULT_ORG) or DEFAULT_ORG)


def month_bounds(month_str=None):
    """Return (first_day, last_day) for 'YYYY-MM' (defaults to current month)."""
    import calendar
    today = date.today()
    if month_str:
        try:
            y, m = [int(x) for x in month_str.split("-")[:2]]
        except (ValueError, AttributeError):
            y, m = today.year, today.month
    else:
        y, m = today.year, today.month
    last = calendar.monthrange(y, m)[1]
    return date(y, m, 1), date(y, m, last)


def commission_statement_rows(date_from=None, date_to=None, controller=None):
    """Flat rows for a month-end commission statement CSV export."""
    data = commission_report(date_from, date_to, controller=controller)
    rows = [["Controller", "Currency", "Role", "Ageing Bucket", "Collected",
             "Rate %", "Owner Share %", "Commission"]]
    for who, byccy in sorted(data["report"].items()):
        for ccy, cc in byccy.items():
            for role in ("owner", "collector"):
                blk = cc[role]
                if not blk["collected"]:
                    continue
                for b in data["order"]:
                    r = blk["buckets"][b]
                    if r["collected"]:
                        rows.append([who, ccy, role, b, f"{r['collected']:.2f}",
                                     f"{r['rate']:.2f}",
                                     (f"{data['splits'][b]:.0f}" if role == "owner" else ""),
                                     f"{r['commission']:.2f}"])
                rows.append([who, ccy, role.upper() + " SUBTOTAL", "",
                             f"{blk['collected']:.2f}", "", "", f"{blk['commission']:.2f}"])
            rows.append([who, ccy, "TOTAL COMMISSION", "", "", "", "",
                         f"{cc['total_commission']:.2f}"])
    return rows


# ==================== Legal sub-ledger & doubtful-debt provision ====================
# Uncollected accounts can be transferred to a separate LEGAL sub-ledger for review
# with the legal team. Legal accounts drop out of routine chasing (calls/reminders)
# and carry a doubtful-debt provision (a % of the outstanding deemed unrecoverable).

LEGAL_STAGES = ["Referred to legal", "Demand letter issued", "Litigation filed",
                "Judgment obtained", "Enforcement", "Settlement agreed", "Written off"]


def legal_provision_default():
    from models import get_setting
    try:
        return float(get_setting("legal_provision_default", "100"))
    except (TypeError, ValueError):
        return 100.0


def transfer_to_legal(cid, reason, stage, provision_pct, user):
    from models import db, Customer
    c = db.session.get(Customer, cid)
    if not c:
        return None
    c.legal_status = "legal"
    c.legal_date = date.today()
    c.legal_reason = reason
    c.legal_stage = stage or "Referred to legal"
    c.provision_pct = provision_pct if provision_pct is not None else legal_provision_default()
    db.session.commit()
    add_note(cid, user, f"Transferred to LEGAL sub-ledger — stage: {c.legal_stage}, "
                        f"provision {float(c.provision_pct):.0f}%. {reason or ''}".strip(),
             kind="legal")
    return c


def update_legal(cid, stage, provision_pct, user):
    from models import db, Customer
    c = db.session.get(Customer, cid)
    if not c or c.legal_status != "legal":
        return None
    if stage:
        c.legal_stage = stage
    if provision_pct is not None:
        c.provision_pct = provision_pct
    db.session.commit()
    add_note(cid, user, f"Legal case updated — stage: {c.legal_stage}, "
                        f"provision {float(c.provision_pct or 0):.0f}%.", kind="legal")
    return c


def return_from_legal(cid, user):
    from models import db, Customer
    c = db.session.get(Customer, cid)
    if not c:
        return None
    c.legal_status = "active"
    db.session.commit()
    add_note(cid, user, "Returned from legal sub-ledger to active collections.", kind="legal")
    return c


def _empty_legal_tot():
    return dict(n=0, gross=0.0, overdue=0.0, provision=0.0, net=0.0)


def legal_ledger(report_date=None):
    """Accounts in the legal sub-ledger with doubtful-debt provision. Per currency."""
    from models import Customer
    legal = {c.id: c for c in Customer.query.filter_by(legal_status="legal").all()}
    default_pct = legal_provision_default()
    rows = []
    totals = {"EGP": _empty_legal_tot(), "USD": _empty_legal_tot()}
    for b in customer_balances(report_date=report_date):
        if b["customer_id"] not in legal:
            continue
        c = legal[b["customer_id"]]
        if not (b["total"] or b["credit"]):
            continue
        pct = float(c.provision_pct) if c.provision_pct is not None else default_pct
        owed = max(0.0, b["balance"])                # after any money on account
        provision = round(owed * pct / 100.0, 2)
        ccy = b["currency"]
        rows.append(dict(cust=c, currency=ccy, total=owed, overdue=min(owed, b["overdue"]),
                         oldest=b["oldest"], pct=pct, provision=provision,
                         net=owed - provision,
                         stage=c.legal_stage, legal_date=c.legal_date, reason=c.legal_reason))
        t = totals[ccy]
        t["n"] += 1
        t["gross"] += owed
        t["overdue"] += min(owed, b["overdue"])
        t["provision"] += provision
        t["net"] += owed - provision
    rows.sort(key=lambda x: x["total"], reverse=True)
    return dict(rows=rows, totals=totals)


def legal_summary(report_date=None):
    return legal_ledger(report_date=report_date)["totals"]


def legal_candidates(report_date=None, min_days=180):
    """Heavily overdue accounts not yet in legal — suggested for transfer."""
    from models import Customer
    active = {c.id for c in Customer.query.all() if c.legal_status != "legal"}
    out = []
    for b in customer_balances(report_date=report_date):
        if b["customer_id"] in active and b["overdue"] > 0 and b["oldest"] >= min_days:
            out.append(b)
    out.sort(key=lambda x: -x["overdue"])
    return out


def next_customer_ref(currency, reserved=None):
    """Next unused customer reference for a currency, e.g. EGP049 / USD015.
    Uses (highest existing number + 1); `reserved` avoids clashes within a batch."""
    import re as _re
    from models import Customer
    prefix = (currency or "EGP").upper()
    reserved = {r.upper() for r in (reserved or set())}
    taken = set(reserved)
    nums = []
    for c in Customer.query.all():
        r = (c.cust_ref or "").upper()
        if r:
            taken.add(r)
        m = _re.match(rf"^{_re.escape(prefix)}0*(\d+)$", r)
        if m and (c.currency or "").upper() == prefix:
            nums.append(int(m.group(1)))
    n = (max(nums) + 1) if nums else 1
    while f"{prefix}{n:03d}" in taken:
        n += 1
    return f"{prefix}{n:03d}"


# ---------------- Organisation logo (white-label branding asset) ----------------
def set_org_logo(data, mime):
    from models import db, BrandAsset
    a = db.session.get(BrandAsset, "org_logo")
    if not a:
        a = BrandAsset(key="org_logo"); db.session.add(a)
    a.mime = mime or "image/png"; a.data = data
    db.session.commit()


def get_org_logo():
    from models import db, BrandAsset
    a = db.session.get(BrandAsset, "org_logo")
    return (a.data, a.mime) if (a and a.data) else None


def has_org_logo():
    from models import db, BrandAsset
    try:
        a = db.session.get(BrandAsset, "org_logo")
        return bool(a and a.data)
    except Exception:
        return False


def clear_org_logo():
    from models import db, BrandAsset
    a = db.session.get(BrandAsset, "org_logo")
    if a:
        db.session.delete(a); db.session.commit()


# ---------------- Machine accounts (sub-accounts of a customer) ----------------
def next_machine_code(customer, reserved=()):
    """Next sub-account code of a customer, e.g. EGP012-M02."""
    from models import MachineAccount
    prefix = f"{customer.cust_ref}-M"
    taken = {m.code.upper() for m in MachineAccount.query.filter(MachineAccount.code.like(prefix + "%")).all()} | {r.upper() for r in reserved}
    n = 1
    while f"{prefix}{n:02d}".upper() in taken:
        n += 1
    return f"{prefix}{n:02d}"


def machine_rows(customer_id, report_date=None):
    """Each machine of a customer with what is still owed on it, plus one line per currency for debt that is not
    linked to a machine. Totals always equal the customer's own balance."""
    from models import MachineAccount
    out = {m.id: dict(machine=m, currency=m.currency, total=0.0, overdue=0.0, paid=0.0, original=0.0, open=0)
           for m in MachineAccount.query.filter_by(customer_id=customer_id).order_by(MachineAccount.code).all()}
    for r in instalment_rows(report_date=report_date, customer_id=customer_id):
        key = r["machine_id"] or (r["account_type"], r["currency"])
        if not r["machine_id"] and not r["net"] and key not in out:
            continue
        a = out.setdefault(key, dict(machine=None, account_type=r["account_type"], currency=r["currency"], total=0.0,
                                     overdue=0.0, paid=0.0, original=0.0, open=0))
        a["total"] = round(a["total"] + r["net"], 2)
        a["paid"] = round(a["paid"] + r["received"], 2)
        a["original"] = round(a["original"] + r["original"], 2)
        if r["net"]:
            a["open"] += 1
        if r["bucket"] in OVERDUE_BUCKETS:
            a["overdue"] = round(a["overdue"] + r["net"], 2)
    return list(out.values())


# ---------------- Statement of account ----------------
def statement(customer_id, currency, date_from=None, date_to=None):
    """Every movement on a customer's account in one currency with a running balance. The closing balance is
    the same figure as in the aged analysis for that date, after money on account."""
    from models import Receipt
    date_to = date_to or date.today()
    moves = []
    for i in Instalment.query.filter_by(customer_id=customer_id, currency=currency).all():
        # A debt without a date raised was there when the ledger was loaded, so it belongs to the opening balance.
        moves.append((i.date_raised or date.min, 0, i.inst_id, i.description or i.reference or "Instalment",
                      float(i.original_amount), 0.0, i.due_date))
        if i.closed_on and i.closed_amount:
            moves.append((i.closed_on, 1, i.inst_id, f"{CLOSED.get(i.state, i.state)} {i.agreement_ref or ''}".strip(), 0.0, float(i.closed_amount), None))
    for r in Receipt.query.filter_by(customer_id=customer_id, currency=currency).all():
        amt = float(r.amount)
        text = f"Receipt · {r.method}" if amt > 0 else "Refund"
        text += f" · {r.cheque_number or r.txn_ref}" if (r.cheque_number or r.txn_ref) else ""
        moves.append((r.received_on, 2, r.number, text, max(0.0, -amt), max(0.0, amt), None))
        if r.reversed_on:
            moves.append((r.reversed_on, 3, r.number, f"Reversed: {r.reverse_reason}", max(0.0, amt), max(0.0, -amt), None))
    moves.sort(key=lambda m: (m[0], m[1], m[2]))
    opening, bal, rows = 0.0, 0.0, []
    for on, _k, ref, text, dr, cr, due in moves:
        if on > date_to:
            break
        bal = round(bal + dr - cr, 2)
        if date_from and on < date_from:
            opening = bal
            continue
        rows.append(dict(date=(None if on == date.min else on), ref=ref, text=text, debit=dr, credit=cr, balance=bal, due=due))
    return dict(rows=rows, opening=opening, closing=bal, debit=round(sum(r["debit"] for r in rows), 2),
                credit=round(sum(r["credit"] for r in rows), 2))
