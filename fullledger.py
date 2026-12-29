"""Replace the entire ledger from one Excel workbook: customers, machines, and every instalment, old and new, with
what has been paid on it so far.

The file is checked first and nothing changes until it is confirmed. A backup of the ledger is taken in the same step,
and "Undo" puts it back. Customers that are in both keep their contact details, notes, calls and reminders.
"""
import io
import json
import zlib
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import text

import importer as imp
import receipts as rc
import services as svc
from models import (db, AccountCredit, Approval, CallNote, CallTask, Collection, Customer, Guarantee, Instalment, LedgerFile,
                    MachineAccount, Receipt, Reminder, User)

D, D0 = rc.D, Decimal("0")
KEEP_BACKUPS = 5
# (key, header, required, help, example)
SHEETS = {
    "Customers": [
        ("ref", "Customer Ref", "Yes", "One per customer, whatever currencies and machines it has", "EGP001"),
        ("name", "Customer Name", "Yes", "Arabic or English", "عيادة النور"),
        ("name_en", "Second Name", "No", "The name in the other language (used on e-invoices in TriB)", "Al Nour Clinic"),
        ("currency", "Main Currency", "Yes", "EGP or USD. Credit limits are in this currency", "EGP"),
        ("account_no", "Account No", "No", "The account number in the old system", "120301"),
        ("tax_id", "Tax Number", "No", "Tax registration number (needed for e-invoices in TriB)", "123-456-789"),
        ("contact", "Contact Person", "No", "", "Dr Ahmed"),
        ("phone", "Phone", "No", "", "+20 100 000 0000"),
        ("email", "Email", "No", "", ""),
        ("address", "Address", "No", "", "Cairo"),
        ("credit_limit", "Machine Credit Limit", "No", "", "500000"),
        ("parts_limit", "Parts Credit Limit", "No", "", "50000"),
        ("owner", "Ledger Owner", "No", "Username or full name of the credit controller", ""),
        ("notes", "Notes", "No", "", ""),
    ],
    "Machines": [
        ("code", "Machine Account", "Yes", "One per machine and currency", "EGP001-M01"),
        ("ref", "Customer Ref", "Yes", "Must be on the Customers sheet", "EGP001"),
        ("currency", "Currency", "Yes", "EGP or USD", "EGP"),
        ("model", "Machine Model", "No", "", "CBCT X5"),
        ("serial", "Serial No", "No", "", "SN-10025"),
        ("contract", "Contract Ref", "No", "", "CT-2025-014"),
        ("sold_on", "Sale Date", "No", "YYYY-MM-DD", "2025-01-15"),
    ],
    "Instalments": [
        ("inst_id", "Instalment ID", "Yes", "Different for every instalment", "EGP001-01"),
        ("ref", "Customer Ref", "Yes", "Must be on the Customers sheet", "EGP001"),
        ("machine", "Machine Account", "No", "From the Machines sheet. Blank = not linked to a machine", "EGP001-M01"),
        ("type", "Account Type", "No", "MACHINE (default) or PARTS", "MACHINE"),
        ("currency", "Currency", "No", "Blank = the machine's, else the customer's main currency", "EGP"),
        ("amount", "Original Amount", "Yes", "The full instalment, before any payment", "50000"),
        ("paid", "Paid To Date", "No", "What has been received on it so far (blank = nothing)", "20000"),
        ("paid_on", "Last Payment Date", "If paid", "YYYY-MM-DD", "2026-05-02"),
        ("due", "Due Date", "Yes", "YYYY-MM-DD", "2026-03-15"),
        ("raised", "Date Raised", "No", "YYYY-MM-DD. Blank = part of the opening balance", "2025-01-15"),
        ("security", "Security", "No", "Cheque / Trust Receipt / Unsecured …", "Cheque"),
        ("reference", "Reference", "No", "Cheque / invoice / contract number", "CHQ-88213"),
        ("description", "Description", "No", "", ""),
        ("trib_invoice", "TriB Invoice", "No", "Number of the invoice in TriB, when there is one", ""),
    ],
    "On account": [
        ("ref", "Customer Ref", "Yes", "Money received and not yet set against an instalment", "EGP001"),
        ("type", "Account Type", "No", "MACHINE (default) or PARTS", "MACHINE"),
        ("currency", "Currency", "No", "Blank = the customer's main currency", "EGP"),
        ("amount", "Amount", "Yes", "", "1500"),
        ("date", "Date Received", "Yes", "YYYY-MM-DD", "2026-06-20"),
        ("reference", "Reference", "No", "", "RCPT-1201"),
    ],
}


