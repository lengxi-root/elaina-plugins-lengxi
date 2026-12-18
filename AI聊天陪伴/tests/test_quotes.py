"""从插件仓库根目录执行 unittest discover，PYTHONPATH 指向 ElainaBot_v2。"""

import base64
import copy
import json
import sqlite3
import unittest
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image
from core.message.event import Event

from AI聊天陪伴 import main
from AI聊天陪伴.services import central, config, quotes, vision


def event(
    *,
    parts=None,
    nodes=None,
    attachments=None,
    question="是什么意思",
    ref=True,
    group=True,
):
    ext = ["msg_idx=REFIDX_now"]
    if ref:
        ext.append("ref_msg_idx=REFIDX_a%2Bb")
    return Event.from_websocket(
        "bot1",
        {
            "t": "GROUP_AT_MESSAGE_CREATE" if group else "C2C_MESSAGE_CREATE",
            "d": {
                "author": {"id": "user1"},
                "group_id": "group1" if group else "",
                "content": question,
                "message_scene": {"ext": ext},
                "msg_elements": parts or [],
                "parallel_message": {"msg_nodes": nodes or []},
                "attachments": attachments or [],
            },
        },
    )


def photo(name):
    return {
        "content_type": "image/png",
        "url": f"https://example.org/{name}?a=1&amp;b=2",
    }


def ref_part(text="", attachments=None):
    return {
        "message_type": 103,
        "msg_idx": "REFIDX_a+b",
        "content": text,
        "attachments": attachments or [],
    }


class TestQuotes(unittest.IsolatedAsyncioTestCase):
    async def test_embedded(self):
        ev = event(
            parts=[ref_part("<@123>原话", [photo("old")])],
            nodes=[{"content": "[图片]", "message_type": 7}],
            attachments=[photo("new")],
        )
        with patch.object(quotes, "_lookup", side_effect=AssertionError) as lookup:
            source = await quotes.resolve(ev)
        lookup.assert_not_called()
        self.assertEqual(source.text, "原话")
        self.assertEqual(source.urls, ["https://example.org/old?a=1&b=2"])
        self.assertEqual(quotes.current_images(ev), ["https://example.org/new?a=1&b=2"])
        self.assertEqual(main._event_text(ev), "是什么意思")

    async def test_normal(self):
        ev = event(ref=False, parts=[{"attachments": [photo("img")]}], question="")
        self.assertIsNone(await quotes.resolve(ev))
        self.assertEqual(main._event_text(ev), "请看看这张图片。")
        self.assertEqual(len(quotes.current_images(ev)), 1)
        self.assertFalse(quotes.has_quote(event(ref=False)))

    async def test_alt_fields(self):
        ev = event(nodes=[{"content": "引文"}], question="")
        self.assertEqual((await quotes.resolve(ev)).text, "引文")
        self.assertIn("引用", main._event_text(ev))
        ev = event(ref=False, parts=[ref_part("无编号")])
        self.assertEqual((await quotes.resolve(ev)).text, "无编号")
        ev = event(ref=False)
        ev.raw["d"]["referenced_message"] = {"content": "文字回复"}
        self.assertEqual((await quotes.resolve(ev)).text, "文字回复")

    async def test_log_scope(self):
        con = sqlite3.connect(":memory:", check_same_thread=False)
        self.addCleanup(con.close)
        con.row_factory = sqlite3.Row
        con.execute(
            "CREATE TABLE log(id INTEGER PRIMARY KEY, group_id, user_id, "
            "reference_id, message_id, content, raw_message)"
        )
        con.executemany(
            "INSERT INTO log VALUES (NULL,?,?, 'REFIDX_a+b', 'm1', ?, ?)",
            [
                (
                    "group1",
                    "user2",
                    "同群",
                    json.dumps({"d": {"attachments": [photo("a")]}}),
                ),
                ("", "user1", "私聊", "{}"),
                ("", "user2", "他人", "{}"),
                ("group2", "user1", "跨群", "{}"),
            ],
        )

        def query(kind, sql, params, date):
            return [dict(r) for r in con.execute(sql, params)]

        app = Mock()
        app.get_bot.return_value.log_service.query.side_effect = query
        with patch("core.application.get_app", return_value=app):
            src = await quotes.resolve(event(nodes=[{"content": "[图片]"}]))
            self.assertEqual(src.text, "同群")
            self.assertEqual(len(src.urls), 1)
            app.get_bot.assert_called_once_with("bot1")
            self.assertEqual((await quotes.resolve(event(group=False))).text, "私聊")
            ev = event(group=False, ref=False)
            ev.raw["d"]["message_reference"] = {"message_id": "m1"}
            self.assertEqual((await quotes.resolve(ev)).text, "私聊")
            ev.user_id = "user3"
            self.assertFalse((await quotes.resolve(ev)).text)

    async def test_missing(self):
        with patch.object(quotes, "_lookup", return_value=None):
            result = await main.reply_for_event(
                event(), "看看", {"moderation_enabled": False}
            )
            self.assertIn("原消息", result)
            result = await main.reply_for_event(
                event(nodes=[{"content": "[图片]"}]),
                "看看",
                {"moderation_enabled": False},
            )
            self.assertIn("原图", result)


