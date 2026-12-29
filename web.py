"""Screens for receipts, machine accounts, statements, the TriB link and the ledger upload."""
import json
from datetime import date, datetime, timedelta
from decimal import Decimal

from flask import Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

import fullledger as fl
import receipts as rc
import services as svc
import trib
from models import (db, Collection, Customer, Instalment, LedgerFile, MachineAccount, Receipt, TribEvent, get_setting, set_setting)

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def register(app, audit, require_perm, safe_next):
    from app import parse_date, report_download

    def me():
        return current_user.full_name or current_user.username

    def excel(data, name):
        return Response(data, mimetype=XLSX, headers={"Content-Disposition": f"attachment; filename={name}"})

    # ---------------- Receipts ----------------
    @app.route("/collections", methods=["GET", "POST"])
    @login_required
    def collections():
        if request.method == "GET":
            customers = Customer.query.order_by(Customer.cust_ref).all()
            open_ = {}
            for r in svc.instalment_rows():
                if r["net"] > 0:
                    key = f"{r['account_type']}|{r['currency']}"
                    d = open_.setdefault(r["customer_id"], {})
                    d[key] = round(d.get(key, 0) + r["net"], 2)
            held = {}
            for (cid, kind, ccy), v in rc.credits().items():
                held.setdefault(cid, {})[f"{kind}|{ccy}"] = float(v)
            info = {c.cust_ref: dict(main=c.currency, open=open_.get(c.id, {}), held=held.get(c.id, {}),
                                     machines=[dict(id=m.id, label=m.label, ccy=m.currency) for m in c.machines if m.active is not False])
                    for c in customers}
            recent = Receipt.query.filter(Receipt.origin.notin_(rc.NOT_CASH)).order_by(Receipt.id.desc()).limit(25).all()
            return render_template("collections.html", recent=recent, customers=customers, info=info, methods=rc.METHODS,
                                   picked=request.args.get("cust", ""))
        f = request.form
        cust = Customer.query.filter_by(cust_ref=(f.get("cust_ref") or "").strip()).first()
        atype, ccy = (f.get("account_type") or "MACHINE").upper(), (f.get("currency") or "").upper()
        if not cust or atype not in svc.ACCOUNT_TYPES or ccy not in svc.CURRENCIES:
            raise rc.ReceiptError("Choose a customer, account and currency.")
        cash = rc.money(f.get("amount")) if (f.get("amount") or "").strip() else Decimal("0")
        if cash is None or cash < 0:
            raise rc.ReceiptError("The amount is not a number.")
        machine_id = int(f["machine_id"]) if f.get("machine_id") and atype == "MACHINE" else None
        on = parse_date(f.get("collected_on")) or date.today()
        avail = max(Decimal("0"), rc.credit_for(cust.id, atype, ccy))
        credit = avail if f.get("apply_credit") == "1" else Decimal("0")
        extra = dict(method=f.get("method"), txn_ref=(f.get("txn_ref") or "").strip()[:60], comments=(f.get("comments") or "").strip()[:300],
                     cheque_number=(f.get("cheque_number") or "").strip()[:40], cheque_bank=(f.get("cheque_bank") or "").strip()[:120],
                     cheque_due_date=parse_date(f.get("cheque_due_date")))
        if extra["method"] != "Cheque":
            extra.update(cheque_number="", cheque_bank="", cheque_due_date=None)
        if f.get("step") == "propose":
            if cash + credit <= 0:
                raise rc.ReceiptError("Enter a positive amount (or use money on account).")
            if on > date.today():
                raise rc.ReceiptError("The receipt date is in the future.")
            if cash and extra["method"] == "Cheque" and not (extra["cheque_number"] and extra["cheque_due_date"]):
                raise rc.ReceiptError("A cheque needs its number and its due date.")
            prop = svc.propose_allocation(cust.id, atype, ccy, cash + credit, machine_id)
            impact = svc.ageing_impact([(r["bucket"], r["suggested"]) for r in prop["rows"] if r["suggested"] > 0])
            twin = None
            if cash:
                twin = Receipt.query.filter_by(customer_id=cust.id, currency=ccy, amount=cash, received_on=on, reversed_on=None).first()
            start = trib.start_date()
            return render_template("collections_confirm.html", cust=cust, atype=atype, ccy=ccy, cash=cash, credit_used=credit, avail_credit=avail,
                                   prop=prop, impact=impact, machine_id=machine_id, machine=db.session.get(MachineAccount, machine_id) if machine_id else None,
                                   collected_on=on, twin=twin, early=trib.is_on() and start and on < start and start, **extra)
        # ---- confirm: one receipt, its split, and any money on account used, saved together
        rc.lock_customer(cust.id)
        fk = (f.get("form_key") or "")[:40]
        done = Receipt.query.filter_by(form_key=fk).first() if fk else None
        if done:
            flash(f"Receipt {done.number} was already saved; it was not saved twice.", "warning")
            return redirect(url_for("receipt_view", rid=done.id))
        split = []
        for key, val in f.items():
            if key.startswith("alloc_") and (val or "").strip():
                part = rc.money(val)
                if part is None or part < 0:
                    raise rc.ReceiptError("One of the split amounts is not a number.")
                split.append((int(key[6:]), part))
        used = sum((p for _i, p in split), Decimal("0"))
        suggested = {r["id"]: Decimal(str(r["suggested"])) for r in svc.propose_allocation(cust.id, atype, ccy, cash + credit, machine_id)["rows"]}
        changed = any(p != suggested.get(i, Decimal("0")) for i, p in split)
        r = rc.post(cust, atype, ccy, cash, extra["method"], on, me(), split, use_credit=min(credit, used), machine_id=machine_id,
                    txn_ref=extra["txn_ref"], cheque_number=extra["cheque_number"], cheque_bank=extra["cheque_bank"],
                    cheque_due_date=extra["cheque_due_date"], comments=extra["comments"], trib_status=trib.new_receipt_status(on), commit=False)
        if r:
            r.form_key = fk or None
        db.session.commit()
        how = "split changed by hand" if changed else "oldest first"
        audit("collection_recorded", cust.cust_ref, f"{r.number if r else 'money on account'}: {ccy} {cash:,.2f}, {used:,.2f} set against "
                                                    f"{len([1 for _i, p in split if p])} instalment(s) ({how})")
        if not r:
            flash(f"{used:,.2f} {ccy} of the money on account was set against the instalments.", "success")
            return redirect(url_for("customer_detail", cid=cust.id))
        flash(f"Receipt {r.number} saved: {cash:,.2f} {ccy}.", "success")
        if r.trib_status == "queued":
            trib.sync_in_background(app)
        return redirect(url_for("receipt_view", rid=r.id))

    @app.route("/receipts")
    @login_required
    def receipts_list():
        a = request.args
        start, end = parse_date(a.get("from")) or date.today().replace(day=1), parse_date(a.get("to")) or date.today()
        q = Receipt.query.filter(Receipt.received_on >= start, Receipt.received_on <= end).join(Customer, Receipt.customer_id == Customer.id)
        if a.get("ccy") in svc.CURRENCIES:
            q = q.filter(Receipt.currency == a["ccy"])
        if a.get("status") == "reversed":
            q = q.filter(Receipt.reversed_on.isnot(None))
        elif a.get("status") == "live":
            q = q.filter(Receipt.reversed_on.is_(None))
        elif a.get("status") in trib.STATUS_LABELS:
            q = q.filter(Receipt.trib_status == a["status"])
        if (a.get("q") or "").strip():
            like = f"%{a['q'].strip()}%"
            q = q.filter(db.or_(Receipt.number.ilike(like), Receipt.txn_ref.ilike(like), Receipt.cheque_number.ilike(like), Customer.name.ilike(like),
                                Customer.cust_ref.ilike(like)))
        rows = q.order_by(Receipt.received_on.desc(), Receipt.id.desc()).all()
        free = {r.id: Decimal(str(r.amount)) - u for u_all in [rc.used()] for r in rows for u in [u_all.get(r.id, Decimal(0))]}
        tot = {c: sum((Decimal(str(r.amount)) for r in rows if r.currency == c and r.live), Decimal(0)) for c in svc.CURRENCIES}
        if a.get("export") in ("csv", "xlsx", "pdf"):
            headers = ["Receipt", "Date", "Cust Ref", "Customer", "Machine", "Ccy", "Amount", "On account", "Method", "Reference", "Received by", "Reversed", "TriB"]
            data = [[r.number, r.received_on, r.customer.cust_ref, r.customer.name, r.machine.code if r.machine else "", r.currency, float(r.amount),
                     float(free[r.id]) if r.live else 0.0, r.method, r.cheque_number or r.txn_ref or "", r.received_by or "", r.reversed_on or "",
                     trib.STATUS_LABELS.get(r.trib_status, "")] for r in rows]
            return report_download(a["export"], f"Receipts — {start} to {end}", headers, data, "receipts")
        return render_template("receipts.html", rows=rows, free=free, tot=tot, start=start, end=end, a=a)

    @app.route("/receipt/<int:rid>")
    @login_required
    def receipt_view(rid):
        r = db.session.get(Receipt, rid) or abort(404)
        live = [c for c in r.lines if c.reversed_on is None]
        free = Decimal(str(r.amount)) - sum((Decimal(str(c.amount)) for c in live), Decimal(0)) if r.live else Decimal(0)
        return render_template("receipt.html", r=r, lines=sorted(r.lines, key=lambda c: c.id), free=free)

    @app.route("/receipt/<int:rid>/reverse", methods=["POST"])
    @login_required
    def receipt_reverse(rid):
        r = db.session.get(Receipt, rid) or abort(404)
        if r.origin == "trib":
            raise rc.ReceiptError("This was recorded in TriB. Cancel it there and Collecta follows.")
        over = rc.reverse(r, parse_date(request.form.get("date")), request.form.get("reason"), me(), commit=False)
        if r.trib_status:
            r.trib_status = "to_reverse"
        db.session.commit()
        audit("receipt_reversed", r.customer.cust_ref, f"{r.number}: {r.currency} {r.amount:,.2f} from {r.reversed_on}: {r.reverse_reason}")
        flash(f"Receipt {r.number} reversed. The instalments it paid are open again.", "success")
        if over:
            flash("Part of this money had already been refunded, so the customer now has a minus on account. Check the account.", "warning")
        if r.trib_status and trib.is_on():
            trib.sync_in_background(app)
        return redirect(url_for("receipt_view", rid=rid))

    # ---------------- Machine accounts ----------------
    @app.route("/machines")
    @login_required
    def machines_list():
        q = (request.args.get("q") or "").strip().lower()
        sums = {}
        for r in svc.instalment_rows():
            if r["machine_id"]:
                s = sums.setdefault(r["machine_id"], dict(total=0.0, overdue=0.0, paid=0.0))
                s["total"] = round(s["total"] + r["net"], 2)
                s["paid"] = round(s["paid"] + r["received"], 2)
                if r["bucket"] in svc.OVERDUE_BUCKETS:
                    s["overdue"] = round(s["overdue"] + r["net"], 2)
        rows = [dict(m=m, **sums.get(m.id, dict(total=0.0, overdue=0.0, paid=0.0))) for m in MachineAccount.query.order_by(MachineAccount.code).all()
                if not q or q in " ".join(str(x or "") for x in (m.code, m.machine_model, m.serial_no, m.contract_ref, m.customer.name, m.customer.cust_ref)).lower()]
        if request.args.get("export") in ("csv", "xlsx", "pdf"):
            data = [[r["m"].code, r["m"].customer.cust_ref, r["m"].customer.name, r["m"].machine_model or "", r["m"].serial_no or "", r["m"].contract_ref or "",
                     r["m"].currency, r["paid"], r["total"], r["overdue"]] for r in rows]
            return report_download(request.args["export"], "Machine Accounts", ["Account", "Cust Ref", "Customer", "Machine", "Serial No", "Contract", "Ccy",
                                                                               "Received", "Outstanding", "Overdue"], data, "machine_accounts")
        return render_template("machines.html", rows=rows, q=request.args.get("q", ""))

    @app.route("/customer/<int:cid>/machine", methods=["GET", "POST"])
    @app.route("/customer/<int:cid>/machine/<int:mid>", methods=["GET", "POST"])
    @login_required
    def machine_edit(cid, mid=None):
        cust = db.session.get(Customer, cid) or abort(404)
        m = db.session.get(MachineAccount, mid) if mid else None
        if mid and (not m or m.customer_id != cid):
            abort(404)
        loose = [r for r in svc.instalment_rows(customer_id=cid, account_type="MACHINE") if not r["machine_id"]]
        if request.method == "POST":
            f = request.form
            serial, ccy = (f.get("serial_no") or "").strip()[:80] or None, m.currency if m else f.get("currency")
            if ccy not in svc.CURRENCIES:
                raise rc.ReceiptError("Choose the currency.")
            other = MachineAccount.query.filter_by(serial_no=serial, currency=ccy).first() if serial else None
            if other and other is not m:
                raise rc.ReceiptError(f"Serial number {serial} is already on {other.code} ({other.customer.name}).")
            new = m is None
            if new:
                m = MachineAccount(code=svc.next_machine_code(cust), customer_id=cid, currency=ccy)
                db.session.add(m)
            m.machine_model, m.serial_no = (f.get("machine_model") or "").strip()[:120] or None, serial
            m.contract_ref, m.sold_on = (f.get("contract_ref") or "").strip()[:120] or None, parse_date(f.get("sold_on"))
            m.active = new or f.get("active") == "1"
            db.session.flush()
            moved = 0
            allowed = {r["id"] for r in loose if r["currency"] == m.currency}
            for iid in f.getlist("inst_ids"):
                if int(iid) in allowed:
                    db.session.get(Instalment, int(iid)).machine_id = m.id
                    moved += 1
            db.session.commit()
            audit("machine_account_" + ("added" if new else "changed"), cust.cust_ref, f"{m.label}; {moved} instalment(s) linked")
            flash(f"Machine account {m.code} saved" + (f", {moved} instalment(s) linked to it." if moved else "."), "success")
            return redirect(url_for("customer_detail", cid=cid))
        return render_template("machine_edit.html", cust=cust, m=m, loose=[r for r in loose if not m or r["currency"] == m.currency])

    # ---------------- Statement of account ----------------
    @app.route("/customer/<int:cid>/statement")
    @login_required
    def statement(cid):
        cust = db.session.get(Customer, cid) or abort(404)
        ccy = request.args.get("ccy") if request.args.get("ccy") in svc.CURRENCIES else cust.currency
        start, end = parse_date(request.args.get("from")), parse_date(request.args.get("to")) or date.today()
        st = svc.statement(cid, ccy, start, end)
        if request.args.get("export") in ("csv", "xlsx", "pdf"):
            data = [["", "", "Opening balance", "", "", "", st["opening"]]] if start else []
            data += [[r["date"] or "", r["ref"], r["text"], r["due"] or "", r["debit"] or "", r["credit"] or "", r["balance"]] for r in st["rows"]]
            data.append(["", "", "Closing balance", "", st["debit"], st["credit"], st["closing"]])
            return report_download(request.args["export"], f"Statement of account — {cust.cust_ref} {cust.name} — {ccy} — to {end}",
                                   ["Date", "Reference", "Details", "Due", "Debit", "Credit", "Balance"], data, f"statement_{cust.id}_{ccy.lower()}")
        return render_template("statement.html", cust=cust, ccy=ccy, st=st, start=start, end=end)

    # ---------------- TriB ----------------
    @app.route("/trib")
    @login_required
    def trib_home():
        last = get_setting("trib_last_sync", "")
        waiting = Receipt.query.filter(Receipt.trib_status.in_(("queued", "to_reverse", "error", "waiting", "reversal"))).order_by(Receipt.id).all()
        events = TribEvent.query.order_by(TribEvent.attention.desc(), TribEvent.id.desc()).limit(60).all()
        plans = Instalment.query.filter_by(origin="trib", account_type="MACHINE", state="open").order_by(Instalment.id.desc()).all()
        paid = {c.instalment_id for c in Collection.query.filter(Collection.reversed_on.is_(None)).all()}
        return render_template("trib.html", on=trib.is_on(), url=get_setting("trib_url", ""), has_key=bool(trib._key()), start=trib.start_date(),
                               company=get_setting("trib_company", ""), last=datetime.fromisoformat(last) if last else None, waiting=waiting, events=events,
                               error=get_setting("trib_last_error", ""), history=trib.balance_history(), plans=[i for i in plans if i.id not in paid],
                               utc_offset=datetime.now() - datetime.utcnow())

    @app.route("/trib/settings", methods=["POST"])
    @login_required
    def trib_settings():
        f = request.form
        if f.get("action") == "off":
            set_setting("trib_on", "")
            audit("trib_link_off")
            flash("The TriB link is switched off. Nothing is sent or taken until it is switched on again.", "success")
            return redirect(url_for("trib_home"))
        try:
            url, key = trib.clean_url(f.get("url")), (f.get("key") or "").strip() or trib._key()
            if not key:
                raise trib.TribError("Paste the access key from TriB (gear, Collecta link, Create an access key).")
            hello = trib.call("GET", "ping", url=url, key=key)
        except trib.TribError as e:
            flash(f"Not connected: {e}", "danger")
            return redirect(url_for("trib_home"))
        old = get_setting("trib_url", "")
        if old and old != url:                      # another TriB knows nothing yet: send every customer again
            Customer.query.update({"trib_synced": None})
            MachineAccount.query.update({"trib_synced": None})
            db.session.commit()
        for k, v in (("trib_url", url), ("trib_start", hello["start_date"]), ("trib_company", hello["company"])):
            set_setting(k, v)
        if f.get("key"):
            set_setting("trib_key", key)
        set_setting("trib_on", "1")
        audit("trib_link_on", hello["company"], f"{url}, receipts from {hello['start_date']}")
        flash(f"Connected to {hello['company']}. Receipts dated from {hello['start_date']} are sent to TriB.", "success")
        return redirect(url_for("trib_home"))

    @app.route("/trib/sync", methods=["POST"])
    @login_required
    def trib_sync():
        try:
            r = trib.sync()
            flash(f"Up to date with TriB. Sent: {r['customers']} customer/machine change(s), {r['receipts']} receipt(s). "
                  f"Taken: {r['events']} item(s) of news." + "".join(f" Balances at {d}: {'all agree' if not n else f'{n} differ'}." for d, n in r["balances"]), "success")
            if r["problems"] or r["attention"]:
                flash("Some items need your attention. They are listed below.", "warning")
        except trib.TribError as e:
            flash(str(e), "danger")
        return redirect(url_for("trib_home"))

    @app.route("/trib/balances", methods=["POST"])
    @login_required
    def trib_balances():
        day = parse_date(request.form.get("as_of")) or date.today() - timedelta(days=1)
        try:
            r = trib.send_balances(day)
            flash(f"Balances at {day} sent: " + ("every customer agrees with TriB." if not r["differences"] else
                                                 f"{r['differences']} customer(s) differ. Treasury sees each one in TriB under Collecta, Reconciliation."),
                  "success" if not r["differences"] else "warning")
        except trib.TribError as e:
            flash(str(e), "danger")
        return redirect(url_for("trib_home"))

    @app.route("/trib/event/<int:eid>/done", methods=["POST"])
    @login_required
    def trib_event_done(eid):
        e = db.session.get(TribEvent, eid) or abort(404)
        e.attention = False
        db.session.commit()
        audit("trib_event_done", e.kind, e.result or "")
        return redirect(url_for("trib_home"))

    @app.route("/invoice-plan/<int:iid>", methods=["GET", "POST"])
    @login_required
    def invoice_plan(iid):
        """A machine invoice arrives from TriB as one amount; this turns it into the instalments of the contract."""
        i = db.session.get(Instalment, iid) or abort(404)
        if i.origin != "trib" or i.state != "open":
            abort(404)
        cust = i.customer
        if request.method == "POST":
            f = request.form
            rc.lock_customer(cust.id)
            if any(c.reversed_on is None for c in i.payments):
                raise rc.ReceiptError("Something was already paid on this invoice. Use Reschedule instead.")
            count, down = int(f.get("count") or 1), rc.money(f.get("down") or "0")
            first, total = parse_date(f.get("first_due")), Decimal(str(i.original_amount))
            if not first or not 1 <= count <= 360 or down is None or not 0 <= down < total:
                raise rc.ReceiptError("Check the first due date, the number of instalments and the down payment.")
            sched = ([dict(amount=down, due_date=i.date_raised)] if down else []) + svc.build_schedule(total - down, count, first, int(f.get("freq_days") or 30))
            ref = (f.get("contract_ref") or "").strip()[:120] or i.reference
            rate = Decimal(f["orig_fx_rate"].replace(",", "")) if f.get("orig_fx_rate") and i.currency == "USD" else None
            keep = dict(customer_id=i.customer_id, currency=i.currency, account_type=i.account_type, machine_id=i.machine_id, trib_invoice=i.trib_invoice,
                        date_raised=i.date_raised, description=i.description)
            if i.machine:
                i.machine.contract_ref = ref
            for c in list(i.payments):              # only reversed lines can be left; they keep pointing at the first instalment
                c.instalment_id = i.id
            i.original_amount, i.due_date, i.agreement_ref, i.reference, i.orig_fx_rate = sched[0]["amount"], sched[0]["due_date"], ref, ref, rate
            i.security, i.origin = f.get("security") or "Contract", "machine"
            for s in sched[1:]:
                db.session.add(Instalment(inst_id=svc.next_deal_inst_id(cust, "MC"), original_amount=s["amount"], due_date=s["due_date"], agreement_ref=ref,
                                          reference=ref, orig_fx_rate=rate, security=i.security, origin="machine", state="open", **keep))
                db.session.flush()
            for e in TribEvent.query.filter_by(kind="invoice.posted", attention=True).all():
                if json.loads(e.data).get("number") == i.trib_invoice:
                    e.attention = False
            db.session.commit()
            audit("invoice_plan_set", cust.cust_ref, f"{i.trib_invoice}: {i.currency} {total} over {len(sched)} instalments")
            flash(f"Invoice {i.trib_invoice} is now {len(sched)} instalments, {total:,.2f} {i.currency} in total.", "success")
            return redirect(url_for("customer_detail", cid=cust.id))
        return render_template("invoice_plan.html", i=i, cust=cust)

    # ---------------- Replace the entire ledger ----------------
    @app.route("/ledger/upload", methods=["GET", "POST"])
    @login_required
    def ledger_upload():
        ctx = dict(now=fl.current_totals(), blocked=fl.blocked(), backups=LedgerFile.query.filter_by(kind="backup").order_by(LedgerFile.id.desc()).all())
        if request.method == "GET":
            return render_template("ledger_upload.html", stage="home", **ctx)
        f = request.files.get("file")
        raw = f.read() if f and f.filename else b""
        if not raw:
            raise rc.ReceiptError("Choose the Excel file.")
        try:
            clean, errors, warnings, totals = fl.check(fl.read(raw))
        except rc.ReceiptError:
            raise
        except Exception as e:
            raise rc.ReceiptError(f"The file could not be read: {e}") from None
        upload = None
        if not errors:
            LedgerFile.query.filter_by(kind="upload").delete()
            upload = LedgerFile(kind="upload", filename=f.filename[:200], created_by=me(), data=fl.pack(raw))
            db.session.add(upload)
            db.session.commit()
        return render_template("ledger_upload.html", stage="review", filename=f.filename, clean=clean, errors=errors, warnings=warnings, totals=totals,
                               missing=fl.left_out(clean), upload=upload, **ctx)

    @app.route("/ledger/upload/<int:fid>/confirm", methods=["POST"])
    @login_required
    def ledger_confirm(fid):
        up = LedgerFile.query.filter_by(id=fid, kind="upload").first()
        if not up:
            raise rc.ReceiptError("That upload is no longer waiting. Upload the file again.")
        if (request.form.get("word") or "").strip().upper() != "REPLACE":
            raise rc.ReceiptError("Nothing was changed. Type REPLACE to confirm.")
        why = fl.blocked()
        if why:
            raise rc.ReceiptError(why)
        clean, errors, _w, totals = fl.check(fl.read(fl.unpack(up)))
        if errors:
            raise rc.ReceiptError("The ledger or the users changed since the check. Upload the file again.")
        name = up.filename
        try:
            fl.apply(clean, me(), remove_missing=request.form.get("remove") == "1")
        except ValueError as e:
            raise rc.ReceiptError(str(e)) from None
        LedgerFile.query.filter_by(kind="upload").delete()
        db.session.commit()
        text = " · ".join(f"{ccy} {t['owed']:,.2f} in {t['count']} instalments" for ccy, t in totals.items() if t["count"])
        audit("ledger_replaced", name, text)
        flash(f"The ledger was replaced: {len(clean['customers'])} customers, {len(clean['machines'])} machines, {text}. "
              "The old ledger is kept below and can be put back.", "success")
        return redirect(url_for("ledger_upload"))

    @app.route("/ledger/backup/<int:fid>/undo", methods=["POST"])
    @login_required
    def ledger_undo(fid):
        f = LedgerFile.query.filter_by(id=fid, kind="backup").first() or abort(404)
        if (request.form.get("word") or "").strip().upper() != "RESTORE":
            raise rc.ReceiptError("Nothing was changed. Type RESTORE to confirm.")
        why = fl.blocked()
        n = fl.used_since(f)
        if why or n:
            raise rc.ReceiptError(why or f"{n} receipt(s) or instalment(s) were entered after that ledger was saved and would be lost. "
                                         "Upload a corrected file instead.")
        name = f.filename
        fl.restore(f, me())
        audit("ledger_restored", name)
        flash(f"The {name} was put back.", "success")
        return redirect(url_for("ledger_upload"))

    @app.route("/ledger/template")
    @login_required
    def ledger_template():
        return excel(fl.template(), "Collecta_full_ledger_template.xlsx")

    @app.route("/ledger/export")
    @login_required
    def ledger_export():
        return excel(fl.export_current(), f"Collecta_ledger_{date.today()}.xlsx")
