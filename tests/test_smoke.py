"""Smoke tests — no network, no live account needed.

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from syntex.config import Config
from syntex.engine import Engine
from syntex.models import Combo, Progress, Result, Status
from syntex.services import base as svc_base
from syntex.services import extract, resolve, table
from syntex.services.base import BaseModule, Ctx
from syntex.storage import Storage

SAMPLE_SERVICES = """
<div data-currency="USD"></div>
<script>window.__data = {"balance":"12.34","currency":"USD"};</script>
{"displayName":"PC Game Pass","displayName":"Minecraft Launcher"}
"""

SAMPLE_ORDERS = json.dumps({
    "orders": [
        {
            "orderId": "O-1001",
            "orderDate": "2026-01-02T10:00:00Z",
            "orderAmount": "9.99",
            "productInfo": {"skuId": "SKU-1", "productId": "P-1"},
            "items": [{"localTitle": "Minecraft Java", "giftCode": "AAAAA-BBBBB-CCCCC-DDDDD-EEEEE"}],
        },
        {
            "orderId": "O-1002",
            "orderDate": "2026-02-03T10:00:00Z",
            "orderAmount": "19.99",
            "productInfo": {"skuId": "SKU-2"},
            "items": [{"localTitle": "Game Pass Ultimate"}],
        },
    ]
})


class TestModels(unittest.TestCase):
    def test_combo_parse(self):
        combo = Combo.parse("user@outlook.com:pa:ss:word")
        self.assertEqual(combo.email, "user@outlook.com")
        self.assertEqual(combo.password, "pa:ss:word")
        self.assertEqual(combo.display, "user@outlook.com:pa:ss:word")

    def test_masked(self):
        self.assertTrue(Combo.parse("abcdef@x.com:p").masked.startswith("ab"))

    def test_result_line_order(self):
        result = Result(email="a@b.com", module="balance", status=Status.HIT,
                        combo="a@b.com:p", data={"orders": 2, "balance": "5.00", "zzz": 1})
        line = result.line()
        self.assertIn("balance=5.00", line)
        self.assertLess(line.index("balance"), line.index("orders"))

    def test_progress_bar(self):
        progress = Progress(total=10, done=5)
        self.assertEqual(progress.percent, 50.0)
        self.assertEqual(len(progress.bar), 20)


class TestExtract(unittest.TestCase):
    def test_balance(self):
        amount, currency = extract.balance(SAMPLE_SERVICES)
        self.assertEqual(amount, "12.34")
        self.assertEqual(currency, "USD")

    def test_subscriptions(self):
        names = extract.subscriptions(SAMPLE_SERVICES)
        self.assertIn("PC Game Pass", names)
        self.assertEqual(extract.gamepass_label(names), "PC Game Pass")

    def test_orders_json(self):
        rows = extract.orders(SAMPLE_ORDERS)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["order_id"], "O-1001")
        self.assertEqual(rows[0]["gift_code"], "AAAAA-BBBBB-CCCCC-DDDDD-EEEEE")

    def test_orders_regex_fallback(self):
        html = '"orderId":"O-9" "sku":"S-9" "amount":"3.50" "giftCode":"ZZZZZ-YYYYY-XXXXX-WWWWW-VVVVV"'
        rows = extract.orders(html)
        self.assertEqual(rows[0]["order_id"], "O-9")
        self.assertEqual(rows[0]["amount"], "3.50")

    def test_money(self):
        self.assertEqual(extract.money("1,234.50"), 1234.5)
        self.assertEqual(extract.money(None), 0.0)


class FakeHit(BaseModule):
    name = "fakehit"
    label = "Fake hit"
    description = "test module"

    def check(self, combo, ctx, proxy=None):
        return self.result(combo, Status.HIT, "fake", proxy or "", balance="1.00")


class FakeInvalid(BaseModule):
    name = "fakeinvalid"
    label = "Fake invalid"
    description = "test module"

    def check(self, combo, ctx, proxy=None):
        return self.result(combo, Status.INVALID, "nope")


class TestEngine(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.config = Config()
        self.config.general.output_dir = self.tmp
        self.config.general.threads = 4
        self.config.general.update_interval = 0.2
        self.config.general.resume = False
        self.config.proxy.enabled = False

    def test_run_counts_and_files(self):
        engine = Engine(self.config)
        combos = [Combo.parse(f"user{i}@x.com:pw{i}") for i in range(6)]
        stats = engine.run([FakeHit(), FakeInvalid()], combos)
        self.assertEqual(stats.total, 12)
        self.assertEqual(stats.done, 12)
        self.assertEqual(stats.hits, 6)
        self.assertEqual(stats.invalid, 6)
        self.assertGreaterEqual(stats.valid, 6)
        hits = Path(self.tmp) / "hits.txt"
        self.assertTrue(hits.exists())
        self.assertEqual(len(hits.read_text().strip().splitlines()), 6)
        self.assertTrue((Path(self.tmp) / "results.jsonl").exists())

    def test_resume_skips_done(self):
        storage = Storage(self.tmp, resume=True)
        storage.mark_done("fakehit", "a@x.com:p")
        self.assertTrue(storage.already_done("fakehit", "a@x.com:p"))
        self.assertFalse(storage.already_done("fakehit", "b@x.com:p"))

    def test_run_one(self):
        engine = Engine(self.config)
        result = engine.run_one(FakeHit(), Combo.parse("solo@x.com:p"))
        self.assertEqual(result.status, Status.HIT)

    def test_cancel(self):
        engine = Engine(self.config)

        class Slow(BaseModule):
            name = "slow"
            label = "Slow"
            description = "slow module"

            def check(self, combo, ctx, proxy=None):
                time.sleep(0.05)
                return self.result(combo, Status.VALID, "ok")

        combos = [Combo.parse(f"s{i}@x.com:p") for i in range(60)]
        import threading

        threading.Timer(0.2, engine.cancel).start()
        stats = engine.run([Slow()], combos, threads=1)
        self.assertTrue(stats.cancelled)
        self.assertLess(stats.done, stats.total)


class TestRegistry(unittest.TestCase):
    def test_names(self):
        names = [m.name for m in resolve(["all"])]
        self.assertIn("account", names)
        self.assertIn("minecraft", names)
        self.assertEqual(len(names), 12)

    def test_alias(self):
        self.assertEqual(resolve(["mc"])[0].name, "minecraft")
        self.assertEqual(resolve(["wallet"])[0].name, "balance")

    def test_table(self):
        self.assertIn("minecraft", table())


class TestConfig(unittest.TestCase):
    def test_roundtrip(self):
        tmp = Path(tempfile.mkdtemp()) / "config.json"
        config = Config()
        config.general.threads = 77
        config.modules.redeem = {"code": "AAAAA-BBBBB-CCCCC-DDDDD-EEEEE"}
        config.save(str(tmp))
        loaded = Config.load(str(tmp))
        self.assertEqual(loaded.general.threads, 77)
        self.assertEqual(loaded.module_opts("redeem")["code"], "AAAAA-BBBBB-CCCCC-DDDDD-EEEEE")

    def test_clamp(self):
        config = Config()
        config.general.threads = 9999
        config.general.clamp()
        self.assertEqual(config.general.threads, 500)


if __name__ == "__main__":
    unittest.main()
