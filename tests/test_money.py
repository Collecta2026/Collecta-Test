"""Receipts, balances, commission, and everything that changes what a customer owes."""
import json
import random
from base import *            # noqa: F401,F403
from base import Case, app, db, svc, rc, D, TODAY, ago
from models import Approval, CallTask, Collection, Customer, Instalment, MachineAccount, Receipt, Reminder, get_setting, set_setting


class Receipts(Case):
    def setUp(self):
        super().setUp()
        self.a = self.cust("T001")
        self.m1, self.m2 = self.machine(self.a), self.machine(self.a, n=2)
        self.inst(self.a, "A1", 1000, ago(100), machine=self.m1)
        self.inst(self.a, "A2", "500.25", ago(50), machine=self.m2)
        self.inst(self.a, "A3", 2000, ago(-20), machine=self.m1)

    def test_one_receipt_oldest_first_rest_on_account(self):
        r = self.confirm(self.pay(self.a, "4000.50", txn_ref="TT-1"))
        self.assertEqual((r.number, r.amount, len(r.lines)), (f"COL-{TODAY.year}-00001", D("4000.50"), 3))
        self.assertEqual([self.net(i) for i in ("A1", "A2", "A3")], [0, 0, 0])
        self.assertEqual(rc.credit_for(self.a.id, "MACHINE", "EGP"), D("500.25"))
        self.assertEqual(Receipt.query.count(), 1)
        self.check_books()
        self.get(f"/receipt/{r.id}")
        # later debt is paid from the money on account, without a new receipt
        self.inst(self.a, "A4", 300, ago(1), machine=self.m2)
        f = self.pay(self.a, "", apply_credit="1")
        self.post("/collections", **f)
        self.assertEqual(self.net("A4"), 0)
        self.assertEqual((Receipt.query.count(), rc.credit_for(self.a.id, "MACHINE", "EGP")), (1, D("200.25")))
        self.check_books()

    def test_chosen_machine_first_and_changed_split(self):
        f = self.pay(self.a, 600, machine_id=str(self.m2.id))
        i = {x.inst_id: f"alloc_{x.id}" for x in Instalment.query.all()}
        self.assertEqual((f[i["A2"]], f.get(i["A1"], "0.00")), ("500.25", "0.00"))
        r = self.confirm(f, **{i["A2"]: "100"})
        self.assertEqual((self.net("A1"), self.net("A2"), r.machine_id), (1000, D("400.25"), self.m2.id))
        self.assertEqual(rc.credit_for(self.a.id, "MACHINE", "EGP"), 500)
        self.check_books()

    def test_refused(self):
        f = self.pay(self.a, 600)
        i = {x.inst_id: f"alloc_{x.id}" for x in Instalment.query.all()}
        for bad in ({i["A1"]: "700"}, {i["A1"]: "-5"}, {i["A1"]: "nan"}, {"amount": "-3"}, {"amount": "abc"}, {"collected_on": str(ago(-1))}, {"currency": "EUR"},
                    {"method": "Gift"}, {"method": "Cheque"}, {"cust_ref": "NOBODY"}, {i["A1"]: "1000.01", "amount": "5000"}):
            self.confirm(f, **bad)
            self.assertEqual(Receipt.query.count(), 0, bad)
        self.assertEqual(self.net("A1"), 1000)

    def test_double_click_saves_once(self):
        f = self.pay(self.a, 100)
        self.confirm(f)
        self.confirm(f)
        self.assertEqual((Receipt.query.count(), self.net("A1")), (1, 900))

    def test_stale_page_cannot_overpay(self):
        f, g = self.pay(self.a, 1000), self.pay(self.a, 1000)
        self.confirm(f)
        self.assertIsNone(self.confirm(g))
        self.assertEqual(self.net("A1"), 0)
        self.check_books()

    def test_reverse_keeps_the_past_true(self):
        r = self.confirm(self.pay(self.a, 1200, on=ago(30)))
        self.assertEqual((self.net("A1"), self.net("A2")), (0, D("300.25")))
        for bad in (dict(date=str(ago(31)), reason="x"), dict(date=str(ago(-1)), reason="x"), dict(date=str(ago(3)), reason=" ")):
            self.post(f"/receipt/{r.id}/reverse", **bad)
            self.assertIsNone(db.session.get(Receipt, r.id).reversed_on)
        self.ok(self.post(f"/receipt/{r.id}/reverse", date=str(ago(3)), reason="Entered twice"), "Reversed from")
        self.assertEqual((self.net("A1"), self.net("A2")), (1000, D("500.25")))
        self.assertEqual((self.net("A1", ago(10)), self.net("A1", ago(40)), self.net("A1", ago(3))), (0, 1000, 1000))
        for d in (0, 3, 4, 10, 29, 30, 31, 200):
            self.check_books(ago(d))
        self.post(f"/receipt/{r.id}/reverse", date=str(TODAY), reason="again")
        self.assertEqual(db.session.get(Receipt, r.id).reversed_on, ago(3))
        st = svc.statement(self.a.id, "EGP")
        self.assertEqual(st["closing"], 3500.25)
        self.assertEqual(svc.statement(self.a.id, "EGP", ago(29), ago(4))["opening"], 2300.25)
        self.get(f"/customer/{self.a.id}/statement?from={ago(29)}")

    def test_cheque_number_is_used_once(self):
        k = dict(method="Cheque", cheque_number="777", cheque_bank="Demo Bank", cheque_due_date=str(ago(-10)))
        r = self.confirm(self.pay(self.a, 100, **k))
        self.assertIsNone(self.confirm(self.pay(self.a, 100, **k)))
        self.post(f"/receipt/{r.id}/reverse", date=str(TODAY), reason="Returned")
        self.assertIsNotNone(self.confirm(self.pay(self.a, 100, **k)))

    def test_currencies_never_mix(self):
        mu = self.machine(self.a, "USD", 3)
        self.inst(self.a, "U1", 80, ago(10), "USD", machine=mu)
        self.confirm(self.pay(self.a, 100, ccy="USD"))
        self.assertEqual((self.net("U1"), self.net("A1")), (0, 1000))
        self.assertEqual(rc.credit_for(self.a.id, "MACHINE", "USD"), 20)
        self.assertEqual({b["currency"]: b["balance"] for b in svc.customer_balances()}, {"EGP": 3500.25, "USD": -20.0})
        html = self.get(f"/customer/{self.a.id}")
        self.assertIn("3,500.25 EGP", html)
        self.check_books()

    def test_random_year(self):
        """A year of random receipts, reversals and conversions: every total agrees on every date tried."""
        rnd = random.Random(7)
        cs = [self.a] + [self.cust(f"R{n:03d}", rnd.choice(["EGP", "USD"])) for n in range(8)]
        for c in cs[1:]:
            for ccy in svc.CURRENCIES:
                m = self.machine(c, ccy, 1 if ccy == "EGP" else 2, serial=f"{c.cust_ref}{ccy}")
                for k in range(6):
                    self.inst(c, f"{c.cust_ref}-{ccy}{k}", rnd.randint(1, 90000) / 100, ago(rnd.randint(-200, 500)), ccy, rnd.choice(["MACHINE", "MACHINE", "PARTS"]), raised=ago(500))
        made = []
        for _ in range(140):
            c, ccy, kind, on = rnd.choice(cs), rnd.choice(svc.CURRENCIES), rnd.choice(svc.ACCOUNT_TYPES), ago(rnd.randint(0, 360))
            amt = D(rnd.randint(1, 60000)) / 100
            made.append(rc.post(c, kind, ccy, amt, "Cash", on, "Admin", rc.oldest_first(c.id, kind, ccy, amt)))
            if rnd.random() < .3:
                r = rnd.choice(made)
                if r.live:
                    try:
                        rc.reverse(r, max([r.received_on] + [x.applied_on for x in r.lines]) + (TODAY - r.received_on) * 0, "random", "Admin")
                    except rc.ReceiptError:
                        db.session.rollback()
        for d in (0, 1, 7, 45, 90, 180, 300, 400):
            self.check_books(ago(d))
        for r in Receipt.query.all():
            self.assertLessEqual(sum((x.amount for x in r.lines if not x.reversed_on), D(0)), r.amount)
        self.assertTrue(all(x["net"] >= 0 for x in svc.instalment_rows()))

    def test_commission_and_month_report(self):
        u = perms_user("credit_control")
        self.a.owner_id = u.id
        db.session.commit()
        self.post("/settings", section="commission", owner_share="60", comm_rate_61_90_days="2", comm_rate_91_180_days="4", comm_rate_31_60_days="1.5")
        rates = svc.get_commission_rates()
        r = self.confirm(self.pay(self.a, 1200, on=ago(5)))       # A1 was 95 days late, A2 45 days late
        rep = svc.commission_report()["report"]
        total = sum(cc["total_commission"] for p in rep.values() for cc in p.values())
        self.assertAlmostEqual(total, 1000 * rates["91-180 Days"] / 100 + 200 * rates["31-60 Days"] / 100, 6)
        own = svc.get_owner_share("91-180 Days") / 100
        self.assertAlmostEqual(rep["Credit_Control"]["EGP"]["owner"]["buckets"]["91-180 Days"]["commission"], 1000 * rates["91-180 Days"] / 100 * own, 6)
        self.post(f"/receipt/{r.id}/reverse", date=str(TODAY), reason="Mistake")
        rep = svc.commission_report()["report"]
        self.assertAlmostEqual(sum(cc["total_commission"] for p in rep.values() for cc in p.values()), 0, 6)
        self.assertAlmostEqual(sum(cc["total_commission"] for p in svc.commission_report(ago(5), ago(1))["report"].values() for cc in p.values()), total, 6)
        self.get("/reports/commission")
        self.get("/reports/collections")
        self.get("/reports/performance")


