import unittest
from datetime import date, timedelta

from app import main, database
import test_booking_api
from test_compact_tables import prepare_all_tables_fixture


class WorkspaceUiTests(unittest.TestCase):
    def setUp(self):
        fixture = test_booking_api.BookingApiTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        prepare_all_tables_fixture(fixture)
        self.client, self.execute, self.login = fixture.client, fixture.execute, fixture.login
        self.login(1)

    def test_column_preferences_are_scoped_validated_and_resettable(self):
        path = "/preferences/tables/licenses-123"
        headers = {"X-Table-View": "1", "Content-Type": "application/json"}
        self.assertEqual(self.client.put(path, json=[1]).status_code, 400)
        for bad in ([-1], [64], list(range(65))):
            self.assertEqual(self.client.put(path, headers=headers, json=bad).status_code, 400)
        self.assertEqual(self.client.put(path, headers=headers, json=[3, 1, 3]).status_code, 200)
        saved = self.client.get("/licenses").context["user"]["table_preferences"]
        self.assertEqual(saved, {"licenses-123": [1, 3]})
        self.login(2)
        self.assertEqual(self.client.get("/").context["user"]["table_preferences"], {})
        self.login(1)
        self.assertEqual(self.client.put(path, headers=headers, content="null").status_code, 200)
        self.assertEqual(self.client.get("/licenses").context["user"]["table_preferences"], {})

    def test_preferences_automatic_migration(self):
        self.execute("ALTER TABLE users DROP COLUMN table_preferences")
        database.init_db()
        database.init_db()
        self.assertEqual(self.client.get("/").context["user"]["table_preferences"], {})

    def test_dashboard_links_filter_work_and_contracts(self):
        if database.IS_POSTGRES:
            self.execute("SELECT setval(pg_get_serial_sequence('notifications', 'id'), 1)")
        today = date.today()
        self.execute("UPDATE contracts SET end_date = ? WHERE id = 1", (today.isoformat(),))
        self.execute("UPDATE contracts SET end_date = ? WHERE id = 2", ((today - timedelta(days=1)).isoformat(),))
        page = self.client.get("/")
        self.assertIn("Ausstehende Freigaben", page.text)
        self.assertNotIn("Aktuelle Verträge", page.text)
        self.assertNotIn("Letzte Stundenbuchungen", page.text)
        self.assertIn("Jetzt abrechnen", page.text)
        self.assertIn("Jetzt Rechnung finalisieren", page.text)
        self.assertIn('action="/billing/create"', page.text)
        self.assertIn('action="/invoices/1/finalize"', page.text)
        self.assertIn('name="datev_invoice_number"', page.text)
        self.assertIn('name="datev_invoice_date"', page.text)
        self.assertEqual(page.context["metrics"]["expiring_count"], 1)
        contracts = self.client.get("/contracts?expiring=true").context["contracts"]
        self.assertEqual([row["id"] for row in contracts], [1])
        entries = self.client.get("/time-entries?entry_status=submitted").context["entries"]
        self.assertTrue(entries)
        self.assertEqual(len(entries), page.context["metrics"]["pending_count"])
        self.assertTrue(all(entry["status"] == "submitted" for entry in entries))
        groups = self.client.get("/billing?contract_id=2").context["billing_groups"]
        self.assertTrue(all(group["contract"]["id"] == 2 for group in groups))
        self.login(2)
        home = self.client.get("/")
        self.assertNotIn("Ausstehende Freigaben", home.text)
        self.assertNotIn("Jetzt abrechenbar", home.text)
        self.assertNotIn("Jetzt Rechnung finalisieren", home.text)
        self.assertNotIn('action="/billing/create"', home.text)
        self.assertIn('href="/time-entries/new"', home.text)

    def test_dashboard_bulk_approval_checks_scope_reservations_and_permissions(self):
        path = "/time-entries/approve-selected"
        self.execute("UPDATE service_time_entries SET contract_id=2, service_id=2 WHERE id=5")
        self.execute("INSERT INTO invoice_time_entries (invoice_id, time_entry_id) VALUES (1, 7)")
        self.execute("UPDATE service_time_entries SET invoice_id=1 WHERE id=9")
        page = self.client.get("/")
        self.assertIn(f'action="{path}"', page.text)
        self.assertEqual(page.text.count('name="entry_ids"'), page.context["metrics"]["pending_count"])
        self.assertIn('popovertarget="pick-1"', page.text)

        def statuses():
            return {row["id"]: row["status"] for row in self.execute(
                "SELECT id, status FROM service_time_entries"
            ).fetchall()}

        self.assertEqual(self.client.post(path, data={}).status_code, 422)
        before = statuses()
        response = self.client.post(path, data={"contract_id": 1, "entry_ids": [1, 1, 3, 5, 7, 9, 17]})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/?contract_id=1")
        self.assertEqual(statuses(), {**before, 1: "approved", 3: "approved"})

        response = self.client.post(path, data={"entry_ids": [5, 11]})
        self.assertEqual(response.headers["location"], "/")
        self.assertEqual(statuses(), {**before, 1: "approved", 3: "approved", 5: "approved", 11: "approved"})
        self.login(2)
        self.assertEqual(self.client.post(path, data={"entry_ids": [13, 15]}).status_code, 403)
        self.assertEqual(statuses()[13], "submitted")

    def test_my_day_preview_matches_billing_after_approval(self):
        today = date.today().isoformat()
        self.execute("UPDATE service_time_entries SET status = 'approved', start_date = ?, end_date = ? WHERE invoice_id IS NULL", (today, today))
        self.execute("UPDATE service_time_entries SET status = 'submitted' WHERE id IN (1, 3, 5)")
        tomorrow = (date.today() + timedelta(days=1)).isoformat()
        self.execute("UPDATE service_time_entries SET start_date = ?, end_date = ? WHERE id = 5", (tomorrow, tomorrow))
        self.execute("UPDATE flat_fees SET start_date = ?, amount_cents = 40000 WHERE fee_kind = 'travel_cost'", (today,))
        page = self.client.get("/?contract_id=1")
        self.assertIn("Mein Tag", page.text)
        self.assertEqual(page.context["step"], "freigaben")
        self.assertIn("nur Controlling", page.text)
        self.assertIn("Aktuell nicht abrechenbar", page.text)
        self.assertIn('action="/time-entries/1/approve"', page.text)
        metrics = page.context["metrics"]
        self.assertEqual(metrics["pending_count"], 3)
        # 12 hours at 125 EUR + 1.5 travel days at 400 EUR. No revenue for package or future hours.
        self.assertEqual(metrics["potential"], {"EUR": 210000})
        self.assertIn('href="/?step=freigaben&amp;contract_id=1"', page.text)
        self.assertEqual(page.context["billable_groups"][0]["extra_cents"], 210000)

        def billable():
            groups = self.client.get("/billing?contract_id=1").context["billing_groups"]
            return sum(group["total_cents"] for group in groups)
        before = billable()
        self.assertEqual(metrics["ready"], {"EUR": before})
        for entry_id in [3, 5, 1]:
            response = self.client.post(f"/time-entries/{entry_id}/approve", data={"from_dashboard": "true", "contract_id": 1})
            self.assertEqual(response.status_code, 303)
            self.assertEqual(response.headers["location"], "/?contract_id=1")
        after = self.client.get("/?contract_id=1").context
        self.assertEqual(after["step"], "abrechnung")
        self.assertEqual(after["reviews"], [])
        self.assertEqual(billable(), before + metrics["potential"]["EUR"])
        self.assertEqual(after["metrics"]["ready"], {"EUR": billable()})
        self.assertEqual(sum(after["billable_groups"][0]["by_type"].values()), billable())

    def test_my_day_scope_reservations_currencies_and_roles(self):
        self.execute("UPDATE contracts SET currency = 'USD' WHERE id = 2")
        today = date.today().isoformat()
        self.execute("UPDATE service_time_entries SET contract_id=2, service_id=2, start_date=?, end_date=? WHERE id IN (1, 2)", (today, today))
        self.execute("INSERT INTO invoice_time_entries (invoice_id, time_entry_id) VALUES (1, 5)")
        page = self.client.get("/?step=abrechnung")
        self.assertEqual(page.context["step"], "abrechnung")
        self.assertEqual(set(page.context["metrics"]["ready"]), {"EUR", "USD"})
        self.assertNotIn('action="/time-entries/5/approve"', page.text)
        self.client.post("/time-entries/5/approve")
        self.assertEqual(self.execute("SELECT status FROM service_time_entries WHERE id=5").fetchone()[0], "submitted")
        scoped = self.client.get("/?contract_id=2").context
        self.assertEqual(scoped["metrics"]["ready"], {"USD": 75000})
        self.assertEqual(scoped["metrics"]["potential"], {"USD": 150000})
        self.assertEqual(scoped["metrics"]["pending_count"], 1)
        self.assertEqual(scoped["invoices"], [])
        self.assertEqual(scoped["billing_nav_count"], 2)
        self.assertEqual(self.client.post("/time-entries/1/approve").headers["location"], "/time-entries")
        self.login(2)
        self.assertNotIn("Mein Tag", self.client.get("/?step=abrechnung&contract_id=1").text)
        self.assertEqual(self.client.post("/time-entries/7/approve", data={"from_dashboard": "true"}).status_code, 403)

    def test_my_day_drafts_and_manager_permissions(self):
        self.execute("UPDATE invoices SET contract_id = 3, datev_invoice_number = 'RE-123' WHERE id = 1")
        page = self.client.get("/?contract_id=3")
        self.assertEqual(page.context["step"], "entwuerfe")
        self.assertEqual(page.context["metrics"]["draft_invoice_count"], 1)
        self.assertEqual(page.context["metrics"]["draft_totals"], {"EUR": 1200000})
        self.assertIn("DATEV-Datum fehlt", page.text)
        self.assertNotIn('href="/invoices/2"', page.text)
        self.execute("INSERT INTO permissions (id, key, label, description) VALUES (2, 'billing.create', 'Abrechnung', '')")
        self.execute("INSERT INTO role_permissions (role_id, permission_id) VALUES (3, 2)")
        self.login(3)
        page = self.client.get("/?contract_id=3&step=entwuerfe")
        self.assertEqual(page.context["metrics"]["draft_invoice_count"], 0)
        self.assertIn("Nur Superadmin", page.text)
        self.assertNotIn('action="/invoices/1/finalize"', page.text)
        self.assertNotIn('data-dialog="finish-1"', page.text)
        self.assertNotIn("Ausstehende Freigaben", page.text)

    def test_timeline_respects_reservations_prices_and_expiry(self):
        self.execute("UPDATE licenses SET billing_frequency = 'annual'")
        self.execute("UPDATE invoice_line_items SET item_type='license', billing_key = 'license:1:2026-01-01:2026-12-31' WHERE id = 1")
        today = date(2026, 6, 1)
        def events():
            return main.contract_timeline(main.fetch_contract_bundle(1), today, True)["events"]
        schedule = events()
        self.assertEqual([event["date"] for event in schedule if event["kind"] == "price"], [date(2027, 1, 1)])
        self.assertEqual([event["date"] for event in schedule if "Lizenz" in event["description"] and
                          event["kind"] == "billing"], [date(2026, 12, 2)])
        self.execute("UPDATE contracts SET end_date = '2026-10-31' WHERE id = 1")
        self.assertFalse(any(event["kind"] == "price" or "Lizenz" in event["description"] for event in events()))
        self.assertIn("Vertragsverlauf", self.client.get("/contracts/1").text)

    def test_save_and_finalize_is_atomic(self):
        self.execute("INSERT INTO invoice_time_entries (invoice_id, time_entry_id) VALUES (1, 2)")
        data = dict(line_item_ids=list(range(1, 13)), line_comments=["Erklärung"] + [""] * 11,
                    line_discount_units=["percent"] * 12, line_discount_values=["-10"] + [""] * 11,
                    datev_invoice_number=" ", datev_invoice_date="2026-12-01")
        def finalize():
            return self.client.post("/invoices/1/finalize", data=data)
        def saved():
            return main.invoice_detail_context(1)
        invalid = finalize()
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("Erklärung", invalid.text)
        self.assertIsNone(saved()["lines"][0]["comment"])
        self.assertEqual(saved()["invoice"]["total_cents"], 1200000)
        data["datev_invoice_number"] = "D-555"
        data["line_discount_values"][-1] = "102"
        self.assertEqual(finalize().status_code, 400)
        self.assertEqual(saved()["invoice"]["status"], "draft")
        data["line_discount_values"][-1] = "0"
        self.assertEqual(finalize().status_code, 303)
        result = saved()
        self.assertEqual(result["invoice"]["status"], "finalized")
        self.assertEqual(result["invoice"]["datev_invoice_number"], "D-555")
        self.assertEqual(result["invoice"]["total_cents"], 1210000)
        self.assertEqual(result["lines"][0]["comment"], "Erklärung")
        self.assertEqual(result["linked_entries"][0]["status"], "billed")
        data["datev_invoice_number"] = "D-666"
        self.assertEqual(finalize().status_code, 303)
        self.assertEqual(saved()["invoice"]["datev_invoice_number"], "D-555")
