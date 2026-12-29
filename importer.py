"""Bulk import for Collecta: instalments and payments.

Flow: download an Excel template (with an Instructions/mapping sheet) -> paste rows
-> upload -> validate (preview) -> confirm -> audit report with old/new balances.
"""
import io
import csv
from datetime import datetime, date
from decimal import Decimal, InvalidOperation

import services as svc

# ---- column specs: (key, header, required, help, example) ----
SPECS = {
    "instalments": dict(
        title="Instalments",
        columns=[
            ("cust_ref", "Customer Ref", "No", "Leave blank for a new customer and Collecta assigns the next code; or give an existing ref", "(blank) or EGP049"),
            ("customer_name", "Customer Name", "If new", "Required for a new customer", "شركة النور"),
            ("currency", "Currency", "If new", "EGP or USD. Blank = the customer's main currency", "EGP"),
            ("account_no", "Account No", "No", "Optional account number for a new customer", "900123"),
            ("inst_id", "Instalment ID", "Yes", "Unique ID for this instalment", "EGP049-01"),
            ("account_type", "Account Type", "No", "MACHINE (default) or PARTS for spare-parts/accessories credit", "MACHINE"),
            ("machine", "Machine Account", "No", "Code of the customer's machine account, or a new code to create it (e.g. EGP049-M01)", "EGP049-M01"),
            ("machine_model", "Machine Model", "No", "For a new machine account", "CBCT X5"),
            ("serial_no", "Serial No", "No", "For a new machine account", "SN-10025"),
            ("original_amount", "Original Amount", "Yes", "Instalment amount (number, no currency symbol)", "50000"),
            ("due_date", "Due Date", "Yes", "Date the instalment is due (YYYY-MM-DD)", "2026-03-15"),
            ("date_raised", "Date Raised", "No", "Date the instalment was raised (YYYY-MM-DD)", "2026-01-15"),
            ("security", "Security", "No", "Cheque / Trust Receipt / Unsecured / etc.", "Cheque"),
            ("reference", "Reference", "No", "Cheque / invoice / contract number", "CHQ-88213"),
            ("description", "Description", "No", "Free-text note", "Q1 delivery"),
        ],
    ),
    "payments": dict(
        title="Payments (receipts)",
        columns=[
            ("inst_id", "Instalment ID", "Yes", "The instalment this receipt pays (must already exist). Rows with the same customer, date, method and Transaction Ref become one receipt", "EGP049-01"),
            ("amount", "Amount", "Yes", "Amount received (number, no currency symbol)", "20000"),
            ("method", "Method", "Yes", "Cash / Cheque / Bank Transfer / Card / Other", "Bank Transfer"),
            ("collected_on", "Collected On", "Yes", "Actual date received (YYYY-MM-DD)", "2026-05-02"),
            ("txn_ref", "Transaction Ref", "No", "Receipt / transaction reference", "RCPT-1201"),
            ("received_by", "Received By", "No", "Defaults to the person importing", "Ahmed"),
        ],
    ),
}