# ---------------- workbooks ----------------
def _sheet(wb, name, headers, rows, grey=False):
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    ws = wb.create_sheet(name)
    ws.append(headers)
    for j, h in enumerate(headers, 1):
        c = ws.cell(row=1, column=j)
        c.fill, c.font, c.alignment = PatternFill("solid", fgColor="1F3864"), Font(bold=True, color="FFFFFF"), Alignment(horizontal="center")
        ws.column_dimensions[get_column_letter(j)].width = max(14, len(h) + 3)
    for r in rows:
        ws.append(r)
        if grey:
            for c in ws[ws.max_row]:
                c.font = Font(color="9AA0A6", italic=True)
    ws.freeze_panes = "A2"
    return ws


def template():
    from openpyxl import Workbook
    wb = Workbook()
    wb.remove(wb.active)
    for name, cols in SHEETS.items():
        _sheet(wb, name, [c[1] for c in cols], [[c[4] for c in cols]], grey=True)
    rows = [[sheet, c[1], c[2], c[3], c[4]] for sheet, cols in SHEETS.items() for c in cols]
    ws = _sheet(wb, "Instructions", ["Sheet", "Column", "Required?", "What to enter", "Example"], rows)
    ws.column_dimensions["D"].width = 70
    ws.append([])
    ws.append(["Delete the grey example row on every sheet before uploading."])
    return _bytes(wb)


def export_current():
    """The ledger as it stands today, in the same layout as the upload: change it in Excel and send it back."""
    from openpyxl import Workbook
    wb = Workbook()
    wb.remove(wb.active)
    owners = {u.id: u.username for u in User.query.all()}
    custs = Customer.query.order_by(Customer.cust_ref).all()
    refs = {c.id: c.cust_ref for c in custs}
    f = lambda v: float(v) if v is not None else None
    data = {
        "Customers": [[c.cust_ref, c.name, c.name_en, c.currency, c.account_no, c.tax_id, c.contact_person, c.phone, c.email, c.address,
                       f(c.credit_limit), f(c.parts_credit_limit), owners.get(c.owner_id), c.notes] for c in custs],
        "Machines": [[m.code, refs[m.customer_id], m.currency, m.machine_model, m.serial_no, m.contract_ref, m.sold_on]
                     for m in MachineAccount.query.order_by(MachineAccount.code)],
        "Instalments": [], "On account": []}
    last = dict(db.session.query(Collection.instalment_id, db.func.max(Collection.collected_on)).filter(Collection.reversed_on.is_(None))
                .group_by(Collection.instalment_id).all())
    rows = svc.instalment_rows()
    desc = dict(db.session.query(Instalment.id, Instalment.description).all())
    for r in sorted(rows, key=lambda r: (r["cust_ref"], r["due_date"] or date.max, r["inst_id"])):
        amount = round(r["original"] - r["closed"], 2)          # what a conversion or reschedule closed lives on in the new instalments
        if amount <= 0:
            continue
        data["Instalments"].append([r["inst_id"], r["cust_ref"], r["machine_code"] or None, r["account_type"], r["currency"], amount,
                                    r["received"] or None, last.get(r["id"]) if r["received"] else None, r["due_date"], r["date_raised"],
                                    r["security"], r["reference"], desc.get(r["id"]), r["trib_invoice"]])
    u = rc.used()
    for r in rc.live_receipts():
        left = D(r.amount) - u.get(r.id, D0)
        if left > 0:
            data["On account"].append([refs[r.customer_id], r.account_type, r.currency, float(left), r.received_on, r.txn_ref or r.number])
    for name, cols in SHEETS.items():
        _sheet(wb, name, [c[1] for c in cols], data[name])
    return _bytes(wb)


