"""Replacing the whole ledger, putting it back, and the smaller imports."""
import io
import re
from base import *            # noqa: F401,F403
from base import Case, app, db, svc, rc, D, TODAY, ago
import fullledger as fl
import importer
from models import Approval, CallNote, Collection, Customer, Guarantee, Instalment, LedgerFile, MachineAccount, Receipt, get_setting
from openpyxl import Workbook, load_workbook

C, M, I, H = "Customers", "Machines", "Instalments", "On account"


def book(**sheets):
    wb = Workbook(); wb.remove(wb.active)
    for name, cols in fl.SHEETS.items():
        ws = wb.create_sheet(name)
        keys = [c[0] for c in cols]
        ws.append([c[1] for c in cols])
        for row in sheets.get(name.replace(" ", "_"), []):
            ws.append([row.get(k) for k in keys])
    b = io.BytesIO(); wb.save(b)
    return b.getvalue()


GOOD = dict(
    Customers=[dict(ref="T001", name="عيادة تجريبية", name_en="Demo Clinic", currency="EGP", account_no=120301, tax_id="123-456-789", credit_limit=9000, owner="credit_control"),
               dict(ref="T002", name="Demo Hospital", currency="USD")],
    Machines=[dict(code="T001-M01", ref="T001", currency="EGP", model="CBCT", serial="S1"), dict(code="T001-M02", ref="T001", currency="USD", model="Laser", serial="S2")],
    Instalments=[dict(inst_id="A1", ref="T001", machine="T001-M01", amount=1000, paid=1000, paid_on=ago(200), due=ago(210), raised=ago(400)),
                 dict(inst_id="A2", ref="T001", machine="T001-M01", amount="1,000.50", paid=400.25, paid_on=ago(90), due=ago(100), raised=ago(400)),
                 dict(inst_id="A3", ref="T001", machine="t001-m02", amount=300, due=ago(-60)),
                 dict(inst_id="A4", ref="T002", type="PARTS", amount=75, due=ago(3), raised=ago(33))],
    On_account=[dict(ref="T001", amount=55.5, date=ago(20), reference="ADV")])


