"""用临时 SQLite 库验证首屏不加载目标、统计口径与发送一致。"""

import json
import sqlite3
import sys
import unittest
from contextlib import closing
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

PLUGIN = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(PLUGIN.parent), *sys.path]):
    routes = import_module(f"{PLUGIN.name}.web.routes")
push, store = routes.push, routes.store


class PanelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(
            patch.multiple(
                store,
                _DATA_DIR=str(root),
                _CONFIG_FILE=str(root / "config.json"),
                _DB_FILE=str(root / "push.db"),
                _db_connection=None,
            )
        )
        store.init_db()
        self.addCleanup(store.close_db)
        self.db = self.enterContext(
            closing(sqlite3.connect(root / "测试 #1.db", check_same_thread=False))
        )
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE members(user_id TEXT PRIMARY KEY, allow_proactive_msg INTEGER);
            CREATE TABLE groups_users(group_id TEXT PRIMARY KEY, in_group INTEGER, allow_proactive_msg INTEGER);
            INSERT INTO members VALUES ('A',1), ('B',0), ('C',1), ('D',1), ('',1);
            INSERT INTO groups_users VALUES ('A',1,1), ('B',0,1), ('C',1,0), ('D',1,1), ('',1,1);
        """)
        self.queries = []
        bot = SimpleNamespace(appid="one", log_service=self)
        self.enterContext(patch.object(push, "_get_bot", return_value=bot))
        for appid, mode, target in (
            ("one", "group", "A"),
            ("one", "group", "B"),
            ("one", "group", "old"),
            ("one", "private", "C"),
            ("two", "group", "D"),
        ):
            store.add_sent_target(appid, mode, target, "message", "web", "{}")

    def query_data(self, sql):
        self.queries.append(sql)
        return [dict(row) for row in self.db.execute(sql)]

    async def read(self, handler, mode):
        response = await handler(SimpleNamespace(query={"mode": mode, "appid": "one"}))
        result = json.loads(response.body)
        self.assertTrue(result["success"], result)
        return result["data"]

    async def test_initial_config_and_records_never_load_targets(self):
        with (
            patch.object(push, "list_bots", return_value=[]),
            patch.object(store, "get_sent_records", side_effect=AssertionError("首屏不应加载记录")),
        ):
            cfg = await self.read(routes.api_get_config, "group")
            self.assertIn("config", cfg)
            self.assertNotIn("stats", cfg)
        rows = await self.read(routes.api_get_records, "private")
        self.assertEqual([row["target_id"] for row in rows], ["C"])
        self.assertEqual(self.queries, [])

    async def test_counts_are_scoped_and_do_not_materialize_ids(self):
        for mode, targets, sent, pending in (
            ("group", ["A", "D"], 3, 1),
            ("private", ["A", "C", "D"], 1, 2),
        ):
            self.queries.clear()
            counts = await self.read(routes.api_get_stats, mode)
            self.assertEqual(
                counts, dict(target_count=len(targets), sent_count=sent, pending_count=pending)
            )
            self.assertTrue(all(sql.startswith("PRAGMA") for sql in self.queries))
            self.assertEqual(push.get_targets(mode, "one"), targets)

    async def test_legacy_members_and_empty_history(self):
        self.db.executescript("ALTER TABLE members DROP COLUMN allow_proactive_msg;")
        store.clear_sent_targets("one", "private")
        counts = await self.read(routes.api_get_stats, "private")
        self.assertEqual(counts, dict(target_count=4, sent_count=0, pending_count=4))