class TestFlow(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.current = {
            **copy.deepcopy(config.DEFAULT_CONFIG),
            "moderation_enabled": False,
            "tts_enabled": False,
            "network_tools_enabled": True,
        }
        self.service = SimpleNamespace(
            supports_model_timeout=True,
            complete=AsyncMock(return_value={"text": "看到了"}),
        )
        for obj, name, value in [
            (central, "available", Mock(return_value=True)),
            (central, "get_service", Mock(return_value=self.service)),
            (central, "resolve_selection", Mock(return_value=("", ""))),
            (main, "_personality_for", AsyncMock(return_value={"prompt": "伊蕾娜"})),
            (main, "_personal_context", Mock(return_value=(0, {}, "", ""))),
            (
                main.context,
                "window",
                Mock(
                    side_effect=lambda scope, text, cfg: (
                        [{"role": "user", "content": text}],
                        "",
                        0,
                    )
                ),
            ),
            (main.context, "schedule", Mock()),
            (main.store, "append_exchange", Mock()),
            (main.learning, "enqueue_exchange", Mock()),
            (
                vision,
                "download_images",
                AsyncMock(
                    side_effect=lambda urls: [
                        "data:img" + str(i) for i in range(len(urls))
                    ]
                ),
            ),
        ]:
            self.enterContext(patch.object(obj, name, value))

    async def test_quote_images(self):
        ev = event(
            parts=[ref_part("帮我搜索一下今天的新闻", [photo("old")])],
            attachments=[photo("new")],
        )
        with patch.object(main, "_profile_answer", side_effect=AssertionError):
            result = await main.reply_for_event(ev, main._event_text(ev), self.current)
        self.assertEqual(result, "看到了")
        args, opts = self.service.complete.await_args
        parts = args[0][-1]["content"]
        self.assertIn("帮我搜索", parts[0]["text"])
        self.assertIn("【本次提问】\n是什么意思", parts[0]["text"])
        self.assertIn("前 1 张", parts[0]["text"])
        self.assertEqual(
            [p["image_url"]["url"] for p in parts[1:]], ["data:img0", "data:img1"]
        )
        self.assertNotIn("example.org", str(args))
        self.assertNotIn("web_search", str(opts["tools"]))
        self.assertEqual(opts["model_timeout"], 60)
        self.assertEqual(main.store.append_exchange.call_args.args[1], "是什么意思")
        self.assertNotIn("帮我搜索", str(main.learning.enqueue_exchange.call_args))

    async def test_text(self):
        ev = event(ref=False)
        await main.reply_for_event(ev, main._event_text(ev), self.current)
        args, opts = self.service.complete.await_args
        self.assertEqual(args[0][-1]["content"], "是什么意思")
        self.assertEqual(opts["model_timeout"], 30)
        self.assertNotIn("引用原文", opts["system_prompt"])

    async def test_moderated(self):
        self.current.update(
            moderation_enabled=True, blocked_words=["禁止词"], blocked_response="拦截"
        )
        ev = event(parts=[ref_part("禁止词", [photo("a")])])
        self.assertEqual(await main.reply_for_event(ev, "看看", self.current), "拦截")
        vision.download_images.assert_not_called()
        self.service.complete.assert_not_called()

    async def test_image_timeout(self):
        self.service.complete.side_effect = TimeoutError("timeout")
        ev = event(parts=[ref_part("", [photo("img")])])
        result = await main.reply_for_event(ev, "看看", self.current)
        self.assertIn("看图", result)
        main.store.append_exchange.assert_not_called()
        vision.download_images.side_effect = vision.ImageInputError("HTTP 403")
        result = await main.reply_for_event(ev, "看看", self.current)
        self.assertIn("失效", result)
        main.store.append_exchange.assert_not_called()


class TestImages(unittest.TestCase):
    def test_large_rgba(self):
        buf = BytesIO()
        Image.new("RGBA", (3328, 4864), (50, 80, 90, 0)).save(buf, format="PNG")
        url = vision.image_data_url(buf.getvalue())
        img = base64.b64decode(url.split(",")[1])
        self.assertLessEqual(len(img), 1024**2)
        with Image.open(BytesIO(img)) as src:
            self.assertEqual(src.height, 1536)
            self.assertAlmostEqual(src.width / src.height, 3328 / 4864, places=3)
            self.assertEqual(src.getpixel((0, 0)), (255, 255, 255))

    def test_small_and_invalid(self):
        buf = BytesIO()
        Image.new("RGB", (72, 80), "red").save(buf, format="PNG")
        self.assertTrue(
            vision.image_data_url(buf.getvalue()).startswith("data:image/png")
        )
        with self.assertRaises(vision.ImageInputError):
            vision.image_data_url(b"\x89PNG\r\n\x1a\nbad")
        with (
            patch.object(vision, "MAX_PIXELS", 50),
            self.assertRaises(vision.ImageInputError),
        ):
            vision.image_data_url(buf.getvalue())
