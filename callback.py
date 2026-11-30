"""An explicit owner-only friend message can request one native QQ call."""
import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import time
import unicodedata
from contextlib import closing


log = logging.getLogger("astrbot")
ACCOUNT = re.compile(r"[1-9][0-9]{4,14}")
COMMAND = re.compile(r"(?:/QQ电话|肥鱼[,、:]?给我打(?:个|一个)QQ电话)[!。.]?", re.I)
JOIN_GROUP = re.compile(r"/加入群通话[ \t\u3000]+(" + ACCOUNT.pattern + r")")
GROUP_JOINED = "肥鱼已加入所选群的 QQ 语音。".encode()
GROUP_FAULT_LINE = re.compile(rb"LIFE_GROUP_FAULT ([a-z_]{1,16}) (?:call|group_call|qq_ui|realtime_turn|conversation|friend_note|call_service|unknown) [0-9]{1,6}")
GROUP_FAULT_NOTICE = {
    "budget": "QQ 助手的每日费用已达上限。", "chat": "对话模型请求失败。",
    "stt": "语音识别失败。", "tts": "语音合成失败。", "audio": "请检查本机通话音频设备和音频服务。",
    "ui": "QQ 通话窗口或连接状态未能通过核验。", "binding": "未能核实电脑上的 QQ 账号或目标群。",
    "no_room": "这个群当前没有正在进行的 QQ 语音。", "busy": "电脑 QQ 已有来电或通话。",
    "select_group": "请先在肥鱼的电脑 QQ 打开目标群的群聊或群资料。", "foreground": "QQ 群资料窗口未能在前台打开。",
    "join_timeout": "QQ 没有及时建立群语音连接。", "config": "请在 LIFE 中核对通话服务的配置。",
    "storage": "读写本机通话状态失败。", "timeout": "通话操作等待超时。",
    "system": "Windows 或本机服务连接发生错误。", "other": "通话组件发生了尚未分类的错误。",
}


def request(event):
    if event.get_platform_name() != "aiocqhttp" or not event.is_private_chat() or event.get_group_id():
        return None
    raw = getattr(event.message_obj, "raw_message", None)
    if (not isinstance(raw, dict) or raw.get("post_type") != "message" or raw.get("message_type") != "private"
            or raw.get("sub_type") != "friend" or raw.get("group_id") or raw.get("is_history") or raw.get("history")):
        return None
    parts = raw.get("message")
    if not isinstance(parts, list) or len(parts) != 1 or not isinstance(parts[0], dict):
        return None
    part = parts[0]
    if part.get("type") != "text" or not isinstance(part.get("data"), dict):
        return None
    text = part["data"].get("text")
    if not isinstance(text, str) or len(text) > 48:
        return None
    group = JOIN_GROUP.fullmatch(text.strip(" \t\u3000"))
    if group is None and not COMMAND.fullmatch(re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))):
        return None
    account, sender = str(event.get_self_id()), str(event.get_sender_id())
    seq = str(raw.get("message_id", ""))
    stamp = raw.get("time")
    if (not ACCOUNT.fullmatch(account) or not ACCOUNT.fullmatch(sender) or account == sender
            or str(raw.get("self_id")) != account or str(raw.get("user_id")) != sender
            or not re.fullmatch(r"-?[1-9][0-9]{0,19}", seq)
            or not isinstance(stamp, (int, float)) or not -5 <= time.time() - stamp <= 60):
        return None
    if raw.get("sender") is not None and (not isinstance(raw["sender"], dict)
                                         or str(raw["sender"].get("user_id")) != sender):
        return None
    return (account, sender, seq), group[1] if group else None


def claim(directory, identity):
    # Persist only a hash. A redelivery during a reconnect or hot reload cannot
    # launch a second call after the first process exits.
    key = hashlib.sha256(":".join(identity).encode("ascii")).hexdigest()
    now = int(time.time())
    with closing(sqlite3.connect(directory / "callback-requests.sqlite3", timeout=3)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY, seen INTEGER NOT NULL)")
        db.execute("DELETE FROM requests WHERE seen < ?", (now - 300,))
        written = db.execute("INSERT OR IGNORE INTO requests VALUES (?, ?)", (key, now))
        return written.rowcount == 1


def launch(runtime, account, sender, group_id=None):
    if group_id is not None and not ACCOUNT.fullmatch(group_id):
        raise ValueError("invalid_group")
    folder = runtime / "native-call"
    python = runtime / "astrbot/Scripts/pythonw.exe"
    script = folder / "call.py"
    if not python.is_file() or not script.is_file():
        raise FileNotFoundError()
    signature = hashlib.sha256(f"{account}:{sender}".encode("ascii")).hexdigest()
    action = ["--join-group", group_id] if group_id is not None else ["--dial"]
    return subprocess.Popen(
        [str(python), "-X", "utf8", "-u", str(script), *action], cwd=folder,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        env={**os.environ, "LIFE_QQ_CALLBACK_PAIR": signature, "PYTHONIOENCODING": "utf-8"},
        creationflags=subprocess.CREATE_NO_WINDOW)


async def notify(event, message):
    try:
        await event.send(event.plain_result(message))
    except Exception:
        log.warning("LIFE QQ could not deliver a private callback status")


