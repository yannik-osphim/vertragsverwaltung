import unittest
from datetime import date

from sqlmodel import Session

from app import database, main
import test_booking_api


class InvoiceMonthsTests(unittest.TestCase):
    def setUp(self):
        fixture = test_booking_api.BookingApiTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.client = fixture.client
        self.execute = fixture.execute
        self.login = fixture.login
        self.login(1)
        with Session(fixture.engine) as session:
            stamp = main.now_iso()
            session.add(database.LicenseType(id=1, name="Software", datev_account="4401",
                                             created_at=stamp, updated_at=stamp))
            session.commit()
        self.form = dict(contract_id=1, license_type_id=1, annual_amount="1200,00",
                         quantity="1", start_date="2026-01-01", end_date="2026-04", billing_frequency="annual")

    def add_license(self, **fields):
        result = self.client.post("/licenses", data={**self.form, **fields})
        self.assertEqual(result.status_code, 303, result.text[:500])

    def lines(self, end=date(2028, 12, 31)):
        contract = dict(self.execute("SELECT * FROM contracts WHERE id = 1").fetchone())
        return main.license_billing_lines(contract, date(2026, 1, 1), end)

    def test_create_and_update_require_valid_month_end(self):
        for path in ("/licenses", "/contracts/1/licenses"):
            for value in ("2026-02-27", "2026-02-29", "2025-12", "2026-05-01"):
                with self.subTest(path=path, end=value):
                    self.assertEqual(self.client.post(path, data={**self.form, "end_date": value}).status_code, 400)
        self.add_license(end_date="2028-02")
        self.assertEqual(self.execute("SELECT end_date FROM licenses").fetchone()[0], "2028-02-29")
        path = "/contracts/1/licenses/1/update"
        for end, expected in (("2028-02-28", 400), ("2026-02-28", 303), ("", 303)):
            self.assertEqual(self.client.post(path, data={**self.form, "end_date": end}).status_code, expected)
        self.assertIsNone(self.execute("SELECT end_date FROM licenses").fetchone()[0])

    def test_calendar_months_quantity_leap_year_and_reservation(self):
        self.add_license(start_date="2027-12-19", end_date="2028-02", quantity="2,50")
        self.assertEqual(self.lines(date(2027, 11, 18)), [])
        line, = self.lines(date(2027, 11, 19))
        self.assertEqual((line["period_start"], line["period_end"]), (date(2027, 12, 19), date(2028, 2, 29)))
        self.assertEqual(line["amount_cents"], 75000)
        invoice_id = main.create_billing_invoice(1, date(2027, 1, 1), date(2028, 1, 1), True, False, False, False, 1)
        invoice = main.invoice_detail_context(invoice_id)["invoice"]
        self.assertEqual((invoice["total_cents"], invoice["period_end"]), (75000, "2028-02-29"))
        self.assertEqual(self.lines(), [])

    def test_month_end_start_no_duplicate_month_and_no_rounding_drift(self):
        self.add_license(start_date="2026-01-31", end_date="2026-12", billing_frequency="monthly",
                         annual_amount="10000")
        lines = self.lines()
        self.assertEqual(len(lines), 12)
        self.assertEqual(lines[0]["period_end"], date(2026, 1, 31))
        self.assertEqual(lines[1]["period_start"], date(2026, 2, 1))
        self.assertEqual(lines[1]["period_end"], date(2026, 2, 28))
        self.assertEqual(sum(row["amount_cents"] for row in lines), 1_000_000)
        self.assertEqual(lines[1]["billing_key"], "license:1:2026-02-28:2026-03-27")

    def test_strategy_renewal_and_truncated_final_period(self):
        self.add_license(start_date="2026-04-01", end_date="2027-07", billing_strategy="first_year_then_renewal",
                         first_year_billing_frequency="semiannual", renewal_billing_frequency="annual")
        self.assertEqual([line["amount_cents"] for line in self.lines()], [60000, 60000, 43200])
        self.execute("UPDATE contracts SET end_date = '2027-05-31' WHERE id = 1")
        self.assertEqual([line["amount_cents"] for line in self.lines()], [60000, 60000, 21600])

    def test_short_one_off_and_quarterly_periods(self):
        self.add_license(billing_frequency="once")
        self.assertEqual([line["amount_cents"] for line in self.lines()], [40000])
        self.execute("UPDATE licenses SET billing_frequency = 'quarterly'")
        self.assertEqual([line["amount_cents"] for line in self.lines()], [30000, 10000])

    def test_mid_month_renewal_uses_increased_price_once_per_month(self):
        self.add_license(start_date="2026-02-17", end_date="2027-03", billing_strategy="first_year_then_renewal",
                         first_year_billing_frequency="annual", renewal_billing_frequency="once")
        for renewal in ("once", "annual"):
            self.execute("UPDATE licenses SET renewal_billing_frequency = ?", (renewal,))
            first, second = self.lines()
            self.assertEqual(first["period_end"], date(2027, 1, 31))
            self.assertEqual(second["period_start"], date(2027, 2, 1))
            self.assertEqual([first["amount_cents"], second["amount_cents"]], [120000, 21600])

    def invoice(self):
        self.add_license(billing_frequency="quarterly")
        return main.create_billing_invoice(1, date(2026, 1, 1), date(2026, 4, 30), True, False, False, False, 1)

    def test_signed_discounts_comments_and_totals_survive_edit_and_migration(self):
        invoice_id = self.invoice()
        url = f"/invoices/{invoice_id}"
        self.execute("ALTER TABLE invoice_line_items DROP COLUMN comment")
        database.init_db()
        database.init_db()
        before = main.invoice_detail_context(invoice_id)
        self.assertEqual(before["invoice"]["total_cents"], 40000)
        self.assertIsNone(before["lines"][0]["comment"])
        data = {"line_item_ids": [2, 1], "line_discount_units": ["absolute", "percent"],
                "line_discount_values": ["5,00", "-10.5"], "line_comments": ["", "Grund: <script>x()</script>"]}
        self.assertEqual(self.client.post(url + "/line-discounts", data=data).status_code, 303)
        context = main.invoice_detail_context(invoice_id)
        invoice = context["invoice"]
        self.assertEqual([row["amount_cents"] for row in context["lines"]], [33150, 9500])
        self.assertEqual((invoice["discount_cents"], invoice["total_cents"], invoice["vat_cents"],
                          invoice["gross_total_cents"]), (-2650, 42650, 8104, 50754))
        self.assertEqual(context["lines"][0]["comment"], data["line_comments"][1])
        self.assertEqual(context["lines"][0]["description"], before["lines"][0]["description"])
        self.assertNotIn("<script>x()</script>", self.client.get(url).text)
        self.assertIn("Grund: &lt;script&gt;", self.client.get(url + "/positions/edit").text)
        del data["line_comments"]
        data.update(line_discount_values=["-12,50", "0"], line_subtotal_amounts=["100", "300"],
                    line_descriptions=["Position B", "Position A"], line_quantity_texts=["1", "1"])
        self.assertEqual(self.client.post(url + "/positions", data=data).status_code, 303)
        self.assertEqual(main.invoice_detail_context(invoice_id)["invoice"]["total_cents"], 41250)
        self.assertIn("Grund: &lt;script&gt;", self.client.get(url).text)
        data["line_comments"] = ["Neu", ""]
        self.assertEqual(self.client.post(url + "/positions", data=data).status_code, 303)
        database.init_db()
        context = main.invoice_detail_context(invoice_id)
        self.assertEqual([line["comment"] for line in context["lines"]], [None, "Neu"])
        self.assertEqual(context["invoice"]["discount_cents"], -1250)

    def test_invalid_second_row_does_not_save_first_row(self):
        url = f"/invoices/{self.invoice()}"
        for suffix in ("/positions", "/line-discounts"):
            for invalid in ("101", "NaN", "--20", "9e900", "-1000000000"):
                data = dict(line_item_ids=[1, 2], line_subtotal_amounts=["300", "100"],
                            line_comments=["Uncommitted", ""], line_discount_values=["-12", invalid],
                            line_discount_units=["absolute", "percent"])
                response = self.client.post(url + suffix, data=data)
                self.assertEqual(response.status_code, 400, invalid)
                self.assertIn("Uncommitted", response.text)
                line = self.execute("SELECT * FROM invoice_line_items WHERE id = 1").fetchone()
                self.assertEqual((line["comment"], line["amount_cents"]), (None, 30000))

    def test_finalized_comments_follow_invoice_permissions(self):
        url = f"/invoices/{self.invoice()}"
        self.execute("UPDATE invoices SET status = 'finalized'")
        self.execute("INSERT INTO permissions (id, key, label, description) VALUES (2, 'billing.create', 'Abrechnung', '')")
        self.execute("INSERT INTO role_permissions (role_id, permission_id) VALUES (3, 2)")
        data = dict(line_item_ids=[1, 2], line_comments=["Grund", ""])
        self.assertEqual(self.client.post(url + "/line-discounts", data=data).status_code, 303)
        self.login(3)
        for suffix in ("/positions", "/line-discounts"):
            self.assertEqual(self.client.post(url + suffix, data=data).status_code, 403)
        page = self.client.get(url)
        self.assertIn("Grund", page.text)
        self.assertNotIn('name="line_comments"', page.text)

    def test_signed_half_cent_and_ordinary_amount_validation(self):
        self.assertEqual(main.normalize_line_discount(5, "percent", "-10")["discount_cents"], -1)
        self.assertEqual(main.normalize_line_discount(100, "absolute", "-1.234,56")["discount_cents"], -123456)
        self.assertEqual(main.normalize_line_discount(100, "absolute", "120")["discount_cents"], 100)
        with self.assertRaises(ValueError):
            main.parse_amount_to_cents("-2")

    def test_adjustment_selectors_and_monthly_balance(self):
        invoice_id = self.invoice()
        url = f"/invoices/{invoice_id}"
        data = dict(line_item_ids=[2, 1], line_discount_units=["absolute", "percent"],
                    line_discount_kinds=["surcharge", "discount"], line_discount_values=["12,50", "10"])
        self.assertEqual(self.client.post(url + "/line-discounts", data=data).status_code, 303)
        context = main.invoice_detail_context(invoice_id)
        self.assertEqual([line["amount_cents"] for line in context["lines"]], [27000, 11250])
        self.assertEqual(context["invoice"]["total_cents"], 38250)
        self.assertIn("-17,50 EUR", self.client.get(url).text)
        self.assertEqual(main.analytics_data(2026)["analytics_charts"]["adjustments"]["discounts"], [0] * 12)
        data.update(line_subtotal_amounts=["100", "300"], line_quantity_texts=["1", "1"])
        self.assertEqual(self.client.post(url + "/positions", data=data).status_code, 303)
        self.assertEqual(main.invoice_detail_context(invoice_id)["invoice"]["total_cents"], 38250)
        data.update(datev_invoice_number="DATEV-01", datev_invoice_date="2026-07-12")
        self.assertEqual(self.client.post(url + "/finalize", data=data).status_code, 303)
        def july_adjustments():
            series = main.analytics_data(2026)["analytics_charts"]["adjustments"]
            self.assertTrue(all(len(values) == 12 and sum(values) == values[6] for values in series.values()))
            return {name: values[6] for name, values in series.items()}

        self.assertEqual(july_adjustments(), dict(discounts=-3000, surcharges=1250, balance=-1750))
        data["line_discount_values"][0] = "30"
        self.assertEqual(self.client.post(url + "/line-discounts", data=data).status_code, 303)
        self.assertEqual(july_adjustments(), dict(discounts=-3000, surcharges=3000, balance=0))
        self.execute("UPDATE invoice_line_items SET discount_cents = 0")
        self.execute("UPDATE invoices SET discount_cents = 1200")
        self.assertEqual(july_adjustments(), dict(discounts=-1200, surcharges=0, balance=-1200))

    def test_saved_surcharge_roundtrip_and_input_validation(self):
        invoice_id = self.invoice()
        path = f"/invoices/{invoice_id}/line-discounts"
        data = dict(line_item_ids=[1, 2], line_discount_units=["percent", "absolute"],
                    line_discount_values=["-10,5", ""])
        self.assertEqual(self.client.post(path, data=data).status_code, 303)
        rows = main.invoice_detail_context(invoice_id)["lines"]
        self.assertEqual(rows[0]["adjustment_kind"], "surcharge")
        self.assertEqual(rows[0]["adjustment_value"], "10,5")
        data["line_discount_kinds"] = [row["adjustment_kind"] for row in rows]
        data["line_discount_values"] = [row["adjustment_value"] for row in rows]
        self.assertEqual(self.client.post(path, data=data).status_code, 303)
        self.assertEqual(main.invoice_detail_context(invoice_id)["invoice"]["total_cents"], 43150)
        for kind, value in (("surcharge", "-10"), ("discount", "-1"), ("other", "10"), ("discount", "101")):
            data.update(line_discount_kinds=[kind, "discount"], line_discount_values=[value, "5"])
            self.assertEqual(self.client.post(path, data=data).status_code, 400)
        self.assertEqual(main.invoice_detail_context(invoice_id)["invoice"]["total_cents"], 43150)
        data.update(line_discount_kinds=["surcharge", "discount"], line_discount_values=["120", "0"])
        self.assertEqual(self.client.post(path, data=data).status_code, 303)
        self.assertEqual(main.invoice_detail_context(invoice_id)["invoice"]["total_cents"], 76000)