def perms_user(name):
    from models import User
    return User.query.filter_by(username=name).first()


class Deals(Case):
    def test_machine_deal(self):
        c = self.cust("T010")
        d = dict(cust_ref="T010", currency="USD", total="1000", count="3", down="100", first_due="2026-01-31", freq_days="30", contract_ref="CT-1", machine_model="CBCT", serial_no="S1",
                 sold_on="2026-01-10", orig_fx_rate="50.1234")
        self.ok(self.post("/machine/new", **d), "T010-M01")
        rows = Instalment.query.order_by(Instalment.id).all()
        self.assertEqual([(str(i.original_amount), str(i.due_date)) for i in rows],
                         [("100.00", "2026-01-10"), ("300.00", "2026-01-31"), ("300.00", "2026-02-28"), ("300.00", "2026-03-31")])
        self.assertEqual({(i.currency, i.machine.code, float(i.orig_fx_rate)) for i in rows}, {("USD", "T010-M01", 50.1234)})
        self.post("/machine/new", **d)                                   # the same serial number again
        for bad in (dict(count="0"), dict(total="-5"), dict(down="1000"), dict(contract_ref=""), dict(sold_on=str(ago(-3)))):
            self.post("/machine/new", **{**d, "serial_no": "S2", **bad})
        self.assertEqual((MachineAccount.query.count(), Instalment.query.count()), (1, 4))
        self.post("/machine/new", **{**d, "serial_no": "S2", "currency": "EGP", "total": "100", "down": "", "count": "7", "orig_fx_rate": ""})
        egp = [i.original_amount for i in Instalment.query.filter_by(currency="EGP")]
        self.assertEqual((sum(egp), egp[0], egp[-1]), (100, D("14.28"), D("14.32")))
        self.check_books()

    def test_parts_sale_and_limit(self):
        self.cust("T011", parts_credit_limit=100)
        self.post("/parts/new", cust_ref="T011", amount="90", terms="30", date_raised=str(ago(1)))
        i = Instalment.query.one()
        self.assertEqual((i.account_type, i.due_date), ("PARTS", ago(1) + timedelta(days=30)))
        self.assertEqual(Approval.query.count(), 0)
        self.post("/parts/new", cust_ref="T011", amount="1", currency="USD", terms="60")       # 1 USD counts as 50 EGP
        self.assertEqual(Approval.query.filter_by(kind="parts_over_limit").count(), 1)
        self.check_books()

    def test_reschedule(self):
        c = self.cust("T012")
        m = self.machine(c)
        a, b = self.inst(c, "A1", 1000, ago(90), machine=m), self.inst(c, "A2", 500, ago(60), machine=m)
        other = self.inst(c, "P1", 70, ago(5), kind="PARTS")
        self.confirm(self.pay(c, 250, on=ago(2)))
        url = f"/reschedule/{c.id}"
        form = dict(count="4", first_due=str(ago(-30)), freq_days="30", agreement_ref="RS-1")
        self.post(url, inst_ids=[a.id, other.id], **form)
        self.assertEqual(Approval.query.count(), 0)                       # two accounts at once
        self.post(url, inst_ids=[a.id, b.id], **form)
        self.post(url, inst_ids=[a.id], **form)
        ap = Approval.query.one()                                         # not twice for the same instalment
        self.post(f"/approvals/{ap.id}/approve")
        self.assertEqual(db.session.get(Approval, ap.id).status, "pending")     # not one's own request
        self.login("cfo")
        self.post(f"/approvals/{ap.id}/approve")
        self.assertEqual(db.session.get(Approval, ap.id).status, "approved")
        new = Instalment.query.filter_by(origin="reschedule").all()
        self.assertEqual((len(new), sum(i.original_amount for i in new), {i.machine_id for i in new}), (4, 1250, {m.id}))
        self.assertEqual((self.net("A1"), self.net("A2"), self.net("A1", ago(1))), (0, 0, 750))
        self.check_books(); self.check_books(ago(1)); self.check_books(ago(3))
        self.assertEqual(Receipt.query.count(), 1)
        self.post(f"/approvals/{ap.id}/approve")
        self.assertEqual(Instalment.query.filter_by(origin="reschedule").count(), 4)
        # the receipt behind it bounces: that debt opens again next to the new plan
        self.post(f"/receipt/{Receipt.query.one().id}/reverse", date=str(TODAY), reason="Bounced")
        self.assertEqual(self.net("A1"), 250)
        self.check_books()

    def test_approval_after_a_payment_is_refused(self):
        c = self.cust("T013")
        a = self.inst(c, "A1", 1000, ago(90))
        self.post(f"/reschedule/{c.id}", inst_ids=[a.id], count="2", first_due=str(ago(-30)))
        self.confirm(self.pay(c, 100))
        self.login("cfo")
        self.ok(self.post(f"/approvals/{Approval.query.one().id}/approve"), "has changed since the request")
        self.assertEqual((Approval.query.one().status, Instalment.query.count(), self.net("A1")), ("pending", 1, 900))
        self.post(f"/approvals/{Approval.query.one().id}/reject")
        self.assertEqual(Approval.query.one().status, "rejected")

    def test_conversion(self):
        c = self.cust("T014", "USD")
        m = self.machine(c, "USD")
        a = self.inst(c, "U1", 100, ago(30), "USD", machine=m, orig_fx_rate=D("48"))
        self.confirm(self.pay(c, 40, ccy="USD", on=ago(1)))
        self.get(f"/convert/{c.id}?agreed_rate=50.5")
        self.post(f"/convert/{c.id}", inst_ids=[a.id], agreed_rate="50.5", mode="convert_reschedule", count="3", first_due=str(ago(-10)), agreement_ref="FX-1")
        self.login("md")
        self.post(f"/approvals/{Approval.query.one().id}/approve")
        new = Instalment.query.filter_by(origin="conversion").all()
        self.assertEqual((sum(i.original_amount for i in new), {i.currency for i in new}), (D("3030.00"), {"EGP"}))
        self.assertEqual({i.machine.serial_no for i in new}, {m.serial_no})
        self.assertNotEqual(new[0].machine_id, m.id)
        self.assertEqual({b["currency"]: b["total"] for b in svc.customer_balances() if b["total"]}, {"EGP": 3030.0})
        row = svc.conversion_report_rows()[0]
        self.assertEqual((row["usd"], row["orig_egp"], row["new_egp"], row["fx_diff"]), (60.0, 2880.0, 3030.0, 150.0))
        self.check_books(); self.check_books(ago(1))
        self.get("/reports/conversions")
        self.assertIsNone(svc.compute_conversion([dict(inst_id="a", net=1, orig_fx_rate=None), dict(inst_id="b", net=1, orig_fx_rate=5)], 6)["fx_diff"])