def _bytes(wb):
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ---------------- reading and checking ----------------
def _txt(v, limit, errs=None, what=""):
    if isinstance(v, float) and v.is_integer():
        v = int(v)                                 # Excel stores 120301 as 120301.0
    v = str(v if v is not None else "").strip()
    if len(v) > limit and errs is not None:
        errs.append(f"{what} is longer than {limit} characters")
    return v[:limit] or None


def read(raw):
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
    names = {imp._norm(n): n for n in wb.sheetnames}
    out = {}
    for sheet, cols in SHEETS.items():
        real = names.get(imp._norm(sheet))
        if real is None:
            if sheet in ("Customers", "Instalments"):
                raise ValueError(f"The sheet '{sheet}' is missing. Use the template")
            out[sheet] = []
            continue
        rows = list(wb[real].iter_rows(values_only=True))
        heads = {imp._norm(h): j for j, h in enumerate(rows[0] if rows else []) if h}
        idx = {key: heads.get(imp._norm(h)) for key, h, *_ in cols}
        missing = [h for key, h, req, *_ in cols if req == "Yes" and idx[key] is None]
        if missing:
            raise ValueError(f"Sheet '{sheet}' has no column " + ", ".join(missing))
        out[sheet] = [dict(_row=n, **{k: (row[j] if j is not None and j < len(row) else None) for k, j in idx.items()})
                      for n, row in enumerate(rows[1:], 2) if any(c not in (None, "") for c in row)]
    return out