# ---------------- template ----------------
def build_template(kind):
    """Return xlsx bytes: a Data sheet (headers + 2 example rows) and an Instructions sheet."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    spec = SPECS[kind]
    wb = Workbook()
    ws = wb.active
    ws.title = "Data"
    headers = [c[1] for c in spec["columns"]]
    navy = PatternFill("solid", fgColor="1F3864")
    bold_white = Font(bold=True, color="FFFFFF")
    for j, h in enumerate(headers, 1):
        cell = ws.cell(row=1, column=j, value=h)
        cell.fill = navy; cell.font = bold_white
        cell.alignment = Alignment(horizontal="center")
        ws.column_dimensions[cell.column_letter].width = max(14, len(h) + 3)
    # two example rows (grey) the user overwrites
    grey = Font(color="9AA0A6", italic=True)
    if kind == "instalments":
        ex1 = ["", "شركة النور", "EGP", "900123", "NEW-01", "MACHINE", "", "", "", "50000", "2026-03-15", "2026-01-15", "Cheque", "CHQ-88213", "new customer — ref left blank, auto-assigned"]
        ex2 = ["EGP001", "", "", "", "EGP001-99", "MACHINE", "EGP001-M01", "CBCT X5", "SN-10025", "25000", "2026-06-15", "", "Trust Receipt", "TR-9", "existing customer — give its ref"]
    else:
        ex1 = [c[4] for c in spec["columns"]]
        ex2 = ["EGP049-01", "10000", "Cash", "2026-06-02", "RCPT-1202", ""]
    for r, ex in enumerate((ex1, ex2), start=2):
        for j, v in enumerate(ex, 1):
            c = ws.cell(row=r, column=j, value=v); c.font = grey
    ws.freeze_panes = "A2"
    # instructions sheet
    ins = wb.create_sheet("Instructions")
    ins.append(["Column", "Required?", "What to enter", "Example"])
    for j in range(1, 5):
        c = ins.cell(row=1, column=j); c.fill = navy; c.font = bold_white
    for key, header, req, help_, ex in spec["columns"]:
        ins.append([header, req, help_, ex])
    for col, w in zip("ABCD", (22, 12, 52, 22)):
        ins.column_dimensions[col].width = w
    ins.insert_rows(1)
    ins.cell(row=1, column=1, value=f"Collecta bulk import — {spec['title']}. "
             f"Paste your rows under the headers on the 'Data' sheet, in the same order. "
             f"Delete the two grey example rows before uploading.")
    ins.cell(row=1, column=1).font = Font(bold=True, color="1F3864")
    buf = io.BytesIO(); wb.save(buf); return buf.getvalue()


# ---------------- parsing ----------------
def _norm(s):
    return "".join(ch for ch in str(s or "").strip().lower() if ch.isalnum())


def read_table(file_storage, kind):
    """Read an uploaded xlsx or csv into a list of dict rows keyed by spec keys."""
    spec = SPECS[kind]
    header_to_key = {_norm(h): k for k, h, *_ in spec["columns"]}
    # also allow the internal key itself as a header
    for k, h, *_ in spec["columns"]:
        header_to_key.setdefault(_norm(k), k)
    name = (file_storage.filename or "").lower()
    rows = []
    raw = file_storage.read()
    if name.endswith(".csv") or (not name.endswith((".xlsx", ".xlsm"))):
        text = raw.decode("utf-8-sig", errors="replace")
        reader = csv.reader(io.StringIO(text))
        table = list(reader)
    else:
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
        ws = wb["Data"] if "Data" in wb.sheetnames else wb[wb.sheetnames[0]]
        table = [[c for c in row] for row in ws.iter_rows(values_only=True)]
    if not table:
        return []
    header_row = table[0]
    idx = {}
    for j, h in enumerate(header_row):
        k = header_to_key.get(_norm(h))
        if k:
            idx[k] = j
    for r_i, row in enumerate(table[1:], start=2):
        if row is None or all((c is None or str(c).strip() == "") for c in row):
            continue
        rec = {"_row": r_i}
        for k, j in idx.items():
            v = row[j] if j < len(row) else None
            rec[k] = v
        rows.append(rec)
    return rows


def _to_date(v):
    if v is None or str(v).strip() == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%Y/%m/%d", "%d %b %Y", "%d-%b-%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return "ERR"


def _to_amount(v):
    if v is None or str(v).strip() == "":
        return None
    try:
        d = Decimal(str(v).replace(",", "").replace(" ", ""))
        if not d.is_finite() or abs(d) >= Decimal("1e12"):
            return "ERR"
        return float(d.quantize(Decimal("0.01"), rounding="ROUND_HALF_UP"))
    except (InvalidOperation, ValueError):
        return "ERR"


# ---------------- validation ----------------
def validate(kind, rows):
    """Return (accepted, rejected). accepted rows are normalized dicts ready to commit."""
    from models import Customer, Instalment, MachineAccount
    accepted, rejected = [], []
    existing_cust = {c.cust_ref.upper(): c for c in Customer.query.all() if c.cust_ref}
    existing_inst = {i.inst_id.upper() for i in Instalment.query.all() if i.inst_id}
    seen_inst = set()
    machines = {m.code.upper(): m for m in MachineAccount.query.all()}
    new_machines = {}

    if kind == "instalments":
        for r in rows:
            errs = []
            ref = str(r.get("cust_ref") or "").strip()
            inst_id = str(r.get("inst_id") or "").strip()
            amt = _to_amount(r.get("original_amount"))
            due = _to_date(r.get("due_date"))
            raised = _to_date(r.get("date_raised"))
            ccy = str(r.get("currency") or "").strip().upper()
            name = str(r.get("customer_name") or "").strip()
            if not inst_id: errs.append("Instalment ID is required")
            if amt in (None, "ERR") or (isinstance(amt, float) and amt <= 0):
                errs.append("Original Amount must be a positive number")
            if due in (None, "ERR"): errs.append("Due Date is missing or unreadable")
            if raised == "ERR": errs.append("Date Raised is unreadable")
            elif raised and raised > date.today(): errs.append("Date Raised is in the future")
            if len(inst_id) > 30: errs.append("Instalment ID is longer than 30 characters")
            atype = str(r.get("account_type") or "MACHINE").strip().upper()
            if atype not in ("MACHINE", "PARTS"): errs.append("Account Type must be MACHINE or PARTS")
            mcode = str(r.get("machine") or "").strip()
            if ref:
                cust = existing_cust.get(ref.upper())
                is_new_customer = cust is None
                if is_new_customer:
                    if not name: errs.append("Customer Name is required for a new customer")
                    if ccy not in ("EGP", "USD"): errs.append("Currency (EGP/USD) is required for a new customer")
                else:
                    ccy = ccy or cust.currency
                    if ccy not in ("EGP", "USD"): errs.append("Currency must be EGP or USD")
            else:
                # blank ref -> a new customer; Collecta will auto-assign the next code
                is_new_customer = True
                if not name: errs.append("Provide a Customer Ref, or a Customer Name for a new customer")
                if ccy not in ("EGP", "USD"): errs.append("Currency (EGP/USD) is required for a new customer")
            if mcode:
                m = machines.get(mcode.upper())
                owner = (existing_cust.get(ref.upper()).id if ref and existing_cust.get(ref.upper()) else None)
                known = (m.customer_id, m.currency) if m else new_machines.setdefault(mcode.upper(), (owner or ref.upper() or _norm(name), ccy))
                if len(mcode) > 40: errs.append("Machine Account is longer than 40 characters")
                if known[0] != (owner or ref.upper() or _norm(name)): errs.append(f"Machine Account {mcode} belongs to another customer")
                elif known[1] != ccy: errs.append(f"Machine Account {mcode} is in {known[1]}")
                if atype == "PARTS": errs.append("Parts are not linked to a machine account")
            if inst_id and inst_id.upper() in existing_inst:
                errs.append("Instalment ID already exists in the system")
            if inst_id and inst_id.upper() in seen_inst:
                errs.append("Instalment ID is duplicated within the file")
            if inst_id: seen_inst.add(inst_id.upper())
            if errs:
                rejected.append(dict(row=r["_row"], key=inst_id or ref or name, reason="; ".join(errs)))
            else:
                accepted.append(dict(_row=r["_row"], cust_ref=ref, customer_name=name,
                                     currency=ccy,
                                     account_no=str(r.get("account_no") or "").strip() or None,
                                     inst_id=inst_id, original_amount=amt, account_type=atype, machine=mcode or None,
                                     machine_model=str(r.get("machine_model") or "").strip() or None,
                                     serial_no=str(r.get("serial_no") or "").strip() or None,
                                     due_date=due.isoformat() if due else None,
                                     date_raised=raised.isoformat() if isinstance(raised, date) else None,
                                     security=str(r.get("security") or "").strip() or None,
                                     reference=str(r.get("reference") or "").strip() or None,
                                     description=str(r.get("description") or "").strip() or None,
                                     is_new_customer=is_new_customer,
                                     auto_ref=(is_new_customer and not ref)))
    else:  # payments
        inst_by_id = {i.inst_id.upper(): i for i in Instalment.query.all() if i.inst_id}
        cust_by_id = {c.id: c for c in Customer.query.all()}
        left = {r["inst_id"].upper(): Decimal(str(r["net"])) for r in svc.instalment_rows()}
        from receipts import METHODS
        method_of = {_norm(m): m for m in METHODS}
        method_of.update(transfer="Bank Transfer", bank="Bank Transfer", check="Cheque")
        for r in rows:
            errs = []
            inst_id = str(r.get("inst_id") or "").strip()
            amt = _to_amount(r.get("amount"))
            method = str(r.get("method") or "").strip()
            on = _to_date(r.get("collected_on"))
            if not inst_id: errs.append("Instalment ID is required")
            elif inst_id.upper() not in inst_by_id: errs.append("Instalment ID not found in the system")
            if amt in (None, "ERR") or (isinstance(amt, float) and amt <= 0):
                errs.append("Amount must be a positive number")
            if not method: errs.append("Method is required")
            elif _norm(method) not in method_of: errs.append("Method must be " + " / ".join(METHODS))
            if on in (None, "ERR"): errs.append("Collected On is missing or unreadable")
            elif on > date.today(): errs.append("Collected On is in the future")
            if not errs:
                method = method_of[_norm(method)]
                owed = left.get(inst_id.upper(), Decimal(0))
                if Decimal(str(amt)) > owed:
                    errs.append(f"Only {owed:,.2f} is owed on {inst_id}. Enter the full receipt under Collections to hold the rest on account")
                else:
                    left[inst_id.upper()] = owed - Decimal(str(amt))
            if errs:
                rejected.append(dict(row=r["_row"], key=inst_id, reason="; ".join(errs)))
            else:
                inst = inst_by_id[inst_id.upper()]
                cust = cust_by_id.get(inst.customer_id)
                accepted.append(dict(_row=r["_row"], inst_id=inst.inst_id, amount=amt,
                                     method=method, collected_on=on.isoformat(),
                                     txn_ref=str(r.get("txn_ref") or "").strip() or None,
                                     received_by=str(r.get("received_by") or "").strip() or None,
                                     currency=inst.currency,
                                     cust_ref=(cust.cust_ref if cust else ""),
                                     _ref=(cust.cust_ref.upper() if cust and cust.cust_ref else "")))
    return accepted, rejected


# ---------------- balances snapshot ----------------
def balances_by_customer():
    """"cust_ref|currency" -> dict(ref, name, currency, net). A customer with two currencies has two lines."""
    out = {}
    for b in svc.customer_balances():
        out[f"{b['cust_ref'].upper()}|{b['currency']}"] = dict(ref=b["cust_ref"], name=b["customer"], currency=b["currency"], net=b["total"])
    return out


# ---------------- commit ----------------
def commit(kind, accepted, user):
    from models import db, Customer, Instalment, MachineAccount
    created = 0
    affected_refs = set()
    new_customers = []
    if kind == "instalments":
        cust_by_ref = {c.cust_ref.upper(): c for c in Customer.query.all() if c.cust_ref}
        reserved = set(cust_by_ref.keys())
        group_ref = {}   # (normalized name, currency) -> auto-assigned ref, for blank-ref rows

        def resolve_ref(a):
            ref = (a.get("cust_ref") or "").strip()
            if ref:
                return ref
            key = (_norm(a.get("customer_name")), a.get("currency"))
            if key not in group_ref:
                nr = svc.next_customer_ref(a.get("currency"), reserved)
                reserved.add(nr.upper())
                group_ref[key] = nr
            return group_ref[key]

        for a in accepted:
            ref = resolve_ref(a)
            cust = cust_by_ref.get(ref.upper())
            if cust is None:
                cust = Customer(cust_ref=ref, name=a["customer_name"], currency=a["currency"],
                                account_no=a.get("account_no"),
                                owner_id=svc.default_owner_for(a["currency"]))
                db.session.add(cust); db.session.flush()
                cust_by_ref[ref.upper()] = cust
                new_customers.append(ref)
            machine = None
            if a.get("machine"):
                machine = MachineAccount.query.filter(db.func.upper(MachineAccount.code) == a["machine"].upper()).first()
                if machine is None:
                    machine = MachineAccount(code=a["machine"], customer_id=cust.id, currency=a["currency"], machine_model=a.get("machine_model"),
                                             serial_no=a.get("serial_no"), contract_ref=a.get("reference"))
                    db.session.add(machine); db.session.flush()
            raised = date.fromisoformat(a["date_raised"]) if a.get("date_raised") else date.today()
            inst = Instalment(inst_id=a["inst_id"], customer_id=cust.id, currency=a["currency"], account_type=a["account_type"],
                              original_amount=Decimal(str(a["original_amount"])), machine_id=machine.id if machine else None,
                              due_date=date.fromisoformat(a["due_date"]) if a.get("due_date") else None,
                              date_raised=raised, state="open", origin="original",
                              security=a.get("security"), reference=a.get("reference"),
                              description=a.get("description"))
            db.session.add(inst); created += 1
            affected_refs.add(f"{ref.upper()}|{a['currency']}")
        db.session.commit()
    else:
        import receipts as rc
        import trib
        groups = {}
        for a in accepted:
            inst = Instalment.query.filter_by(inst_id=a["inst_id"]).first()
            key = (inst.customer_id, inst.account_type or "MACHINE", inst.currency, a["method"], a["collected_on"], a.get("txn_ref") or "",
                   a.get("received_by") or user, "" if a.get("txn_ref") else a["inst_id"])
            groups.setdefault(key, []).append((inst.id, Decimal(str(a["amount"]))))
        for (cid, atype, ccy, method, on, ref, by, _x), split in groups.items():
            cust = db.session.get(Customer, cid)
            on = date.fromisoformat(on)
            rc.post(cust, atype, ccy, sum(p for _i, p in split), method, on, by, split, txn_ref=ref, origin="import",
                    cheque_number=(ref or "-") if method == "Cheque" else None, cheque_due_date=on if method == "Cheque" else None,
                    comments="Bulk import", trib_status=trib.new_receipt_status(on), commit=False)
            created += 1
            affected_refs.add(f"{cust.cust_ref.upper()}|{ccy}")
        db.session.commit()
    return dict(created=created, affected_refs=affected_refs, new_customers=new_customers)


# ---------------- audit xlsx ----------------
def build_audit(kind, meta, accepted, rejected, before, after):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    navy = PatternFill("solid", fgColor="1F3864"); bw = Font(bold=True, color="FFFFFF")
    wb = Workbook(); s = wb.active; s.title = "Summary"
    s["A1"] = f"Collecta bulk-import audit — {SPECS[kind]['title']}"; s["A1"].font = Font(bold=True, size=14, color="1F3864")
    rows = [("Imported by", meta.get("user")), ("Date/time", meta.get("when")),
            ("Source file", meta.get("filename")), ("Rows accepted", len(accepted)),
            ("Rows rejected", len(rejected))]
    for i, (k, v) in enumerate(rows, start=3):
        s.cell(row=i, column=1, value=k).font = Font(bold=True); s.cell(row=i, column=2, value=v)
    s.column_dimensions["A"].width = 20; s.column_dimensions["B"].width = 46

    # balances sheet
    bs = wb.create_sheet("Balance movement")
    hdr = ["Customer Ref", "Customer", "Currency", "Old balance", "Change", "New balance"]
    bs.append(hdr)
    for j in range(1, len(hdr) + 1):
        bs.cell(row=1, column=j).fill = navy; bs.cell(row=1, column=j).font = bw
    tot = {}
    for ref in sorted(meta.get("affected_refs", [])):
        b = before.get(ref, {}); a = after.get(ref, {})
        ccy = a.get("currency") or b.get("currency") or ""
        old = b.get("net", 0.0); new = a.get("net", 0.0)
        bs.append([ref.split("|")[0], a.get("name") or b.get("name") or "", ccy, round(old, 2),
                   round(new - old, 2), round(new, 2)])
        t = tot.setdefault(ccy, [0.0, 0.0]); t[0] += old; t[1] += new
    for w, col in zip((14, 34, 10, 16, 14, 16), "ABCDEF"):
        bs.column_dimensions[col].width = w
    bs.append([])
    for ccy, (old, new) in tot.items():
        row = ["TOTAL", "", ccy, round(old, 2), round(new - old, 2), round(new, 2)]
        bs.append(row)
        for j in range(1, 7):
            bs.cell(row=bs.max_row, column=j).font = Font(bold=True)

    # accepted sheet
    aa = wb.create_sheet("Accepted")
    cols = [c[1] for c in SPECS[kind]["columns"]]
    keys = [c[0] for c in SPECS[kind]["columns"]]
    aa.append(["File row"] + cols)
    for j in range(1, len(cols) + 2):
        aa.cell(row=1, column=j).fill = navy; aa.cell(row=1, column=j).font = bw
    for a in accepted:
        aa.append([a.get("_row")] + [a.get(k) for k in keys])
    # rejected sheet
    rj = wb.create_sheet("Rejected")
    rj.append(["File row", "Key", "Reason"])
    for j in range(1, 4):
        rj.cell(row=1, column=j).fill = navy; rj.cell(row=1, column=j).font = bw
    for r in rejected:
        rj.append([r["row"], r["key"], r["reason"]])
    rj.column_dimensions["C"].width = 70; rj.column_dimensions["B"].width = 18
    buf = io.BytesIO(); wb.save(buf); return buf.getvalue()


def projected(kind, accepted, before):
    """For the preview: per-customer old -> projected new balance (and totals)."""
    move = {}
    for a in accepted:
        if kind == "instalments":
            ref = (a.get("cust_ref") or "").strip()
            if ref:
                key = f"{ref.upper()}|{a['currency']}"; disp = ref
            else:  # blank ref -> new customer grouped by name; ref auto-assigned at commit
                key = "NEW:" + _norm(a.get("customer_name")) + ":" + (a.get("currency") or "")
                disp = "(auto)"
        else:
            key = f"{a.get('_ref')}|{a['currency']}"
            disp = a.get("cust_ref", key)
        if not key:
            continue
        m = move.setdefault(key, dict(ref=disp, name=a.get("customer_name", "") if kind == "instalments" else "",
                                      currency=a.get("currency", ""), old=0.0, change=0.0))
        if kind == "instalments":
            m["change"] += float(a["original_amount"])
            if a.get("customer_name"): m["name"] = a["customer_name"]
        else:
            m["change"] -= float(a["amount"])
    rows, tot = [], {}
    for key, m in move.items():
        b = before.get(key, {})
        old = b.get("net", 0.0)
        name = b.get("name") or m["name"] or ""
        ccy = b.get("currency") or m["currency"] or ""
        new = old + m["change"]
        rows.append(dict(ref=m["ref"], name=name, currency=ccy, old=old, change=m["change"], new=new))
        t = tot.setdefault(ccy, dict(old=0.0, change=0.0, new=0.0))
        t["old"] += old; t["change"] += m["change"]; t["new"] += new
    rows.sort(key=lambda x: x["ref"])
    return rows, tot
