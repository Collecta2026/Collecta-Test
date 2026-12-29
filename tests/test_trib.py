"""The TriB link, with a stand-in for TriB. (The two real systems are also run against each other before a release.)"""
from base import *            # noqa: F401,F403
from base import Case, app, db, svc, rc, D, TODAY, ago
import trib
from models import Customer, Instalment, MachineAccount, Receipt, TribEvent, get_setting, set_setting

HELLO = dict(ok=True, company="Demo Trading", base_currency="EGP", start_date=str(ago(60)))


class Stub:
    """Answers like TriB and remembers what it was asked."""

    def __init__(self):
        self.calls, self.events, self.receipts, self.fail = [], [], {}, {}

    def __call__(self, method, path, body=None, **k):
        self.calls.append((method, path, body))
        if path in self.fail:
            raise self.fail[path]
        if path == "ping":
            return HELLO
        if path in ("customers", "sub-accounts", "events/ack"):
            if path == "events/ack":
                self.events = [e for e in self.events if e["id"] not in body["ids"]]
            return {}
        if path == "receipts":
            self.receipts[body["external_id"]] = body
            return dict(status="waiting")
        if path == "events":
            return dict(events=self.events[:200], more=len(self.events) > 200)
        if path == "balances":
            return dict(rows=len(body["balances"]), differences=0, totals={"EGP": dict(expected="0", collecta="0", difference="0")})
        n = path.split("/")[1]
        if n not in self.receipts:
            raise trib.TribError("Unknown receipt", 404, "not_found")
        return dict(status="reversal")

    def news(self, kind, **d):
        self.events.append(dict(id=1000 + len(self.calls) + len(self.events) + TribEvent.query.count(), kind=kind, data=d))


