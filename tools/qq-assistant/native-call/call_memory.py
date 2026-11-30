"""Private QQ notes for an authenticated native call in LIFE Fusion."""
import asyncio
from contextlib import closing
from dataclasses import dataclass, field
import fnmatch
import json
from pathlib import Path
import re
import runpy
import sqlite3
import threading
from types import SimpleNamespace
import uuid


@dataclass(frozen=True)
class MemoryTurn:
    context: str = ""
    reply: str = ""
    _owner: object = field(default=None, repr=False)
    _id: str = field(default="", repr=False)
    _request: object = field(default=None, repr=False)
    _preference: str = field(default="", repr=False)


class CallMemory:
    def __init__(self, runtime, account, peer):
        self.data = Path(runtime) / "astrbot-service/data"
        self.account, self.peer = str(account), str(peer)
        self.valid = (self.account != self.peer and all(
            re.fullmatch(r"[1-9][0-9]{4,14}", value) for value in (self.account, self.peer)))
        self._session = uuid.uuid4().hex
        self._seq = 0
        self._lock = threading.Lock()
        self._api = None

    def _load(self):
        if self._api is None:
            # These two LIFE modules are independent of the AstrBot process.
            # Use the exact implementation installed for this QQ assistant.
            source = self.data / "plugins/life_qq_group"
            api = SimpleNamespace(**runpy.run_path(str(source / "qq_memory.py")))
            prefs = runpy.run_path(str(source / "preferences.py"))["PreferenceFile"]
            directory = self.data / "config"
            self._notes = api.QQMemory(directory)
            self._scope = self._notes.scope(self.account, "", self.peer)
            self._preferences = prefs(directory, frozenset())
            self._api = api

    def _enabled(self):
        # Mirror AstrBot's global disable list and first matching private UMO
        # profile. The plugin's group participation switch only applies to groups.
        path = self.data / "data_v4.db"
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.5)) as db:
            rows = db.execute("SELECT key,value FROM preferences WHERE scope='global' AND scope_id='global' "
                              "AND key IN ('inactivated_plugins','umop_config_routing')").fetchall()
        saved = {key: json.loads(value)["val"] for key, value in rows}
        disabled = saved.get("inactivated_plugins", [])
        if not isinstance(disabled, list) or "data.plugins.life_qq_group.main" in disabled:
            return False
        profile = self.data / "cmd_config.json"
        route = ("life-qq", "FriendMessage", self.peer)
        for pattern, profile_id in saved.get("umop_config_routing", {}).items():
            fields = pattern.split(":", 2)
            if len(fields) == 3 and all(not p or fnmatch.fnmatchcase(value, p) for value, p in zip(route, fields)):
                if profile_id != "default":
                    # AstrBot stores generated routing profiles under UUID filenames.
                    if str(uuid.UUID(profile_id)) != profile_id:
                        return False
                    profile = self.data / "config" / f"abconf_{profile_id}.json"
                break
        plugins = json.loads(profile.read_text(encoding="utf-8-sig")).get("plugin_set", ["*"])
        return isinstance(plugins, list) and ("*" in plugins or "life_qq_group" in plugins)

    def _prepare(self, transcript, mid):
        with self._lock:
            self._load()
            api = self._api
            request = api.parse_request(transcript)
            change = api.preference_change(transcript)
            if not (request or change or api.may_use_memory(transcript)):
                return MemoryTurn()
            if not self._enabled():
                return MemoryTurn(reply="现在私聊记忆是关闭的。" if request else "")
            settings = self._preferences.read()
            if request:
                reply, plan = self._notes.preview(self._scope, request)
                return MemoryTurn(reply=reply, _owner=self if plan else None, _id=mid, _request=plan)
            if change and settings.memory_auto_tokens > 0:
                # Store only the recognized preference. Recheck the live token
                # budget when the completed reply actually reaches the cable.
                phrase = ("我不再喜欢" if change.retract else "我喜欢") + change.activity
                return MemoryTurn(_owner=self, _id=mid, _preference=phrase)
            context = self._notes.recall(self._scope, transcript, settings.memory_context_tokens,
                                         settings.memory_auto_tokens)
            return MemoryTurn(context=context)

    async def prepare(self, transcript):
        if not self.valid or not isinstance(transcript, str) or not transcript.strip() or len(transcript) > 1500:
            return MemoryTurn()
        self._seq += 1
        try:
            return await asyncio.to_thread(self._prepare, transcript.strip(), f"call:{self._session}:{self._seq}")
        except (OSError, ValueError, sqlite3.Error, AttributeError, TypeError, ImportError, KeyError):
            explicit = re.match(r"^(?:肥鱼[，,：:\s]*)?(?:(?:请|麻烦)?(?:你)?(?:帮我)?(?:记住|记下|记一下)|"
                                r"(?:查看|列出|看看|撤回|忘掉|删除)(?:我的)?记忆)", transcript.strip())
            return MemoryTurn(reply="这会儿我的私聊记忆读不到了。" if explicit else "")

    def _commit(self, turn):
        with self._lock:
            if not self._enabled():
                return False
            if turn._request is not None:
                return bool(self._notes.execute(self._scope, turn._request, turn._id))
            settings = self._preferences.read()
            if not turn._preference or settings.memory_auto_tokens <= 0:
                return False
            self._notes.observe(self._scope, turn._preference, turn._id, settings.memory_auto_tokens)
            return True

    async def commit(self, turn):
        if not self.valid or not isinstance(turn, MemoryTurn) or turn._owner is not self:
            return False
        try:
            return await asyncio.to_thread(self._commit, turn)
        except (OSError, ValueError, sqlite3.Error, AttributeError, TypeError, KeyError):
            return False
