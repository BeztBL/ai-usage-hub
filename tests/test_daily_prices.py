import importlib.util
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
ENGINE_PATH = ROOT / "engine.py"
spec = importlib.util.spec_from_file_location("usage_hub_engine", ENGINE_PATH)
engine = importlib.util.module_from_spec(spec)
spec.loader.exec_module(engine)


class DailyPricesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.history = root / "history.sqlite3"
        self.cache = root / "prices.json"
        self.now = datetime(2026, 11, 25, 12, tzinfo=timezone(timedelta(hours=8)))
        self.fetch = Mock()
        self.usage = {}
        mocks = patch.multiple(
            engine,
            BASE_DIR=str(root),
            OR_CACHE_PATH=str(self.cache),
            PRICE_HISTORY_PATH=str(self.history),
            CODEX_PROFILE_PATH=str(root / "codex_profile.json"),
            XAI_USAGE_PATH=str(root / "xai.sqlite3"),
            now_local_time=lambda: self.now,
            load_local_overrides=lambda: {},
            fetch_openrouter_prices=self.fetch,
            sync_all_sources=lambda: (self.usage, set(self.usage)),
            discover_sources=lambda: [],
            load_codex_switcher_metadata=lambda: {},
        )
        mocks.start()
        self.addCleanup(mocks.stop)

    def catalog(self, input_price, other_price=None):
        models = {"vendor/model": self.rate(input_price)}
        if other_price is not None:
            models["vendor/other"] = self.rate(other_price)
        return {"syncedAt": self.now.isoformat(), "modelCount": len(models), "models": models}

    def rate(self, price):
        return {"name": "Example", "in": price, "cr": price / 10, "cw": price * 1.25, "out": price * 5}

    def use(self, day, key, model="vendor/model"):
        event = self.now.replace(day=day, hour=1)
        self.usage.setdefault("codex:one", {"app": "codex", "steps": []})["steps"].append(
            {"k": key, "m": model, "t": event.timestamp(), "in": 1_000_000, "cr": 100_000, "cw": 50_000, "out": 10_000}
        )

    def price(self, payload, day):
        series = payload["scopes"]["all"]["dailySeries"]
        return next(row["actualUSD"] for row in series if row["date"] == f"2026-11-{day:02d}")

    def test_old_days_survive_price_changes_and_late_arrivals(self):
        self.use(24, "old")
        self.use(25, "today")
        self.fetch.return_value = self.catalog(4, 6)
        opened = engine.compute_payload()
        self.assertAlmostEqual(self.price(opened, 24), 4.49)
        self.assertAlmostEqual(self.price(opened, 25), 4.49)

        self.fetch.return_value = self.catalog(2, 3)
        refreshed = engine.compute_payload(force_or_sync=True)
        self.assertAlmostEqual(self.price(refreshed, 24), 4.49)
        self.assertAlmostEqual(self.price(refreshed, 25), 2.245)

        self.now += timedelta(days=2)
        self.use(25, "late", "vendor/other")
        self.use(26, "missed")
        self.use(27, "new")
        self.fetch.return_value = self.catalog(1, 1)
        later = engine.compute_payload()
        self.assertAlmostEqual(self.price(later, 24), 4.49)
        self.assertAlmostEqual(self.price(later, 25), 2.245 + 3.3675)
        self.assertAlmostEqual(self.price(later, 26), 2.245)
        self.assertAlmostEqual(self.price(later, 27), 1.1225)
        self.assertEqual(later["ranges"]["all"]["totalTokens"], 5 * 1_160_000)

    def test_daily_sync_cache_and_offline_retry(self):
        self.fetch.return_value = self.catalog(4)
        engine.compute_payload()
        self.assertEqual(self.fetch.call_count, 1)
        self.now += timedelta(minutes=14)
        engine.compute_payload()
        self.assertEqual(self.fetch.call_count, 1)

        self.now += timedelta(minutes=1)
        self.fetch.return_value = None
        self.use(25, "today")
        self.assertAlmostEqual(self.price(engine.compute_payload(), 25), 4.49)
        self.assertEqual(self.fetch.call_count, 2)
        self.now += timedelta(minutes=4)
        engine.compute_payload()
        self.assertEqual(self.fetch.call_count, 2)
        self.now += timedelta(minutes=1)
        self.fetch.return_value = self.catalog(2)
        self.assertAlmostEqual(self.price(engine.compute_payload(), 25), 2.245)
        self.assertEqual(self.fetch.call_count, 3)
        self.now += timedelta(hours=12)
        self.fetch.return_value = None
        self.use(26, "tomorrow")
        self.assertAlmostEqual(self.price(engine.compute_payload(), 26), 2.245)

    def test_previous_catalog_initializes_offline_baseline(self):
        self.cache.write_text(json.dumps(self.catalog(4)))
        self.fetch.return_value = None
        self.use(24, "old")
        self.use(25, "today")
        self.assertAlmostEqual(self.price(engine.compute_payload(), 24), 4.49)
        self.fetch.return_value = self.catalog(1)
        payload = engine.compute_payload(force_or_sync=True)
        self.assertAlmostEqual(self.price(payload, 24), 4.49)
        self.assertAlmostEqual(self.price(payload, 25), 1.1225)

    def test_fetch_crossing_midnight_keeps_previous_day(self):
        self.use(25, "old")
        self.fetch.return_value = self.catalog(4)
        engine.compute_payload()
        self.now = self.now.replace(hour=23, minute=59)

        def cross_midnight():
            self.now += timedelta(minutes=2)
            return self.catalog(2)

        self.fetch.side_effect = cross_midnight
        self.use(26, "new")
        payload = engine.compute_payload(force_or_sync=True)
        self.assertAlmostEqual(self.price(payload, 25), 4.49)
        self.assertAlmostEqual(self.price(payload, 26), 2.245)
        self.assertEqual(payload["pricingDay"], "2026-11-26")

    def test_clock_rollback_does_not_reopen_old_days(self):
        self.use(25, "old")
        self.fetch.return_value = self.catalog(4)
        engine.compute_payload()
        self.now += timedelta(days=1)
        self.fetch.return_value = self.catalog(2)
        engine.compute_payload()
        self.now -= timedelta(days=1)
        self.fetch.return_value = self.catalog(1)
        payload = engine.compute_payload(force_or_sync=True)
        self.assertAlmostEqual(self.price(payload, 25), 4.49)
        self.assertEqual(self.fetch.call_count, 2)
        with closing(sqlite3.connect(self.history)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")


if __name__ == "__main__":
    unittest.main()