class Link(Case):
    def setUp(self):
        super().setUp()
        self.real, self.t = trib.call, Stub()
        trib.call = self.t
        self.post("/trib/settings", url="https://trib.example.com/", key="made-up-key")
        self.a = self.cust("T001")

    def tearDown(self):
        trib.call = self.real
        super().tearDown()

    def who(self, code="T001"):
        return dict(code=code, name_en="Demo", name_ar="", tax_id="", currency="EGP")

    def invoice(self, number, total, on=None, **k):
        return dict(number=number, date=str(on or TODAY), due_date=str(ago(-30)), customer=self.who(k.pop("code", "T001")), currency=k.pop("currency", "EGP"), total=str(total), vat="0",
                    reference=k.pop("reference", ""), serials=k.pop("serials", []), lines=[dict(description="CBCT", qty="1", net=str(total), vat="0", serials=[])], **k)

    def test_settings(self):
        self.assertTrue(trib.is_on())
        self.assertEqual((get_setting("trib_url"), str(trib.start_date())), ("https://trib.example.com", str(ago(60))))
        self.assertNotIn("made-up-key", self.get("/trib"))
        for bad in ("http://trib.example.com", "ftp://x", "https://user:pw@x", "nonsense", ""):
            self.post("/trib/settings", url=bad, key="k")
            self.assertEqual(get_setting("trib_url"), "https://trib.example.com")
        self.login("credit_control")
        self.assertEqual(self.post("/trib/settings", action="off").status_code, 403)
        self.login("admin")
        self.post("/trib/settings", action="off")
        self.assertFalse(trib.is_on())
        self.assertIsNone(self.confirm(self.pay(self.a, 5)).trib_status)

    def test_receipt_is_sent_and_reversed(self):
        self.inst(self.a, "A1", 100, ago(5))
        r = self.confirm(self.pay(self.a, "80.10", method="Cheque", cheque_number="7", cheque_due_date=str(ago(-9))))
        self.assertEqual(r.trib_status, "queued")
        self.ok(self.post("/trib/sync"), "Up to date with TriB")
        sent = self.t.receipts[r.number]
        self.assertEqual((sent["amount"], sent["method"], sent["cheque_number"], sent["cheque_due_date"], sent["customer_code"]), ("80.10", "cheque", "7", str(ago(-9)), "T001"))
        self.assertEqual(db.session.get(Receipt, r.id).trib_status, "waiting")
        n = len(self.t.receipts); trib.sync(); self.assertEqual(sum(1 for c in self.t.calls if c[1] == "receipts"), n)     # sent once
        self.post(f"/receipt/{r.id}/reverse", date=str(TODAY), reason="Wrong")
        trib.sync()
        self.assertEqual(db.session.get(Receipt, r.id).trib_status, "reversal")
        old = self.confirm(self.pay(self.a, 5, on=ago(61)))
        self.assertIsNone(old.trib_status)

    def test_refused_receipt_stays_and_the_rest_go(self):
        r = self.confirm(self.pay(self.a, 10))
        self.t.fail["receipts"] = trib.TribError("Unknown customer.", 422, "unknown_customer")
        out = trib.sync()
        r = db.session.get(Receipt, r.id)
        self.assertEqual((out["problems"], r.trib_status, r.trib_message), (1, "error", "Unknown customer."))
        self.assertIn("Unknown customer.", self.get("/trib"))
        self.t.fail["receipts"] = trib.TribError("down", 503)
        self.assertRaises(trib.TribError, trib.sync)
        del self.t.fail["receipts"]
        trib.sync()
        self.assertEqual(db.session.get(Receipt, r.id).trib_status, "waiting")
        self.assertEqual(get_setting("trib_lock") or "", "")

    def test_machine_invoice_becomes_a_plan(self):
        self.t.news("invoice.posted", **self.invoice("INV-1", "1000.00", serials=["S9"]))
        trib.sync()
        i = Instalment.query.one()
        self.assertEqual((i.trib_invoice, i.machine.serial_no, TribEvent.query.one().attention), ("INV-1", "S9", True))
        self.assertIn("Set the plan", self.get("/trib"))
        self.get(f"/invoice-plan/{i.id}")
        self.post(f"/invoice-plan/{i.id}", down="2000", count="3", first_due=str(ago(-30)))
        self.assertEqual(Instalment.query.count(), 1)
        self.post(f"/invoice-plan/{i.id}", down="100", count="7", first_due=str(ago(-30)), contract_ref="CT-9")
        rows = Instalment.query.order_by(Instalment.id).all()
        self.assertEqual((len(rows), sum(x.original_amount for x in rows), {x.trib_invoice for x in rows}, rows[0].original_amount), (8, 1000, {"INV-1"}, 100))
        self.assertFalse(TribEvent.query.one().attention)
        self.confirm(self.pay(self.a, 250))
        self.t.news("invoice.voided", **self.invoice("INV-1", "1000.00"), void_date=str(TODAY))
        trib.sync()
        self.assertEqual((svc.dashboard_kpis()["EGP"]["total"], rc.credit_for(self.a.id, "MACHINE", "EGP")), (0, 250))
        self.check_books()

    def test_deal_booked_here_first_is_not_doubled(self):
        self.post("/machine/new", cust_ref="T001", currency="EGP", total="900", count="3", contract_ref="CT-1", first_due=str(ago(-30)), sold_on=str(ago(2)))
        self.t.news("invoice.posted", **self.invoice("INV-2", "900.00", reference="CT-1"))
        self.t.news("invoice.posted", **self.invoice("INV-3", "55.00"))
        trib.sync()
        self.assertEqual({i.trib_invoice for i in Instalment.query.filter_by(origin="machine")}, {"INV-2"})
        self.assertEqual(svc.dashboard_kpis()["EGP"]["total"], 955)

    def test_same_news_twice_and_bad_news(self):
        d = dict(number="PAY-1", date=str(TODAY), customer_code="T001", currency="EGP", amount="40.00", method="cash", reference="", cheque_number="")
        self.t.events = [dict(id=5, kind="payment.posted", data=d), dict(id=6, kind="payment.posted", data=dict(d, amount="oops", number="PAY-2")), dict(id=7, kind="something.new", data={}),
                         dict(id=8, kind="refund.posted", data=dict(d, number="REF-1", amount="15.00"))]
        again = list(self.t.events)
        trib.sync()
        self.t.events = again
        trib.sync()
        self.assertEqual(TribEvent.query.count(), 4)
        self.assertEqual({e.id for e in TribEvent.query.filter_by(attention=True)}, {6, 7})
        self.assertEqual(rc.credit_for(self.a.id, "MACHINE", "EGP"), 25)
        self.assertEqual({r.number: str(r.amount) for r in Receipt.query.all()}, {f"COL-{TODAY.year}-00001": "40.00", f"COL-{TODAY.year}-00002": "-15.00"})
        self.check_books()
        self.get(f"/receipt/{Receipt.query.filter(Receipt.amount < 0).one().id}")
        self.ok(self.post("/trib/event/6/done"))
        self.assertEqual(TribEvent.query.filter_by(attention=True).count(), 1)
        r = Receipt.query.filter(Receipt.amount > 0).one()                       # recorded in TriB: cancelled there, not here
        self.post(f"/receipt/{r.id}/reverse", date=str(TODAY), reason="x")
        self.assertIsNone(db.session.get(Receipt, r.id).reversed_on)

    def test_only_one_update_at_a_time(self):
        self.assertTrue(trib._lock())
        self.assertRaises(trib.TribError, trib.sync)
        set_setting("trib_lock", "2020-01-01T00:00:00")          # left behind by a server that stopped
        trib.sync()

    def test_month_end_until_signed_off(self):
        trib.sync()
        month_end = TODAY.replace(day=1) - timedelta(days=1)
        sent = lambda: [c[2]["as_of"] for c in self.t.calls if c[1] == "balances"]
        self.assertIn(str(month_end), sent())
        self.t.fail["balances"] = trib.TribError("Signed off.", 409, "signed_off")
        trib.sync(); n = len(sent()); trib.sync()
        self.assertEqual(sent()[n:].count(str(month_end)), 0)


if __name__ == "__main__":
    import unittest
    unittest.main()