def check(data):
    """(clean data, errors, warnings, totals). Everything is checked here; `apply` only writes."""
    errors, warnings = [], []
    today = date.today()

    def bad(sheet, row, key, errs):
        if errs:
            errors.append(dict(sheet=sheet, row=row, key=key or "", reason="; ".join(errs)))

    def ccy_of(v, default=None):
        return str(v or default or "").strip().upper()

    def day(v, errs, what, required=False, past=False):
        d = imp._to_date(v)
        if d == "ERR":
            errs.append(f"{what} is unreadable")
            return None
        if d is None and required:
            errs.append(f"{what} is required")
        if d and past and d > today:
            errs.append(f"{what} is in the future")
        return d

    def amount(v, errs, what, required=False):
        a = imp._to_amount(v)
        if a == "ERR" or (a is not None and a < 0):
            errs.append(f"{what} must be a positive number")
            return None
        if required and not a:
            errs.append(f"{what} is required")
        return None if a is None else Decimal(str(a))

    owners = {}
    for u in User.query.all():
        for n in (u.username, u.full_name):
            if n:
                owners[n.strip().lower()] = u.id
    custs, machines, insts, held = {}, {}, {}, []
    names = {}
    for r in data["Customers"]:
        errs = []
        ref = _txt(r["ref"], 20, errs, "Customer Ref")
        c = dict(ref=ref, name=_txt(r["name"], 200, errs, "Customer Name"), name_en=_txt(r["name_en"], 200), currency=ccy_of(r["currency"]),
                 account_no=_txt(r["account_no"], 40), tax_id=_txt(r["tax_id"], 30, errs, "Tax Number"), contact=_txt(r["contact"], 120),
                 phone=_txt(r["phone"], 40), email=_txt(r["email"], 120), address=_txt(r["address"], 1000),
                 credit_limit=amount(r["credit_limit"], errs, "Machine Credit Limit"), parts_limit=amount(r["parts_limit"], errs, "Parts Credit Limit"),
                 notes=_txt(r["notes"], 4000), owner_id=None)
        if not ref: errs.append("Customer Ref is required")
        if not c["name"]: errs.append("Customer Name is required")
        if c["currency"] not in svc.CURRENCIES: errs.append("Main Currency must be EGP or USD")
        if ref and ref.upper() in custs: errs.append("Customer Ref is in the file twice")
        if r["owner"]:
            c["owner_id"] = owners.get(str(r["owner"]).strip().lower())
            if not c["owner_id"]:
                warnings.append(f"Customers row {r['_row']}: there is no user called {r['owner']}, so {ref} keeps its present owner.")
        bad("Customers", r["_row"], ref, errs)
        if ref and ref.upper() not in custs:
            custs[ref.upper()] = c
            names.setdefault(imp._norm(c["name"]), []).append(ref)
    for refs in names.values():
        if len(refs) > 1:
            warnings.append(f"{' and '.join(refs)} have the same name. If they are one customer, use one Customer Ref with a machine account for each.")
    serials = {}
    for r in data["Machines"]:
        errs = []
        code, ref, ccy = _txt(r["code"], 40, errs, "Machine Account"), _txt(r["ref"], 20), ccy_of(r["currency"])
        m = dict(code=code, ref=ref, currency=ccy, model=_txt(r["model"], 120), serial=_txt(r["serial"], 80), contract=_txt(r["contract"], 120),
                 sold_on=day(r["sold_on"], errs, "Sale Date"))
        if not code: errs.append("Machine Account is required")
        if not ref or ref.upper() not in custs: errs.append(f"Customer {ref or ''} is not on the Customers sheet")
        if ccy not in svc.CURRENCIES: errs.append("Currency must be EGP or USD")
        if code and code.upper() in machines: errs.append("Machine Account is in the file twice")
        if m["serial"]:
            other = serials.setdefault((m["serial"].upper(), ccy), code)
            if other != code:
                warnings.append(f"Serial number {m['serial']} is on both {other} and {code}.")
        bad("Machines", r["_row"], code, errs)
        if code:
            machines.setdefault(code.upper(), m)
    for r in data["Instalments"]:
        errs = []
        iid, ref, code = _txt(r["inst_id"], 30, errs, "Instalment ID"), _txt(r["ref"], 20), _txt(r["machine"], 40)
        cust, m = custs.get((ref or "").upper()), machines.get((code or "").upper())
        kind = str(r["type"] or "MACHINE").strip().upper()
        ccy = ccy_of(r["currency"], m["currency"] if m else cust["currency"] if cust else None)
        amt, paid = amount(r["amount"], errs, "Original Amount", True), amount(r["paid"], errs, "Paid To Date") or D0
        i = dict(inst_id=iid, ref=ref, machine=code, type=kind, currency=ccy, amount=amt, paid=paid,
                 paid_on=day(r["paid_on"], errs, "Last Payment Date", past=True), due=day(r["due"], errs, "Due Date", True),
                 raised=day(r["raised"], errs, "Date Raised", past=True), security=_txt(r["security"], 60), reference=_txt(r["reference"], 200),
                 description=_txt(r["description"], 300), trib_invoice=_txt(r["trib_invoice"], 40))
        if not iid: errs.append("Instalment ID is required")
        if not cust: errs.append(f"Customer {ref or ''} is not on the Customers sheet")
        if kind not in svc.ACCOUNT_TYPES: errs.append("Account Type must be MACHINE or PARTS")
        if ccy not in svc.CURRENCIES: errs.append("Currency must be EGP or USD")
        if code and not m: errs.append(f"Machine Account {code} is not on the Machines sheet")
        if m and cust and (m["ref"] or "").upper() != cust["ref"].upper(): errs.append(f"Machine Account {code} belongs to {m['ref']}")
        if m and ccy != m["currency"]: errs.append(f"Machine Account {code} is in {m['currency']}")
        if m and kind == "PARTS": errs.append("Parts are not linked to a machine account")
        if amt and paid > amt: errs.append("Paid To Date is more than the instalment. Put the extra on the 'On account' sheet")
        if paid and not i["paid_on"]: errs.append("Last Payment Date is required when something was paid")
        if i["raised"] and i["paid_on"] and i["paid_on"] < i["raised"]: errs.append("Last Payment Date is before Date Raised")
        if iid and iid.upper() in insts: errs.append("Instalment ID is in the file twice")
        bad("Instalments", r["_row"], iid, errs)
        if iid:
            insts.setdefault(iid.upper(), i)
    for r in data["On account"]:
        errs = []
        ref = _txt(r["ref"], 20)
        cust = custs.get((ref or "").upper())
        h = dict(ref=ref, type=str(r["type"] or "MACHINE").strip().upper(), currency=ccy_of(r["currency"], cust["currency"] if cust else None),
                 amount=amount(r["amount"], errs, "Amount", True), date=day(r["date"], errs, "Date Received", True, True), reference=_txt(r["reference"], 60))
        if not cust: errs.append(f"Customer {ref or ''} is not on the Customers sheet")
        if h["type"] not in svc.ACCOUNT_TYPES: errs.append("Account Type must be MACHINE or PARTS")
        if h["currency"] not in svc.CURRENCIES: errs.append("Currency must be EGP or USD")
        bad("On account", r["_row"], ref, errs)
        held.append(h)
    if not custs or not insts:
        errors.append(dict(sheet="", row="", key="", reason="The file has no customers or no instalments."))
    clean = dict(customers=list(custs.values()), machines=list(machines.values()), instalments=list(insts.values()), held=held)
    return clean, errors, warnings, ({} if errors else file_totals(clean))


