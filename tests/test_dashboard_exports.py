import csv
import io
import unittest
from unittest.mock import patch

from werkzeug.security import generate_password_hash

from dashboard import app as dashboard_app


class StreamingExportTests(unittest.TestCase):
    def setUp(self):
        dashboard_app.app.config.update(TESTING=True, SECRET_KEY="test-secret")
        self.client = dashboard_app.app.test_client()
        users = {"reader": {"role": "viewer", "password_hash": generate_password_hash("a-secure-test-password")}}
        patcher = patch.object(dashboard_app, "_load_dashboard_users", return_value=users)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client.post("/api/auth/login", json={"username": "reader", "password": "a-secure-test-password"})

    def fake_rows(self, count):
        width = len(dashboard_app.DISPLAY_COLUMNS)
        return iter([tuple(f"r{i}c{j}" for j in range(width)) for i in range(count)])

    def test_csv_streams_header_and_every_row(self):
        with patch.object(dashboard_app, "_iter_export_rows", return_value=self.fake_rows(3)):
            response = self.client.get("/download/csv")
            self.assertTrue(response.is_streamed)
            rows = list(csv.reader(io.StringIO(response.get_data(as_text=True))))
        self.assertEqual(rows[0], dashboard_app.DISPLAY_COLUMNS)
        self.assertEqual([r[0] for r in rows[1:]], ["r0c0", "r1c0", "r2c0"])

    def test_csv_with_no_rows_still_has_header(self):
        with patch.object(dashboard_app, "_iter_export_rows", return_value=iter([])):
            rows = list(csv.reader(io.StringIO(self.client.get("/download/csv").get_data(as_text=True))))
        self.assertEqual(rows, [dashboard_app.DISPLAY_COLUMNS])

    def test_excel_export_is_a_workbook(self):
        import openpyxl
        with patch.object(dashboard_app, "_iter_export_rows", return_value=self.fake_rows(2)):
            response = self.client.get("/download/excel")
            data = response.get_data()
            response.close()
        ws = openpyxl.load_workbook(io.BytesIO(data)).active
        self.assertEqual(ws.max_row, 3)

    def test_all_flag_exports_without_category_filter(self):
        with patch.object(dashboard_app, "_iter_export_rows", return_value=self.fake_rows(1)) as rows:
            response = self.client.get("/download/excel/custom?all=1")
            response.close()
        self.assertEqual(response.status_code, 200)
        self.assertIn("all_categories", response.headers["Content-Disposition"])
        where, params = rows.call_args.args
        self.assertEqual((where, params), ("", []))

    def test_estimate_all_flag_counts_without_category_filter(self):
        class Cur:
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def execute(self, sql, params): self.sql = sql
            def fetchone(self): return (24851,)
        class Conn:
            def cursor(self): return Cur()
            def close(self): pass
        with patch.object(dashboard_app, "_get_conn", return_value=Conn()):
            data = self.client.get("/api/estimate?all=1").get_json()
        self.assertEqual(data["count"], 24851)

    def test_filenames_include_extraction_date(self):
        with patch.object(dashboard_app, "_iter_export_rows", return_value=iter([])):
            csv_resp = self.client.get("/download/csv?category=Finance&date=2026-10-14")
            csv_resp.close()
        self.assertIn('jobscope_finance_2026-10-14.csv', csv_resp.headers["Content-Disposition"])
        with patch.object(dashboard_app, "_iter_export_rows", return_value=self.fake_rows(1)):
            xlsx = self.client.get("/download/excel/custom?all=1&date=2026-10-14")
            xlsx.close()
        self.assertIn("jobscope_all_categories_2026-10-14.xlsx", xlsx.headers["Content-Disposition"])

    def test_bad_date_falls_back_to_today(self):
        from datetime import datetime, timezone
        today = datetime.now(timezone.utc).date().isoformat()
        with patch.object(dashboard_app, "_iter_export_rows", return_value=iter([])):
            resp = self.client.get("/download/csv?date=../../etc")
            resp.close()
        self.assertIn(f"jobscope_all_{today}.csv", resp.headers["Content-Disposition"])


if __name__ == "__main__":
    unittest.main()
