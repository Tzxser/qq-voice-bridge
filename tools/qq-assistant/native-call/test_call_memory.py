import asyncio
import os
from contextlib import closing
import json
from pathlib import Path
import runpy
import shutil
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from call_memory import CallMemory


class CallMemoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = self.root / "astrbot-service/data"
        self.plugin = self.data / "plugins/life_qq_group"
        self.plugin.mkdir(parents=True)
        source = Path(os.environ["LOCALAPPDATA"]) / "LIFE-QQ/astrbot-service/data/plugins/life_qq_group"
        for name in ("qq_memory.py", "preferences.py"):
            shutil.copyfile(source / name, self.plugin / name)
        self.api = SimpleNamespace(**runpy.run_path(str(self.plugin / "qq_memory.py")))
        self.config = self.data / "config"
        self.config.mkdir()
        self.options()
        (self.data / "cmd_config.json").write_text('{"plugin_set":["*"]}')
        self.status = self.data / "data_v4.db"
        with closing(sqlite3.connect(self.status)) as db, db:
            db.execute("CREATE TABLE preferences(scope TEXT,scope_id TEXT,key TEXT PRIMARY KEY,value TEXT)")
        self.text_notes = self.api.QQMemory(self.config)
        self.a = CallMemory(self.root, "123451", "234562")
        self.b = CallMemory(self.root, "123451", "345673")
        self.c = CallMemory(self.root, "123452", "234562")
        self.scope = self.text_notes.scope(self.a.account, "", self.a.peer)

    def options(self, context=384, auto=512):
        (self.config / "life_qq_dialogue.json").write_text(json.dumps({
            "version": 1, "quoteEnabled": True, "quoteCooldownMinutes": 10,
            "quoteFollowupPercent": 25, "memoryContextTokens": context, "memoryAutoTokens": auto}))

    def saved(self, key, val):
        with closing(sqlite3.connect(self.status)) as db, db:
            db.execute("INSERT OR REPLACE INTO preferences VALUES ('global','global',?,?)",
                       (key, json.dumps({"val": val})))

    def qq_message(self, scope, text, mid):
        # Exercise precisely the parser and store used by AstrBot's private message handler.
        raw = {"post_type": "message", "message_type": "private" if scope[1] == "private" else "group",
               "message": [{"type": "text", "data": {"text": "肥鱼，" + text}}]}
        direct = self.api.addressed_text(raw, scope[0], scope[1] == "private")
        return self.text_notes.execute(scope, self.api.parse_request(direct), mid)

    async def test_astrbot_and_phone_share_both_directions_without_crossing_scopes(self):
        plan = await self.a.prepare("记住我的猫叫小雪")
        self.assertIn("记下", plan.reply)
        self.assertFalse(self.text_notes.path.parent.exists())
        self.assertFalse(await self.b.commit(plan))
        self.assertTrue(await self.a.commit(plan))
        self.assertIn("小雪", self.qq_message(self.scope, "查看我的记忆", "1000"))
        self.qq_message(self.scope, "记住我的狗叫豆豆", "1001")
        other = self.text_notes.scope(self.a.account, "", self.b.peer)
        group = self.text_notes.scope(self.a.account, "456784", self.a.peer)
        different_bot = self.text_notes.scope(self.c.account, "", self.c.peer)
        self.qq_message(other, "记住我的狗叫其他狸", "1002")
        self.qq_message(group, "记住我的狗叫群组狸", "1003")
        self.qq_message(different_bot, "记住我的狗叫别号狸", "1004")
        redial = CallMemory(self.root, self.a.account, self.a.peer)
        result = (await redial.prepare("你还记得我的狗叫什么吗？")).context
        self.assertIn("豆豆", result)
        for wrong in ("群组狸", "其他狸", "别号狸"):
            self.assertNotIn(wrong, result)
        self.assertIn("其他狸", (await self.b.prepare("查看我的记忆")).reply)
        self.assertIn("别号狸", (await self.c.prepare("查看我的记忆")).reply)
        self.assertNotIn("小雪", (await self.c.prepare("查看我的记忆")).reply)

    async def test_drafting_does_not_save_and_commit_rechecks_auto_and_recall_budget(self):
        discarded = await self.a.prepare("我喜欢咖啡。")
        for unrelated in ("朋友喜欢草莓", "今天中午吃了饭", "我之前今天的心情有点奇怪"):
            self.assertFalse(await self.a.commit(await self.a.prepare(unrelated)))
        self.assertFalse(self.text_notes.path.parent.exists())
        self.options(auto=0)
        self.assertFalse(await self.a.commit(discarded))
        self.assertFalse(self.text_notes.path.parent.exists())
        self.options()
        self.assertTrue(await self.a.commit(await self.a.prepare("其实我比较喜欢喝咖啡。")))
        survey = self.qq_message(self.scope, "查看我的记忆", "2001")
        self.assertIn("我喜欢喝咖啡", survey)
        self.assertNotIn("其实", survey)
        self.options(context=0)
        self.assertEqual((await self.a.prepare("我喜欢喝什么？")).context, "")
        self.options()
        self.assertIn("咖啡", (await self.a.prepare("我喜欢喝什么？")).context)

    async def test_remove_pins_message_and_repeat_delivery_is_idempotent(self):
        self.qq_message(self.scope, "记住我的猫叫暖暖", "3001")
        plan = await self.a.prepare("撤回记忆 上一条")
        self.qq_message(self.scope, "记住我的狗叫豆子", "3002")
        self.assertTrue(await self.a.commit(plan))
        await self.a.commit(plan)
        result = self.qq_message(self.scope, "查看我的记忆", "3003")
        self.assertNotIn("暖暖", result)
        self.assertIn("豆子", result)
        with closing(sqlite3.connect(self.text_notes.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM handled WHERE mid LIKE 'call:%'").fetchone()[0], 1)

    async def test_mute_runtime_plugin_or_private_profile_does_not_write(self):
        pending = await self.a.prepare("请记住我的猫叫风风")
        self.saved("inactivated_plugins", ["data.plugins.life_qq_group.main"])
        self.assertIn("关闭", (await self.a.prepare("查看我的记忆")).reply)
        self.assertFalse(await self.a.commit(pending))
        self.saved("inactivated_plugins", [])
        profile = str(uuid.uuid4())
        (self.config / f"abconf_{profile}.json").write_text('{"plugin_set":[]}')
        self.saved("umop_config_routing", {"life-qq:FriendMessage:" + self.a.peer: profile})
        self.assertFalse(await self.a.commit(pending))
        self.assertIn("关闭", (await self.a.prepare("查看我的记忆")).reply)
        self.assertNotIn("关闭", (await self.b.prepare("查看我的记忆")).reply)
        self.assertFalse(self.text_notes.path.parent.exists())

    async def test_missing_or_cancelled_preparation_and_private_only(self):
        group = await self.a.prepare("记住群记忆：每周聚餐")
        self.assertIn("群", group.reply)
        self.assertFalse(await self.a.commit(group))
        unknown = CallMemory(self.root, "unknown", self.a.peer)
        self.assertEqual((await unknown.prepare("记住我的狗")).reply, "")
        with patch.object(self.a, "_prepare", side_effect=asyncio.CancelledError()):
            with self.assertRaises(asyncio.CancelledError):
                await self.a.prepare("我喜欢游泳")
        self.plugin.joinpath("qq_memory.py").unlink()
        offline = CallMemory(self.root, self.a.account, self.a.peer)
        self.assertIn("读不到", (await offline.prepare("请记住我的狗叫豆豆")).reply)
        self.assertFalse(self.text_notes.path.parent.exists())