class Replace(Case):
    def old(self):
        a, z = self.cust("T001", phone="0100", credit_limit=5), self.cust("Z9")
        i = self.inst(a, "OLD1", 800, ago(20)); self.inst(z, "Z1", 60, ago(20)); self.inst(a, "A2", 10, ago(20), "USD")
        self.confirm(self.pay(a, 900, on=ago(4)))
        db.session.add(Guarantee(customer_id=a.id, instalment_id=Instalment.query.filter_by(inst_id="A2").one().id, instrument="PN", currency="USD", amount=D(10), status="held"))
        svc.add_note(a.id, "Admin", "keep me")
        db.session.commit()
        return a, z

    def upload(self, raw):
        return self.post("/ledger/upload", file=(io.BytesIO(raw), "ledger.xlsx")).get_data(as_text=True)

    def confirm_upload(self, word="REPLACE", **k):
        return self.post(f"/ledger/upload/{LedgerFile.query.filter_by(kind='upload').one().id}/confirm", word=word, **k)

    def snapshot(self):
        return {m.__tablename__: sorted([tuple(str(v) for v in r) for r in db.session.execute(m.__table__.select())]) for m in fl.TABLES}

    def test_replace_and_put_back(self):
        self.old()
        before = self.snapshot()
        html = self.upload(book(**GOOD))
        for w in ("2 customers", "2 machines", "4 instalments", "2,000.50", "1,400.25", "600.25", "1 customer(s) are in Collecta but not in the file"):
            self.assertIn(w, html)
        self.assertEqual(self.snapshot(), before)                       # looking changes nothing
        self.confirm_upload("yes")
        self.assertEqual(self.snapshot(), before)
        self.ok(self.confirm_upload(), "The ledger was replaced")
        k = svc.dashboard_kpis()
        self.assertEqual((k["EGP"]["total"], k["EGP"]["overdue"], k["EGP"]["credit"], k["USD"]["total"], k["USD"]["overdue"]), (600.25, 600.25, 55.5, 375.0, 75.0))
        self.check_books(); self.check_books(ago(95)); self.check_books(ago(205))
        self.assertEqual((self.net("A2", ago(95)), self.net("A2")), (D("1000.50"), D("600.25")))
        a = Customer.query.filter_by(cust_ref="T001").one()
        self.assertEqual((a.name, a.phone, a.account_no, float(a.credit_limit), a.owner_id is not None), ("عيادة تجريبية", "0100", "120301", 9000.0, True))
        self.assertEqual([n.text for n in CallNote.query.all()], ["keep me"])
        self.assertEqual(Guarantee.query.one().instalment_id, Instalment.query.filter_by(inst_id="A2").one().id)
        self.assertEqual(svc.collections_summary()["EGP"], dict(amount=0.0, count=0))          # money from before loading is not this system's cash
        self.assertEqual(svc.commission_report()["report"], {})
        self.assertIsNotNone(Customer.query.filter_by(cust_ref="Z9").first())
        self.assertTrue(all(r.trib_status is None for r in Receipt.query.all()))
        self.assertNotIn("COL-%d-00001" % ago(4).year, {r.number for r in Receipt.query.all() if r.received_on == ago(4)})
        # put it back: identical, row for row
        b = LedgerFile.query.filter_by(kind="backup").order_by(LedgerFile.id).first()
        self.post(f"/ledger/backup/{b.id}/undo", word="no")
        self.assertEqual(Instalment.query.count(), 4)
        self.ok(self.post(f"/ledger/backup/{b.id}/undo", word="restore"), "was put back")
        self.assertEqual(self.snapshot(), before)
        self.check_books()
        # and the next receipt still gets a new number
        n = {r.number for r in Receipt.query.all()}
        r = self.confirm(self.pay(Customer.query.filter_by(cust_ref="Z9").one(), 10))
        self.assertNotIn(r.number, n)

    def test_undo_refused_after_new_work(self):
        self.old(); self.upload(book(**GOOD)); self.confirm_upload()
        self.confirm(self.pay(Customer.query.filter_by(cust_ref="T001").one(), 10))
        b = LedgerFile.query.filter_by(kind="backup").one()
        self.ok(self.post(f"/ledger/backup/{b.id}/undo", word="RESTORE"), "would be lost")
        self.assertEqual(Instalment.query.count(), 4)

    def test_remove_missing(self):
        self.old(); self.upload(book(**GOOD)); self.confirm_upload(remove="1")
        self.assertEqual({c.cust_ref for c in Customer.query.all()}, {"T001", "T002"})

    def test_blocked(self):
        a, _ = self.old()
        self.upload(book(**GOOD))
        r = Receipt.query.one(); r.trib_status = "waiting"; db.session.commit()
        self.ok(self.confirm_upload(), "still being handled with TriB")
        r.trib_status = None
        db.session.add(Approval(kind="date_reschedule", status="pending", customer_id=a.id)); db.session.commit()
        self.ok(self.confirm_upload(), "waiting under Approvals")
        self.assertEqual(Instalment.query.count(), 3)

    def test_mistakes_are_found(self):
        base = GOOD["Instalments"][0]
        for change, word in ((dict(amount=-1), "positive number"), (dict(amount="abc"), "positive number"), (dict(paid=1000.01), "more than the instalment"), (dict(paid_on=None), "Last Payment Date is required"),
                             (dict(paid_on=ago(-2)), "in the future"), (dict(due=None), "Due Date is required"), (dict(due="soon"), "unreadable"), (dict(ref="X"), "not on the Customers sheet"),
                             (dict(machine="NOPE"), "not on the Machines sheet"), (dict(currency="USD"), "is in EGP"), (dict(type="PARTS"), "not linked to a machine"), (dict(type="CAR"), "MACHINE or PARTS"),
                             (dict(inst_id="A2"), "in the file twice"), (dict(raised=ago(-9)), "in the future"), (dict(ref="T002"), "belongs to T001")):
            html = self.upload(book(**{**GOOD, "Instalments": [{**base, **change}] + GOOD["Instalments"][1:]}))
            self.assertIn(word, html, change)
            self.assertEqual(LedgerFile.query.count(), 0)
        self.assertIn("twice", self.upload(book(**{**GOOD, "Customers": GOOD["Customers"] * 2})))
        self.assertIn("could not be read", self.upload(b"not a workbook"))
        self.assertIn("same name", self.upload(book(**{**GOOD, "Customers": [GOOD["Customers"][0], {**GOOD["Customers"][1], "name": "عيادة تجريبية"}]})))

    def test_failure_in_the_middle_changes_nothing(self):
        self.old(); before = self.snapshot(); self.upload(book(**GOOD))
        real = svc.dashboard_kpis
        svc.dashboard_kpis = lambda *a, **k: {c: dict(total=1, credit=0, overdue=0, balance=0, customers=0, customers_overdue=0, overdue_pct=0) for c in svc.CURRENCIES}
        try:
            self.ok(self.confirm_upload(), "Nothing was changed")
        finally:
            svc.dashboard_kpis = real
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(LedgerFile.query.filter_by(kind="backup").count(), 0)

    def test_download_and_send_back(self):
        """The downloaded ledger, sent back untouched, gives the same balances on every line."""
        self.old()
        c = self.cust("T003"); m = self.machine(c, "USD")
        a = self.inst(c, "U1", 100, ago(30), "USD", machine=m, orig_fx_rate=D("48"), trib_invoice="INV-5")
        self.confirm(self.pay(c, 40, ccy="USD", on=ago(1)))
        self.post(f"/convert/{c.id}", inst_ids=[a.id], agreed_rate="50.5", first_due=str(ago(-10)))
        self.login("cfo"); self.post(f"/approvals/{Approval.query.one().id}/approve"); self.login("admin")
        def state():
            return ({r["inst_id"]: (r["net"], r["machine_code"], r["currency"], r["account_type"], r["trib_invoice"]) for r in svc.instalment_rows() if r["net"]},
                    {(Customer.query.get(k[0]).cust_ref, *k[1:]): v for k, v in rc.credits().items()})
        before = state()
        raw = self.c.get("/ledger/export").data
        self.assertNotIn("to correct", self.upload(raw))
        self.confirm_upload()
        self.assertEqual(state(), before)
        self.check_books()
        wb = load_workbook(io.BytesIO(self.c.get("/ledger/template").data))
        self.assertEqual(wb.sheetnames, [C, M, I, H, "Instructions"])
        clean, errors, _w, _t = fl.check(fl.read(self.c.get("/ledger/template").data))
        self.assertEqual(errors, [])

    def test_big_ledger(self):
        import time
        cs = [dict(ref=f"B{n:04d}", name=f"Demo {n}", currency="EGP") for n in range(300)]
        ins = [dict(inst_id=f"I{n:05d}", ref=f"B{n % 300:04d}", amount=100 + n / 100, paid=50 if n % 3 else None, paid_on=ago(n % 300 + 1) if n % 3 else None, due=ago(n % 700 - 350)) for n in range(6000)]
        t = time.time(); self.upload(book(Customers=cs, Instalments=ins)); self.confirm_upload(); took = time.time() - t
        self.assertEqual(Instalment.query.count(), 6000)
        self.assertEqual(D(str(svc.dashboard_kpis()["EGP"]["total"])), sum(D(str(i["amount"])) - (i["paid"] or 0) for i in ins))
        self.assertLess(took, 60)
        t = time.time(); self.get("/"); self.get("/ledger"); self.assertLess(time.time() - t, 15)


