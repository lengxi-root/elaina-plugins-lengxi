"""从 ElainaBot_v2 根目录运行 unittest discover。测试使用临时数据库和模拟服务。"""

from __future__ import annotations

import asyncio
import copy
import re
import shutil
import subprocess
import sys
import unittest
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
from typing import ClassVar
from unittest.mock import AsyncMock, patch

from core.plugin import decorators
from core.plugin._loader import _LoaderMixin

PLUGIN_DIR = Path(__file__).resolve().parents[1]
ANSWER = "我会带一把伞。"
SUGGESTIONS = ["要带外套吗？", "明天会放晴吗？", "你喜欢下雨吗？"]
RESULT = {"text": ANSWER, "structured": {"reply": ANSWER, "suggestions": SUGGESTIONS}}


class CompanionTest(unittest.IsolatedAsyncioTestCase):
    plugin: ClassVar[ModuleType]
    handlers: ClassVar[list[Callable]]
    load_hooks: ClassVar[list[Callable]]
    unload_hooks: ClassVar[list[Callable]]

    @classmethod
    def setUpClass(cls) -> None:
        # 与实际加载器一样把 main.py 作为包入口。隔离装饰器及插件的模块缓存。
        package = "_companion_regression"
        with ExitStack() as stack:
            for name in (
                "_pending_handlers",
                "_pending_on_load",
                "_pending_on_unload",
                "_pending_interceptors",
            ):
                stack.enter_context(patch.object(decorators, name, []))
            cls.plugin = _LoaderMixin._import_plugin(
                package, str(PLUGIN_DIR), str(PLUGIN_DIR / "main.py")
            )
            cls.handlers = [item["func"] for item in decorators._pending_handlers]
            cls.load_hooks = [fn for fn, _ in decorators._pending_on_load]
            cls.unload_hooks = [fn for fn, _ in decorators._pending_on_unload]

    @classmethod
    def tearDownClass(cls) -> None:
        module = cls.plugin
        for name in list(sys.modules):
            if name == module.__name__ or name.startswith(module.__name__ + "."):
                del sys.modules[name]
        delattr(sys.modules["plugins"], module.__name__.split(".")[-1])

    def setUp(self):
        plugin = self.plugin
        directory = self.enterContext(TemporaryDirectory())
        plugin.store.connect(directory)
        self.addCleanup(plugin.store.close)
        self.addCleanup(plugin.session.clear_runtime_state)
        self.addCleanup(plugin.learning.reset_runtime)
        self.addAsyncCleanup(plugin.context.stop)
        self.addCleanup(plugin.central.clear_runtime_state)
        self.config = plugin.config.validate(copy.deepcopy(plugin.config.DEFAULT_CONFIG))
        self.config.update(
            direct_stream_enabled=False,
            direct_suggest_enabled=True,
            moderation_enabled=False,
            affinity_enabled=False,
            reflection_enabled=False,
            meme_enabled=False,
            network_tools_enabled=False,
            tools_on_demand=True,
        )
        self.event = SimpleNamespace(
            appid="demo",
            user_id="u",
            is_group=False,
            is_direct=True,
            attachments=[],
            event_type="C2C_MESSAGE_CREATE",
            reply=AsyncMock(return_value={"id": "sent"}),
        )
        self.service = SimpleNamespace(
            available=lambda: True,
            config=lambda **kwargs: {
                "providers": [{"id": "test", "enabled": True, "models": ["small"]}]
            },
            supports_structured_output=True,
            supports_model_routing=True,
            supports_tool_stream=True,
            supports_parallel_tools=True,
            complete=AsyncMock(return_value=RESULT),
        )
        self.enterContext(patch.object(plugin.central, "get_service", return_value=self.service))

    def history(self):
        return self.plugin.store.history(self.plugin.user_context_scope(self.event), 20, 0)

    async def ask(self, question="出门要带什么？"):
        delivery = self.plugin.direct.DirectReply(self.event, self.config, question)
        return await self.plugin.reply_for_event(
            self.event, question, self.config, delivery=delivery
        )

    def test_loader_registers_entry_once(self):
        self.assertEqual(self.load_hooks, [self.plugin.initialize])
        self.assertEqual(self.unload_hooks, [self.plugin.cleanup])
        self.assertEqual(self.handlers.count(self.plugin.chat_message), 1)
        self.assertIn(self.plugin.remember_command, self.handlers)
        self.assertIs(self.plugin.services.central, self.plugin.central)

    async def test_single_request_preserves_selected_model_and_plain_history(self):
        self.config.update(provider_id="test", model_preference="small")
        self.assertEqual(await self.ask(), ANSWER)
        self.service.complete.assert_awaited_once()
        kw = self.service.complete.await_args.kwargs
        self.assertEqual(
            (kw["task_type"], kw["provider_id"], kw["model"]), ("chat", "test", "small")
        )
        self.assertIs(kw["response_schema"], self.plugin.direct.SUGGEST_SCHEMA)
        self.assertEqual(kw["response_text_field"], "reply")
        self.event.reply.assert_awaited_once_with(
            ANSWER, suggest_prompt=[{"text": s} for s in SUGGESTIONS]
        )
        self.assertEqual([row["content"] for row in self.history()], ["出门要带什么？", ANSWER])

    async def test_stream_only_shows_final_deltas_and_done_suggestions(self):
        received = []
        prompts = []
        calls = []

        async def stream(messages, **options):
            calls.append(options)
            yield {"type": "tool_start", "text": "工具参数"}
            yield {"type": "tool_end", "text": "中间结果"}
            yield {"type": "delta", "text": ANSWER[:2]}
            yield {"type": "delta", "text": ANSWER[2:]}
            yield {"type": "text_done", "structured": {"suggestions": ["错一", "错二", "错三"]}}
            yield {"type": "done", "structured": RESULT["structured"]}

        async def send(chunks, *, suggest_prompt):
            async for chunk in chunks:
                received.append(chunk)
            prompts.extend(await suggest_prompt("".join(received)))
            return {"id": "streamed"}

        self.config.update(direct_stream_enabled=True, tools_on_demand=False)
        self.event.reply_stream = send
        self.service.stream_complete = stream
        self.assertEqual(await self.ask(), ANSWER)
        self.assertEqual(len(calls), 1)
        self.assertIn("get_server_time", calls[0]["parallel_tool_names"])
        self.assertEqual("".join(received), ANSWER)
        self.assertEqual([p["text"] for p in prompts], SUGGESTIONS)
        self.service.complete.assert_not_awaited()
        self.event.reply.assert_not_awaited()

    async def test_legacy_service_omits_optional_arguments(self):
        self.service.supports_structured_output = False
        self.service.supports_model_routing = False
        self.service.supports_parallel_tools = False
        self.service.complete.return_value = {"text": ANSWER}
        await self.ask()
        kw = self.service.complete.await_args.kwargs
        self.assertFalse(
            {"task_type", "parallel_tool_names", "response_schema", "response_text_field"}
            & kw.keys()
        )
        self.event.reply.assert_awaited_once_with(ANSWER)

    async def test_invalid_suggestions_do_not_start_a_second_request(self):
        self.service.complete.return_value = {
            "text": ANSWER,
            "structured": {"reply": ANSWER, "suggestions": ["重复", "重复", "再来一条"]},
        }
        await self.ask()
        self.service.complete.assert_awaited_once()
        self.event.reply.assert_awaited_once_with(ANSWER)

    async def test_interrupted_stream_is_not_saved_or_replayed(self):
        received = []

        async def stream(messages, **options):
            yield {"type": "delta", "text": "尚未完成"}
            raise TimeoutError

        async def send(chunks, *, suggest_prompt):
            async for chunk in chunks:
                received.append(chunk)
            self.assertIsNone(await suggest_prompt("".join(received)))

        self.config.update(direct_stream_enabled=True)
        self.event.reply_stream = send
        self.service.stream_complete = stream
        with self.assertRaises(self.plugin.direct.DeliveryError):
            await self.ask()
        self.assertEqual(received[0], "尚未完成")
        self.assertEqual(self.history(), [])
        self.service.complete.assert_not_awaited()
        self.event.reply.assert_not_awaited()

    async def test_public_tool_selection_is_deferred_to_central_routing(self):
        self.service.supports_public_tool_selection = True
        self.config["enabled_model_tools"] = ["weather"]
        await self.ask()
        options = self.service.complete.await_args.kwargs
        self.assertEqual(options["public_tool_ids"], ["weather"])
        self.assertTrue(options["enable_public_tools"])
        self.assertTrue(callable(options["before_public_tool"]))
        self.assertNotIn("tool_weather", [t["function"]["name"] for t in options["tools"] or []])

    async def test_parallel_tools_share_review_and_output_waits(self):
        self.config.update(moderation_enabled=True, tools_on_demand=False)
        order = []

        async def complete(messages, **options):
            if options["task_type"] == "review":
                order.append("review")
                await asyncio.sleep(0)
                return {"text": "安全"}
            call = options["tool_handler"]
            await asyncio.gather(call("get_server_time", {}), call("get_server_time", {}))
            order.append("tools")
            return RESULT

        self.service.complete.side_effect = complete
        await self.ask()
        self.assertEqual(order, ["review", "tools", "review"])
        self.assertIn(SUGGESTIONS[0], self.service.complete.await_args.args[0][0]["content"])
        self.event.reply.assert_awaited_once()

    async def test_context_retry_never_replays_executed_tool(self):
        self.config.update(tools_on_demand=False)
        scope = self.plugin.user_context_scope(self.event)
        self.plugin.store.append_exchange(scope, "先前的问题", "先前的回答")

        async def complete(messages, **options):
            await options["tool_handler"]("get_server_time", {})
            raise ValueError("context length")

        self.service.complete.side_effect = complete
        with self.assertRaisesRegex(ValueError, "context length"):
            await self.ask()
        self.service.complete.assert_awaited_once()
        self.event.reply.assert_not_awaited()
        self.assertEqual(len(self.history()), 2)

    async def test_file_extract_is_transient(self):
        self.config.update(native_files_enabled=True)
        self.service.supports_native_ai = True
        self.service.understand_file = AsyncMock(return_value={"text": "文档示例片段"})
        self.event.attachments = [
            {"content_type": "application/pdf", "url": "https://example.test/notes.pdf"}
        ]
        with patch.object(
            self.plugin.attachments, "_download", AsyncMock(return_value=b"local sample")
        ):
            await self.ask("概括这份文件")
        content = self.service.complete.await_args.args[0][-1]["content"]
        self.assertIn("文档示例片段", content)
        self.assertNotIn("example.test", content)
        self.assertEqual(self.history()[0]["content"], "概括这份文件")

    async def test_new_local_tool_needs_selection_and_is_serial_by_default(self):
        runtime = self.plugin.services.tool_runtime
        handler = AsyncMock(return_value={"ok": True})
        audit = AsyncMock()
        tools = runtime.TurnTools(
            self.plugin.central.ModelTarget(self.service, "", ""),
            {},
            {},
            None,
            [{"function": {"name": "example"}}],
            before_tool=audit,
            moderate_output=AsyncMock(),
        )
        with patch.dict(runtime.HANDLERS, {"example": runtime.ToolHandler(handler)}):
            self.assertFalse((await tools.call("get_server_time", {}))["ok"])
            self.assertTrue((await tools.call("example", {}))["ok"])
            self.assertEqual(tools.options()["parallel_tool_names"], [])
        handler.assert_awaited_once_with(tools, "example", {})
        audit.assert_awaited_once()

    async def test_only_background_tasks_can_use_batch(self):
        central = self.plugin.central
        self.config["native_batch_enabled"] = True
        self.service.supports_native_ai = True
        with patch.object(
            self.plugin.background, "submit", AsyncMock(return_value="批处理结果")
        ) as batch:
            self.assertEqual(
                await central.compress_context(self.config, [{"role": "user", "content": "闲聊"}]),
                "批处理结果",
            )
            await central.aux_text(
                self.config,
                system_prompt="反思",
                payload={},
                consumer_plugin="ai_companion_reflection",
            )
            await central.generate_proactive(self.config, {}, instruction="问候")
        self.assertEqual(batch.await_count, 2)
        self.service.complete.assert_awaited_once()
        self.assertEqual(self.service.complete.await_args.kwargs["task_type"], "chat")

    async def test_delivery_rejects_failed_or_unconfirmed_and_never_learns(self):
        plugin = self.plugin
        with patch.object(plugin.learning, "enqueue_exchange") as learn:
            for receipt in ({"code": 400, "message": "拒绝"}, None, False, RuntimeError("失败")):
                with self.subTest(receipt=receipt):
                    self.event.reply = AsyncMock(side_effect=[receipt])
                    with self.assertRaises(RuntimeError):
                        await self.ask()
                    self.event.reply.assert_awaited_once()
                    self.assertEqual(self.history(), [])
            learn.assert_not_called()
        confirmed = plugin.services.receipts.confirmed
        self.assertIsNone(confirmed(None))
        self.assertIs(confirmed((True, {}, {})), True)
        self.assertIs(confirmed((False, {"code": 400}, {})), False)
        self.service.supports_native_ai = True
        self.service.synthesize = AsyncMock(return_value={"audio": b"sample"})
        self.event.reply_voice = AsyncMock(return_value={"code": 400, "message": "拒绝"})
        result = await plugin.native.voice(
            self.service, {"text": "早上好"}, {"event": self.event}, self.config
        )
        self.assertFalse(result["sent"])

    async def test_group_writes_after_successful_send_only(self):
        plugin = self.plugin
        self.config["group_enabled"] = True
        self.event.is_group = True
        self.event.group_id = "g"
        self.event.event_type = "GROUP_AT_MESSAGE_CREATE"
        self.event.content = "下雨了"
        receipts = iter([{"code": 400}, {"id": "ok"}])

        async def send(text, **options):
            self.assertTrue(text.startswith("<@u>"))
            self.assertEqual([], self.history())
            return next(receipts)

        self.event.reply.side_effect = send
        with (
            patch.object(plugin.config, "load", return_value=self.config),
            patch.object(plugin.config, "get_value", return_value=True),
            patch.object(plugin.learning, "enqueue_exchange") as learn,
        ):
            await plugin.chat_message(self.event, None)
            self.assertEqual([], self.history())
            learn.assert_not_called()
            await plugin.chat_message(self.event, None)
            learn.assert_called_once()
        self.assertEqual(self.event.reply.await_count, 2)
        self.assertEqual(len(self.history()), 2)

    async def test_legacy_stream_needs_no_extra_suggestion_packet(self):
        self.config["direct_stream_enabled"] = True
        self.service.supports_structured_output = False

        async def stream(messages, **options):
            yield {"type": "delta", "text": ANSWER}
            yield {"type": "done"}

        async def send(chunks, **options):
            self.assertNotIn("suggest_prompt", options)
            self.assertEqual([part async for part in chunks], [ANSWER])
            return {"id": "done"}

        self.service.stream_complete = stream
        self.event.reply_stream = send
        self.assertEqual(await self.ask(), ANSWER)
        self.assertEqual(len(self.history()), 2)

    async def test_clear_during_model_or_send_drops_late_writes(self):
        plugin = self.plugin
        scope = plugin.user_context_scope(self.event)
        memory = plugin.user_memory_scope(self.event)
        self.config.update(reflection_enabled=True, reflection_every_n=4)
        await self.ask("旧问题")
        self.assertIn(scope, plugin.learning._PAIR_BUFFER)
        plugin.store.add_memory(memory, "保留长期记忆")

        async def clear_while_generating(*args, **kwargs):
            await plugin.clear_command(self.event, None)
            return RESULT

        self.service.complete.side_effect = clear_while_generating
        self.assertEqual(await self.ask("延迟问题"), "")
        self.assertNotIn(scope, plugin.learning._PAIR_BUFFER)
        self.assertEqual([], self.history())
        self.assertTrue(plugin.store.has_memory(memory, "保留长期记忆"))
        self.service.complete.side_effect = None

        async def clear_while_sending(*args, **kwargs):
            plugin.store.clear()
            return {"id": "ok"}

        self.event.reply.side_effect = clear_while_sending
        await self.ask()
        self.assertEqual([], self.history())
        self.assertNotIn(scope, plugin.learning._PAIR_BUFFER)
        self.assertFalse(plugin.store.append_exchange(scope, "旧", "旧", expected_context=0))

    async def test_inflight_reflection_respects_both_reset_and_clear(self):
        plugin = self.plugin
        scope = plugin.user_context_scope(self.event)
        memory = plugin.user_memory_scope(self.event)
        item = {"scope": scope, "memory_scope": memory, "pairs": [{"user": "你好", "bot": "早"}]}
        self.config.update(reflection_enabled=True, affinity_enabled=True, learning_enabled=False)
        answer = '{"portrait":"旧画像","affinity_delta":3}'
        with patch.object(plugin.config, "load", return_value=self.config):
            for reset in (lambda: plugin.store.reset_user_state(memory), lambda: plugin.store.clear(scope)):
                item["memory_revision"] = plugin.store.learning_revision(memory)
                item["context_version"] = plugin.store.context_revision(scope)

                async def delayed(*args, callback=reset, **kwargs):
                    callback()
                    return answer

                with patch.object(plugin.central, "aux_text", delayed):
                    await plugin.learning._process_reflection(item)
                self.assertEqual(plugin.store.get_portrait(memory), "")
                self.assertEqual(plugin.store.get_user_state(memory)["affinity"], 20)
            item["context_version"] = plugin.store.context_revision(scope)
            with patch.object(plugin.central, "aux_text", AsyncMock(return_value=answer)):
                await plugin.learning._process_reflection(item)
            self.assertEqual(plugin.store.get_portrait(memory), "旧画像")

    async def test_summary_rebuilds_only_unexpired_rows_and_keeps_source_age(self):
        plugin = self.plugin
        self.config["context_expire_seconds"] = 60
        store = plugin.store
        first = store.append("s", "user", "旧")
        last = store.append("s", "user", "新")
        calls = []

        async def compress(config, batch, summary):
            calls.append([row["content"] for row in batch])
            with store._conn() as db:
                db.execute("UPDATE messages SET created_at=created_at-120 WHERE id=?", (first,))
            return "".join(calls[-1])

        with patch.object(plugin.central, "compress_context", compress):
            await plugin.context._summarize("s", last + 1, self.config)
        self.assertEqual(calls, [["旧", "新"], ["新"]])
        self.assertEqual(store.get_summary("s", 60), "新")
        source = store._conn().execute("SELECT created_at FROM messages WHERE id=?", (last,)).fetchone()
        saved = store._conn().execute("SELECT updated_at FROM context_summaries WHERE scope='s'").fetchone()
        self.assertEqual(saved[0], source[0])

    async def test_expired_entire_summary_is_discarded(self):
        plugin = self.plugin
        self.config["context_expire_seconds"] = 60
        key = plugin.store.append("s", "user", "旧")

        async def compress(config, batch, summary):
            with plugin.store._conn() as db:
                db.execute("UPDATE messages SET created_at=created_at-61")
            return "已失效"

        with patch.object(plugin.central, "compress_context", compress):
            await plugin.context._summarize("s", key + 1, self.config)
        self.assertEqual(plugin.store.get_summary("s"), "")

    async def test_paginated_memory_can_be_corrected_and_deleted(self):
        plugin = self.plugin
        memory = plugin.user_memory_scope(self.event)
        for i in range(31):
            plugin.store.add_memory(memory, f"记忆{i}", limit=100)
        await plugin.memories_command(self.event, re.match(r"(4)", "4"))
        text = self.event.reply.await_args.args[0]
        self.assertIn("第 4/4 页", text)
        self.assertIn("ID 1 [手动] 记忆0", text)
        self.assertEqual(plugin.store.correct_memory(memory, 1, "新记录"), 1)
        self.assertTrue(plugin.store.has_memory(memory, "新记录"))
        self.assertEqual(plugin.store.forget_memory(memory, 1), 1)
        self.assertNotIn(1, [row["id"] for row in plugin.store.memories([memory], 100)])

    async def test_voice_before_document_and_expired_quote(self):
        plugin = self.plugin
        self.config.update(native_asr_enabled=True, native_files_enabled=True)
        self.service.supports_native_ai = True
        self.service.transcribe = AsyncMock(return_value={"text": "何时开始？"})
        self.service.understand_file = AsyncMock(return_value={"text": "明天"})
        pdf = {"url": "https://example.test/f.pdf", "content_type": "application/pdf"}
        with (
            patch.object(plugin.attachments, "_download", AsyncMock(return_value=b"sample")),
            patch.object(plugin.quotes, "resolve", AsyncMock(return_value=plugin.quotes.Quote("", []))),
        ):
            for ext in ("mpga", "mpeg"):
                audio = {"url": f"https://example.test/f.{ext}", "content_type": "audio/mpeg"}
                self.event.attachments = [pdf, audio] if ext == "mpga" else [audio, pdf]
                self.assertEqual(await self.ask("[语音]"), ANSWER)
                self.assertEqual(self.service.transcribe.await_args.kwargs["filename"], f"voice.{ext}")
                prompt = self.service.understand_file.await_args.kwargs["prompt"]
                self.assertIn("何时开始？", prompt)
                self.assertNotIn("[语音]", prompt)
            self.event.attachments = [pdf]
            self.assertEqual(await self.ask("新的问题"), ANSWER)
        self.assertEqual(self.service.understand_file.await_count, 3)
        self.assertNotIn("example.test", str(self.history()))

    def test_quoted_media_placeholders_hide_temporary_urls(self):
        quote = self.plugin.quotes._parse(
            [{"content": "[语音]https://example.test/voice?a=1&b=2\n其他文本"}]
        )
        self.assertNotIn("example.test", quote.text)
        self.assertIn("其他文本", quote.text)

    async def test_busy_summary_slots_keep_latest_pending_marker(self):
        context = self.plugin.context
        release = asyncio.Event()
        started = asyncio.Event()
        calls = []

        async def summarize(scope, before, config):
            calls.append((scope, before))
            if scope == "c":
                started.set()
            else:
                await release.wait()

        with patch.object(context, "_summarize", summarize):
            for scope in ("a", "b", "c"):
                context.schedule(scope, 1, self.config)
            context.schedule("c", 3, self.config)
            await asyncio.sleep(0)
            self.assertEqual(context.pending_count(), 3)
            self.assertEqual(calls, [("a", 1), ("b", 1)])
            release.set()
            await asyncio.wait_for(started.wait(), 2)
        self.assertEqual(calls[-1], ("c", 3))

    async def test_later_users_start_without_waiting_for_first_batch(self):
        plugin = self.plugin
        queue: asyncio.Queue[dict] = asyncio.Queue()
        release = asyncio.Event()
        ninth = asyncio.Event()
        calls = []

        async def reflect(item):
            calls.append(item["i"])
            if item["i"] == 8:
                ninth.set()
            await release.wait()

        with (
            patch.object(plugin.learning, "_QUEUE", queue),
            patch.object(plugin.config, "get_value", return_value=True),
            patch.object(plugin.learning, "_process_reflection", reflect),
        ):
            worker = asyncio.create_task(plugin.learning._worker())
            try:
                for i in range(9):
                    await queue.put({"memory_scope": str(i), "i": i})
                await queue.put({"memory_scope": "0", "i": 9})
                await asyncio.wait_for(ninth.wait(), 2)
                self.assertEqual(plugin.learning.pending_count(), 10)
                self.assertNotIn(9, calls)
                release.set()
                await asyncio.wait_for(queue.join(), 2)
                self.assertEqual(calls[-1], 9)
                self.assertEqual(plugin.learning.pending_count(), 0)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    async def test_model_only_pins_to_nondefault_provider(self):
        providers = [
            {"id": "a", "enabled": True, "models": ["same", "a1"]},
            {"id": "b", "enabled": True, "models": ["same", "b1"]},
            {"id": "c", "enabled": False, "models": ["c1"]},
        ]
        catalog = {"active_provider": "a", "providers": providers}
        self.service.config = lambda **kwargs: catalog
        central = self.plugin.central
        self.assertEqual(central.resolve_selection("", "same"), ("", "same"))
        self.assertEqual(central.resolve_selection("", "b1"), ("b", "b1"))
        self.assertEqual(central.resolve_selection("", "c1"), ("", ""))
        self.config["model_preference"] = "b1"
        await self.ask()
        self.assertEqual(self.service.complete.await_args.kwargs["provider_id"], "b")
        providers.pop(1)
        refreshed = await central.refresh_models("b")
        self.assertIn("b", refreshed["errors"])
        self.assertEqual(refreshed["providers"], catalog["providers"])
        self.assertEqual(central.resolve_selection("b", "b1"), ("", ""))

    async def test_nondefault_owners_use_priority_and_save_only_one_card(self):
        versions = {"provider:b": "rev1", "provider:c": "rev2"}
        catalog = {
            "active_provider": "a",
            "providers": [
                {"id": "a", "enabled": True, "models": ["a1"]},
                {"id": "b", "enabled": True, "models": ["shared"], "priority": 50},
                {"id": "c", "enabled": True, "models": ["shared"], "priority": 60, "base_url": "http://localhost/v1"},
            ],
            "revisions": versions,
        }
        self.service.supports_provider_revisions = True
        self.service.config = lambda **kwargs: catalog
        self.service.save = AsyncMock(return_value=catalog)
        central = self.plugin.central
        self.assertEqual(central.resolve_selection("", "shared"), ("c", "shared"))
        await central.set_default_model("c", "shared")
        self.service.save.assert_awaited_once_with(
            {
                "provider": {"id": "c", "base_url": "http://localhost/v1", "model": "shared"},
                "revisions": versions,
            },
            section="providers",
        )

    async def run_batch(self, status, errors=None, *, override=False):
        central = self.plugin.central
        self.config.update(
            native_batch_enabled=True,
            provider_id="test",
            model_preference="small",
            reflection_provider_id="test",
            reflection_model="small",
            native_batch_provider_id="batch-only" if override else "",
            native_batch_model="batch-model" if override else "",
        )
        self.service.supports_native_ai = True
        self.service.complete.reset_mock()
        requests = []

        async def submit(rows, **options):
            requests.extend(rows)
            return {"id": "batch", "status": status}

        async def results(batch_id, **options):
            return {
                "results": [{"custom_id": requests[0]["custom_id"], "text": "取回历史摘要"}],
                "errors": errors or [],
            }

        self.service.batch_submit = AsyncMock(side_effect=submit)
        self.service.batch_results = AsyncMock(side_effect=results)
        tasks = [central.compress_context(self.config, [{"role": "user", "content": "摘要"}])]
        for consumer in ("ai_companion_reflection", "ai_companion_slang"):
            tasks.append(
                central.aux_text(
                    self.config, system_prompt="辅助任务", payload={}, consumer_plugin=consumer
                )
            )
        output = await asyncio.gather(*tasks)
        self.service.batch_submit.assert_awaited_once()
        self.service.batch_results.assert_awaited_once()
        options = self.service.batch_submit.await_args.kwargs
        self.assertEqual(options["provider_id"], self.config["native_batch_provider_id"])
        self.assertEqual(options["model"], self.config["native_batch_model"])
        self.assertEqual(len(requests), 3)
        self.assertEqual(output[0], "取回历史摘要")
        return output

    async def test_expired_batch_recovers_success_and_only_retries_missing(self):
        output = await self.run_batch("expired", {"data": [{"code": "expired", "line": 2}]})
        self.assertEqual(output[1:], [ANSWER, ANSWER])
        self.assertEqual(self.service.complete.await_count, 2)

    async def test_cancelled_batch_and_task_errors_do_not_replay(self):
        output = await self.run_batch("cancelled", override=True)
        self.assertEqual(output[1:], ["", ""])
        self.service.complete.assert_not_awaited()
        output = await self.run_batch("failed", [{"code": "invalid", "line": None}])
        self.assertEqual(output[1:], ["", ""])
        self.service.complete.assert_not_awaited()

    async def test_combined_review_timeout_blocks_without_second_review(self):
        self.config.update(moderation_enabled=True, batch_review_enabled=True, review_timeout_seconds=0.02)

        async def delayed(*args):
            await asyncio.sleep(1)
            return {"available": True, "flagged": False}

        with patch.object(self.plugin.central, "moderate_exchange", AsyncMock(side_effect=delayed)) as audit:
            self.assertEqual(await self.ask(), self.config["blocked_response"])
        audit.assert_awaited_once()
        self.event.reply.assert_not_awaited()
        self.assertEqual(self.history(), [])

    async def test_combined_rejection_sends_only_approved_answer_once(self):
        self.config.update(moderation_enabled=True, batch_review_enabled=True)
        checks = [{"available": True, "flagged": True}, {"available": True, "flagged": False}]
        with patch.object(self.plugin.central, "moderate_exchange", AsyncMock(side_effect=checks)) as audit:
            self.assertEqual(await self.ask(), ANSWER)
        self.assertEqual(audit.await_count, 2)
        self.assertIn(SUGGESTIONS[0], audit.await_args_list[0].args[-1])
        self.assertEqual(ANSWER, audit.await_args_list[1].args[-1])
        self.event.reply.assert_awaited_once_with(ANSWER)

    async def test_central_reports_review_queue_timeout(self):
        class QueueTimeoutError(RuntimeError):
            category = "queue_timeout"

        self.config.update(moderation_enabled=True, batch_review_enabled=True)
        self.service.complete.side_effect = [RESULT, QueueTimeoutError()]
        self.assertEqual(await self.ask(), self.config["blocked_response"])
        self.assertEqual(self.service.complete.await_count, 2)
        self.event.reply.assert_not_awaited()

    async def test_failed_final_qq_stream_receipt_is_not_committed(self):
        self.config.update(direct_stream_enabled=True, direct_suggest_enabled=False)

        async def stream(*args, **kwargs):
            yield {"type": "delta", "text": ANSWER}
            yield {"type": "done"}

        async def reject(chunks, **kwargs):
            self.assertEqual([part async for part in chunks], [ANSWER])
            return {"code": 500, "message": "未送达"}

        self.service.stream_complete = stream
        self.event.reply_stream = reject
        with self.assertRaises(self.plugin.direct.DeliveryError):
            await self.ask()
        self.event.reply.assert_not_awaited()
        self.assertEqual(self.history(), [])

    async def test_stopping_new_batch_unblocks_waiter_without_replay(self):
        plugin = self.plugin
        self.config["native_batch_enabled"] = True
        self.service.supports_native_ai = True
        self.service.batch_submit = AsyncMock()
        waiter = asyncio.create_task(
            plugin.central.compress_context(self.config, [{"role": "user", "content": "摘要"}])
        )
        await asyncio.sleep(0)
        await plugin.background.stop()
        self.assertEqual(await asyncio.wait_for(waiter, 1), "")
        self.service.complete.assert_not_awaited()
        self.service.batch_submit.assert_not_awaited()

    async def test_batch_result_download_failure_retries_only_download(self):
        self.config["native_batch_enabled"] = True
        self.service.supports_native_ai = True
        self.service.batch_submit = AsyncMock(return_value={"id": "b", "status": "completed"})
        self.service.batch_results = AsyncMock(side_effect=TimeoutError)
        summary = await self.plugin.central.compress_context(
            self.config, [{"role": "user", "content": "摘要"}]
        )
        self.assertEqual(summary, "")
        self.service.batch_submit.assert_awaited_once()
        self.assertEqual(self.service.batch_results.await_count, 3)
        self.service.complete.assert_not_awaited()

    async def test_clear_before_first_stream_delta_suppresses_stale_reply(self):
        plugin = self.plugin
        self.config.update(direct_stream_enabled=True, direct_suggest_enabled=False)
        received = []

        async def stream(*args, **kwargs):
            await plugin.clear_command(self.event, None)
            yield {"type": "delta", "text": "已清空的旧结果"}
            yield {"type": "done"}

        async def send(chunks):
            received.extend([part async for part in chunks])
            return {"id": "ok"}

        self.service.stream_complete = stream
        self.event.reply_stream = send
        await self.ask()
        self.assertEqual(received, [])
        self.assertEqual(self.history(), [])

    async def test_clear_before_tool_drops_old_action(self):
        plugin = self.plugin
        self.config.update(tools_on_demand=False)

        async def complete(messages, **options):
            await plugin.clear_command(self.event, None)
            await options["tool_handler"]("get_server_time", {})
            return RESULT

        self.service.complete.side_effect = complete
        with patch.object(plugin.central.time_tool, "run") as run:
            self.assertEqual(await self.ask(), "")
        run.assert_not_called()
        self.assertEqual(self.history(), [])

    async def test_delayed_quote_does_not_reorder_same_user_messages(self):
        entered, release = asyncio.Event(), asyncio.Event()
        second = copy.copy(self.event)
        second.reply = AsyncMock(return_value={"id": "second"})

        async def resolve(event):
            if event is self.event:
                entered.set()
                await release.wait()

        with patch.object(self.plugin.quotes, "resolve", resolve):
            first = asyncio.create_task(self.ask("先提问"))
            await asyncio.wait_for(entered.wait(), 1)
            later = asyncio.create_task(self.plugin.reply_for_event(
                second, "再提问", self.config,
                delivery=self.plugin.direct.DirectReply(second, self.config, "再提问"),
            ))
            try:
                await asyncio.wait_for(asyncio.shield(later), 0.15)
            except TimeoutError:
                pass
            finally:
                release.set()
                await asyncio.gather(first, later)
        self.assertEqual([row["content"] for row in self.history()[::2]], ["先提问", "再提问"])

    async def test_partial_stream_consumption_never_commits_as_full_answer(self):
        self.config.update(direct_stream_enabled=True, direct_suggest_enabled=False)

        async def stream(*args, **kwargs):
            yield {"type": "delta", "text": "只收到开头"}
            yield {"type": "delta", "text": "结尾"}
            yield {"type": "done"}

        async def send(chunks):
            await anext(chunks)
            return {"id": "partial"}

        self.service.stream_complete = stream
        self.event.reply_stream = send
        with self.assertRaises(self.plugin.direct.DeliveryError):
            await self.ask()
        self.assertEqual([], self.history())

    async def test_rejected_voice_is_not_used_to_query_document(self):
        plugin = self.plugin
        self.config.update(native_asr_enabled=True, native_files_enabled=True, moderation_enabled=True)
        self.service.supports_native_ai = True
        self.service.transcribe = AsyncMock(return_value={"text": "待审核的语音"})
        self.service.understand_file = AsyncMock(return_value={"text": "文档内容"})
        self.event.attachments = [
            {"url": "https://example.test/file.pdf", "content_type": "application/pdf"},
            {"url": "https://example.test/audio.mp3", "content_type": "audio/mpeg"},
        ]
        checks = [{"available": True, "flagged": False}, {"available": True, "flagged": True}]
        with (
            patch.object(plugin.attachments, "_download", AsyncMock(return_value=b"sample")),
            patch.object(plugin.central, "moderate_input", AsyncMock(side_effect=checks)),
        ):
            self.assertEqual(await self.ask("[语音]"), self.config["blocked_response"])
        self.service.understand_file.assert_not_awaited()
        self.service.complete.assert_not_awaited()
        self.assertEqual(self.history(), [])

    async def test_audio_mime_overrides_opaque_download_name(self):
        plugin = self.plugin
        self.config.update(native_asr_enabled=True)
        self.service.supports_native_ai = True
        self.service.transcribe = AsyncMock(return_value={"text": "几点出门？"})
        with patch.object(plugin.attachments, "_download", AsyncMock(return_value=b"sample")):
            for fmt in ("flac", "mp3", "m4a", "webm"):
                self.event.attachments = [
                    {"url": "https://example.test/media.bin", "content_type": "audio/" + fmt}
                ]
                self.assertEqual(await self.ask("[语音]"), ANSWER)
                self.assertEqual(self.service.transcribe.await_args.kwargs["filename"], "voice." + fmt)

    async def test_rejected_combined_review_requires_successful_recheck(self):
        self.config.update(moderation_enabled=True, batch_review_enabled=True)
        checks = [
            {"available": True, "flagged": True},
            {"available": False, "flagged": False, "error": "服务暂不可用"},
        ]
        with patch.object(self.plugin.central, "moderate_exchange", AsyncMock(side_effect=checks)):
            self.assertEqual(await self.ask(), self.config["blocked_response"])
        self.event.reply.assert_not_awaited()
        self.assertEqual(self.history(), [])

    async def test_transient_batch_status_error_does_not_cancel_finished_work(self):
        self.config.update(native_batch_enabled=True)
        self.service.supports_native_ai = True
        self.service.batch_submit = AsyncMock(return_value={"id": "b", "status": "in_progress"})
        self.service.batch_status = AsyncMock(side_effect=[TimeoutError(), {"id": "b", "status": "completed"}])
        self.service.batch_cancel = AsyncMock(return_value={"status": "cancelled"})

        async def results(*args, **kwargs):
            row = self.service.batch_submit.await_args.args[0][0]
            return {"results": [{"custom_id": row["custom_id"], "text": "成功摘要"}]}

        self.service.batch_results = AsyncMock(side_effect=results)
        with patch.object(self.plugin.background.asyncio, "sleep", AsyncMock()):
            summary = await self.plugin.central.compress_context(self.config, [{"role": "user", "content": "摘要"}])
        self.assertEqual(summary, "成功摘要")
        self.service.batch_submit.assert_awaited_once()
        self.service.batch_cancel.assert_not_awaited()
        self.service.complete.assert_not_awaited()

    @unittest.skipUnless(shutil.which("node"), "面板脚本测试需要 Node.js")
    def test_model_panel_uses_same_priority_as_backend(self):
        panel = (PLUGIN_DIR / "assets/panel.html").read_text("utf8")
        script = """
        const state={shared_ai:{active_provider:"a",providers:[
            {id:"a",enabled:true,models:["main"]},
            {id:"b",enabled:true,models:["shared"],priority:50},
            {id:"c",enabled:true,models:["shared"],priority:60}
        ]}};
        const fields={model_preference:{value:"shared"},provider_id:{value:""}};
        const $=id=>fields[id],esc=String;
        """ + panel[panel.index("function providers()"):panel.index("function providerCard(")] + (
            panel[panel.index("function bindChatModel()"):panel.index("function renderModels()")]
        ) + """
        bindChatModel();
        require("node:assert/strict").equal(state.provider_id,"c");
        """
        subprocess.run(["node", "-"], input=script.encode(), check=True, capture_output=True, timeout=10)

    async def test_clear_frees_inflight_learning_without_waiting_for_old_batch(self):
        plugin = self.plugin
        learning = plugin.learning
        scope = plugin.user_context_scope(self.event)
        memory = plugin.user_memory_scope(self.event)
        self.config.update(
            native_batch_enabled=True, reflection_enabled=True, affinity_enabled=True,
            reflection_every_n=1, reflection_min_interval_seconds=0, learning_enabled=False,
        )
        started, finished = asyncio.Event(), asyncio.Event()
        queue: asyncio.Queue[dict] = asyncio.Queue()

        async def reflect(config, **kwargs):
            if kwargs["payload"]["pairs"][0]["user"] == "旧问题":
                started.set()
                await asyncio.Event().wait()
            finished.set()
            return '{"affinity_delta":1}'

        with (
            patch.object(learning, "_QUEUE", queue),
            patch.object(plugin.config, "load", return_value=self.config),
            patch.object(plugin.config, "get_value", return_value=True),
            patch.object(plugin.central, "aux_text", reflect),
        ):
            worker = asyncio.create_task(learning._worker())
            try:
                learning.enqueue_exchange(scope, memory, "", "", "旧问题", "好", self.config)
                await asyncio.wait_for(started.wait(), 1)
                await plugin.clear_command(self.event, None)
                learning.enqueue_exchange(
                    scope, memory, "", "", "新问题", "好", self.config,
                    context_version=plugin.store.context_revision(scope),
                )
                await asyncio.wait_for(finished.wait(), 1)
                await asyncio.wait_for(queue.join(), 1)
                self.assertEqual(learning.pending_count(), 0)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    async def test_reset_profile_drops_learning_throttle_and_buffer(self):
        plugin = self.plugin
        scope = plugin.user_context_scope(self.event)
        memory = plugin.user_memory_scope(self.event)
        self.config.update(reflection_enabled=True, reflection_every_n=1, reflection_min_interval_seconds=600)
        queue: asyncio.Queue[dict] = asyncio.Queue()
        with patch.object(plugin.learning, "_QUEUE", queue):
            plugin.learning.enqueue_exchange(scope, memory, "", "", "旧问题", "好", self.config)
            queue.get_nowait()
            queue.task_done()
            plugin.learning.enqueue_exchange(scope, memory, "", "", "尚未反思", "好", self.config)
            request = SimpleNamespace(json=AsyncMock(return_value={"scope": memory}))
            await plugin.webpanel._reset_affinity(request)
            plugin.learning.enqueue_exchange(
                scope, memory, "", "", "新问题", "好", self.config,
                memory_revision=plugin.store.learning_revision(memory),
            )
            self.assertEqual(queue.qsize(), 1)
            self.assertEqual([row["user"] for row in queue.get_nowait()["pairs"]], ["新问题"])

    async def test_reset_during_delivery_does_not_spend_new_learning_window(self):
        plugin = self.plugin
        memory = plugin.user_memory_scope(self.event)
        self.config.update(reflection_enabled=True, reflection_every_n=1, reflection_min_interval_seconds=600)

        async def reset(*args, **kwargs):
            await plugin.webpanel._reset_affinity(SimpleNamespace(json=AsyncMock(return_value={"scope": memory})))
            return {"id": "sent"}

        queue: asyncio.Queue[dict] = asyncio.Queue()
        with patch.object(plugin.learning, "_QUEUE", queue):
            self.event.reply.side_effect = reset
            await self.ask("旧问题")
            self.event.reply.side_effect = None
            await self.ask("新问题")
            self.assertEqual(queue.qsize(), 1)
            self.assertEqual(queue.get_nowait()["pairs"][0]["user"], "新问题")

    async def test_old_framework_can_stream_when_service_cannot_suggest(self):
        self.service.supports_structured_output = False
        self.config.update(direct_stream_enabled=True, direct_suggest_enabled=True)
        received = []

        async def stream(*args, **kwargs):
            yield {"type": "delta", "text": ANSWER}
            yield {"type": "done"}

        async def send(chunks):
            received.extend([part async for part in chunks])
            return {"id": "sent"}

        self.service.stream_complete = stream
        self.event.reply_stream = send
        await self.ask()
        self.assertEqual(received, [ANSWER])
        self.service.complete.assert_not_awaited()
        self.event.reply.assert_not_awaited()

    async def test_clear_during_asr_does_not_start_next_attachment(self):
        plugin = self.plugin
        self.config.update(native_asr_enabled=True, native_files_enabled=True)
        self.service.supports_native_ai = True
        self.event.attachments = [
            {"url": "https://example.test/file.pdf", "content_type": "application/pdf"},
            {"url": "https://example.test/audio.mp3", "content_type": "audio/mpeg"},
        ]

        async def clear_before_transcript(*args, **kwargs):
            await plugin.clear_command(self.event, None)
            return {"text": "这次提问已经清空"}

        self.service.transcribe = clear_before_transcript
        self.service.understand_file = AsyncMock(return_value={"text": "摘录"})
        with patch.object(plugin.attachments, "_download", AsyncMock(return_value=b"sample")):
            self.assertEqual(await self.ask("[语音]"), "")
        self.service.understand_file.assert_not_awaited()
        self.service.complete.assert_not_awaited()
        self.assertEqual(self.history(), [])

    async def test_cancelled_waiter_does_not_discard_another_batch_result(self):
        plugin = self.plugin
        self.config["native_batch_enabled"] = True
        self.service.supports_native_ai = True
        submitted, release = asyncio.Event(), asyncio.Event()
        requests = []

        async def submit(rows, **kwargs):
            requests.extend(rows)
            submitted.set()
            await release.wait()
            return {"id": "batch", "status": "completed"}

        async def results(*args, **kwargs):
            return {"results": [
                {"custom_id": row["custom_id"], "text": str(i)} for i, row in enumerate(requests)
            ]}

        self.service.batch_submit = AsyncMock(side_effect=submit)
        self.service.batch_results = AsyncMock(side_effect=results)
        callers = [
            asyncio.create_task(plugin.central.compress_context(
                self.config, [{"role": "user", "content": line}]
            ))
            for line in ("甲", "乙")
        ]
        await asyncio.wait_for(submitted.wait(), 2)
        callers[0].cancel()
        release.set()
        output = await asyncio.gather(*callers, return_exceptions=True)
        self.assertIsInstance(output[0], asyncio.CancelledError)
        self.assertEqual(output[1], "1")
        self.service.batch_submit.assert_awaited_once()
        self.service.complete.assert_not_awaited()

    async def test_clear_before_review_result_does_not_send_old_notice(self):
        plugin = self.plugin
        self.config.update(moderation_enabled=True, batch_review_enabled=True, direct_suggest_enabled=False)

        async def late_check(*args):
            await plugin.clear_command(self.event, None)
            return {"available": False, "flagged": True, "error": "审核超时"}

        with patch.object(plugin.central, "moderate_exchange", late_check):
            self.assertEqual(await self.ask(), "")
        self.event.reply.assert_awaited_once()
        self.assertEqual(self.history(), [])
