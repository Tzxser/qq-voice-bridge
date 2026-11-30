import asyncio
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import importlib
from types import SimpleNamespace

root = Path(__file__).resolve().parents[1]
isolated = tempfile.TemporaryDirectory(prefix="voice-bridge-test-", ignore_cleanup_errors=True)
os.environ["ASTRBOT_ROOT"] = isolated.name
sys.path.insert(0, str(root.parent))
main = importlib.import_module(root.name + ".main")
callback = importlib.import_module(root.name + ".callback")


class Event:
    def __init__(self, user, account, text, group, segments):
        self.user, self.account, self.group = user, account, group
        self.message_obj = SimpleNamespace(raw_message={"message": segments})
        self.sent, self.stopped = [], False

    def is_private_chat(self): return not self.group
    def get_platform_name(self): return "aiocqhttp"
    def get_self_id(self): return self.account
    def get_sender_id(self): return self.user
    def get_group_id(self): return self.group
    def stop_event(self): self.stopped = True
    def plain_result(self, text): return text
    async def send(self, text): self.sent.append(text)


BOT, OWNER = "57000001", "58000001"
GROUP = "59000001"


def incoming(seq=1, text="肥鱼，给我打个 QQ 电话", *, sender=OWNER, account=BOT, group=""):
    parts = [{"type": "text", "data": {"text": text}}]
    ev = Event(user=sender, account=account, text=text, group=group, segments=parts)
    ev.message_obj.raw_message.update(post_type="message", message_type="group" if group else "private",
                                      sub_type="friend", self_id=account, user_id=sender, message_id=seq,
                                      sender={"user_id": sender}, time=int(time.time()))
    return ev


class FakeCall:
    def __init__(self):
        self.done = threading.Event()
        self.returncode = None
        self.output = b""

    def poll(self):
        return self.returncode

    def communicate(self):
        self.done.wait(3)
        return self.output, None

    def exit(self, code=0):
        self.returncode = code
        self.done.set()


class FakeGroupCall(FakeCall):
    def __init__(self):
        super().__init__()
        reader, writer = os.pipe()
        self.stdout = os.fdopen(reader, "rb")
        self.writer = os.fdopen(writer, "wb")

    def emit(self, message):
        self.writer.write(message.encode() + b"\r\n")
        self.writer.flush()

    def wait(self):
        self.done.wait(3)
        return self.returncode

    def exit(self, code=0):
        super().exit(code)
        self.writer.close()


