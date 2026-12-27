import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import duckdb
from MeteoAlbiano import (
    SOLAR, ROME, Day, Measure, Result, RainDay, RainResult, day_type, holiday_name,
    easter_sunday, month_days, extract_rain_month, make_pdf, select_series,
)
import app


class CalendarRain(unittest.TestCase):
    def test_calendar(self):
        for d, name in [(dt.date(2027, 2, 3), "San Biagio"),
                        (dt.date(2027, 3, 28), "Pasqua"),
                        (dt.date(2027, 3, 29), "Pasquetta"),
                        (dt.date(2026, 10, 4), "San Francesco"),
                        (dt.date(2027, 12, 25), "Natale")]:
            self.assertEqual(holiday_name(d), name)
            self.assertEqual(day_type(d), "holiday")
        self.assertEqual(day_type(dt.date(2025, 10, 4)), "weekend")
        self.assertEqual(day_type(dt.date(2026, 12, 27)), "weekend")
        self.assertEqual(day_type(dt.date(2026, 12, 28)), "workday")
        self.assertEqual(easter_sunday(2024), dt.date(2024, 3, 31))
        days = [d for month in range(1,13) for d in month_days(2027,month)]
        self.assertEqual(sum(day_type(d) == "workday" for d in days), 253)

    def test_rain_parquet(self):
        start = dt.datetime(2025, 12, 1, tzinfo=SOLAR)
        # 288 valid values, with the final midnight belonging to 1 December.
        records = [(start, 999., 1)]  # excluded from 1 December
        records += [(start + dt.timedelta(minutes=5*i), .1 if i<=14 else .2 if i==288 else 0., 1)
                    for i in range(1,289)]
        records += [(start+dt.timedelta(days=1,minutes=5), 1.6, 145),
                    (start+dt.timedelta(days=1,minutes=10), 0., 151),
                    (start+dt.timedelta(minutes=5), 100., 145)] # duplicate discarded
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)/"measures.parquet"
            with duckdb.connect() as c:
                c.execute("CREATE TABLE t(time TIMESTAMPTZ, value DOUBLE, quality INTEGER)")
                c.executemany("INSERT INTO t VALUES (?,?,?)", records)
                c.execute("COPY t TO ? (FORMAT PARQUET)", [str(p)])
            r = extract_rain_month(p,2025,12,"solare",dt.datetime(2025,12,10,tzinfo=ROME))
            d1,d2,d3 = r.days[:3]
            self.assertTrue(d1.complete)
            self.assertAlmostEqual(d1.mm,1.6)
            self.assertEqual(d1.samples,288)
            self.assertTrue(d1.over_threshold)
            self.assertFalse(d2.complete)
            self.assertEqual(d2.samples,1)
            self.assertAlmostEqual(d2.mm,1.6)
            self.assertIn("parz.",d2.display)
            self.assertNotEqual(d2.quality,"Validato")
            self.assertIsNone(d3.mm)
            self.assertEqual(d3.display,"n.d.")
            self.assertTrue(r.days[-1].future)

    def test_dst(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/"empty.parquet"
            with duckdb.connect() as c:
                c.execute("CREATE TABLE t(time TIMESTAMPTZ,value DOUBLE,quality INTEGER)")
                c.execute("COPY t TO ? (FORMAT PARQUET)",[str(p)])
            r=extract_rain_month(p,2025,3,"civile",dt.datetime(2025,4,1,tzinfo=ROME))
            self.assertEqual(r.days[29].expected,276)
            r=extract_rain_month(p,2025,10,"civile",dt.datetime(2025,11,1,tzinfo=ROME))
            self.assertEqual(r.days[25].expected,300)

    def test_api_and_pdf(self):
        fetched=dt.datetime(2026,12,27,tzinfo=ROME)
        day=dt.date(2026,12,25)
        t=Result(2026,12,"solare",[Day(day,Measure(.5,1),None)],"",fetched)
        rain=RainResult(2026,12,"solare",[RainDay(day,1.5,288,288,"Validato")],"",fetched)
        with app.app.test_client() as client:
            with patch.object(app,"fetch_month",return_value=t):
                j=client.get("/api/month?year=2026&month=12").get_json()
                self.assertEqual(j["days"][0]["holiday"],"Natale")
                self.assertTrue(j["days"][0]["cold8"])
                pdf=client.get("/api/month.pdf?year=2026&month=12")
                self.assertEqual(pdf.status_code,200)
                self.assertIn(b"Natale",pdf.data)
                self.assertTrue(pdf.data.startswith(b"%PDF"))
            with patch.object(app,"fetch_rain_month",return_value=rain):
                j=client.get("/api/month?year=2026&month=12&mode=rain").get_json()
                self.assertEqual(j["mode"],"rain")
                self.assertTrue(j["days"][0]["over_threshold"])
                self.assertEqual(j["days"][0]["day_type"],"holiday")
                self.assertEqual(j["days"][0]["rain"],"1,5")
                pdf=client.get("/api/month.pdf?year=2026&month=12&mode=rain")
                self.assertIn("Precipitazioni_Albiano",pdf.headers["Content-Disposition"])
                self.assertIn(b"INPS 1,5 mm",pdf.data)
            self.assertEqual(client.get("/api/month?mode=bad").status_code,400)
            self.assertIn(b"mode-rain",client.get("/").data)

    def test_series(self):
        catalog={"series":[{"station":"T0117","code":"400.00"},{"station":"T0117","code":"10.70"},{"station":"T0117","code":"10.00"}]}
        self.assertEqual(select_series(catalog,"10.00")["code"],"10.00")
        with self.assertRaises(RuntimeError):
            select_series({"series":[{"station":"T0117","code":"10.70"}]},"10.00")

if __name__=="__main__":
    unittest.main()
