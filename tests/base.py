"""Shared pieces of the tests. Every customer in here is made up."""
import os
import re
import sys
import tempfile
import unittest
from datetime import date, timedelta
from decimal import Decimal

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
# The tests empty the database, so they use only one that is named for them: never DATABASE_URL.
os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL") or "sqlite:///" + os.path.join(tempfile.mkdtemp(), "t.db").replace("\\", "/")
os.environ.pop("TRIB_API_KEY", None)
os.environ.pop("RENDER", None)

from flask import g                                                                     # noqa: E402
from app import app                                                                     # noqa: E402
import permissions as perms                                                             # noqa: E402
import receipts as rc                                                                   # noqa: E402
import services as svc                                                                  # noqa: E402
from models import (db, Collection, Customer, Instalment, MachineAccount, Receipt, Setting, User, set_setting)      # noqa: E402

app.config["TESTING"] = True
app.logger.disabled = True
# The tests hold one application context open; every request must still find out by itself who is signed in.
app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("_login_user", None) and None)
D = Decimal
TODAY = date.today()
PW = "made-up-pass-1"


def ago(n):
    return TODAY - timedelta(days=n)


class Case(unittest.TestCase):
    def setUp(self):
        self.ctx = app.app_context()
        self.ctx.push()
        db.session.remove()
        for t in reversed(db.metadata.sorted_tables):
            db.session.execute(t.delete())
        db.session.commit()
        perms.seed_matrix()
        for k, v in (("data_version", "2"), ("fx_rate", "50")):
            set_setting(k, v)
        for role in ("admin", "cfo", "fm", "md", "credit_control", "sales", "maintenance"):
            u = User(username=role, full_name=role.title(), role=role)
            u.password_hash = _HASH
            db.session.add(u)
        db.session.commit()
        app.extensions["login_tries"].clear()
        self.login("admin")

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    # ---- the browser ----
    def login(self, name):
        self.c = app.test_client()
        r = self.post("/login", username=name, password=PW)
        self.assertEqual(r.status_code, 200)

    def token(self):
        with self.c.session_transaction() as s:
            if "csrf" not in s:
                s["csrf"] = "t" * 64
            return s["csrf"]

    def get(self, url, code=200):
        r = self.c.get(url)
        self.assertEqual(r.status_code, code, url)
        return r.get_data(as_text=True)

    def post(self, page, follow=True, /, **data):
        data["_csrf"] = self.token()
        r = self.c.post(page, data=data, follow_redirects=follow, content_type="multipart/form-data")
        db.session.expire_all()
        return r

    def ok(self, r, *words):
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        for w in words:
            self.assertIn(w, html)
        return html

    # ---- made-up data ----
    def cust(self, ref="T001", ccy="EGP", **k):
        c = Customer(cust_ref=ref, name=k.pop("name", f"Demo Clinic {ref}"), currency=ccy, **k)
        db.session.add(c)
        db.session.commit()
        return c

    def machine(self, c, ccy="EGP", n=1, **k):
        m = MachineAccount(code=f"{c.cust_ref}-M{n:02d}", customer_id=c.id, currency=ccy, machine_model=f"Scanner {n}", serial_no=k.pop("serial", f"{c.cust_ref}-SN{n}"), **k)
        db.session.add(m)
        db.session.commit()
        return m

    def inst(self, c, iid, amount, due, ccy="EGP", kind="MACHINE", machine=None, raised=None, **k):
        i = Instalment(inst_id=iid, customer_id=c.id, currency=ccy, account_type=kind, original_amount=D(str(amount)), due_date=due, machine_id=machine.id if machine else None,
                       date_raised=raised or ago(500), state="open", origin=k.pop("origin", "original"), security=k.pop("security", "Cheque"), **k)
        db.session.add(i)
        db.session.commit()
        return i

    def net(self, iid, on=None):
        return next(D(str(r["net"])) for r in svc.instalment_rows(report_date=on) if r["inst_id"] == iid)

    def pay(self, cust, amount, on=None, ccy="EGP", kind="MACHINE", method="Bank Transfer", **k):
        """Through the two screens, as the credit controller does it."""
        data = dict(step="propose", cust_ref=cust.cust_ref, account_type=kind, currency=ccy, amount=str(amount), collected_on=str(on or TODAY), method=method, **k)
        html = self.ok(self.post("/collections", **data), "Confirm the split")
        for m in cust.machines if kind == "MACHINE" else []:
            if any(i.machine_id == m.id and i.currency == ccy and self.net(i.inst_id) > 0 for i in cust.instalments):
                self.assertIn(m.code, html)
        form = {n: v for n, v in re.findall(r'<input[^>]*name="([^"]+)"[^>]*value="([^"]*)"', html) if n != "_csrf"}
        return form

    def confirm(self, form, **change):
        self.post("/collections", **{**form, **{k: str(v) for k, v in change.items()}})
        return Receipt.query.filter_by(form_key=form["form_key"]).first()

    def check_books(self, on=None):
        """The same total worked out in six separate ways, for every currency."""
        on = on or TODAY
        for ccy in svc.CURRENCIES:
            debts = sum((D(i.original_amount) for i in Instalment.query.filter_by(currency=ccy) if not i.date_raised or i.date_raised <= on), D(0))
            closed = sum((D(i.closed_amount or 0) for i in Instalment.query.filter_by(currency=ccy) if i.closed_on and i.closed_on <= on), D(0))
            money = sum((D(r.amount) for r in Receipt.query.filter_by(currency=ccy) if r.received_on <= on and not (r.reversed_on and r.reversed_on <= on)), D(0))
            expected = debts - closed - money
            k = svc.dashboard_kpis(on)[ccy]
            aged = svc.aged_matrix(ccy, on)
            self.assertEqual(D(str(k["balance"])), expected, (ccy, on, "dashboard"))
            self.assertEqual(D(str(aged["balance"])), expected, (ccy, on, "aged"))
            self.assertEqual(sum((D(str(c["balance"])) for c in aged["customers"]), D(0)), expected)
            self.assertEqual(sum((D(str(b["balance"])) for b in svc.customer_balances(on) if b["currency"] == ccy), D(0)), expected, (ccy, on, "customers"))
            if on == TODAY:
                self.assertEqual(sum((D(str(svc.statement(c.id, ccy)["closing"])) for c in Customer.query.all()), D(0)), expected, (ccy, "statements"))
                machines = sum((D(str(a["total"])) for c in Customer.query.all() for a in svc.machine_rows(c.id) if a["currency"] == ccy), D(0))
                self.assertEqual(machines, D(str(k["total"])), (ccy, "machines"))
            import trib
            self.assertEqual(sum((D(r["balance"]) for r in trib.balance_rows(on) if r["currency"] == ccy), D(0)), expected, (ccy, on, "TriB"))


from werkzeug.security import generate_password_hash                                    # noqa: E402
_HASH = generate_password_hash(PW)
