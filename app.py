"""Collecta — credit control and collections (Flask, Neon Postgres).

  * Customers with several machines (one sub-account each) in EGP and USD, never mixed
  * One record per receipt, split oldest first, the rest on account, and reversible
  * Ledger, ageing, statements, reminder letters, calls, commission, legal, approvals
  * The connection to TriB (trib.py), receipts and machines (web.py), the ledger upload (fullledger.py)
"""
import csv
import io
import os
import re
import json
import logging
import secrets
import time
from functools import wraps
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from dotenv import load_dotenv
load_dotenv()
if hasattr(time, "tzset"):                            # "today" is the day in Egypt, not in the data centre
    os.environ.setdefault("TZ", "Africa/Cairo")
    time.tzset()

from flask import (Flask, render_template, request, redirect, url_for, flash,
                   Response, abort, session)
from flask_login import (LoginManager, login_user, logout_user, login_required,
                         current_user)
from sqlalchemy import or_

from models import (db, User, Customer, Instalment, MachineAccount, Reminder,
                    get_setting, set_setting, CallTask)
import receipts as rc
import services as svc
import trib
import emailer

MIN_PASSWORD = 8


ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")


def write_env_value(key, value):
    """Persist a key to the .env file (used to switch DB to Neon from the UI)."""
    lines, found = [], False
    if os.path.exists(ENV_PATH):
        lines = open(ENV_PATH).read().splitlines()
    for i, ln in enumerate(lines):
        if ln.startswith(f"{key}="):
            lines[i] = f"{key}={value}"
            found = True
    if not found:
        lines.append(f"{key}={value}")
    open(ENV_PATH, "w").write("\n".join(lines) + "\n")


def parse_date(s):
    if not s:
        return None
    return datetime.strptime(s, "%Y-%m-%d").date()


parse_money = rc.money


def report_download(export, title, headers, rows, base):
    """Return a CSV / Excel / PDF download from a simple (headers, rows) table."""
    import reportexport as rx
    if export == "xlsx":
        return Response(rx.xlsx_bytes(title, headers, rows), mimetype=rx.XLSX_MIME,
                        headers={"Content-Disposition": f"attachment; filename={base}.xlsx"})
    if export == "pdf":
        return Response(rx.pdf_bytes(title, headers, rows), mimetype=rx.PDF_MIME,
                        headers={"Content-Disposition": f"attachment; filename={base}.pdf"})
    buf = io.StringIO(); w = csv.writer(buf); w.writerow(headers)
    for r in rows:
        w.writerow(r)
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv",   # the mark makes Excel read Arabic
                    headers={"Content-Disposition": f"attachment; filename={base}.csv"})


