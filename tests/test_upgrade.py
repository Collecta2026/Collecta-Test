"""A database made by version 1 is brought up to date without losing a pound."""
import os
from base import *            # noqa: F401,F403
from base import Case, app, db, svc, rc, D, TODAY, ago
from models import Collection, Instalment, Receipt, get_setting
from sqlalchemy import inspect, text
import upgrade


class Upgrade(Case):
    def build(self):
        db.session.remove()
        db.drop_all()
        lite = db.engine.dialect.name == "sqlite"
        sql = open(os.path.join(os.path.dirname(__file__), "old_schema.sql"), encoding="utf-8").read().split("\n", 1)[1]
        for s in filter(str.strip, sql.split(";\n")):
            db.session.execute(text(s.replace("SERIAL NOT NULL", "INTEGER NOT NULL").replace("BYTEA", "BLOB") if lite else s))
        run = lambda q, /, **k: db.session.execute(text(q), k)
        for i, ref, ccy in ((1, "T001", "EGP"), (2, "T002", "USD")):
            run("INSERT INTO customers (id,cust_ref,name,currency) VALUES (:i,:r,:n,:c)", i=i, r=ref, n=f"Demo {ref}", c=ccy)
        for i, iid, c, ccy, amt, due, state in ((1, "A1", 1, "EGP", 1000, ago(90), "open"), (2, "A2", 1, "EGP", 500, ago(20), None), (3, "U1", 2, "USD", 300, ago(50), "converted"), (4, "CV1", 2, "EGP", 13000, ago(-9), "open")):
            run("INSERT INTO instalments (id,inst_id,customer_id,currency,original_amount,due_date,state) VALUES (:i,:q,:c,:y,:a,:d,:s)", i=i, q=iid, c=c, y=ccy, a=amt, d=due, s=state)
        for i, inst, c, ccy, amt, ref, on in ((1, 1, 1, "EGP", 1000, "R1", ago(30)), (2, 2, 1, "EGP", 200, "R1", ago(30)), (3, 2, 1, "EGP", 50, "R2", ago(4)), (4, 3, 2, "USD", 40, "R3", ago(9))):
            run("INSERT INTO collections (id,instalment_id,customer_id,currency,amount,txn_ref,collected_on,method,received_by) VALUES (:i,:n,:c,:y,:a,:r,:d,'Cash','Mona')", i=i, n=inst, c=c, y=ccy, a=amt, r=ref, d=on)
        run("INSERT INTO account_credits (customer_id,account_type,currency,balance) VALUES (1,'MACHINE','EGP',75.50)")
        db.session.commit()

    def test_upgrade(self):
        try:
            self.build()
            upgrade.run()
            once = [(r.number, str(r.amount), len(r.lines), r.origin) for r in Receipt.query.order_by(Receipt.id)]
            upgrade.run()
            self.assertEqual([(r.number, str(r.amount), len(r.lines), r.origin) for r in Receipt.query.order_by(Receipt.id)], once)
            self.assertEqual(sorted((a, n, o) for _x, a, n, o in once), [("1200.00", 2, "collecta"), ("40.00", 1, "collecta"), ("50.00", 1, "collecta"), ("75.50", 0, "credit")])
            self.assertEqual([self.net(i) for i in ("A1", "A2", "U1", "CV1")], [0, 250, 0, 13000])
            self.assertEqual(rc.credit_for(1, "MACHINE", "EGP"), D("75.50"))
            self.check_books()
            self.assertEqual(Collection.query.filter(Collection.receipt_id.is_(None)).count(), 0)
            for t in db.metadata.sorted_tables:                         # every column of this version is there
                self.assertEqual({c.name for c in t.columns} - {c["name"] for c in inspect(db.engine).get_columns(t.name)}, set())
        finally:
            db.session.remove()
            db.drop_all()
            db.create_all()


if __name__ == "__main__":
    import unittest
    unittest.main()
