"""从 ElainaBot_v2 根目录执行 unittest discover，使用模拟时钟和临时配置。"""

import json
import sys
import unittest
from asyncio import sleep
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

PLUGIN = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(PLUGIN.parent), *sys.path]):
    push = import_module(f"{PLUGIN.name}.services.broadcast")
    routes = import_module(f"{PLUGIN.name}.web.routes")
store = push.store


class RateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.config = Path(folder) / "config.json"
        self.enterContext(patch.multiple(store, _DATA_DIR=folder, _CONFIG_FILE=str(self.config)))
        self.enterContext(patch.dict(push._send_pacers, clear=True))
        self.enterContext(patch.dict(push._job_status))
        self.now = 100.0
        self.enterContext(patch.object(push.time, "perf_counter", lambda: self.now))
        self.enterContext(patch.object(push.asyncio, "sleep", self.advance))

    async def advance(self, seconds):
        self.now += seconds

    def test_defaults_and_migration(self):
        cfg = store.get_config()
        self.assertEqual((cfg["private"]["send_rate"], cfg["group"]["send_rate"]), (10, 60))
        old = {"interval": 2, "test_group": "G", "private": {"interval": 0.5, "concurrency": 99}}
        self.config.write_text(json.dumps(old), encoding="utf-8")
        store.save_config("private", {"content": "test"})
        saved = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(saved["group"]["test_target"], "G")
        self.assertEqual(saved["group"]["send_rate"], 30)
        self.assertEqual(saved["private"]["send_rate"], 2)
        for settings in saved.values():
            self.assertNotIn("interval", settings)
            self.assertNotIn("concurrency", settings)

    async def test_invalid_rate_rejected_before_save(self):
        for mode, value in (
            ("private", 11),
            ("group", 61),
            ("private", True),
            ("group", 0),
            ("private", 1.5),
            ("private", None),
        ):
            with self.subTest(mode=mode, rate=value):
                body = {"mode": mode, "data": {"send_rate": value}}
                request = SimpleNamespace(json=AsyncMock(return_value=body))
                response = await routes.api_save_config(request)
                self.assertEqual(response.status, 400)
                self.assertFalse(self.config.exists())

    async def test_rolling_limits_and_stalls(self):
        for mode, rate, period in (
            ("private", 10, 1),
            ("private", 4, 1),
            ("group", 60, 60),
            ("group", 15, 60),
        ):
            pacer = push._SendPacer()
            starts = []
            for i in range(rate * 3):
                self.now += 4 if i == rate else 0.003
                starts.append(await pacer.acquire(None, mode, rate))
            for first, last in zip(starts, starts[rate:], strict=False):
                self.assertGreaterEqual(last - first, period - 1e-9)
            self.assertAlmostEqual(starts[rate + 1] - starts[rate], period / rate)

    async def test_concurrency_follows_rate(self):
        bot = SimpleNamespace(appid="bot", sender=True)
        active = peak = 0

        async def send(*args):
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            await sleep(0)
            active -= 1
            return True, {}, {}

        with (
            patch.multiple(
                push,
                _get_bot=lambda _: bot,
                _send=send,
                get_targets=lambda *_: list(range(20)),
                _still_eligible=AsyncMock(return_value=True),
            ),
            patch.object(store, "aadd_sent_target", AsyncMock()),
        ):
            for rate in (2, 10):
                peak = 0
                store.save_config("private", {"send_rate": rate})
                result = await push.broadcast("private", "test")
                self.assertEqual(result["success"], 20)
                self.assertEqual(peak, rate + 1)

    async def test_trial_broadcast_and_resume_share_slots(self):
        bot = SimpleNamespace(appid="bot", sender=True)
        store.save_config("private", {"test_target": "test", "send_rate": 4})
        launches = []

        async def send(bot, mode, target, content, buttons):
            launches.append((target, self.now))
            return True, {}, {}

        with (
            patch.multiple(
                push,
                _get_bot=lambda _: bot,
                _send=send,
                get_targets=lambda *_: ["A", "B", "C"],
                _still_eligible=AsyncMock(side_effect=[True, False, True, True]),
            ),
            patch.multiple(
                store, aadd_sent_target=AsyncMock(), get_sent_target_ids=lambda *_: {"A", "B"}
            ),
        ):
            await push.send_to_test_target("private", "test")
            await push.broadcast("private", "test")
            status = push.get_broadcast_status("private")
            self.assertEqual((status["skipped"], status["average_per_second"]), (1, 4))
            await push.broadcast("private", "test", continue_only=True)
        self.assertEqual(launches, [("test", 100), ("A", 100.25), ("C", 100.5), ("C", 100.75)])