def create_app():
    # Works whether templates/static are in their folders OR flattened next to this file.
    _base = os.path.dirname(os.path.abspath(__file__))
    _tpl = 'templates' if os.path.isdir(os.path.join(_base, 'templates')) else '.'
    _stc = 'static' if os.path.isdir(os.path.join(_base, 'static')) else '.'
    app = Flask(__name__, template_folder=_tpl, static_folder=_stc, static_url_path='/static')
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", MAX_CONTENT_LENGTH=16 * 1024 * 1024,
                      MAX_FORM_MEMORY_SIZE=16 * 1024 * 1024,
                      SESSION_COOKIE_SECURE=bool(os.environ.get("RENDER")), REMEMBER_COOKIE_HTTPONLY=True)
    # Neon connection string, e.g.
    # postgresql+psycopg://user:pass@ep-xxx.eu-central-1.aws.neon.tech/neondb?sslmode=require
    uri = os.environ.get("DATABASE_URL", "sqlite:///credit_control.db")
    # Force the installed driver (psycopg v3) for any Postgres/Neon URL form.
    if uri.startswith("postgres://"):
        uri = uri.replace("postgres://", "postgresql+psycopg://", 1)
    elif uri.startswith("postgresql://") and "+psycopg" not in uri:
        uri = uri.replace("postgresql://", "postgresql+psycopg://", 1)
    app.config["SQLALCHEMY_DATABASE_URI"] = uri
    engine_opts = {"pool_pre_ping": True}
    if uri.startswith("postgresql+psycopg://"):
        # Neon free tier scales to zero; recycle connections so a woken DB reconnects cleanly.
        engine_opts["pool_recycle"] = 300
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = engine_opts
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

    db.init_app(app)
    with app.app_context():
        import upgrade
        import permissions as _perms
        upgrade.run()                # new tables and columns, and the one-off data steps
        _perms.seed_matrix()         # seed the permission matrix on first run
        # Sign-in cookies are signed with this key. Without one in the environment, a random one is kept in the database.
        key = os.environ.get("SECRET_KEY") or get_setting("secret_key")
        if not key:
            key = secrets.token_hex(32)
            set_setting("secret_key", key)
        app.config["SECRET_KEY"] = key
    login = LoginManager(app)
    login.login_view = "login"

    @login.user_loader
    def load_user(uid):
        return db.session.get(User, int(uid))

    # Jinja helpers
    @app.template_filter("money")
    def money(v, ccy=""):
        try:
            v = round(float(v), 2) + 0.0
            text = f"{v:,.0f}" if v == int(v) else f"{v:,.2f}"      # piasters are shown when there are any
            return f"{text} {ccy}".strip()
        except (TypeError, ValueError):
            return "-"

    app.jinja_env.globals["today"] = date.today
    app.jinja_env.globals["BUCKETS"] = svc.BUCKETS

    @app.context_processor
    def inject_globals():
        try:
            fx = svc.get_fx()
        except Exception:
            fx = 50.5
        try:
            brand = svc.get_brand()
        except Exception:
            brand = {"product": svc.DEFAULT_PRODUCT, "org": svc.DEFAULT_ORG}
        return dict(fx_rate=fx, csrf_token=csrf_token, form_key=lambda: secrets.token_hex(16), trib_on=trib.is_on(),
                    trib_labels=trib.STATUS_LABELS, CURRENCIES=svc.CURRENCIES, WEEKENDS=svc.WEEKENDS, email_ready=_email_ready(),
                    product_name=brand["product"], org_name=brand["org"],
                    app_version=svc.VERSION, has_org_logo=svc.has_org_logo())

    # ---- every form carries a secret of the session, so another website cannot submit one for a signed-in user ----
    def csrf_token():
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(32)
        return session["csrf"]

    @app.before_request
    def _csrf_guard():
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            sent = request.form.get("_csrf") or request.headers.get("X-CSRF-Token") or ""
            if not session.get("csrf") or not secrets.compare_digest(sent.encode(), session["csrf"].encode()):
                flash("The page was open for too long, so nothing was saved. Please try again.", "warning")
                return redirect(safe_next(request.referrer))

    def safe_next(target=None):
        """Only ever go back to a page of this site."""
        from urllib.parse import urlsplit
        parts = urlsplit((target or "").replace("\\", "/"))
        if parts.netloc and parts.netloc != request.host:
            return url_for("dashboard")
        path = parts.path if parts.path.startswith("/") and not parts.path.startswith("//") else url_for("dashboard")
        return path + (f"?{parts.query}" if parts.query else "")

    @app.errorhandler(rc.ReceiptError)
    @app.errorhandler(ValueError)
    @app.errorhandler(InvalidOperation)
    def _bad_value(e):
        """A figure or date that cannot be read, or a rule of the ledger, is a message on the page and not a crash."""
        db.session.rollback()
        logging.getLogger("collecta").info("refused: %s", e)
        flash(str(e) if isinstance(e, rc.ReceiptError) else "One of the figures or dates could not be read. Nothing was saved.", "danger")
        back = safe_next(request.referrer)
        if request.method == "GET" and back.split("?")[0] == request.path:
            back = url_for("help_center")
        return redirect(back)

    @app.after_request
    def _headers(resp):
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        if current_user.is_authenticated and request.endpoint != "static":
            resp.headers.setdefault("Cache-Control", "no-store")
            if request.method == "GET" and trib.due():
                trib.sync_in_background(app)
        return resp

    def _email_ready():
        try:
            return emailer.email_configured()
        except Exception:
            return False

    def _needs_setup():
        try:
            return User.query.first() is None
        except Exception:
            return False

    @app.before_request
    def _first_run_guard():
        from flask import request as rq
        ep = (rq.endpoint or "")
        if ep in ("setup", "static", "login", "brand_org_logo") or ep.startswith("static"):
            return
        if _needs_setup():
            return redirect(url_for("setup"))

    @app.before_request
    def _permission_guard():
        """Central server-side enforcement: block routes the user's role/plan can't use."""
        import permissions as perms
        from flask import request as rq
        ep = (rq.endpoint or "")
        if ep in perms.OPEN_ENDPOINTS or ep.startswith("static"):
            return
        cap = perms.ENDPOINT_CAP.get(ep)
        if current_user.is_authenticated:
            if cap and not perms.has_perm(current_user, cap):
                abort(403)
            if request.args.get("export") and not perms.has_perm(current_user, "exports"):
                abort(403)

    def require_perm(cap):
        from functools import wraps as _wraps

        def deco(f):
            @_wraps(f)
            def w(*a, **k):
                import permissions as perms
                if not perms.has_perm(current_user, cap):
                    abort(403)
                return f(*a, **k)
            return w
        return deco

    def audit(action, target="", detail=""):
        from models import db, AuditLog
        try:
            who = (current_user.full_name or current_user.username) if current_user.is_authenticated else "system"
            db.session.add(AuditLog(actor=who, action=action, target=str(target)[:120], detail=str(detail)[:4000]))
            db.session.commit()
        except Exception:
            db.session.rollback()

    audit_log = audit

    @app.context_processor
    def _inject_perms():
        import permissions as perms
        auth = current_user.is_authenticated
        pending_ct = 0
        if auth and perms.can_approve(current_user):
            try:
                from models import Approval
                pending_ct = Approval.query.filter_by(status="pending").count()
            except Exception:
                pending_ct = 0
        return dict(
            trib_problems=(trib.problems() if auth and trib.is_on() and perms.has_perm(current_user, "collections") else 0),
            can=(lambda c: perms.has_perm(current_user, c)) if auth else (lambda c: False),
            dim_reason=(lambda c: perms.dim_reason(current_user, c)) if auth else (lambda c: "Sign in"),
            can_approve=(perms.can_approve(current_user) if auth else False),
            pending_approvals=pending_ct,
            ROLE_LABELS=perms.ROLE_LABELS, CAPABILITIES=perms.CAPABILITIES,
            subscription_plan=perms.get_plan(), PLAN_LABELS=perms.PLAN_LABELS,
        )

    # ---------------- First-run setup wizard ----------------
    @app.route("/setup", methods=["GET", "POST"])
    def setup():
        if User.query.first() is not None:
            return redirect(url_for("login"))
        if request.method == "POST":
            import seed
            u = request.form.get("username", "admin").strip() or "admin"
            p = request.form.get("password", "").strip()
            if len(p) < MIN_PASSWORD:
                flash(f"Choose a password of at least {MIN_PASSWORD} characters.", "danger")
                return render_template("setup.html", has_seed=seed.has_data())
            load = request.form.get("load_data") == "1"
            seed.initialise(u, p, load_data=load)
            if request.form.get("fx_rate"):
                set_setting("fx_rate", request.form["fx_rate"])
            flash("Setup complete — please sign in.", "success")
            return redirect(url_for("login"))
        db_kind = "Neon / PostgreSQL" if "postgres" in app.config["SQLALCHEMY_DATABASE_URI"] else "local SQLite (single device)"
        import seed
        return render_template("setup.html", db_kind=db_kind, has_seed=seed.has_data())

    # ---------------- Auth ----------------
    tries = app.extensions["login_tries"] = {}       # (user name, address) and user name -> times of failed sign-ins

    def login_view():
        if request.method == "POST":
            name = request.form["username"].strip()
            who, now = (name.lower(), request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0]), time.time()
            recent, by_name = ([t for t in tries.get(k, []) if now - t < 300] for k in (who, who[0]))
            if len(tries) > 5000:
                tries.clear()
            if len(recent) >= 5 or len(by_name) >= 25:
                flash("Too many attempts. Wait five minutes and try again.", "danger")
                return render_template("login.html"), 429
            u = User.query.filter_by(username=name).first()
            if u and u.check_password(request.form["password"]):
                tries.pop(who, None)
                session.clear()                      # a new session at sign-in
                login_user(u)
                return redirect(safe_next(request.args.get("next")))
            tries[who], tries[who[0]] = recent + [now], by_name + [now]
            flash("Invalid username or password", "danger")
        return render_template("login.html")

    app.add_url_rule("/login", "login", login_view, methods=["GET", "POST"])

    @app.route("/logout")
    @login_required
    def logout():
        logout_user()
        return redirect(url_for("login"))

    # ---------------- Dashboard ----------------
    @app.route("/")
    @login_required
    def dashboard():
        rd = parse_date(request.args.get("as_at")) or date.today()
        kpis = svc.dashboard_kpis(rd)
        kpis_type = svc.dashboard_kpis_by_type(rd)
        ageing = svc.ageing_summary(rd)
        coll = svc.collections_summary(rd)
        top = {c: sorted([b for b in svc.customer_balances(rd) if b["currency"] == c and b["total"] > 0],
                         key=lambda x: x["total"], reverse=True)[:10] for c in ("EGP", "USD")}
        eq = svc.egp_equivalent(rd)
        legal = svc.legal_summary(rd)
        return render_template("dashboard.html", kpis=kpis, ageing=ageing, coll=coll,
                               top=top, as_at=rd, eq=eq, legal=legal, kpis_type=kpis_type)

    # ---------------- Overdue customers drill-down (from dashboard) ----------------
    @app.route("/overdue/<ccy>")
    @login_required
    def overdue_customers(ccy):
        ccy = ccy.upper()
        if ccy not in ("EGP", "USD"):
            abort(404)
        rd = parse_date(request.args.get("as_at")) or date.today()
        bals = [b for b in svc.customer_balances(rd) if b["currency"] == ccy and b["overdue"] > 0]
        bals.sort(key=lambda x: x["overdue"], reverse=True)
        custs = {c.id: c for c in Customer.query.all()}
        owners = {u.id: (u.full_name or u.username) for u in User.query.all()}

        def worst_bucket(bk):
            for b in reversed(svc.OVERDUE_BUCKETS):
                if bk.get(b, 0) > 0:
                    return b
            return ""
        rows = []
        for b in bals:
            cust = custs.get(b["customer_id"])
            rows.append(dict(b, phone=(cust.phone if cust else ""),
                             contact=(cust.contact_person if cust else ""),
                             owner=(owners.get(cust.owner_id) if cust and cust.owner_id else ""),
                             worst=worst_bucket(b["buckets"])))
        export = request.args.get("export")
        if export in ("csv", "xlsx", "pdf"):
            headers = ["Cust Ref", "Customer", "Ledger Owner", "Phone", "Total Outstanding",
                       "Overdue", "Oldest (days)", "Worst Bucket"]
            data = [[r["cust_ref"], r["customer"], r["owner"], r["phone"], r["total"],
                     r["overdue"], r["oldest"], r["worst"]] for r in rows]
            data.append(["", "TOTAL", "", "", "", sum(r["overdue"] for r in rows), "", ""])
            return report_download(export, f"Overdue Customers — {ccy}", headers, data,
                                   f"overdue_customers_{ccy.lower()}")
        total_overdue = sum(r["overdue"] for r in rows)
        return render_template("overdue_customers.html", rows=rows, ccy=ccy,
                               total_overdue=total_overdue, as_at=rd)

    # ---------------- Ledger ----------------
    @app.route("/ledger")
    @login_required
    def ledger():
        rd = parse_date(request.args.get("as_at")) or date.today()
        ccy = request.args.get("ccy") or ""
        status = request.args.get("status") or ""
        atype = (request.args.get("type") or "").upper()
        if atype not in ("MACHINE", "PARTS"):
            atype = ""
        rows = svc.instalment_rows(report_date=rd, currency=(ccy or None), account_type=(atype or None))
        if status:
            rows = [r for r in rows if r["status"] == status]
        rows.sort(key=lambda r: (r["currency"], -r["net"]))
        export = request.args.get("export")
        if export in ("csv", "xlsx", "pdf"):
            headers = ["Instalment ID", "Cust Ref", "Account No.", "Customer", "Machine", "Ccy", "Type", "Original",
                       "Received", "Net Outstanding", "Due Date", "Days Overdue", "Bucket", "Status", "Security"]
            data = [[r["inst_id"], r["cust_ref"], r["account_no"], r["customer"], r["machine_code"], r["currency"], r["account_type"],
                     r["original"], r["received"], r["net"], r["due_date"], r["days_overdue"],
                     r["bucket"], r["status"], r["security"]] for r in rows]
            return report_download(export, "Debtors Ledger", headers, data, "debtors_ledger")
        tot = {c: round(sum(r["net"] for r in rows if r["currency"] == c), 2) for c in svc.CURRENCIES}
        return render_template("ledger.html", rows=rows, ccy=ccy, status=status, atype=atype, as_at=rd, tot=tot)

    # ---------------- New instalment / new customer ----------------
    @app.route("/instalment/new", methods=["GET", "POST"])
    @login_required
    def new_instalment():
        if request.method == "POST":
            f = request.form
            ref_in = f.get("cust_ref", "").strip()
            cust = Customer.query.filter_by(cust_ref=ref_in).first() if ref_in else None
            if not cust:                       # create a new customer on the fly
                if not f.get("customer") or not f.get("currency"):
                    flash("New customer needs a name and currency.", "danger")
                    return redirect(url_for("new_instalment"))
                new_ref = ref_in or svc.next_customer_ref(f["currency"])   # blank -> auto code
                cust = Customer(cust_ref=new_ref, account_no=f.get("account_no"),
                                name=f["customer"].strip(), currency=f["currency"],
                                owner_id=(int(f["owner_id"]) if f.get("owner_id") else svc.default_owner_for(f["currency"])))
                db.session.add(cust)
                db.session.flush()
            amt = parse_money(f["original_amount"])
            iid = f["inst_id"].strip()
            atype = "PARTS" if f.get("account_type") == "PARTS" else "MACHINE"
            machine = db.session.get(MachineAccount, int(f["machine_id"])) if f.get("machine_id") and atype == "MACHINE" else None
            ccy = machine.currency if machine else (f.get("currency") or cust.currency)
            raised = parse_date(f.get("date_raised")) or date.today()
            problem = None
            if not iid or len(iid) > 30:
                problem = "Enter an Instalment ID of up to 30 characters."
            elif Instalment.query.filter_by(inst_id=iid).first():
                problem = "That Instalment ID already exists."
            elif not amt or amt <= 0:
                problem = "Enter a positive Original Outstanding amount."
            elif machine and machine.customer_id != cust.id:
                problem = "That machine account belongs to another customer."
            elif ccy not in svc.CURRENCIES:
                problem = "Choose the currency."
            elif raised > date.today():
                problem = "The date raised is in the future."
            if problem:
                db.session.rollback()
                flash(problem, "danger")
            else:
                db.session.add(Instalment(
                    inst_id=iid, customer_id=cust.id, currency=ccy, account_type=atype,
                    original_amount=amt, due_date=parse_date(f.get("due_date")), machine_id=machine.id if machine else None,
                    security=f.get("security"), reference=f.get("reference"), date_raised=raised,
                    description=f.get("reference")))
                db.session.commit()
                audit("instalment_added", cust.cust_ref, f"{iid} {ccy} {amt}")
                flash(f"Added instalment {iid} for {cust.name}.", "success")
                return redirect(url_for("customer_detail", cid=cust.id))
        customers = Customer.query.order_by(Customer.cust_ref).all()
        return render_template("new_instalment.html", customers=customers, machines=MachineAccount.query.order_by(MachineAccount.code).all(),
                               users=User.query.order_by(User.username).all())

    # ---------------- Parts & Accessories sale (short-term credit) ----------------
    @app.route("/parts/new", methods=["GET", "POST"])
    @login_required
    def parts_new():
        from datetime import timedelta
        if request.method == "POST":
            f = request.form
            ref_in = f.get("cust_ref", "").strip()
            cust = Customer.query.filter_by(cust_ref=ref_in).first() if ref_in else None
            if not cust:
                flash("Choose an existing customer for a parts sale.", "danger")
                return redirect(url_for("parts_new"))
            amt = parse_money(f.get("amount"))
            if not amt or amt <= 0:
                flash("Enter a positive amount.", "danger")
                return redirect(url_for("parts_new"))
            # terms -> due date
            terms = f.get("terms", "30")
            raised = parse_date(f.get("date_raised")) or date.today()
            if terms == "custom":
                due = parse_date(f.get("due_date")) or (raised + timedelta(days=30))
            else:
                days = 60 if terms == "60" else 30
                due = raised + timedelta(days=days)
            ccy = f.get("currency") or cust.currency
            if ccy not in svc.CURRENCIES or raised > date.today():
                flash("Check the currency and the sale date (it cannot be in the future).", "danger")
                return redirect(url_for("parts_new"))
            iid = svc.next_parts_inst_id(cust)
            db.session.add(Instalment(
                inst_id=iid, customer_id=cust.id, currency=ccy, account_type="PARTS",
                original_amount=amt, due_date=due, security=None,
                reference=f.get("invoice_ref"), date_raised=raised,
                description=f.get("description") or "Spare parts / accessories"))
            db.session.commit()
            audit("parts_sale_created", cust.cust_ref, f"{ccy} {amt} due {due} ({iid})")
            # parts credit-limit: warn-and-accept (never blocked). If over limit, raise an
            # FM/CFO release approval so management signs it off, but the sale still stands.
            sold = f"{ccy} {amt:,.2f}"
            ccy = cust.currency               # the limit is in the customer's main currency
            parts_out = svc.limit_positions().get((cust.id, "PARTS"), 0)
            if cust.parts_credit_limit is not None and parts_out > float(cust.parts_credit_limit):
                from models import Approval
                ap = Approval(kind="parts_over_limit",
                              requester=(current_user.full_name or current_user.username),
                              requester_id=current_user.id, customer_id=cust.id,
                              summary=(f"Parts over-limit: {cust.name} parts balance {parts_out:,.0f} {ccy} "
                                       f"exceeds limit {float(cust.parts_credit_limit):,.0f} {ccy} ({iid})"),
                              payload=json.dumps(dict(action="parts_over_limit", customer_id=cust.id,
                                                      inst_id=iid, currency=ccy, balance=parts_out,
                                                      limit=float(cust.parts_credit_limit))),
                              reason="Auto-raised on over-limit parts sale")
                db.session.add(ap); db.session.commit()
                audit("parts_over_limit_raised", cust.cust_ref, ap.summary)
                _notify_approvers("parts over-limit", ap.summary, current_user.id)
                flash(f"Recorded {iid}. NOTE: parts balance {parts_out:,.0f} {ccy} now exceeds the "
                      f"parts limit {float(cust.parts_credit_limit):,.0f} {ccy} — sent to Finance Manager/CFO "
                      f"for release. The sale stands in the meantime.", "warning")
            else:
                flash(f"Parts sale {iid} recorded for {cust.name} ({sold}, due {due}).", "success")
            return redirect(url_for("customer_detail", cid=cust.id))
        customers = Customer.query.order_by(Customer.cust_ref).all()
        return render_template("parts_new.html", customers=customers)

    # ================= Upload 3: reschedule / add-machine / currency conversion =================

    def _rate(v):
        """An exchange rate keeps four decimals (amounts keep two)."""
        d = Decimal(str(v).replace(",", "").strip() or "x") if v else None
        if d is None or not d.is_finite() or not 0 < d < 100000:
            raise ValueError("rate")
        return d.quantize(Decimal("0.0001"))

    # ---- (b) Add a new machine deal — contract-backed, the contract IS the authorisation ----
    @app.route("/machine/new", methods=["GET", "POST"])
    @login_required
    def machine_new():
        from datetime import timedelta
        if request.method == "POST":
            f = request.form
            cust = Customer.query.filter_by(cust_ref=f.get("cust_ref", "").strip()).first()
            if not cust:
                flash("Choose an existing customer.", "danger")
                return redirect(url_for("machine_new"))
            total = parse_money(f.get("total"))
            down = parse_money(f.get("down")) or Decimal("0")
            count = int(f.get("count") or 1)
            contract = (f.get("contract_ref") or "").strip()[:120]
            ccy = f.get("currency") or cust.currency
            sold = parse_date(f.get("sold_on")) or date.today()
            first = parse_date(f.get("first_due")) or svc.add_months(sold, 1)
            freq = int(f.get("freq_days") or 30)
            serial = (f.get("serial_no") or "").strip()[:80]
            problem = None
            if not total or total <= 0:
                problem = "Enter a positive contract value."
            elif down < 0 or down >= total:
                problem = "The down payment must be less than the contract value."
            elif not 1 <= count <= 360 or freq < 1:
                problem = "Enter between 1 and 360 instalments."
            elif not contract:
                problem = "A signed-contract reference is required — the contract is the authorisation."
            elif ccy not in svc.CURRENCIES:
                problem = "Choose the currency."
            elif sold > date.today():
                problem = "The contract date is in the future."
            elif serial and MachineAccount.query.filter_by(serial_no=serial, currency=ccy).first():
                problem = f"Serial number {serial} already has a machine account."
            if problem:
                flash(problem, "danger")
                return render_template("machine_new.html", customers=Customer.query.order_by(Customer.cust_ref).all(), f=f)
            fx = _rate(f.get("orig_fx_rate")) if ccy == "USD" and f.get("orig_fx_rate") else None
            machine = MachineAccount(code=svc.next_machine_code(cust), customer_id=cust.id, currency=ccy, serial_no=serial or None,
                                     machine_model=(f.get("machine_model") or "").strip()[:120] or None, contract_ref=contract, sold_on=sold)
            db.session.add(machine)
            db.session.flush()
            sched = ([dict(amount=down, due_date=sold)] if down else []) + svc.build_schedule(total - down, count, first, freq)
            for n, s in enumerate(sched):
                iid = svc.next_deal_inst_id(cust, "MC")
                db.session.add(Instalment(
                    inst_id=iid, customer_id=cust.id, currency=ccy, account_type="MACHINE", machine_id=machine.id,
                    original_amount=s["amount"], due_date=s["due_date"],
                    security=f.get("security") or "Contract", reference=contract,
                    agreement_ref=contract, origin="machine", state="open",
                    orig_fx_rate=fx, date_raised=sold, trib_invoice=(f.get("trib_invoice") or "").strip()[:40] or None,
                    description=("Down payment" if down and n == 0 else f.get("description") or machine.machine_model or "New machine deal")))
                db.session.flush()
            db.session.commit()
            audit("machine_deal_added", cust.cust_ref,
                  f"{machine.code}: {ccy} {total} over {len(sched)} instalments, contract {contract}")
            flash(f"New machine deal booked for {cust.name} on account {machine.code}: {len(sched)} instalments, "
                  f"{ccy} {total:,.2f}, contract {contract}.", "success")
            if trib.is_on():
                trib.sync_in_background(app)
            return redirect(url_for("customer_detail", cid=cust.id))
        customers = Customer.query.order_by(Customer.cust_ref).all()
        return render_template("machine_new.html", customers=customers, f=request.args)

    def _same_account(picked, asked):
        if not picked or len(picked) != asked:
            return "Some of those instalments are no longer open. Choose again."
        if len({(r["currency"], r["account_type"], r["machine_id"]) for r in picked}) > 1:
            return "Choose instalments of one machine (or one account) and one currency at a time."
        return None

    def _already_requested(cid, ids):
        """The same instalment cannot be in two waiting requests: approving both would create the debt twice."""
        from models import Approval
        for ap in Approval.query.filter_by(status="pending", customer_id=cid).all():
            busy = {str(i) for i in json.loads(ap.payload or "{}").get("source_ids", [])}
            if busy & set(ids):
                return f"A request for some of those instalments is already waiting for approval: {ap.summary}"
        return None

    # ---- (a) Date reschedule / new-deal terms — routed for CFO/MD approval ----
    @app.route("/reschedule/<int:cid>", methods=["GET", "POST"])
    @login_required
    def reschedule_request(cid):
        cust = db.session.get(Customer, cid) or abort(404)
        if request.method == "POST":
            from models import Approval
            f = request.form
            ids = request.form.getlist("inst_ids")
            if not ids:
                flash("Select at least one outstanding instalment to reschedule.", "danger")
                return redirect(url_for("reschedule_request", cid=cid))
            open_rows = {str(r["id"]): r for r in svc.open_instalments(cid)}
            picked = [open_rows[i] for i in ids if i in open_rows]
            count = int(f.get("count") or 1)
            problem = _same_account(picked, len(ids)) or _already_requested(cid, ids)
            if not problem and not 1 <= count <= 360:
                problem = "Enter between 1 and 360 instalments."
            if problem:
                flash(problem, "danger")
                return redirect(url_for("reschedule_request", cid=cid))
            ccy = picked[0]["currency"]
            total = round(sum(r["net"] for r in picked), 2)
            first = parse_date(f.get("first_due")) or date.today()
            freq = int(f.get("freq_days") or 30)
            sched = svc.build_schedule(total, count, first, freq)
            payload = dict(action="date_reschedule", customer_id=cid, currency=ccy,
                           source_ids=[r["id"] for r in picked], total=total,
                           schedule=[dict(amount=s["amount"], due_date=s["due_date"].isoformat()) for s in sched],
                           agreement_ref=(f.get("agreement_ref") or "").strip())
            ap = Approval(kind="date_reschedule", requester=(current_user.full_name or current_user.username),
                          requester_id=current_user.id, customer_id=cid,
                          summary=f"Reschedule {ccy} {total:,.2f} for {cust.name} into {count} instalments",
                          payload=json.dumps(payload), reason=(f.get("reason") or ""))
            db.session.add(ap); db.session.commit()
            audit("reschedule_requested", cust.cust_ref, ap.summary)
            _notify_approvers("reschedule", ap.summary, current_user.id)
            flash("Reschedule submitted for CFO/MD approval. No ledger change until approved.", "success")
            return redirect(url_for("customer_detail", cid=cid))
        rows = svc.open_instalments(cid)
        return render_template("reschedule.html", cust=cust, rows=rows)

    # ---- (c) USD→EGP currency conversion with FX-loss flag — routed for CFO/MD approval ----
    @app.route("/convert/<int:cid>", methods=["GET", "POST"])
    @login_required
    def convert_request(cid):
        cust = db.session.get(Customer, cid) or abort(404)
        usd_rows = svc.open_instalments(cid, currency="USD")
        if request.method == "POST":
            from models import Approval
            f = request.form
            ids = request.form.getlist("inst_ids")
            picked = [r for r in usd_rows if str(r["id"]) in ids]
            if not picked:
                flash("Select at least one USD instalment to convert.", "danger")
                return redirect(url_for("convert_request", cid=cid))
            problem = _same_account(picked, len(ids)) or _already_requested(cid, ids)
            if problem:
                flash(problem, "danger")
                return redirect(url_for("convert_request", cid=cid))
            agreed = _rate(f.get("agreed_rate"))
            if not agreed or agreed <= 0:
                flash("Enter the agreed USD→EGP conversion rate.", "danger")
                return redirect(url_for("convert_request", cid=cid))
            agreed = float(agreed)
            # confirm-on-first-use: legacy USD instalments with no stored original rate
            legacy_rate = float(_rate(f.get("legacy_rate"))) if f.get("legacy_rate") else None
            items = []
            for r in picked:
                orig = r["orig_fx_rate"] if r["orig_fx_rate"] is not None else legacy_rate
                items.append(dict(inst_id=r["inst_id"], net=r["net"],
                                  orig_fx_rate=(float(orig) if orig is not None else None), id=r["id"]))
            calc = svc.compute_conversion(items, agreed)
            calc["total_new_egp"] = round(calc["total_new_egp"], 2)
            reschedule = (f.get("mode") == "convert_reschedule")
            count = int(f.get("count") or 1) if reschedule else 1
            first = parse_date(f.get("first_due")) or date.today()
            freq = int(f.get("freq_days") or 30)
            sched = svc.build_schedule(calc["total_new_egp"], count, first, freq) if reschedule else \
                    [dict(amount=calc["total_new_egp"], due_date=first)]
            payload = dict(action="currency_conversion", customer_id=cid,
                           source_ids=[it["id"] for it in items],
                           orig_rates={str(it["id"]): it["orig_fx_rate"] for it in items},
                           agreed_rate=agreed, legacy_rate=legacy_rate,
                           total_usd=calc["total_usd"], total_new_egp=calc["total_new_egp"],
                           total_orig_egp=calc["total_orig_egp"], fx_diff=calc["fx_diff"],
                           schedule=[dict(amount=s["amount"], due_date=s["due_date"].isoformat()) for s in sched],
                           agreement_ref=(f.get("agreement_ref") or "").strip())
            loss_tag = ""
            if calc["is_loss"]:
                loss_tag = f" — FX LOSS {abs(calc['fx_diff']):,.0f} EGP"
            elif calc["is_gain"]:
                loss_tag = f" — FX gain {calc['fx_diff']:,.0f} EGP"
            ap = Approval(kind="currency_conversion", requester=(current_user.full_name or current_user.username),
                          requester_id=current_user.id, customer_id=cid,
                          summary=(f"Convert USD {calc['total_usd']:,.0f} → EGP {calc['total_new_egp']:,.0f} "
                                   f"@ {agreed:g} for {cust.name}{loss_tag}"),
                          payload=json.dumps(payload), reason=(f.get("reason") or ""))
            db.session.add(ap); db.session.commit()
            audit("conversion_requested", cust.cust_ref, ap.summary)
            _notify_approvers("currency conversion", ap.summary, current_user.id)
            flash("Currency conversion submitted for CFO/MD approval. No ledger change until approved.", "success")
            return redirect(url_for("customer_detail", cid=cid))
        # GET — live preview if an agreed rate was passed
        agreed = request.args.get("agreed_rate")
        legacy = request.args.get("legacy_rate")
        calc = None
        needs_legacy = any(r["orig_fx_rate"] is None for r in usd_rows)
        if agreed:
            try:
                a = float(agreed); lg = float(legacy) if legacy else None
                items = [dict(inst_id=r["inst_id"], net=r["net"],
                              orig_fx_rate=(r["orig_fx_rate"] if r["orig_fx_rate"] is not None else lg))
                         for r in usd_rows]
                calc = svc.compute_conversion(items, a)
            except ValueError:
                calc = None
        return render_template("convert.html", cust=cust, rows=usd_rows, calc=calc,
                               needs_legacy=needs_legacy, fx_default=svc.get_fx())

    @app.route("/reports/conversions")
    @login_required
    def conversions_report():
        rows = svc.conversion_report_rows()
        export = request.args.get("export")
        if export in ("csv", "xlsx", "pdf"):
            headers = ["Source ID", "Customer", "Cust Ref", "USD Converted", "Original Rate",
                       "Agreed Rate", "Original EGP Value", "New EGP Value", "FX Gain/(Loss)", "Agreement Ref"]
            data = [[r["inst_id"], r["customer"], r["cust_ref"], r["usd"], r["orig_rate"],
                     r["agreed_rate"], r["orig_egp"], r["new_egp"], r["fx_diff"], r["agreement_ref"]]
                    for r in rows]
            return report_download(export, "Currency Conversions", headers, data, "currency_conversions")
        return render_template("conversions_report.html", rows=rows)

    # ================= Upload 4: guarantees, clearance gates, parts over-limit =================
    @app.route("/guarantees")
    @login_required
    def guarantees_register():
        from models import Guarantee
        status = request.args.get("status") or ""
        q = Guarantee.query
        if status:
            q = q.filter_by(status=status)
        gs = q.order_by(Guarantee.due_date).all()
        cust_map = {c.id: c for c in Customer.query.all()}
        inst_map = {i.id: i for i in Instalment.query.all()}
        export = request.args.get("export")
        if export in ("csv", "xlsx", "pdf"):
            headers = ["Instrument", "Reference", "Bank", "Customer", "Instalment", "Ccy",
                       "Amount", "Due Date", "Status"]
            data = [[svc.INSTRUMENTS.get(g.instrument, g.instrument), g.reference, g.bank,
                     cust_map.get(g.customer_id).name if cust_map.get(g.customer_id) else "",
                     inst_map.get(g.instalment_id).inst_id if inst_map.get(g.instalment_id) else "",
                     g.currency, float(g.amount or 0), g.due_date, g.status] for g in gs]
            return report_download(export, "Guarantees Register", headers, data, "guarantees_register")
        return render_template("guarantees.html", gs=gs, cust_map=cust_map, inst_map=inst_map,
                               status=status, statuses=svc.GUARANTEE_STATUSES)

    @app.route("/guarantees/new", methods=["GET", "POST"])
    @login_required
    def guarantee_new():
        from models import Guarantee
        if request.method == "POST":
            f = request.form
            cust = Customer.query.filter_by(cust_ref=(f.get("cust_ref") or "").strip()).first()
            if not cust:
                flash("Choose a customer.", "danger")
                return redirect(url_for("guarantee_new"))
            inst = None
            if f.get("inst_id"):
                inst = Instalment.query.filter_by(inst_id=f["inst_id"].strip()).first()
                if not inst or inst.customer_id != cust.id:
                    flash("That instalment does not belong to this customer.", "danger")
                    return redirect(url_for("guarantee_new"))
                if (inst.account_type or "MACHINE") != "MACHINE":
                    flash("Guarantees attach to machine instalments only (parts carry no guarantee).", "danger")
                    return redirect(url_for("guarantee_new"))
            if (f.get("instrument") or "CHEQUE") not in svc.INSTRUMENTS or (f.get("status") or "held") not in svc.GUARANTEE_STATUSES \
                    or (f.get("amount") and not parse_money(f["amount"])):
                flash("Check the instrument, the status and the amount.", "danger")
                return redirect(url_for("guarantee_new"))
            g = Guarantee(customer_id=cust.id, instalment_id=(inst.id if inst else None),
                          instrument=(f.get("instrument") or "CHEQUE"), reference=f.get("reference"),
                          bank=f.get("bank"), currency=(inst.currency if inst else f.get("currency") or cust.currency),
                          amount=parse_money(f.get("amount")), due_date=parse_date(f.get("due_date")),
                          status=(f.get("status") or "held"), notes=f.get("notes"),
                          created_by=(current_user.full_name or current_user.username))
            db.session.add(g); db.session.commit()
            audit("guarantee_added", cust.cust_ref,
                  f"{g.instrument} {g.reference} {g.currency} {g.amount} due {g.due_date} ({g.status})")
            flash(f"Guarantee {g.reference or ''} recorded for {cust.name}.", "success")
            return redirect(url_for("guarantees_register"))
        customers = Customer.query.order_by(Customer.cust_ref).all()
        return render_template("guarantee_new.html", customers=customers,
                               instruments=svc.INSTRUMENTS, statuses=svc.GUARANTEE_STATUSES)

    @app.route("/guarantees/<int:gid>/status", methods=["POST"])
    @login_required
    def guarantee_update(gid):
        from models import Guarantee
        g = db.session.get(Guarantee, gid) or abort(404)
        new = (request.form.get("status") or "").lower()
        if new in svc.GUARANTEE_STATUSES:
            old = g.status; g.status = new; db.session.commit()
            cust = db.session.get(Customer, g.customer_id)
            audit("guarantee_status", cust.cust_ref if cust else "", f"{g.reference}: {old} → {new}")
            flash(f"Guarantee {g.reference or gid} marked {new}.", "success")
        return redirect(url_for("guarantees_register"))

    @app.route("/reports/unguaranteed")
    @login_required
    def unguaranteed_report():
        ccy = request.args.get("ccy") or ""
        rows = svc.unguaranteed_exposure(currency=(ccy or None))
        export = request.args.get("export")
        if export in ("csv", "xlsx", "pdf"):
            headers = ["Instalment ID", "Cust Ref", "Customer", "Ccy", "Net Outstanding",
                       "Due Date", "Days Overdue", "Bucket"]
            data = [[r["inst_id"], r["cust_ref"], r["customer"], r["currency"], r["net"],
                     r["due_date"], r["days_overdue"], r["bucket"]] for r in rows]
            return report_download(export, "Unguaranteed Machine Exposure", headers, data, "unguaranteed_exposure")
        # totals per currency (kept separate)
        tot = {}
        for r in rows:
            tot[r["currency"]] = tot.get(r["currency"], 0) + r["net"]
        return render_template("unguaranteed_report.html", rows=rows, ccy=ccy, tot=tot)

    @app.route("/customer/<int:cid>/clearance-override", methods=["POST"])
    @login_required
    def clearance_override(cid):
        import permissions as perms
        cust = db.session.get(Customer, cid) or abort(404)
        if perms.role_key(current_user) not in ("cfo", "admin"):
            flash("Only the CFO can override a credit clearance block.", "danger")
            return redirect(url_for("customer_detail", cid=cid))
        if request.form.get("revoke") == "1":
            cust.clearance_override = False
            cust.clearance_override_reason = None
            db.session.commit()
            audit("clearance_override_revoked", cust.cust_ref, f"by {current_user.username}")
            flash("Clearance override revoked.", "success")
            return redirect(url_for("customer_detail", cid=cid))
        reason = (request.form.get("reason") or "").strip()
        if not reason:
            flash("An override reason is required.", "danger")
            return redirect(url_for("customer_detail", cid=cid))
        cust.clearance_override = True
        cust.clearance_override_by = (current_user.full_name or current_user.username)
        cust.clearance_override_reason = reason
        cust.clearance_override_at = datetime.now()
        db.session.commit()
        audit("clearance_override", cust.cust_ref, f"by {current_user.username}: {reason}")
        flash("Clearance override recorded — sales/maintenance may now proceed for this customer.", "success")
        return redirect(url_for("customer_detail", cid=cid))

    # ---- customer pickers so Reschedule / Convert are reachable from the menu ----
    @app.route("/reschedule", methods=["GET", "POST"])
    @login_required
    def reschedule_picker():
        if request.method == "POST" and request.form.get("cid"):
            return redirect(url_for("reschedule_request", cid=int(request.form["cid"])))
        customers = Customer.query.order_by(Customer.cust_ref).all()
        return render_template("pick_customer.html", customers=customers, post_to="reschedule_picker",
                               title="Reschedule instalments",
                               intro="Choose the customer whose outstanding instalments you want to reschedule.")

    @app.route("/convert", methods=["GET", "POST"])
    @login_required
    def convert_picker():
        if request.method == "POST" and request.form.get("cid"):
            return redirect(url_for("convert_request", cid=int(request.form["cid"])))
        # only customers that actually have open USD instalments
        usd_ids = {r["customer_id"] for r in svc.instalment_rows(currency="USD")
                   if r["state"] == "open" and r["net"] > 0}
        customers = [c for c in Customer.query.order_by(Customer.cust_ref).all() if c.id in usd_ids]
        return render_template("pick_customer.html", customers=customers, post_to="convert_picker",
                               title="Currency conversion (USD→EGP)",
                               intro="Choose the customer whose remaining USD balance you want to convert to EGP.")

    # ---------------- Customers: list, search, detail, edit ----------------
    @app.route("/customers")
    @login_required
    def customers():
        q = (request.args.get("q") or "").strip()
        query = Customer.query
        if q:                                   # search by account number OR name OR ref
            like = f"%{q}%"
            query = query.filter(or_(Customer.account_no.ilike(like),
                                     Customer.name.ilike(like), Customer.name_en.ilike(like), Customer.tax_id.ilike(like),
                                     Customer.id.in_(db.session.query(MachineAccount.customer_id).filter(or_(
                                         MachineAccount.serial_no.ilike(like), MachineAccount.code.ilike(like),
                                         MachineAccount.contract_ref.ilike(like)))),
                                     Customer.cust_ref.ilike(like)))
        rows = query.order_by(Customer.currency, Customer.name).all()
        over = svc._over_limit_customers()
        return render_template("customers.html", rows=rows, bal=svc.balances_map(), over=over, q=q)

    @app.route("/customer/<int:cid>", methods=["GET", "POST"])
    @login_required
    def customer_detail(cid):
        import permissions as perms
        cust = db.session.get(Customer, cid) or abort(404)
        # Clearance gate: Sales/Maintenance see a NO-GO flag instead of account detail
        # when the customer is in legal OR over the configured overdue limit (CFO can override).
        rk = perms.role_key(current_user)
        if rk in ("sales", "maintenance"):
            clr = svc.clearance_status(cust)
            if not clr["ok"] and not cust.clearance_override:
                audit("clearance_blocked", cust.cust_ref, "; ".join(clr["reasons"]))
                return render_template("clearance_block.html", cust=cust, clr=clr)
        if request.method == "POST":
            if not perms.has_perm(current_user, "customer_edit"):
                abort(403)
            f = request.form
            before = (cust.credit_limit, cust.parts_credit_limit, cust.owner_id)
            if f.get("name", "").strip():
                cust.name = f["name"].strip()[:200]
            cust.name_en = (f.get("name_en") or "").strip()[:200] or None
            cust.tax_id = (f.get("tax_id") or "").strip()[:30] or None
            cust.contact_person = f.get("contact_person")
            cust.phone = f.get("phone")
            cust.email = f.get("email")
            cust.address = f.get("address")
            cust.account_no = f.get("account_no") or cust.account_no
            if perms.has_perm(current_user, "credit_limits"):
                for field in ("credit_limit", "parts_credit_limit"):
                    v = parse_money(f.get(field)) if f.get(field) else None
                    if f.get(field) and (v is None or v < 0):
                        db.session.rollback()
                        flash("The credit limit is not a number. Nothing was saved.", "danger")
                        return redirect(url_for("customer_detail", cid=cid))
                    setattr(cust, field, v)
            if "owner_id" in f:
                cust.owner_id = int(f["owner_id"]) if f.get("owner_id") else None
            cust.notes = f.get("notes")
            db.session.commit()
            after = (cust.credit_limit, cust.parts_credit_limit, cust.owner_id)
            if after != before:
                audit("customer_limits_changed", cust.cust_ref, f"machine {before[0]} -> {after[0]}, parts {before[1]} -> {after[1]}, "
                                                                f"owner {before[2]} -> {after[2]}")
            flash("Customer updated.", "success")
            return redirect(url_for("customer_detail", cid=cid))
        allrows = svc.instalment_rows(customer_id=cid)
        allrows.sort(key=lambda r: (r["due_date"] or date.max, r["inst_id"]))
        sums = svc.balances_map(customer_id=cid).get(cid, [])
        owed = svc.limit_positions()
        limits = []
        for kind, limit in (("MACHINE", cust.credit_limit), ("PARTS", cust.parts_credit_limit)):
            used = owed.get((cid, kind), 0)
            limits.append(dict(kind=kind, limit=(float(limit) if limit is not None else None), used=used,
                               over=limit is not None and used > float(limit)))
        from models import Receipt
        pays = Receipt.query.filter_by(customer_id=cid).order_by(Receipt.received_on.desc(), Receipt.id.desc()).all()
        on_account = {r.id: Decimal(str(r.amount)) - u for r in pays for u in [rc.used([r.id]).get(r.id, Decimal(0))]} if len(pays) < 60 else {}
        notes = svc.customer_notes(cid)
        credits = svc.account_credits_for(cid)
        clr = svc.clearance_status(cust)
        guarantees = svc.guarantees_for(cid)
        is_cfo = perms.role_key(current_user) in ("cfo", "admin")
        return render_template("customer_detail.html", cust=cust, rows=allrows, sums=sums, limits=limits, pays=pays,
                               machines=svc.machine_rows(cid), credits=credits, on_account=on_account,
                               clr=clr, guarantees=guarantees, is_cfo=is_cfo,
                               notes=notes, users=User.query.order_by(User.username).all(),
                               legal_stages=svc.LEGAL_STAGES,
                               default_pct=svc.legal_provision_default())

    # ---------------- 4-level reminder letters ----------------
    @app.route("/reminders")
    @login_required
    def reminders():
        cands = svc.reminder_candidates()
        return render_template("reminders.html", cands=cands, levels=svc.REMINDER_LEVELS)

    def _letter(cid):
        """The overdue instalments of a customer, one block per currency, and the age of the oldest."""
        rows = sorted((r for r in svc.instalment_rows(customer_id=cid) if r["bucket"] in svc.OVERDUE_BUCKETS), key=lambda r: r["due_date"])
        blocks = [dict(currency=b["currency"], rows=[r for r in rows if r["currency"] == b["currency"]], overdue=b["overdue"],
                       total=b["total"], credit=b["credit"], balance=b["balance"])
                  for b in svc.balances_map(customer_id=cid).get(cid, []) if b["overdue"] > 0]
        return blocks, max([r["days_overdue"] for r in rows] or [0])

    def _log_reminder(cid, level, blocks, notes):
        for b in blocks:
            db.session.add(Reminder(customer_id=cid, level=level, currency=b["currency"], amount_overdue=b["overdue"],
                                    sent_by=(current_user.full_name or current_user.username), notes=notes))
        db.session.commit()

    @app.route("/reminder/<int:cid>")
    @login_required
    def reminder_letter(cid):
        cust = db.session.get(Customer, cid) or abort(404)
        blocks, oldest = _letter(cid)
        level = int(request.args.get("level") or svc.reminder_level_for_days(oldest) or 1)
        level = max(1, min(4, level))
        return render_template("reminder_letter.html", cust=cust, blocks=blocks, level=level, meta=svc.REMINDER_LEVELS[level], oldest=oldest)

    @app.route("/reminder/<int:cid>/log", methods=["POST"])
    @login_required
    def reminder_log(cid):
        cust = db.session.get(Customer, cid) or abort(404)
        level = max(1, min(4, int(request.form.get("level", 1))))
        _log_reminder(cid, level, _letter(cid)[0], request.form.get("notes"))
        flash(f"Level {level} reminder logged for {cust.name}.", "success")
        return redirect(url_for("reminders"))

    # ---------------- Aged analysis ----------------
    @app.route("/aged/<ccy>")
    @login_required
    def aged(ccy):
        ccy = ccy.upper()
        if ccy not in ("EGP", "USD"):
            abort(404)
        rd = parse_date(request.args.get("as_at")) or date.today()
        m = svc.aged_matrix(ccy, rd)
        export = request.args.get("export")
        if export in ("csv", "xlsx", "pdf"):
            headers = ["Cust Ref", "Customer"] + m["buckets"] + ["Total", "On account", "Balance"]
            data = [[c["cust_ref"], c["customer"]] + [c["buckets"].get(b, 0.0) for b in m["buckets"]] + [c["total"], c["credit"], c["balance"]]
                    for c in m["customers"]]
            data.append(["TOTAL", ""] + [m["totals"].get(b, 0.0) for b in m["buckets"]] + [m["grand"], m["credit"], m["balance"]])
            return report_download(export, f"Aged Debtors Analysis — {ccy} — as at {rd}", headers, data, f"aged_{ccy.lower()}")
        return render_template("aged.html", m=m, ccy=ccy, as_at=rd)

    # ---------------- Report writer ----------------
    @app.route("/reports", methods=["GET"])
    @login_required
    def reports():
        f = request.args
        ran = "run" in f
        ccy = f.get("ccy") or ""
        bucket = f.get("bucket") or ""
        status = f.get("status") or ""
        security = f.get("security") or ""
        over_only = f.get("over_limit") == "1"
        min_amt = parse_money(f.get("min_amount")) if f.get("min_amount") else None
        rows, totals = [], {}
        if ran:
            rows = svc.instalment_rows(currency=(ccy or None))
            if bucket:
                rows = [r for r in rows if r["bucket"] == bucket]
            if status:
                rows = [r for r in rows if r["status"] == status]
            if security:
                rows = [r for r in rows if (r["security"] or "") == security]
            if min_amt is not None:
                rows = [r for r in rows if r["net"] >= float(min_amt)]
            if over_only:
                keep = svc._over_limit_customers()
                rows = [r for r in rows if r["customer_id"] in keep]
            rows.sort(key=lambda r: (r["currency"], -r["net"]))
            for c in ("EGP", "USD"):
                totals[c] = sum(r["net"] for r in rows if r["currency"] == c)
            export = f.get("export")
            if export in ("csv", "xlsx", "pdf"):
                headers = ["Instalment ID", "Cust Ref", "Account No.", "Customer", "Ccy",
                           "Original", "Received", "Net Outstanding", "Due Date",
                           "Days Overdue", "Bucket", "Status", "Security", "Reference"]
                data = [[r["inst_id"], r["cust_ref"], r["account_no"], r["customer"],
                         r["currency"], r["original"], r["received"], r["net"],
                         r["due_date"], r["days_overdue"], r["bucket"], r["status"],
                         r["security"], r["reference"]] for r in rows]
                if export == "csv":
                    return _csv_export(rows)
                import reportexport as rx
                title = "Aged Debtors Report"
                if export == "xlsx":
                    return Response(rx.xlsx_bytes(title, headers, data), mimetype=rx.XLSX_MIME,
                                    headers={"Content-Disposition": "attachment; filename=aged_debtors.xlsx"})
                return Response(rx.pdf_bytes(title, headers, data), mimetype=rx.PDF_MIME,
                                headers={"Content-Disposition": "attachment; filename=aged_debtors.pdf"})
        securities = [s[0] for s in db.session.query(Instalment.security).distinct() if s[0]]
        return render_template("reports.html", rows=rows, totals=totals, ran=ran,
                               f=f, securities=sorted(securities))

    def _csv_export(rows):
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["Instalment ID", "Cust Ref", "Account No.", "Customer", "Ccy",
                    "Original", "Received", "Net Outstanding", "Due Date",
                    "Days Overdue", "Bucket", "Status", "Security", "Reference"])
        for r in rows:
            w.writerow([r["inst_id"], r["cust_ref"], r["account_no"], r["customer"],
                        r["currency"], r["original"], r["received"], r["net"],
                        r["due_date"], r["days_overdue"], r["bucket"], r["status"],
                        r["security"], r["reference"]])
        return Response("\ufeff" + buf.getvalue(), mimetype="text/csv",   # the mark makes Excel read Arabic
                        headers={"Content-Disposition": "attachment; filename=credit_report.csv"})

    # ---------------- Credit-limit report ----------------
    @app.route("/credit-limits")
    @login_required
    def credit_limits():
        owed, rows = svc.limit_positions(), []
        overdue = {}
        for r in svc.instalment_rows():
            if r["bucket"] in svc.OVERDUE_BUCKETS:
                overdue.setdefault((r["customer_id"], r["account_type"]), []).append((r["net"], r["currency"]))
        for cust in Customer.query.order_by(Customer.currency, Customer.name).all():
            for kind, limit in (("MACHINE", cust.credit_limit), ("PARTS", cust.parts_credit_limit)):
                total, lim = owed.get((cust.id, kind), 0.0), float(limit) if limit is not None else None
                if kind == "PARTS" and not total and lim is None:
                    continue
                late = round(sum(svc.in_currency(n, c, cust.currency) for n, c in overdue.get((cust.id, kind), [])), 2)
                rows.append(dict(cust=cust, kind=kind, total=total, overdue=late, limit=lim, over=(lim is not None and total > lim),
                                 headroom=(None if lim is None else round(lim - total, 2))))
        export = request.args.get("export")
        if export in ("csv", "xlsx", "pdf"):
            headers = ["Cust Ref", "Customer", "Account", "Ccy", "Outstanding", "Overdue", "Credit Limit", "Headroom", "Over Limit?"]
            data = [[r["cust"].cust_ref, r["cust"].name, svc.ACCOUNT_TYPE_LABELS[r["kind"]], r["cust"].currency, r["total"], r["overdue"],
                     ("" if r["limit"] is None else r["limit"]),
                     ("" if r["headroom"] is None else r["headroom"]),
                     ("YES" if r["over"] else "")] for r in rows]
            return report_download(export, "Credit Limits", headers, data, "credit_limits")
        return render_template("credit_limits.html", rows=rows)

    # ---------------- Dedicated customer setup screen ----------------
    @app.route("/customer/new", methods=["GET", "POST"])
    @login_required
    def customer_new():
        if request.method == "POST":
            f = request.form
            ref = f.get("cust_ref", "").strip()
            limit = parse_money(f.get("credit_limit")) if f.get("credit_limit") else None
            parts = parse_money(f.get("parts_credit_limit")) if f.get("parts_credit_limit") else None
            if not f.get("name", "").strip() or f.get("currency") not in svc.CURRENCIES:
                flash("Name and currency are required.", "danger")
            elif len(ref) > 20:
                flash("The Cust Ref can have up to 20 characters.", "danger")
            elif (f.get("credit_limit") and (limit is None or limit < 0)) or (f.get("parts_credit_limit") and (parts is None or parts < 0)):
                flash("The credit limit is not a number.", "danger")
            elif ref and Customer.query.filter_by(cust_ref=ref).first():
                flash("That Cust Ref already exists.", "danger")
            else:
                if not ref:                      # blank -> auto-assign next unused code
                    ref = svc.next_customer_ref(f["currency"])
                db.session.add(Customer(
                    cust_ref=ref, account_no=f.get("account_no"), name=f["name"].strip(),
                    currency=f["currency"], contact_person=f.get("contact_person"),
                    phone=f.get("phone"), email=f.get("email"), address=f.get("address"),
                    credit_limit=limit, parts_credit_limit=parts, name_en=(f.get("name_en") or "").strip() or None,
                    tax_id=(f.get("tax_id") or "").strip()[:30] or None,
                    owner_id=(int(f["owner_id"]) if f.get("owner_id") else svc.default_owner_for(f["currency"])),
                    notes=f.get("notes")))
                db.session.commit()
                audit("customer_added", ref, f["name"].strip())
                flash(f"Customer {ref} created.", "success")
                return redirect(url_for("customer_detail", cid=Customer.query.filter_by(cust_ref=ref).first().id))
        # suggest next reference per currency
        nxt = {ccy: svc.next_customer_ref(ccy) for ccy in ("EGP", "USD")}
        return render_template("customer_new.html", nxt=nxt, users=User.query.order_by(User.username).all())

    # ---------------- User administration (admin only) ----------------
    @app.route("/users")
    @login_required
    @require_perm("users_admin")
    def users():
        return render_template("users.html", rows=User.query.order_by(User.username).all())

    def _may_give(role):
        import permissions as perms
        return role in perms.ROLE_LABELS and (role != "admin" or current_user.is_admin)

    def _may_touch(u):
        """Somebody who manages users but is not an administrator cannot change one."""
        if u.is_admin and not current_user.is_admin:
            abort(403)
        return u

    @app.route("/users/new", methods=["POST"])
    @login_required
    @require_perm("users_admin")
    def users_new():
        un = request.form["username"].strip()
        if not un or User.query.filter_by(username=un).first():
            flash("Username missing or already exists.", "danger")
        elif len(request.form.get("password", "")) < MIN_PASSWORD:
            flash(f"The password needs at least {MIN_PASSWORD} characters.", "danger")
        elif not _may_give(request.form.get("role", "credit_control")):
            flash("Only an administrator can create an administrator.", "danger")
        else:
            u = User(username=un, full_name=request.form.get("full_name"),
                     email=(request.form.get("email") or None),
                     role=request.form.get("role", "credit_control"))
            u.set_password(request.form["password"])
            db.session.add(u)
            db.session.commit()
            audit("user_created", un, f"role={u.role}, email={u.email or '-'}")
            flash(f"User {un} created.", "success")
        return redirect(url_for("users"))

    @app.route("/users/<int:uid>/update", methods=["POST"])
    @login_required
    @require_perm("users_admin")
    def users_update(uid):
        u = _may_touch(db.session.get(User, uid) or abort(404))
        old = f"role={u.role}, email={u.email or '-'}"
        u.full_name = request.form.get("full_name") or u.full_name
        u.email = request.form.get("email") or None
        new_role = request.form.get("role")
        # never allow removing the last admin
        if new_role and new_role != u.role:
            if not _may_give(new_role):
                flash("Only an administrator can make somebody an administrator.", "danger")
                return redirect(url_for("users"))
            if u.role == "admin" and User.query.filter_by(role="admin").count() <= 1 and new_role != "admin":
                flash("You cannot change the role of the only administrator.", "danger")
                return redirect(url_for("users"))
            u.role = new_role
        db.session.commit()
        audit("user_updated", u.username, f"{old} -> role={u.role}, email={u.email or '-'}")
        flash(f"User {u.username} updated.", "success")
        return redirect(url_for("users"))

    @app.route("/users/<int:uid>/delete", methods=["POST"])
    @login_required
    @require_perm("users_admin")
    def users_delete(uid):
        u = _may_touch(db.session.get(User, uid) or abort(404))
        if u.id == current_user.id:
            flash("You cannot delete your own account.", "danger")
        else:
            Customer.query.filter_by(owner_id=u.id).update({"owner_id": None})      # their customers become unallocated
            for ccy in svc.CURRENCIES:
                if get_setting(f"default_owner_{ccy}") == str(u.id):
                    set_setting(f"default_owner_{ccy}", "")
            name = u.username
            db.session.delete(u)
            db.session.commit()
            audit("user_deleted", name)
            flash("User deleted. Any customers they looked after are now unallocated.", "success")
        return redirect(url_for("users"))

    @app.route("/users/<int:uid>/reset", methods=["POST"])
    @login_required
    @require_perm("users_admin")
    def users_reset(uid):
        u = _may_touch(db.session.get(User, uid) or abort(404))
        if len(request.form.get("password", "")) < MIN_PASSWORD:
            flash(f"The password needs at least {MIN_PASSWORD} characters. It was not changed.", "danger")
            return redirect(url_for("users"))
        u.set_password(request.form["password"])
        db.session.commit()
        audit("password_reset", u.username)
        flash(f"Password reset for {u.username}.", "success")
        return redirect(url_for("users"))

    # ---------------- Settings (FX rate, email, database) ----------------
    @app.route("/settings", methods=["GET", "POST"])
    @login_required
    @require_perm("settings")
    def settings():
        if request.method == "POST":
            section = request.form.get("section")
            if section == "fx":
                rate, days = _rate(request.form.get("fx_rate")), int(request.form.get("clearance_overdue_days") or 190)
                old = get_setting("fx_rate", "50.5")
                set_setting("fx_rate", f"{rate.normalize():f}")
                set_setting("clearance_overdue_days", max(0, days))
                audit("fx_rate_changed", "USD", f"{old} -> {rate.normalize():f}")
                flash("FX rate updated.", "success")
            elif section == "email":
                for k in ("smtp_host", "smtp_port", "smtp_user", "smtp_pass",
                          "smtp_from"):
                    if k != "smtp_pass" or request.form.get(k):          # a blank password keeps the saved one
                        set_setting(k, request.form.get(k, "").strip())
                set_setting("smtp_tls", "1" if request.form.get("smtp_tls") else "0")
                flash("Email settings saved.", "success")
            elif section == "strategy":
                set_setting("call_strategy", request.form.get("call_strategy", "balanced"))
                set_setting("call_capacity", max(1, min(500, int(request.form.get("call_capacity") or 25))))
                set_setting("call_cooldown", max(0, int(request.form.get("call_cooldown") or 5)))
                if request.form.get("weekend") in svc.WEEKENDS:
                    set_setting("weekend", request.form["weekend"])
                flash("Collection strategy updated.", "success")
            elif section == "branding":
                set_setting("product_name", request.form.get("product_name") or svc.DEFAULT_PRODUCT)
                set_setting("org_name", request.form.get("org_name") or svc.DEFAULT_ORG)
                if request.form.get("remove_logo"):
                    svc.clear_org_logo()
                logo = request.files.get("org_logo")
                if logo and logo.filename:
                    data = logo.read()
                    if len(data) > 1_500_000:
                        flash("Logo image is too large (max ~1.5 MB). Branding text saved; logo not changed.", "warning")
                    elif not (logo.mimetype or "").startswith("image/"):
                        flash("That file isn't an image. Branding text saved; logo not changed.", "warning")
                    else:
                        svc.set_org_logo(data, logo.mimetype or "image/png")
                        flash("Branding and organisation logo updated.", "success")
                        return redirect(url_for("settings"))
                flash("Branding updated.", "success")
            elif section == "commission":
                for k, v in request.form.items():
                    if k.startswith(("comm_", "owner_share", "legal_prov")) and v and not 0 <= float(v) <= 100:
                        raise ValueError(k)
                svc.set_commission_rates(request.form)
                if request.form.get("owner_share") not in (None, ""):
                    set_setting("commission_owner_share", request.form.get("owner_share"))
                if request.form.get("legal_provision_default") not in (None, ""):
                    set_setting("legal_provision_default", request.form.get("legal_provision_default"))
                flash("Commission settings updated.", "success")
            elif section == "database":
                url = request.form.get("database_url", "").strip()
                if url:
                    write_env_value("DATABASE_URL", url)
                    flash("Database URL saved to .env. Restart the app to connect to Neon, "
                          "then run setup/seed once.", "warning")
            return redirect(url_for("settings"))
        vals = {k: get_setting(k, "") for k in
                ("fx_rate", "smtp_host", "smtp_port", "smtp_user", "smtp_from", "smtp_tls")}
        vals["fx_rate"] = vals["fx_rate"] or "50.5"
        vals["clearance_overdue_days"] = get_setting("clearance_overdue_days", "190")
        vals["weekend"] = get_setting("weekend", "fri_sat")
        vals["call_strategy"] = get_setting("call_strategy", "balanced")
        vals["call_capacity"] = get_setting("call_capacity", "25")
        vals["call_cooldown"] = get_setting("call_cooldown", "5")
        current_db = "Neon / PostgreSQL" if "postgres" in app.config["SQLALCHEMY_DATABASE_URI"] \
            else "local SQLite"
        return render_template("settings.html", v=vals, current_db=current_db,
                               email_ready=emailer.email_configured(),
                               strategies=svc.CALL_STRATEGIES,
                               comm_rates=svc.get_commission_rates(),
                               comm_order=svc.COMMISSION_ORDER,
                               owner_share=svc.get_owner_share(),
                               owner_splits=svc.owner_shares_by_bucket(),
                               brand=svc.get_brand(),
                               legal_provision_default=svc.legal_provision_default())

    # ---------------- Email a reminder letter ----------------
    @app.route("/reminder/<int:cid>/email", methods=["POST"])
    @login_required
    def reminder_email(cid):
        cust = db.session.get(Customer, cid) or abort(404)
        level = max(1, min(4, int(request.form.get("level", 1))))
        blocks, _oldest = _letter(cid)
        meta = svc.REMINDER_LEVELS[level]
        if not blocks:
            flash("Nothing is overdue on this account, so no reminder was sent.", "warning")
            return redirect(url_for("reminder_letter", cid=cid))
        html = render_template("email_reminder.html", cust=cust, blocks=blocks, level=level, meta=meta)
        ok, msg = emailer.send_email(cust.email, f"{meta['heading']} — account {cust.cust_ref}", html)
        if ok:
            _log_reminder(cid, level, blocks, "emailed")
        flash(msg, "success" if ok else "danger")
        return redirect(url_for("reminder_letter", cid=cid, level=level))

    # ---------------- Monthly collections report (by method) ----------------
    @app.route("/reports/collections")
    @login_required
    def collections_report():
        rep = svc.collections_by_month()
        export = request.args.get("export")
        if export in ("csv", "xlsx", "pdf"):
            headers = ["Month", "Currency"] + rep["methods"] + ["Total"]
            data = []
            for ccy in svc.CURRENCIES:
                for month in sorted(rep["data"][ccy].keys()):
                    d = rep["data"][ccy][month]
                    data.append([month, ccy] + [d.get(mm, 0.0) for mm in rep["methods"]] + [d.get("_total", 0.0)])
            return report_download(export, "Monthly Collections by Method", headers, data, "monthly_collections")
        return render_template("collections_report.html", rep=rep)

    # ---------------- Ledger allocation (manager) ----------------
    @app.route("/allocations", methods=["GET", "POST"])
    @login_required
    @require_perm("allocation")
    def allocations():
        if request.method == "POST":
            act = request.form.get("action")
            if act == "range":
                owner_id = int(request.form["owner_id"])
                n = svc.allocate_range(owner_id, request.form["kind"],
                                       request.form.get("frm"), request.form.get("to"))
                flash(f"Allocated {n} customer(s) to the selected controller.", "success")
            elif act == "default":
                for ccy in svc.CURRENCIES:
                    v = request.form.get(f"default_{ccy}")
                    set_setting(f"default_owner_{ccy}", v or "")
                flash("Default owners for new customers saved.", "success")
            return redirect(url_for("allocations"))
        summary = svc.allocation_summary()
        defaults = {ccy: get_setting(f"default_owner_{ccy}", "") for ccy in ("EGP", "USD")}
        return render_template("allocations.html", summary=summary,
                               users=User.query.order_by(User.username).all(),
                               defaults=defaults)

    @app.route("/reports/performance")
    @login_required
    def performance_report():
        f = request.args
        perf = svc.controller_performance(parse_date(f.get("from")), parse_date(f.get("to")))
        export = request.args.get("export")
        if export in ("csv", "xlsx", "pdf"):
            headers = ["Controller", "Ccy", "Customers", "Outstanding", "Overdue", "Collected", "Recovery %", "Commission"]
            data = []
            for who in sorted(perf):
                for ccy in svc.CURRENCIES:
                    p = perf[who][ccy]
                    if p["customers"] or p["collected"] or p["commission"]:
                        rec = "" if p.get("recovery_pct") is None else round(p["recovery_pct"], 1)
                        data.append([who, ccy, p["customers"], p["outstanding"], p["overdue"],
                                     p["collected"], rec, p["commission"]])
            return report_download(export, "Controller Performance", headers, data, "controller_performance")
        return render_template("performance.html", perf=perf, f=f, printable=f.get("print") == "1")

    # ---------------- Credit-controller call scheduler ----------------
    @app.route("/calls")
    @login_required
    def calls():
        day = parse_date(request.args.get("day")) or date.today()
        mine = request.args.get("mine") == "1"
        owner_id = current_user.id if mine else None
        todays = svc.call_list_for(day, owner_id=owner_id)
        stats = svc.call_stats()
        strat = svc.get_strategy()
        cap = int(get_setting("call_capacity", "25") or 25)
        cooldown = int(get_setting("call_cooldown", "5") or 5)
        upcoming = (db.session.query(CallTask.scheduled_for, db.func.count(CallTask.id))
                    .filter(CallTask.status == "pending")
                    .group_by(CallTask.scheduled_for)
                    .order_by(CallTask.scheduled_for).limit(10).all())
        preview = svc.collection_priority(owner_id=owner_id)[:15] if not todays else []
        return render_template("calls.html", todays=todays, stats=stats, day=day, mine=mine,
                               strategies=svc.CALL_STRATEGIES, strat=strat, cap=cap,
                               cooldown=cooldown, upcoming=upcoming, outcomes=svc.OUTCOMES,
                               preview=preview, users=User.query.order_by(User.username).all())

    @app.route("/calls/generate", methods=["POST"])
    @login_required
    def calls_generate():
        start = parse_date(request.form.get("start")) or date.today()
        days = max(1, min(60, int(request.form.get("days") or 5)))
        cap = max(1, min(500, int(request.form.get("capacity") or 25)))
        cooldown = max(0, int(request.form.get("cooldown") or 5))
        owner_id = int(request.form["owner_id"]) if request.form.get("owner_id") else None
        assign = None
        if owner_id:
            u = db.session.get(User, owner_id)
            assign = (u.full_name or u.username) if u else None
        set_setting("call_capacity", cap)
        set_setting("call_cooldown", cooldown)
        n = svc.generate_call_plan(start_date=start, days=days, capacity=cap,
                                   cooldown=cooldown, assigned_to=assign, owner_id=owner_id)
        scope = f" for {assign}'s ledger" if assign else ""
        flash(f"Scheduled {n} calls across {days} working day(s) from {start}{scope}, "
              f"by the '{svc.CALL_STRATEGIES[svc.get_strategy()]['label']}' strategy.", "success")
        return redirect(url_for("calls", day=start.isoformat()))

    @app.route("/calls/<int:tid>/log", methods=["POST"])
    @login_required
    def calls_log(tid):
        who = (current_user.full_name or current_user.username)
        outcome = request.form["outcome"]
        notes = request.form.get("notes")
        t = svc.log_call_outcome(
            tid, outcome, who,
            promise_amount=parse_money(request.form.get("promise_amount")) if request.form.get("promise_amount") else None,
            promise_date=parse_date(request.form.get("promise_date")),
            notes=notes)
        if t:
            summary = f"Call outcome: {outcome.replace('_', ' ')}."
            if request.form.get("promise_date"):
                summary += f" Promised {request.form.get('promise_amount') or ''} by {request.form.get('promise_date')}."
            if notes:
                summary += f" {notes}"
            svc.add_note(t.customer_id, who, summary, kind="outcome", call_task_id=tid)
            flash("Call logged.", "success")
        else:
            flash("That call was already logged.", "warning")
        return redirect(safe_next(request.referrer))

    # ---------------- Controller activity scorecard ----------------
    @app.route("/reports/scorecard")
    @login_required
    def controller_scorecard():
        end = parse_date(request.args.get("end")) or date.today()
        start = parse_date(request.args.get("start")) or (end - timedelta(days=30))
        sc = svc.controller_scorecard(start=start, end=end)
        export = request.args.get("export")
        if export in ("csv", "xlsx", "pdf"):
            headers = ["Controller", "Calls Assigned", "Completed", "Coverage %", "Contacted",
                       "Promises", "Promises Kept", "Keep %", "Collected"]
            data = [[r["controller"], r["assigned"], r["completed"], r["coverage_pct"], r["contacted"],
                     r["promises"], r["promises_kept"], r["promise_keep_pct"], " · ".join(f"{a:,.2f} {c}" for c, a in r["collected_ccy"].items())]
                    for r in sc["rows"]]
            return report_download(export, "Controller Scorecard", headers, data, "controller_scorecard")
        return render_template("scorecard.html", sc=sc, start=start, end=end)

    # ---------------- Customer contact notes / comments ----------------
    @app.route("/customer/<int:cid>/note", methods=["POST"])
    @login_required
    def customer_note(cid):
        db.session.get(Customer, cid) or abort(404)
        if not (request.form.get("text") or "").strip():
            return redirect(url_for("customer_detail", cid=cid))
        svc.add_note(cid, (current_user.full_name or current_user.username),
                     request.form.get("text"), kind="note")
        flash("Comment saved.", "success")
        return redirect(url_for("customer_detail", cid=cid))

    # ---------------- Commission report (weighted by ageing bucket) ----------------
    @app.route("/reports/commission")
    @login_required
    def commission_report():
        f = request.args
        month = f.get("month")
        if month:
            df, dt = svc.month_bounds(month)
        else:
            df = parse_date(f.get("from"))
            dt = parse_date(f.get("to"))
        ctrl = f.get("controller") or None
        data = svc.commission_report(date_from=df, date_to=dt, controller=ctrl)
        printable = f.get("print") == "1"
        cur_month = (month or date.today().strftime("%Y-%m"))
        return render_template("commission_report.html", data=data, f=f, month=cur_month,
                               controllers=svc.controllers_list(), printable=printable,
                               period=(df, dt))

    @app.route("/reports/commission/export")
    @login_required
    def commission_export():
        f = request.args
        month = f.get("month") or date.today().strftime("%Y-%m")
        df, dt = svc.month_bounds(month)
        ctrl = f.get("controller") or None
        fmt = f.get("format", "csv")
        rows = svc.commission_statement_rows(df, dt, controller=ctrl)  # rows[0] = headers
        headers, data = rows[0], rows[1:]
        title = f"Commission Statement — {month}" + (f" — {ctrl}" if ctrl else "")
        base = re.sub(r"[^A-Za-z0-9_-]+", "_", f"commission_{month}{('_' + ctrl) if ctrl else ''}")
        if fmt == "xlsx":
            import reportexport as rx
            return Response(rx.xlsx_bytes(title, headers, data), mimetype=rx.XLSX_MIME,
                            headers={"Content-Disposition": f"attachment; filename={base}.xlsx"})
        if fmt == "pdf":
            import reportexport as rx
            return Response(rx.pdf_bytes(title, headers, data), mimetype=rx.PDF_MIME,
                            headers={"Content-Disposition": f"attachment; filename={base}.pdf"})
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow([f"Commission statement — {svc.get_brand()['org']} — {month} ({df} to {dt})"])
        w.writerow([])
        for r in rows:
            w.writerow(r)
        return Response("\ufeff" + buf.getvalue(), mimetype="text/csv",   # the mark makes Excel read Arabic
                        headers={"Content-Disposition": f"attachment; filename={base}.csv"})

    @app.route("/commission/targets", methods=["GET", "POST"])
    @login_required
    @require_perm("allocation")
    def commission_targets():
        from models import CommissionTarget
        if request.method == "POST":
            ctrl = request.form["controller"].strip()
            ccy = request.form["currency"]
            for b in svc.COMMISSION_ORDER:
                key = "t_" + b.replace(" ", "_").replace("-", "_").replace("+", "p")
                amt = parse_money(request.form.get(key)) if request.form.get(key) else Decimal("0")
                row = CommissionTarget.query.filter_by(controller=ctrl, currency=ccy, bucket=b).first()
                if not row:
                    row = CommissionTarget(controller=ctrl, currency=ccy, bucket=b)
                    db.session.add(row)
                row.target_amount = amt or 0
            db.session.commit()
            flash(f"Targets saved for {ctrl} ({ccy}).", "success")
            return redirect(url_for("commission_targets"))
        existing = svc.get_targets()
        return render_template("commission_targets.html", controllers=svc.controllers_list(),
                               order=svc.COMMISSION_ORDER, existing=existing)

    @app.route("/brand/org-logo")
    def brand_org_logo():
        logo = svc.get_org_logo()
        if not logo:
            abort(404)
        data, mime = logo
        return Response(data, mimetype=(mime or "image/png"),
                        headers={"Cache-Control": "no-cache"})

    # ---------------- Bulk import (instalments / payments) ----------------
    @app.route("/import")
    @login_required
    def import_home():
        import importer
        return render_template("import.html", stage="home", specs=importer.SPECS)

    @app.route("/import/template/<kind>")
    @login_required
    def import_template(kind):
        import importer
        if kind not in importer.SPECS:
            flash("Unknown template.", "warning"); return redirect(url_for("import_home"))
        data = importer.build_template(kind)
        fname = f"Collecta_import_template_{kind}.xlsx"
        return Response(data, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f"attachment; filename={fname}"})

    @app.route("/import/preview", methods=["POST"])
    @login_required
    def import_preview():
        import importer, json as _json
        kind = request.form.get("kind")
        if kind not in importer.SPECS:
            flash("Choose what to import.", "warning"); return redirect(url_for("import_home"))
        f = request.files.get("file")
        if not f or not f.filename:
            flash("Please choose a file to upload.", "warning"); return redirect(url_for("import_home"))
        try:
            rows = importer.read_table(f, kind)
        except Exception as e:
            flash(f"Could not read that file: {e}. Use the provided template (.xlsx) or a .csv.", "warning")
            return redirect(url_for("import_home"))
        accepted, rejected = importer.validate(kind, rows)
        before = importer.balances_by_customer()
        move, tot = importer.projected(kind, accepted, before)
        return render_template("import.html", stage="preview", kind=kind, specs=importer.SPECS,
                               accepted=accepted, rejected=rejected, move=move, totals=tot,
                               filename=f.filename, accepted_json=_json.dumps(accepted))

    @app.route("/import/commit", methods=["POST"])
    @login_required
    def import_commit():
        import importer, json as _json, tempfile, os, secrets
        kind = request.form.get("kind")
        if kind not in importer.SPECS:
            flash("Unknown import.", "warning"); return redirect(url_for("import_home"))
        try:
            accepted = _json.loads(request.form.get("accepted_json") or "[]")
        except ValueError:
            accepted = []
        if not accepted:
            flash("Nothing to import.", "warning"); return redirect(url_for("import_home"))
        # The rows came back from the browser and the ledger may have changed meanwhile, so they are checked again.
        accepted, rejected = importer.validate(kind, [dict(r, _row=r.get("_row")) for r in accepted if isinstance(r, dict)])
        if rejected:
            flash("The ledger changed since the review (" + "; ".join(f"row {r['row']}: {r['reason']}" for r in rejected[:3])
                  + "). Nothing was imported. Upload the file again.", "danger")
            return redirect(url_for("import_home"))
        before = importer.balances_by_customer()
        user = (current_user.full_name or current_user.username)
        result = importer.commit(kind, accepted, user)
        audit_log("bulk_import", kind, f"{result['created']} row(s) from {request.form.get('filename') or ''}")
        if trib.is_on():
            trib.sync_in_background(app)
        after = importer.balances_by_customer()
        meta = dict(user=user, when=datetime.now().strftime("%Y-%m-%d %H:%M"),
                    filename=request.form.get("filename") or "", affected_refs=sorted(result["affected_refs"]))
        audit = importer.build_audit(kind, meta, accepted, [], before, after)
        token = secrets.token_hex(8)
        path = os.path.join(tempfile.gettempdir(), f"collecta_audit_{token}.xlsx")
        with open(path, "wb") as fh:
            fh.write(audit)
        # movement table for on-screen audit
        move = []
        tot = {}
        for ref in meta["affected_refs"]:
            b = before.get(ref, {}); a = after.get(ref, {})
            ccy = a.get("currency") or b.get("currency") or ""
            old = b.get("net", 0.0); new = a.get("net", 0.0)
            move.append(dict(ref=ref.split("|")[0], name=a.get("name") or b.get("name") or "", currency=ccy,
                             old=old, change=new - old, new=new))
            t = tot.setdefault(ccy, dict(old=0.0, change=0.0, new=0.0))
            t["old"] += old; t["change"] += (new - old); t["new"] += new
        return render_template("import.html", stage="audit", kind=kind, specs=importer.SPECS,
                               result=result, move=move, totals=tot, token=token, meta=meta,
                               n_new=len(result["new_customers"]))

    @app.route("/import/audit/<token>")
    @login_required
    def import_audit_download(token):
        import os, tempfile, re as _re
        if not _re.fullmatch(r"[0-9a-f]{16}", token or ""):
            flash("Invalid audit reference.", "warning"); return redirect(url_for("import_home"))
        path = os.path.join(tempfile.gettempdir(), f"collecta_audit_{token}.xlsx")
        if not os.path.exists(path):
            flash("That audit file is no longer available — re-run the import if you need it.", "warning")
            return redirect(url_for("import_home"))
        with open(path, "rb") as fh:
            data = fh.read()
        return Response(data, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f"attachment; filename=Collecta_import_audit.xlsx"})

    # ---------------- Legal sub-ledger & doubtful-debt provision ----------------
    @app.route("/legal")
    @login_required
    def legal_ledger():
        ll = svc.legal_ledger()
        export = request.args.get("export")
        if export in ("csv", "xlsx", "pdf"):
            headers = ["Cust Ref", "Customer", "Ccy", "Stage", "Gross Outstanding", "Overdue",
                       "Provision %", "Provision", "Net of Provision", "Legal Date"]
            data = [[r["cust"].cust_ref, r["cust"].name, r["currency"], (r["stage"] or ""),
                     r["total"], r["overdue"], r["pct"], r["provision"], r["net"],
                     (r["legal_date"].isoformat() if r["legal_date"] else "")] for r in ll["rows"]]
            for ccy in svc.CURRENCIES:
                t = ll["totals"][ccy]
                if t["n"]:
                    data.append([f"TOTAL {ccy}", "", ccy, "", t["gross"], t["overdue"], "", t["provision"], t["net"], ""])
            return report_download(export, "Legal Sub-ledger & Doubtful-debt Provision", headers, data, "legal_subledger")
        cands = svc.legal_candidates(min_days=int(request.args.get("min_days", 180)))
        return render_template("legal.html", ll=ll, cands=cands, stages=svc.LEGAL_STAGES,
                               default_pct=svc.legal_provision_default(),
                               min_days=int(request.args.get("min_days", 180)))

    def _percent(v):
        if v and not 0 <= float(v) <= 100:
            raise ValueError("percent")

    @app.route("/legal/transfer", methods=["POST"])
    @login_required
    @require_perm("legal_manage")
    def legal_transfer():
        cid = int(request.form["customer_id"])
        _percent(request.form.get("provision_pct"))
        svc.transfer_to_legal(cid, request.form.get("reason"), request.form.get("stage"),
                              parse_money(request.form.get("provision_pct")) if request.form.get("provision_pct") else None,
                              (current_user.full_name or current_user.username))
        flash("Account transferred to the legal sub-ledger.", "success")
        return redirect(safe_next(request.form.get("next") or url_for("legal_ledger")))

    @app.route("/legal/<int:cid>/update", methods=["POST"])
    @login_required
    @require_perm("legal_manage")
    def legal_update(cid):
        _percent(request.form.get("provision_pct"))
        svc.update_legal(cid, request.form.get("stage"),
                         parse_money(request.form.get("provision_pct")) if request.form.get("provision_pct") else None,
                         (current_user.full_name or current_user.username))
        flash("Legal case updated.", "success")
        return redirect(safe_next(request.form.get("next") or url_for("legal_ledger")))

    @app.route("/legal/<int:cid>/return", methods=["POST"])
    @login_required
    @require_perm("legal_manage")
    def legal_return(cid):
        svc.return_from_legal(cid, (current_user.full_name or current_user.username))
        flash("Account returned to active collections.", "success")
        return redirect(safe_next(request.form.get("next") or url_for("legal_ledger")))

    # ---------------- Integrated operating manual / help ----------------
    @app.route("/help")
    @login_required
    def help_center():
        import manual
        return render_template("help.html", manual=manual.MANUAL,
                               categories=manual.CATEGORIES, q=request.args.get("q", ""))

    # ---------------- Access Control (roles, permissions, subscription) ----------------
    @app.route("/admin/access", methods=["GET", "POST"])
    @login_required
    @require_perm("access_control")
    def access_control():
        import permissions as perms
        from models import db, RolePermission
        if request.method == "POST":
            old_plan = perms.get_plan()
            plan = request.form.get("plan")
            if plan and plan != old_plan:
                perms.set_plan(plan)
                audit("subscription_plan_changed", plan, f"{old_plan} -> {plan}")
            appr = request.form.getlist("approver_roles")
            perms.set_approver_roles(appr)
            changes = 0
            for role, _ in perms.ROLES:
                if role == "admin":
                    continue                      # super-admin always full
                for cap in perms.CAP_KEYS:
                    allowed = request.form.get(f"perm_{role}_{cap}") == "on"
                    rp = db.session.get(RolePermission, (role, cap))
                    cur = rp.allowed if rp else False
                    if cur != allowed:
                        perms.set_permission(role, cap, allowed)
                        changes += 1
            audit("access_control_updated", "matrix", f"{changes} change(s); approvers={','.join(appr)}")
            flash("Access control updated.", "success")
            return redirect(url_for("access_control"))
        return render_template("access_control.html", roles=perms.ROLES, caps=perms.CAPABILITIES,
                               matrix=perms.get_matrix(), plan=perms.get_plan(), plans=perms.PLANS,
                               plan_labels=perms.PLAN_LABELS, approver_roles=perms.get_approver_roles(),
                               cap_min_plan=perms.CAP_MIN_PLAN)

    # ---------------- Audit log ----------------
    @app.route("/admin/audit")
    @login_required
    @require_perm("audit_log")
    def audit_log_view():
        from models import AuditLog
        rows = AuditLog.query.order_by(AuditLog.id.desc()).limit(500).all()
        return render_template("audit_log.html", rows=rows)

    # ---------------- Pending approvals queue (foundation; used by Uploads 2 & 3) ----------------
    @app.route("/approvals")
    @login_required
    @require_perm("approvals")
    def approvals_queue():
        from models import Approval
        pending = Approval.query.filter_by(status="pending").order_by(Approval.id.desc()).all()
        history = Approval.query.filter(Approval.status != "pending").order_by(Approval.id.desc()).limit(50).all()
        details = {}
        for a in pending:
            try:
                details[a.id] = json.loads(a.payload) if a.payload else {}
            except Exception:
                details[a.id] = {}
        return render_template("approvals.html", pending=pending, history=history, details=details)

    @app.route("/approvals/<int:aid>/<decision>", methods=["POST"])
    @login_required
    @require_perm("approvals")
    def approval_decide(aid, decision):
        from models import db, Approval
        import permissions as perms
        ap = db.session.query(Approval).filter_by(id=aid).with_for_update().first() or abort(404)
        if not perms.can_approve(current_user):
            abort(403)
        if ap.status != "pending":
            flash("That request has already been decided.", "warning")
            return redirect(url_for("approvals_queue"))
        if ap.requester_id and current_user.id == ap.requester_id:
            flash("Separation of duties: you cannot approve your own request.", "danger")
            return redirect(url_for("approvals_queue"))
        if decision not in ("approve", "reject"):
            abort(400)
        # Parts over-limit release is restricted to Finance Manager or CFO (not MD).
        if ap.kind == "parts_over_limit" and perms.role_key(current_user) not in ("fm", "cfo", "admin"):
            flash("Parts over-limit release requires the Finance Manager or CFO.", "danger")
            return redirect(url_for("approvals_queue"))
        ap.status = "approved" if decision == "approve" else "rejected"
        ap.approver = (current_user.full_name or current_user.username)
        ap.decided_at = datetime.now()
        if ap.status == "approved":
            _apply_approval(ap)              # the decision and the ledger entries are saved together or not at all
        db.session.commit()
        audit("approval_" + ap.status, ap.kind, ap.summary or "")
        flash(f"Request {ap.status}.", "success")
        return redirect(url_for("approvals_queue"))

    def _pound_account(m):
        """The same machine in pounds: a machine account holds one currency only."""
        twin = MachineAccount.query.filter_by(customer_id=m.customer_id, currency="EGP", contract_ref=m.contract_ref,
                                              serial_no=m.serial_no, machine_model=m.machine_model).first()
        if not twin:
            twin = MachineAccount(code=svc.next_machine_code(m.customer), customer_id=m.customer_id, currency="EGP", contract_ref=m.contract_ref,
                                  serial_no=m.serial_no, machine_model=m.machine_model, sold_on=m.sold_on, notes=f"Converted from {m.code}")
            db.session.add(twin)
            db.session.flush()
        return twin

    def _apply_approval(ap):
        """Turn an approved reschedule/conversion into actual ledger entries."""
        from models import db, Instalment, Customer
        if not ap.payload:
            return
        p = json.loads(ap.payload)
        action = p.get("action")
        cust = db.session.get(Customer, p.get("customer_id"))
        if action in ("date_reschedule", "currency_conversion"):
            convert = action == "currency_conversion"
            rc.lock_customer(cust.id)
            open_rows = {r["id"]: r for r in svc.open_instalments(cust.id)}
            picked = [open_rows.get(iid) for iid in p.get("source_ids", [])]
            now = round(sum(r["net"] for r in picked if r), 2)
            asked = round(float(p.get("total_usd") if convert else p.get("total")), 2)
            if not picked or None in picked or now != asked:
                raise rc.ReceiptError(f"What is owed on these instalments has changed since the request (it was {asked:,.2f} and is now "
                                      f"{now:,.2f}), probably because of a receipt. Reject this request and raise a new one.")
            first = db.session.get(Instalment, picked[0]["id"])
            machine_id, invoice, kind = first.machine_id, first.trib_invoice, first.account_type or "MACHINE"
            orig_rates = p.get("orig_rates", {})
            for r in picked:                 # closed for what was still owed; what had been paid stays paid
                src = db.session.get(Instalment, r["id"])
                src.state = "converted" if convert else "rescheduled"
                src.closed_on, src.closed_amount = date.today(), Decimal(str(r["net"]))
                src.agreement_ref = p.get("agreement_ref") or src.agreement_ref
                if convert:
                    if src.orig_fx_rate is None:
                        src.orig_fx_rate = orig_rates.get(str(src.id)) or p.get("legacy_rate")
                    src.converted_rate = p.get("agreed_rate")
            if convert and machine_id:
                machine_id = _pound_account(db.session.get(MachineAccount, machine_id)).id
            for s in p.get("schedule", []):
                db.session.add(Instalment(
                    inst_id=svc.next_deal_inst_id(cust, "CV" if convert else "RS"), customer_id=cust.id,
                    currency="EGP" if convert else p.get("currency"), account_type=kind, machine_id=machine_id, trib_invoice=invoice,
                    original_amount=Decimal(str(s["amount"])), due_date=date.fromisoformat(s["due_date"]),
                    reference=p.get("agreement_ref"), agreement_ref=p.get("agreement_ref"), security=first.security,
                    origin="conversion" if convert else "reschedule", state="open", date_raised=date.today(),
                    description="USD→EGP currency conversion" if convert else "Rescheduled instalment"))
                db.session.flush()
        elif action == "parts_over_limit":
            # The sale already stands; approval is the management release/acknowledgement.
            pass

    import web
    web.register(app, audit=audit, require_perm=require_perm, safe_next=safe_next)
    return app


def _notify_approvers(kind, summary, requester_id=None):
    """Email users whose role may approve (used from Upload 2 onward). Silent if email off."""
    try:
        import emailer, permissions as perms
        from models import User
        if not emailer.email_configured():
            return
        roles = set(perms.get_approver_roles())
        for u in User.query.all():
            if perms.role_key(u) in roles and u.email and u.id != requester_id:
                emailer.send_email(u.email, f"Collecta — approval needed: {kind}",
                                   f"<p>A request needs your authorisation in Collecta:</p><p><b>{summary}</b></p>"
                                   f"<p>Please sign in and open <b>Approvals</b> to action it.</p>")
    except Exception:
        pass


app = create_app()

if __name__ == "__main__":
    app.run(port=int(os.environ.get("PORT", 5000)))