class CallbackTests(unittest.IsolatedAsyncioTestCase):
    def test_group_failure_reports_only_a_known_status(self):
        cases = [
            ("QQ 窗口未获得前台", "放到前面"),
            ("QQ 控件被其他窗口遮挡", "放到前面"),
            ("请先在肥鱼的电脑 QQ 中打开指定群的群聊或群资料", GROUP),
            ("肥鱼的 QQ 已有通话或来电", "来电窗口"),
            ("QQ 当前群聊或通话窗口已变化", "切换了窗口"),
            ("等待 QQ 建立群语音连接超时", "没有及时建立"),
        ]
        for error, label in cases:
            with self.subTest(error=error):
                reply = callback.failure_notice("test-only-internal-detail " + error, GROUP)
                self.assertIn(label, reply)
                self.assertNotIn("internal-detail", reply)

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.service = callback.OwnerCallback(self.root)
        self.service.directory.mkdir()
        (self.service.directory / "pair.json").write_text(json.dumps({"account": BOT, "peer": OWNER}))
        self.proc = FakeCall()
        self.popen = patch.object(callback, "launch", return_value=self.proc).start()
        self.addCleanup(patch.stopall)
        async def stop():
            self.proc.exit()
            await asyncio.gather(*self.service.watchers)
        self.addAsyncCleanup(stop)

    async def test_normal_entry_exact_friend_and_redelivery(self):
        plugin = object.__new__(main.Main)
        plugin.owner_callback = self.service
        first = incoming()
        await plugin.handle(first)
        self.assertTrue(first.stopped)
        self.assertEqual(self.popen.call_count, 1)
        self.assertIn("试着", str(first.sent))
        self.proc.exit()
        await asyncio.gather(*self.service.watchers)
        # A reload can replay the last event even when the first call finished.
        replay = incoming()
        self.assertTrue(await callback.OwnerCallback(self.root).handle(replay))
        self.assertFalse(replay.sent)
        self.assertEqual(self.popen.call_count, 1)

    async def test_unrelated_traffic_is_unchanged(self):
        cases = [incoming(group="59000001"), incoming(sender="59000001"), incoming(sender=BOT),
                 incoming(account="59000002"), incoming(text="朋友说：肥鱼，给我打个QQ电话"),
                 incoming(text="肥鱼，不要给我打个QQ电话"), incoming(text="/QQ电话 59000001")]
        for field, value in [("post_type", "message_sent"), ("history", True), ("time", time.time() - 90),
                             ("sub_type", "group"), ("group_id", "59000001"), ("user_id", "59000001"),
                             ("self_id", "59000001"), ("sender", {"user_id": "59000001"}), ("message_id", None)]:
            ev = incoming()
            ev.message_obj.raw_message[field] = value
            cases.append(ev)
        reply = incoming()
        reply.message_obj.raw_message["message"].insert(0, {"type":"reply","data":{"id":"5"}})
        cases.append(reply)
        for event in cases:
            self.assertFalse(await self.service.handle(event))
            self.assertFalse(event.stopped or event.sent)
        self.popen.assert_not_called()
        self.assertFalse((self.service.directory / "callback-requests.sqlite3").exists())

    async def test_concurrent_commands_and_failure_retry(self):
        a, b = incoming(12, "/QQ电话"), incoming(13)
        await asyncio.gather(self.service.handle(a), self.service.handle(b))
        self.assertEqual(self.popen.call_count, 1)
        self.assertIn("还在", str([a.sent, b.sent]))
        self.proc.output = "音频线不可用，隐藏原始详情".encode()
        self.proc.exit(1)
        await asyncio.gather(*self.service.watchers)
        self.assertIn("设备还没就绪", str([a.sent, b.sent]))
        self.assertNotIn("隐藏原始详情", str([a.sent, b.sent]))
        self.assertTrue(await self.service.handle(incoming(12)))
        self.assertEqual(self.popen.call_count, 1)
        await self.service.handle(incoming(14))
        self.assertEqual(self.popen.call_count, 2)

    async def test_launch_cannot_repeat_after_exception(self):
        self.popen.side_effect = FileNotFoundError()
        first = incoming(21)
        await self.service.handle(first)
        self.assertIn("未能启动", str(first.sent))
        await self.service.handle(incoming(21))
        await self.service.handle(incoming(22))
        self.assertEqual(self.popen.call_count, 2)

    async def test_owner_group_join_reports_verified_connection_before_process_exit(self):
        self.proc = self.popen.return_value = FakeGroupCall()
        event = incoming(100, f"/加入群通话 {GROUP}")
        plugin = object.__new__(main.Main)
        plugin.owner_callback = self.service
        await plugin.handle(event)
        self.popen.assert_called_once_with(self.root, BOT, OWNER, GROUP)
        self.assertTrue(event.stopped)
        self.assertNotIn("已加入", str(event.sent))
        self.proc.emit("没有收到已加入的验证")
        self.proc.emit(callback.GROUP_JOINED.decode())
        self.proc.emit(callback.GROUP_JOINED.decode())
        async with asyncio.timeout(2):
            while len(event.sent) < 2:
                await asyncio.sleep(.005)
        self.assertIn(f"已加入群 {GROUP}", str(event.sent))
        self.assertIsNone(self.proc.poll())
        other = incoming(101, "/QQ电话")
        self.assertTrue(await self.service.handle(other))
        self.assertIn("还在", str(other.sent))
        self.proc.exit()
        await asyncio.gather(*self.service.watchers)
        self.assertEqual(len(event.sent), 2)
        for text in [f"/加入群通话 {GROUP}", "/加入群通话 49000001", "/QQ电话"]:
            replay = incoming(100, text)
            self.assertTrue(await callback.OwnerCallback(self.root).handle(replay))
            self.assertFalse(replay.sent)
        self.popen.assert_called_once()

    async def test_interrupted_group_only_discloses_whitelisted_fault_to_owner(self):
        for seq, line, expected in [
                (201, "LIFE_GROUP_FAULT stt conversation 123", "语音识别失败"),
                (202, "LIFE_GROUP_FAULT chat conversation 75", "对话模型请求失败"),
                (203, "LIFE_GROUP_FAULT other call 669", "尚未分类"),
                (204, "LIFE_GROUP_FAULT stt C:/private-path 72", "未返回具体原因"),
                (205, "LIFE_GROUP_FAULT private-value call 23", "未返回具体原因")]:
            self.proc = self.popen.return_value = FakeGroupCall()
            event = incoming(seq, f"/加入群通话 {GROUP}")
            await self.service.handle(event)
            self.proc.emit(callback.GROUP_JOINED.decode())
            self.proc.emit("private-value C:/private-path")
            self.proc.emit(line)
            self.proc.exit(1)
            await asyncio.gather(*self.service.watchers)
            messages = str(event.sent)
            self.assertIn("已加入群", messages)
            self.assertIn("中断", messages)
            self.assertIn(expected, messages)
            self.assertNotIn("private", messages)
            self.assertNotIn("LIFE_GROUP_FAULT", messages)

    async def test_group_join_without_room_or_verified_join_returns_only_true_status(self):
        for seq, output, code, expected in [(110, "这个群当前没有正在进行的 QQ 语音。", 1, "没有正在进行"),
                                             (111, "已进入群聊天，还未接通", 0, "未能确认")]:
            self.proc = self.popen.return_value = FakeGroupCall()
            event = incoming(seq, f"/加入群通话 {GROUP}")
            self.assertTrue(await self.service.handle(event))
            self.proc.emit(output)
            self.proc.emit("不应转发的诊断详情")
            self.proc.exit(code)
            await asyncio.gather(*self.service.watchers)
            self.assertIn(expected, str(event.sent))
            self.assertNotIn("已加入", str(event.sent))
            self.assertNotIn("不应转发", str(event.sent))

    async def test_group_join_ignores_unpaired_senders_history_group_events_and_malformed_targets(self):
        text = f"/加入群通话 {GROUP}"
        invalid = [incoming(text=text, sender="47000001"), incoming(text=text, account="47000002"),
                   incoming(text=text, group=GROUP), incoming(text=text, sender=BOT)]
        for body in ("/加入群通话", "/加入群通话 012345", "/加入群通话 1234", "/加入群通话 1234 5678",
                     "/加入群通话 123456;--dial", "他说 " + text, text + "\n/QQ电话", text + " 后回拨"):
            invalid.append(incoming(text=body))
        for field, value in (("history", True), ("time", time.time()-70), ("sub_type", "group"),
                             ("user_id", "47000001"), ("group_id", GROUP)):
            event = incoming(text=text)
            event.message_obj.raw_message[field] = value
            invalid.append(event)
        for event in invalid:
            self.assertFalse(await self.service.handle(event))
            self.assertFalse(event.stopped or event.sent)
        self.popen.assert_not_called()


