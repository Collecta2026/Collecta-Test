# Collecta

Credit control and collections for companies that sell machines on instalments and parts on credit.
Flask + SQLAlchemy, Postgres (Neon) when online, SQLite on one computer. EGP and USD are never added together.

## What it does
- **Customers**, each with several machine accounts (model, serial number, contract, currency) and a parts account.
- **Receipts** as one record each, allocated oldest first, with reversal, money on account and printing.
- **Aged analysis, statements, credit limits, guarantees, legal sub-ledger** and sales/maintenance clearance.
- **Rescheduling and USD to EGP conversion** with a second person's approval.
- **Reminder letters, call scheduler, targets, commission and controller performance.**
- **Bulk import** and **Replace the entire ledger** from Excel, with checks, totals and undo.
- **TriB link**: receipts go to TriB for treasury approval, TriB invoices open here, balances are compared daily.
- Roles and permissions, audit log, Excel/CSV/PDF downloads. Help is inside the app.

## Online (Render and Neon)
1. In Neon, create a database and copy its connection string.
2. In Render, choose New > Blueprint and this repository. Paste the string as `DATABASE_URL`.
3. Open the address and complete the setup screen, which creates the administrator.

An existing database is brought up to date by itself at the first start. Nothing in it is removed.
Take a Neon backup branch first all the same.

| Setting | Meaning |
|---|---|
| `DATABASE_URL` | Postgres connection string. Without it a local SQLite file is used. |
| `SECRET_KEY` | Signs the sessions. If missing, one is made and kept in the database. |
| `TZ` | The day changes by this clock. Default `Africa/Cairo`. |
| `SMTP_*` | Mail server, if not set under Admin > Settings. |

The TriB address and key are entered in the app: Collections > TriB link. `python sync_trib.py` does one update
from a scheduler, if you want updates while nobody is using the site.

## On one computer
```
pip install -r requirements.txt
python run.py
```

## Tests
```
python -m unittest discover -s tests
```
They use made-up customers and a temporary database, or the one in `TEST_DATABASE_URL`. They never use `DATABASE_URL`.

## Files
| File | Content |
|---|---|
| `app.py`, `web.py` | Screens |
| `models.py`, `upgrade.py` | Tables, and bringing an older database up to date |
| `services.py`, `receipts.py` | Balances, ageing, commission; posting and reversing receipts |
| `fullledger.py`, `importer.py` | Replacing the ledger; bulk import |
| `trib.py`, `sync_trib.py` | The TriB link |
| `permissions.py`, `manual.py` | Roles; the help text |
| `backup.yml` | Optional nightly backup (see the note at its top) |
