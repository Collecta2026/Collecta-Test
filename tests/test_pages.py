"""Every page, every role, every download."""
from base import *            # noqa: F401,F403
from base import Case, app, db, svc, perms, D, TODAY, ago
from models import Approval, Guarantee, LedgerFile, TribEvent, get_setting


class Pages(Case):
    def fill(self):
        a, b = self.cust("T001", phone="+20 100", email="a@example.com", credit_limit=1000, name="عيادة تجريبية"), self.cust("T002", "USD")
        m, m2 = self.machine(a), self.machine(a, "USD", 2)
        self.inst(a, "A1", 10000, ago(200), machine=m, security="Unsecured")
        self.inst(a, "A2", "1500.75", ago(10), machine=m)
        self.inst(a, "A3", 700, ago(-40), "USD", machine=m2)
        self.inst(b, "B1", 400, ago(400), "USD")
        self.inst(b, "P1", 90, ago(5), "USD", "PARTS")
        r = self.confirm(self.pay(a, 2000))
        self.confirm(self.pay(b, 500, ccy="USD", kind="PARTS", method="Cheque", cheque_number="99", cheque_due_date=str(ago(-5))))
        svc.generate_call_plan(TODAY, 5, 25, 0)
        db.session.add(Guarantee(customer_id=a.id, instrument="CHEQUE", currency="EGP", amount=D(500), status="held", due_date=ago(-3)))
        i = self.inst(a, "INV-9", 5000, ago(-30), origin="trib", trib_invoice="INV-9")
        db.session.add(TribEvent(id=1, kind="invoice.posted", data="{}", result="Invoice INV-9 added", attention=True))
        db.session.commit()
        return a, b, m, r, i

    def test_every_page_for_every_role(self):
        a, _b, m, r, i = self.fill()
        ids = dict(cid=a.id, mid=m.id, rid=r.id, iid=i.id, ccy="EGP", kind="instalments")
        urls = {}
        for rule in app.url_map.iter_rules():
            if "GET" not in rule.methods or rule.endpoint in ("static", "logout", "setup", "login") or not set(rule.arguments) <= set(ids):
                continue
            with app.test_request_context():
                from flask import url_for
                urls.setdefault(rule.endpoint, url_for(rule.endpoint, **{k: ids[k] for k in rule.arguments}))
        self.assertGreater(len(urls), 45)
        for role in ("admin", "cfo", "fm", "md", "credit_control", "sales", "maintenance"):
            self.login(role)
            for ep, url in urls.items():
                cap = perms.ENDPOINT_CAP.get(ep)
                user = perms_user(role)
                want = (200, 302) if not cap or perms.has_perm(user, cap) else (403,)
                code = self.c.get(url).status_code
                if ep in ("clearance_override", "brand_org_logo", "health", "healthz"):
                    continue
                self.assertIn(code, want + ((404,) if ep == "import_audit_download" else ()), (role, ep, url))

    def test_every_download(self):
        a, *_ = self.fill()
        for path in ("/ledger", "/aged/EGP", "/aged/USD", "/receipts", "/machines", f"/customer/{a.id}/statement", "/credit-limits", "/legal"):
            for f in ("csv", "xlsx", "pdf"):
                r = self.c.get(f"{path}?export={f}")
                self.assertEqual(r.status_code, 200, (path, f))
                start = {"xlsx": b"PK", "pdf": b"%PDF"}.get(f)
                if start:
                    self.assertTrue(r.data.startswith(start), (path, f))
                self.assertNotIn(b"<!doctype", r.data[:40].lower())
        self.login("sales")
        self.assertEqual(self.c.get("/customers?export=csv").status_code, 403)


def perms_user(role):
    from models import User
    return User.query.filter_by(username=role).first()


if __name__ == "__main__":
    import unittest
    unittest.main()