def file_totals(clean):
    out = {ccy: dict(count=0, original=D0, paid=D0, owed=D0, overdue=D0, credit=D0) for ccy in svc.CURRENCIES}
    for i in clean["instalments"]:
        t = out[i["currency"]]
        t["count"] += 1
        t["original"] += i["amount"]
        t["paid"] += i["paid"]
        t["owed"] += i["amount"] - i["paid"]
        if i["due"] < date.today():
            t["overdue"] += i["amount"] - i["paid"]
    for h in clean["held"]:
        out[h["currency"]]["credit"] += h["amount"]
    return out


def current_totals():
    k = svc.dashboard_kpis()
    n = dict(db.session.query(Instalment.currency, db.func.count(Instalment.id)).group_by(Instalment.currency).all())
    return {ccy: dict(count=n.get(ccy, 0), owed=k[ccy]["total"], overdue=k[ccy]["overdue"], credit=k[ccy]["credit"]) for ccy in svc.CURRENCIES}


def left_out(clean):
    """Customers in Collecta that are not in the file."""
    refs = {c["ref"].upper() for c in clean["customers"]}
    return [c for c in Customer.query.order_by(Customer.cust_ref).all() if c.cust_ref.upper() not in refs]


def blocked():
    """Why the ledger cannot be replaced or restored right now, or None."""
    n = Receipt.query.filter(Receipt.trib_status.in_(("queued", "waiting", "to_reverse", "reversal", "error"))).count()
    if n:
        return f"{n} receipt(s) are still being handled with TriB. Finish them first, then replace the ledger."
    n = Approval.query.filter_by(status="pending").count()
    if n:
        return f"{n} request(s) are waiting under Approvals. Approve or reject them first: they refer to instalments that would be replaced."
    return None


# ---------------- backup ----------------
TABLES = [Customer, MachineAccount, Instalment, Receipt, Collection, AccountCredit, Guarantee, CallTask, CallNote, Reminder]


def _plain(v):
    if isinstance(v, datetime):
        return {"t": v.isoformat()}
    if isinstance(v, date):
        return {"d": v.isoformat()}
    if isinstance(v, Decimal):
        return {"n": str(v)}
    return v