class Chasing(Case):
    def test_letter_email_per_currency(self):
        import emailer
        c = self.cust("T020", email="x@example.com")
        self.inst(c, "E1", "1000.50", ago(40)); self.inst(c, "U1", 20, ago(100), "USD"); self.inst(c, "E2", 5, ago(-9))
        html = self.get(f"/reminder/{c.id}")
        for w in ("1,000.50 EGP", "20 USD", "1,005.50 EGP", "level 4 of 4"):
            self.assertIn(w, html)
        self.post(f"/reminder/{c.id}/log", level="4")
        self.assertEqual({(r.currency, float(r.amount_overdue)) for r in Reminder.query.all()}, {("EGP", 1000.5), ("USD", 20.0)})
        sent, old = [], emailer.send_email
        emailer.send_email = lambda to, subject, html, *a, **k: (sent.append((to, html)), (True, "Sent"))[1]
        try:
            self.post(f"/reminder/{c.id}/email", level="2")
        finally:
            emailer.send_email = old
        self.assertEqual(sent[0][0], "x@example.com")
        self.assertIn("1,000.50 EGP", sent[0][1])
        self.assertEqual(Reminder.query.count(), 4)

    def test_calls(self):
        c = self.cust("T021"); self.inst(c, "E1", 1000, ago(40)); self.inst(c, "U1", 20, ago(10), "USD")
        d = self.cust("T022", legal_status="legal"); self.inst(d, "L1", 9000, ago(400))
        self.post("/calls/generate", start=str(TODAY), days="5", capacity="10", cooldown="0")
        t = CallTask.query.one()                                    # nobody calls an account that is with the lawyers
        self.assertTrue(svc.is_working_day(t.scheduled_for))
        self.assertNotIn(t.scheduled_for.weekday(), (4, 5))
        html = self.get(f"/calls?day={t.scheduled_for}")
        self.assertIn("1,000 EGP", html); self.assertIn("20 USD", html)
        t.scheduled_for = ago(2); db.session.commit()
        self.assertIn("missed", self.get("/calls"))
        self.post(f"/calls/{t.id}/log", outcome="promise_to_pay", promise_amount="500", promise_date=str(ago(1)))
        self.assertEqual(svc._broken_promises(), {c.id})
        self.confirm(self.pay(c, 500, on=TODAY))
        self.assertEqual(svc.call_stats()["promises"], 1)
        self.assertIn("500 EGP", self.get("/reports/scorecard"))

    def test_legal(self):
        c = self.cust("T023"); self.inst(c, "E1", 1000, ago(300)); self.confirm(self.pay(c, 100))
        self.post("/legal/transfer", customer_id=c.id, stage="Referred to legal", provision_pct="50", reason="demo")
        t = svc.legal_ledger()["totals"]["EGP"]
        self.assertEqual((t["gross"], t["provision"], t["net"]), (900.0, 450.0, 450.0))
        self.assertEqual(svc.reminder_candidates(), [])
        self.post(f"/legal/{c.id}/update", stage="Referred to legal", provision_pct="250")
        self.assertEqual(svc.legal_ledger()["totals"]["EGP"]["provision"], 450.0)
        self.post(f"/legal/{c.id}/return")
        self.assertEqual(svc.legal_ledger()["rows"], [])


if __name__ == "__main__":
    import unittest
    unittest.main()