def failure_notice(output, group_id=None):
    if group_id is not None:
        if "这个群当前没有正在进行的 QQ 语音。" in output:
            return f"群 {group_id} 目前没有正在进行的 QQ 语音。"
        if "已经有一个窗口" in output:
            return "电脑上已有一通 QQ 电话正在等候或通话，请稍后再试。"
        if "已有通话或来电" in output:
            return "肥鱼的电脑 QQ 还有来电窗口或正在通话，这次没有加入群语音。"
        if "未获得前台" in output or "遮挡" in output:
            return "肥鱼的电脑 QQ 没能打开群资料。请把肥鱼的 QQ 窗口放到前面，再发一次指令。"
        if "打开指定群的群聊或群资料" in output:
            return f"请先在肥鱼的电脑 QQ 打开群 {group_id}，再发一次指令。"
        if "配对" in output or "绑定" in output:
            return "电脑未能核实配对账号，请在 LIFE 的通话设置里核对。"
        if "窗口已变化" in output or "目标控件已变化" in output:
            return "核对期间 QQ 切换了窗口。请让肥鱼的电脑 QQ 停在目标群，再发一次指令。"
        if "未显示从指定群加入" in output or "群语音连接超时" in output:
            return "QQ 没有及时建立群语音连接，请看看群里的通话是否还在。"
        if any(word in output for word in ("音频线", "虚拟线", "麦克风", "FFmpeg", "音频组件")):
            return "电脑的 QQ 通话音频设备还没就绪，请在 LIFE 检查通话设置。"
        return f"未能加入群 {group_id} 的语音。请确认群里已有语音通话，电脑 QQ 的群聊天里能看到“立即加入”。"
    if "已经有一个窗口" in output:
        return "电脑上已经有一通 QQ 电话正在等候或通话，这次没有再拨。"
    if any(word in output for word in ("绑定", "配对", "主号资料")):
        return "电脑没能确认这次回拨的 QQ 账号，请在 LIFE 的通话设置里重新核对配对。"
    if any(word in output for word in ("音频线", "虚拟线", "麦克风", "FFmpeg", "音频组件")):
        return "这次电话没能完成，电脑的 QQ 通话音频设备还没就绪。"
    if "等候已结束" in output:
        return "这次等候已结束，没有接通。"
    return "这次 QQ 电话没能完成。请看看电脑上的肥鱼 QQ 窗口是否可操作，再发一次回拨指令。"


class OwnerCallback:
    def __init__(self, runtime):
        self.runtime = runtime
        self.directory = runtime / "native-call"
        self.lock = asyncio.Lock()
        self.process = None
        self.watchers = set()
        self.closed = False

    async def watch_group(self, proc, event, group_id):
        confirmed = False
        fault = None
        tail = b""
        with proc.stdout as stream:
            while line := await asyncio.to_thread(stream.readline, 4096):
                tail = (tail + line)[-8192:]
                if not confirmed and line.rstrip(b"\r\n") == GROUP_JOINED:
                    confirmed = True
                    if not self.closed:
                        await notify(event, f"已加入群 {group_id} 的 QQ 语音。")
                marker = GROUP_FAULT_LINE.fullmatch(line.rstrip(b"\r\n"))
                if marker:
                    fault = GROUP_FAULT_NOTICE.get(marker[1].decode("ascii")) or fault
        status = await asyncio.to_thread(proc.wait)
        if self.closed:
            return
        if status and fault:
            summary = f"群 {group_id} 的这次语音已中断。" if confirmed else f"未能加入群 {group_id} 的语音。"
            await notify(event, summary + fault)
        elif status and confirmed:
            await notify(event, f"群 {group_id} 的这次语音已中断，电脑未返回具体原因。")
        elif status:
            await notify(event, failure_notice(tail.decode("utf-8", "replace"), group_id))
        elif not confirmed:
            await notify(event, f"本次操作已结束，电脑未能确认加入群 {group_id} 的语音。")

    async def watch(self, proc, event, group_id):
        try:
            if group_id is not None:
                await self.watch_group(proc, event, group_id)
                return
            output, _ = await asyncio.to_thread(proc.communicate)
            if proc.returncode and not self.closed:
                await notify(event, failure_notice((output or b"").decode("utf-8", "replace")))
        except (OSError, ValueError):
            if not self.closed:
                await notify(event, "电脑未能确认加入群语音的结果。" if group_id else "电脑未能确认这次回拨的结果。")
        finally:
            if self.process is proc:
                self.process = None

    async def handle(self, event):
        command = request(event)
        if not command or self.closed:
            return False
        identity, group_id = command
        try:
            pair = json.loads((self.directory / "pair.json").read_text(encoding="utf-8-sig"))
            if not isinstance(pair, dict) or identity[:2] != (str(pair.get("account")), str(pair.get("peer"))):
                return False
        except (OSError, ValueError):
            return False
        event.stop_event()
        proc = None
        async with self.lock:
            try:
                if not await asyncio.to_thread(claim, self.directory, identity):
                    return True
                if self.process and self.process.poll() is None:
                    message = "上一通 QQ 电话还在拨号或通话中。"
                else:
                    proc = await asyncio.to_thread(launch, self.runtime, *identity[:2], group_id)
                    self.process = proc
                    message = (f"收到，我去看看群 {group_id} 是否有正在进行的 QQ 语音。"
                               if group_id else "收到，我试着给你打个 QQ 电话。")
            except (OSError, sqlite3.Error):
                message = ("电脑未能启动群通话组件，请在 LIFE 检查后再试。" if group_id else
                           "电脑未能启动 QQ 回拨，请在 LIFE 检查通话组件后再发一次指令。")
        try:
            await notify(event, message)
        finally:
            if proc is not None:
                task = asyncio.create_task(self.watch(proc, event, group_id))
                self.watchers.add(task)
                task.add_done_callback(self.watchers.discard)
        return True