def _back(v):
    if isinstance(v, dict):
        (k, x), = v.items()
        return {"t": datetime.fromisoformat, "d": date.fromisoformat, "n": Decimal}[k](x)
    return v


def backup(user, note):
    data = {}
    for model in TABLES:
        cols = [c.name for c in model.__table__.columns]
        data[model.__tablename__] = [cols] + [[_plain(v) for v in row] for row in db.session.execute(model.__table__.select())]
    f = LedgerFile(kind="backup", created_by=user, note=note, filename=f"ledger {datetime.now():%Y-%m-%d %H:%M}",
                   data=zlib.compress(json.dumps(data, ensure_ascii=False).encode("utf-8"), 9))
    db.session.add(f)
    db.session.flush()
    old = LedgerFile.query.filter_by(kind="backup").order_by(LedgerFile.id.desc()).offset(KEEP_BACKUPS).all()
    for o in old:
        db.session.delete(o)
    return f


def _clear():
    for model in reversed(TABLES):
        db.session.execute(model.__table__.delete())


def restore(f, user):
    data = json.loads(zlib.decompress(f.data).decode("utf-8"))
    note = f"Before putting back the ledger of {f.created_at:%Y-%m-%d %H:%M}"
    backup(user, note)
    _clear()
    users = {u.id for u in User.query.all()}
    for model in TABLES:
        cols, *rows = data.get(model.__tablename__, [[]])
        have = {c.name for c in model.__table__.columns}
        values = [{k: _back(v) for k, v in zip(cols, row) if k in have} for row in rows]
        for v in values:
            if v.get("owner_id") and v["owner_id"] not in users:
                v["owner_id"] = None
        if values:
            db.session.execute(model.__table__.insert(), values)
        if db.engine.dialect.name == "postgresql":            # keep the automatic numbers ahead of the rows put back
            t = model.__tablename__
            db.session.execute(text(f"SELECT setval(pg_get_serial_sequence('{t}','id'), COALESCE((SELECT MAX(id) FROM {t}), 0) + 1, false)"))
    db.session.commit()
    db.session.expire_all()


def used_since(f):
    """Receipts and instalments entered after a backup was taken: putting it back would lose them."""
    q = Receipt.query.filter(Receipt.created_at > f.created_at, Receipt.origin.notin_(rc.NOT_CASH)).count()
    return q + Instalment.query.filter(Instalment.created_at > f.created_at, Instalment.origin.in_(("machine", "trib", "conversion", "reschedule"))).count()