class RealLauncherShapeTests(unittest.TestCase):
    def test_pythonw_and_pair_must_match_at_child_read(self):
        sys.path.insert(0, str(root / "tools/qq-assistant/native-call"))
        self.addCleanup(sys.path.pop, 0)
        import call
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"LOCALAPPDATA": tmp}):
            folder = Path(tmp) / "LIFE-QQ/native-call"
            folder.mkdir(parents=True)
            python = folder.parent / "astrbot/Scripts/pythonw.exe"
            python.parent.mkdir(parents=True)
            python.touch()
            (folder / "call.py").touch()
            (folder / "pair.json").write_text(json.dumps({"account":BOT, "peer": OWNER, "main_hwnd":1, "peer_main_hwnd":2}))
            with patch.object(callback.subprocess, "Popen") as popen:
                callback.launch(folder.parent, BOT, OWNER)
            args, opt = popen.call_args
            self.assertEqual(args[0][-2:], [str(folder / "call.py"), "--dial"])
            self.assertEqual(args[0][0], str(python))
            digest = opt["env"]["LIFE_QQ_CALLBACK_PAIR"]
            self.assertEqual(digest, hashlib.sha256(f"{BOT}:{OWNER}".encode()).hexdigest())
            with patch.object(callback.subprocess, "Popen") as group_popen:
                callback.launch(folder.parent, BOT, OWNER, GROUP)
                with self.assertRaises(ValueError):
                    callback.launch(folder.parent, BOT, OWNER, "59000001 --dial")
            group_popen.assert_called_once()
            self.assertEqual(group_popen.call_args.args[0], [str(python), "-X", "utf8", "-u",
                                                            str(folder / "call.py"), "--join-group", GROUP])
            self.assertEqual(group_popen.call_args.kwargs["env"]["LIFE_QQ_CALLBACK_PAIR"], digest)
            with patch.object(call.NativePeerCall, "bind") as bind:
                with patch.dict(os.environ, {"LIFE_QQ_CALLBACK_PAIR": digest}):
                    call.read_pair()
                bind.assert_called_once()
                with patch.dict(os.environ, {"LIFE_QQ_CALLBACK_PAIR": "changed"}), self.assertRaises(call.UiUnavailable):
                    call.read_pair()
                bind.assert_called_once()


if __name__ == "__main__":
    unittest.main()