class Import(Case):
    def send(self, kind, rows):
        import json as j
        wb = Workbook(); ws = wb.active; ws.append([c[1] for c in importer.SPECS[kind]["columns"]])
        for r in rows:
            ws.append([r.get(c[0]) for c in importer.SPECS[kind]["columns"]])
        b = io.BytesIO(); wb.save(b)
        html = self.post("/import/preview", kind=kind, file=(io.BytesIO(b.getvalue()), "x.xlsx")).get_data(as_text=True)
        import html as h
        acc = h.unescape(re.search(r"name=\"accepted_json\" value='([^']*)'", html).group(1))
        return html, acc

    def commit(self, kind, acc):
        return self.post("/import/commit", kind=kind, filename="x.xlsx", accepted_json=acc)

    def test_instalments(self):
        a = self.cust("T001")
        rows = [dict(cust_ref="T001", currency="USD", inst_id="N1", original_amount="50.50", due_date=str(ago(5)), account_type="PARTS"),
                dict(cust_ref="T001", inst_id="N2", original_amount=100, due_date=str(ago(5)), machine="T001-M07", machine_model="X", serial_no="S7"),
                dict(cust_ref="T001", inst_id="N2", original_amount=100, due_date=str(ago(5))), dict(cust_ref="T001", inst_id="N3", original_amount="nan", due_date=str(ago(5)))]
        html, acc = self.send("instalments", rows)
        self.assertEqual(Instalment.query.count(), 0)
        self.ok(self.commit("instalments", acc), "Import complete")
        self.assertEqual({(i.inst_id, i.currency, i.account_type, i.machine.code if i.machine else None) for i in Instalment.query.all()},
                         {("N1", "USD", "PARTS", None), ("N2", "EGP", "MACHINE", "T001-M07")})
        self.commit("instalments", acc)                                   # sent twice by mistake
        self.assertEqual(Instalment.query.count(), 2)
        self.check_books()

    def test_payments(self):
        a = self.cust("T001"); self.inst(a, "N1", 100, ago(50)); self.inst(a, "N2", 100, ago(20))
        k = dict(collected_on=str(ago(2)), method="bank transfer", txn_ref="TT9")
        html, acc = self.send("payments", [dict(inst_id="N1", amount=100, **k), dict(inst_id="N2", amount=30, **k), dict(inst_id="N2", amount=80, **k), dict(inst_id="NO", amount=1, **k),
                                           dict(inst_id="N2", amount=1, **{**k, "method": "Gold"}), dict(inst_id="N2", amount=1, **{**k, "collected_on": str(ago(-3))})])
        self.assertIn("Only 70.00 is owed", html)
        self.commit("payments", acc)
        r = Receipt.query.one()
        self.assertEqual((r.amount, len(r.lines), r.method, r.txn_ref), (130, 2, "Bank Transfer", "TT9"))
        self.commit("payments", acc.replace("100", "5000"))
        self.assertEqual(Receipt.query.count(), 1)
        self.check_books()


if __name__ == "__main__":
    import unittest
    unittest.main()
