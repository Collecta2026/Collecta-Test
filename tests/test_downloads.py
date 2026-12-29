"""Downloads: PDF, Excel and CSV carry Arabic names, odd characters and full amounts."""
import io
import os
import unittest
from base import *            # noqa: F401,F403
from base import Case, D, ago, db
import reportexport as rx

NAME = "شركة النيل التجريبية لتجارة الأجهزة الطبية والمستلزمات المعملية ش.م.م"
try:
    import arabic_reshaper, bidi            # noqa: F401,E401
    SHAPER = True
except ImportError:
    SHAPER = False


class Downloads(Case):
    def test_shaping_library_is_installed_on_the_server(self):
        if os.environ.get("CI"):
            self.assertTrue(SHAPER)

    @unittest.skipUnless(SHAPER, "needs arabic-reshaper and python-bidi (in requirements.txt)")
    def test_arabic_is_joined_and_right_to_left(self):
        s = rx._shape("شركة تجريبية")
        self.assertTrue(all(c == " " or "\uFB50" <= c <= "\uFEFF" for c in s), ascii(s))       # joined letter shapes
        self.assertEqual(ascii(s[0]), ascii("\uFE94"))                                          # the last letter comes first on the page
        self.assertEqual(len(s.split()[0]), len("تجريبية"))
        self.assertEqual(rx._shape("Statement — DEM001 شركة — EGP")[:9], "Statement")            # English line stays left to right
        self.assertIn("123", rx._shape("عيادة 123"))

    def test_odd_names_and_many_rows(self):
        head = ["Date", "Customer", "Days", "Debit", "Notes"]
        rows = [["2026-01-01", NAME, 5, D("25000"), "a < b & c"], ["", "Closing balance", None, -1234567.5, "=1+1"]] * 60
        self.assertEqual(rx.pdf_bytes(f"R&D <x> {NAME}", head, rows)[:5], b"%PDF-")
        self.assertEqual(rx.pdf_bytes("Wide", head * 4, [r * 4 for r in rows])[:5], b"%PDF-")
        self.assertEqual(rx.pdf_bytes("Empty", head, [])[:5], b"%PDF-")
        self.assertEqual([rx._text(v) for v in (D("25000"), -1234567.5, 1500, None, "x")], ["25,000.00", "-1,234,567.50", "1,500", "", "x"])
        from openpyxl import load_workbook
        ws = load_workbook(io.BytesIO(rx.xlsx_bytes("T", head, rows))).active
        self.assertEqual((ws["B5"].value, ws["D5"].value, ws["E6"].value, ws["E6"].data_type), (NAME, 25000, "=1+1", "s"))

    def test_from_the_screens(self):
        c = self.cust("T001")
        c.name = NAME + " & <b>"
        db.session.commit()
        self.inst(c, "A1", 100, ago(5))
        for url in (f"/customer/{c.id}/statement?ccy=EGP", "/aged/EGP?", "/overdue/EGP?"):
            self.assertEqual(self.c.get(f"{url}&export=pdf").data[:5], b"%PDF-", url)
            text = self.c.get(f"{url}&export=csv").data
            self.assertTrue(text.startswith(b"\xef\xbb\xbf"), url)
        self.assertIn(NAME, self.c.get("/aged/EGP?export=csv").data.decode("utf-8-sig"))


if __name__ == "__main__":
    unittest.main()