# ---------------- writing ----------------
def apply(clean, user, remove_missing=False):
    """Replace the ledger in one step. Any failure leaves the old ledger exactly as it was."""
    try:
        f = backup(user, "Before the whole ledger was replaced")
        guarantees = [(g.id, db.session.get(Instalment, g.instalment_id).inst_id) for g in Guarantee.query.all() if g.instalment_id]
        db.session.execute(Guarantee.__table__.update().values(instalment_id=None))
        for model in (Collection, Receipt, AccountCredit, Instalment):
            db.session.execute(model.__table__.delete())
        db.session.execute(MachineAccount.__table__.delete())
        db.session.expire_all()
        existing = {c.cust_ref.upper(): c for c in Customer.query.all()}
        keep = {c["ref"].upper() for c in clean["customers"]}
        if remove_missing:
            for key, c in list(existing.items()):
                if key not in keep:
                    for model in (CallNote, CallTask, Reminder, Guarantee):
                        db.session.execute(model.__table__.delete().where(model.__table__.c.customer_id == c.id))
                    db.session.execute(Customer.__table__.delete().where(Customer.__table__.c.id == c.id))
                    del existing[key]
            db.session.expire_all()
        ids = {}
        for c in clean["customers"]:
            k = existing.get(c["ref"].upper())
            if not k:
                k = Customer(cust_ref=c["ref"], owner_id=c["owner_id"] or svc.default_owner_for(c["currency"]))
                db.session.add(k)
            k.name, k.currency = c["name"], c["currency"]
            for field, key in (("name_en", "name_en"), ("account_no", "account_no"), ("tax_id", "tax_id"), ("contact_person", "contact"), ("phone", "phone"),
                               ("email", "email"), ("address", "address"), ("credit_limit", "credit_limit"),
                               ("parts_credit_limit", "parts_limit"), ("owner_id", "owner_id"), ("notes", "notes")):
                if c[key] is not None:                       # a blank cell never wipes what Collecta already holds
                    setattr(k, field, c[key])
            db.session.flush()
            ids[c["ref"].upper()] = k.id
        mids = {}
        for m in clean["machines"]:
            k = MachineAccount(code=m["code"], customer_id=ids[m["ref"].upper()], currency=m["currency"], machine_model=m["model"], serial_no=m["serial"],
                               contract_ref=m["contract"], sold_on=m["sold_on"])
            db.session.add(k)
            db.session.flush()
            mids[m["code"].upper()] = k.id
        paid, by_code = {}, {}
        for i in clean["instalments"]:
            k = Instalment(inst_id=i["inst_id"], customer_id=ids[i["ref"].upper()], currency=i["currency"], account_type=i["type"],
                           original_amount=i["amount"], due_date=i["due"], date_raised=i["raised"], security=i["security"], reference=i["reference"],
                           description=i["description"], state="open", origin="original", trib_invoice=i["trib_invoice"],
                           machine_id=mids.get((i["machine"] or "").upper()))
            db.session.add(k)
            db.session.flush()
            by_code[i["inst_id"].upper()] = k.id
            if i["paid"]:
                paid.setdefault((k.customer_id, i["type"], i["currency"], i["paid_on"]), []).append((k.id, i["paid"]))
        for (cid, kind, ccy, on), lines in sorted(paid.items(), key=lambda x: (x[0][3], x[0][0])):
            r = Receipt(number=rc.next_number(on.year), customer_id=cid, account_type=kind, currency=ccy, amount=sum(a for _i, a in lines),
                        method="Other", received_on=on, received_by=None, origin="opening", comments="Paid before the ledger was loaded")
            db.session.add(r)
            db.session.flush()
            for iid, a in lines:
                db.session.add(Collection(customer_id=cid, instalment_id=iid, receipt_id=r.id, amount=a, currency=ccy, method="Other",
                                          collected_on=on, applied_on=on, comments="Paid before the ledger was loaded"))
        for h in clean["held"]:
            db.session.add(Receipt(number=rc.next_number(h["date"].year), customer_id=ids[h["ref"].upper()], account_type=h["type"], currency=h["currency"],
                                   amount=h["amount"], method="Other", received_on=h["date"], txn_ref=h["reference"], origin="opening",
                                   comments="On account when the ledger was loaded"))
            db.session.flush()
        for gid, code in guarantees:                          # cheques and notes find their instalment again by its ID
            g = db.session.get(Guarantee, gid)
            if g and code.upper() in by_code:
                g.instalment_id = by_code[code.upper()]
        db.session.flush()
        # Last check before saving: the ledger must equal the file to the piaster, in every currency.
        want, got = file_totals(clean), svc.dashboard_kpis()
        for ccy in svc.CURRENCIES:
            if D(got[ccy]["total"]) != want[ccy]["owed"] or D(got[ccy]["credit"]) != want[ccy]["credit"]:
                raise ValueError(f"The {ccy} ledger came to {got[ccy]['total']:,.2f} instead of {want[ccy]['owed']:,.2f}. Nothing was changed")
        db.session.commit()
        return f
    except Exception:
        db.session.rollback()
        raise


def pack(data):
    return zlib.compress(data)


def unpack(f):
    return zlib.decompress(f.data)
