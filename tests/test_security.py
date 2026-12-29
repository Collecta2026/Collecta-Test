from base import *            # noqa: F401,F403
from base import Case, app, db, svc, PW, ago
from models import AuditLog, Customer, Setting, User, get_setting, set_setting


class Security(Case):
    def test_forms_need_the_session_secret(self):
        self.c.post("/customer/new", data=dict(name="X", currency="EGP"))
        self.c.post("/customer/new", data=dict(name="X", currency="EGP", _csrf="0" * 64))
        self.assertEqual(Customer.query.count(), 0)
        self.post("/customer/new", name="X", currency="EGP")
        self.assertEqual(Customer.query.count(), 1)

    def test_after_login_only_this_site(self):
        for bad in ("https://evil.example/x", "//evil.example", "/\\evil.example", "javascript:alert(1)"):
            self.c = app.test_client()
            r = self.post(f"/login?next={bad}", False, username="admin", password=PW)
            self.assertNotIn("evil", r.headers["Location"].replace("/\\", "//").split("//", 2)[-1] if "//" in r.headers["Location"] else r.headers["Location"], bad)
        self.c = app.test_client()
        self.assertTrue(self.post("/login?next=/ledger", False, username="admin", password=PW).headers["Location"].endswith("/ledger"))

    def test_password_guessing_is_slowed(self):
        self.c = app.test_client()
        for _ in range(5):
            self.post("/login", username="fm", password="wrong")
        self.assertEqual(self.post("/login", username="fm", password=PW).status_code, 429)

    def test_limits_need_the_right(self):
        c = self.cust("T001", credit_limit=100)
        self.login("sales")
        self.assertEqual(self.post(f"/customer/{c.id}", name="Hacked", credit_limit="999999").status_code, 403)
        import permissions as perms
        self.login("credit_control")
        can = perms.has_perm(User.query.filter_by(username="credit_control").first(), "credit_limits")
        self.post(f"/customer/{c.id}", name="New name", credit_limit="500", phone="1")
        c = Customer.query.one()
        self.assertEqual((c.name, float(c.credit_limit)), ("New name", 500.0 if can else 100.0))

    def test_users(self):
        import permissions as perms
        from models import RolePermission
        RolePermission.query.filter_by(role="fm", capability="users_admin").update(dict(allowed=True)); db.session.commit()
        adm = User.query.filter_by(username="admin").one().id
        self.login("fm")
        self.post("/users/new", username="boss", password="long-enough-1", role="admin")
        self.assertIsNone(User.query.filter_by(username="boss").first())
        for url, data in ((f"/users/{adm}/reset", dict(password="long-enough-1")), (f"/users/{adm}/delete", {}), (f"/users/{adm}/update", dict(role="sales"))):
            self.assertEqual(self.post(url, **data).status_code, 403)
        self.post("/users/new", username="short", password="1234567", role="sales")
        self.assertIsNone(User.query.filter_by(username="short").first())
        self.login("admin")
        u = User.query.filter_by(username="credit_control").one()
        c = self.cust("T001", owner_id=u.id); set_setting("default_owner_EGP", str(u.id))
        self.post(f"/users/{u.id}/delete")
        self.assertEqual((User.query.filter_by(username="credit_control").count(), Customer.query.one().owner_id, get_setting("default_owner_EGP") or ""), (0, None, ""))

    def test_settings(self):
        self.post("/settings", section="email", smtp_host="mail.example.com", smtp_user="u", smtp_pass="s3cret", smtp_tls="1")
        self.post("/settings", section="email", smtp_host="mail.example.com", smtp_user="u", smtp_pass="")
        self.assertEqual((get_setting("smtp_pass"), get_setting("smtp_tls")), ("s3cret", "0"))
        self.assertNotIn("s3cret", self.get("/settings"))
        for bad in ("abc", "0", "-1", "nan", ""):
            self.post("/settings", section="fx", fx_rate=bad, clearance_overdue_days="190")
            self.assertEqual(float(get_setting("fx_rate")), 50)
        self.post("/settings", section="fx", fx_rate="51.25", clearance_overdue_days="120")
        self.assertEqual(svc.get_fx(), 51.25)
        self.post("/settings", section="strategy", call_capacity="9", call_cooldown="1", weekend="fri", call_strategy=svc.get_strategy())
        self.assertEqual(get_setting("weekend"), "fri")

    def test_bad_values_are_messages(self):
        self.cust("T001")
        for url, d in (("/instalment/new", dict(inst_id="X", cust_ref="T001", original_amount="1e999")), ("/instalment/new", dict(inst_id="X", cust_ref="T001", original_amount="5", machine_id="zz")),
                       ("/machine/new", dict(cust_ref="T001", total="10", count="many", contract_ref="c")), ("/parts/new", dict(cust_ref="T001", amount="inf"))):
            r = self.post(url, **d)
            self.assertIn(r.status_code, (200,), (url, d))
        self.assertEqual(svc.instalment_rows(), [])
        self.assertIn(self.c.get("/reports?run=1&min_amount=abc", follow_redirects=True).status_code, (200,))

    def test_text_is_never_run(self):
        c = self.cust("T001", name="<script>alert(1)</script>"); self.inst(c, "A1", 5, ago(3))
        for url in ("/customers", f"/customer/{c.id}", "/ledger", "/collections", f"/reminder/{c.id}", "/aged/EGP", "/"):
            self.assertNotIn("<script>alert(1)", self.get(url), url)


if __name__ == "__main__":
    import unittest
    unittest.main()
