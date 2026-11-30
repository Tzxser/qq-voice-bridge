import asyncio
import io
import math
import os
import runpy
import struct
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import ClientError, web
from aiohttp.test_utils import TestServer

import conversation as call


SILENCE = bytes(call.FRAME_BYTES)
BEEP = struct.pack("<320h", *(int(800 * math.sin(x * math.pi / 40)) for x in range(320)))
MP3 = b"\xff\xfb\x90\x64" + bytes(413)


class SegmenterTests(unittest.TestCase):
    def test_split_packets_trim_and_reset(self):
        data = SILENCE * 15 + BEEP * 20 + SILENCE * 50
        expected = call.SpeechSegmenter().feed(data)
        self.assertEqual(len(expected), 1)
        self.assertIn(BEEP * 20, expected[0])
        self.assertLess(len(expected[0]), len(data))
        seg = call.SpeechSegmenter()
        results = []
        for start in range(0, len(data), 271):
            results.extend(seg.feed(data[start:start + 271]))
        self.assertEqual(results, expected)
        seg.feed(BEEP * 10)
        self.assertTrue(seg.speaking)
        seg.reset()
        self.assertFalse(seg.speaking)
        self.assertEqual(seg.flush(), b"")

    def test_drop_noise_and_split_long_speech(self):
        seg = call.SpeechSegmenter()
        self.assertEqual(seg.feed(SILENCE * 25 + BEEP * 5 + SILENCE * 50), [])
        seg.reset()
        self.assertEqual(seg.feed(BEEP * (call.MAX_FRAMES + 12)), [BEEP * call.MAX_FRAMES])
        self.assertEqual(seg.flush(), BEEP * 12)

    def test_short_and_long_utterances_keep_their_own_pause_threshold(self):
        for voiced, quiet in [(18, 26), (60, 43)]:
            with self.subTest(voiced=voiced):
                seg = call.SpeechSegmenter()
                self.assertEqual(seg.feed(BEEP * voiced + SILENCE * (quiet - 1)), [])
                self.assertEqual(len(seg.feed(SILENCE)), 1)


class ConversationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.runtime = Path(temp.name, "LIFE-QQ")
        self.runtime.mkdir()
        self.profile = self.runtime / "voice-provider.dpapi"
        self.profile.write_bytes(b"test-profile")
        self.text = "测试输入"
        self.answer = "测试输出"
        self.prompts = []
        self.synth = []
        self.budget = False
        self.mp3 = MP3
        self.stt_gate = None
        self.stt_seen = asyncio.Event()
        self.pcm_first = asyncio.Event()
        self.pcm_tail = asyncio.Event()
        self.pcm_status = 200
        app = web.Application()
        app.router.add_post("/stt", self.stt)
        app.router.add_post("/chat/completions", self.chat)
        app.router.add_post("/audio/speech", self.tts)
        app.router.add_post("/voice/selected/stream", self.stream)
        app.router.add_post("/qq/chat-guidance", self.style)
        app.router.add_get("/redirect", self.redirect)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        url = str(server.make_url("/")).rstrip("/")
        self.url = url
        validate = runpy.run_path(str(Path(os.environ["LOCALAPPDATA"]) / "LIFE-QQ/dsh-model/singing.py"))["check_mp3"]
        for mock in (patch.dict(os.environ, {"LOCALAPPDATA": temp.name}),
                     patch.object(call, "SCRIBE", url + "/stt"),
                     patch.object(call, "BRIDGE", url),
                     patch.object(call, "VOICE_URL", url + "/voice"),
                     patch.object(call, "_settings", return_value=("stt-only", "local-only", "角色", validate, "", ""))):
            mock.start()
            self.addCleanup(mock.stop)
        self.convo = await call.CallConversation().__aenter__()
        self.addAsyncCleanup(self.convo.close)

    async def stt(self, request):
        self.assertEqual(request.headers.get("xi-api-key"), "stt-only")
        self.assertNotIn("Authorization", request.headers)
        form = await request.multipart()
        fields = {}
        async for field in form:
            fields[field.name] = bytes(await field.read())
        self.assertEqual(fields["model_id"], b"scribe_v2")
        with wave.open(io.BytesIO(fields["file"])) as reader:
            self.assertEqual((reader.getframerate(), reader.getsampwidth(), reader.getnchannels()), (16000, 2, 1))
            self.assertEqual(reader.readframes(reader.getnframes()), BEEP * 10)
        self.stt_seen.set()
        if self.stt_gate:
            await self.stt_gate.wait()
        return web.json_response({"text": self.text})

    async def chat(self, request):
        self.assertEqual(request.headers.get("Authorization"), "Bearer local-only")
        self.assertNotIn("xi-api-key", request.headers)
        payload = await request.json()
        self.prompts.append(payload["messages"])
        if self.budget:
            return web.json_response({"error": {"code": "qq_budget_exhausted", "message": "confidential"}}, status=402)
        return web.json_response({"choices": [{"message": {"content": self.answer}}]})

    async def tts(self, request):
        self.assertEqual(request.headers.get("Authorization"), "Bearer local-only")
        self.assertNotIn("xi-api-key", request.headers)
        self.synth.append(await request.json())
        return web.Response(body=self.mp3, content_type="audio/mpeg")

    async def style(self, request):
        self.assertEqual(await request.json(), {"text": ""})
        self.assertEqual(request.headers.get("Authorization"), "Bearer local-only")
        return web.json_response({"tone": "当前QQ口语风格"})

    async def redirect(self, request):
        raise web.HTTPFound("/redirect-target")

    async def test_recognition_handshake_does_not_follow_redirect_with_voice_key(self):
        with self.assertRaisesRegex(ClientError, "call_endpoint_redirect"):
            async with self.convo.http.ws_connect(self.url + "/redirect", headers={"xi-api-key": "stt-only"}):
                self.fail("unexpected handshake")

    async def stream(self, request):
        self.assertEqual(request.headers.get("xi-api-key"), "stt-only")
        self.assertNotIn("Authorization", request.headers)
        self.assertEqual(await request.json(), {"text": self.answer, "model_id": "selected-model"})
        if request.query["output_format"] == "mp3_44100_128":
            return web.Response(body=MP3, content_type="audio/mpeg")
        self.assertEqual(request.query["output_format"], "pcm_16000")
        if self.pcm_status != 200:
            return web.Response(status=self.pcm_status)
        stream = web.StreamResponse(headers={"Content-Type": "audio/pcm"})
        await stream.prepare(request)
        await stream.write(BEEP)
        self.pcm_first.set()
        await self.pcm_tail.wait()
        await stream.write(BEEP)
        return stream

    async def test_streams_same_selected_voice_before_synthesis_finishes(self):
        self.convo._voice, self.convo._model = "selected", "selected-model"
        heard = []
        async def play(chunks):
            async for chunk in chunks:
                heard.append(chunk)
                self.pcm_tail.set()
        audio = SimpleNamespace(speak_stream=play)
        ready = AsyncMock(return_value=True)
        try:
            played = await asyncio.wait_for(self.convo.play_reply(
                "你好", audio=audio, ready=ready), 2)
        finally:
            self.pcm_tail.set()
        self.assertTrue(played)
        ready.assert_awaited_once()
        self.assertEqual(b"".join(heard), BEEP * 2)
        self.assertFalse(self.synth)
        self.assertFalse(self.convo._history)
        await self.convo.delivered()
        self.assertEqual(list(self.convo._history), [("你好", self.answer)])

    async def test_unsupported_pcm_falls_back_to_same_configured_mp3(self):
        self.convo._voice, self.convo._model = "selected", "selected-model"
        self.pcm_status = 422
        audio = AsyncMock()
        self.assertTrue(await self.convo.play_reply("你好", audio=audio, ready=AsyncMock(return_value=True)))
        audio.speak_stream.assert_not_awaited()
        audio.speak.assert_awaited_once_with(MP3)

    async def test_scoped_history_and_audio(self):
        for i in range(6):
            self.text = f"输入{i}"
            self.assertEqual(await self.convo.reply(BEEP * 10), MP3)
            await self.convo.delivered()
        self.assertEqual(self.synth[-1], {"input": self.answer})
        self.assertIn("角色", self.prompts[-1][0]["content"])
        self.assertIn("当前QQ口语风格", self.prompts[-1][0]["content"])
        self.assertEqual([p["content"] for p in self.prompts[-1] if p["role"] == "user"],
                         [f"输入{i}" for i in range(1, 6)])
        async with call.CallConversation() as other:
            await other.reply(BEEP * 10)
        self.assertEqual(len(self.prompts[-1]), 2)

    async def test_model_chooses_each_opening_once_per_call(self):
        await self.convo.start_greeting()
        await self.convo.start_greeting()
        self.assertEqual(await self.convo.greeting(), MP3)
        first = self.answer
        self.assertIn("对方打来", self.prompts[0][-1]["content"])
        self.answer = "睡醒了？"
        async with call.CallConversation(incoming=False) as other:
            self.assertEqual(await other.greeting(), MP3)
        self.assertIn("你打给对方", self.prompts[1][-1]["content"])
        self.assertEqual(self.synth, [{"input": first}, {"input": self.answer}])
        self.assertFalse((self.runtime / "native-call/greeting.cache").exists())

    async def test_failed_opening_does_not_block_conversation(self):
        self.mp3 = b"invalid"
        self.assertEqual(await self.convo.greeting(), b"")
        self.mp3 = MP3
        self.assertEqual(await self.convo.reply(BEEP * 10), MP3)
        self.assertEqual(self.synth[-1], {"input": self.answer})

    async def test_opening_uses_selected_voice_without_another_desktop_process(self):
        self.convo._voice, self.convo._model = "selected", "selected-model"
        self.assertEqual(await self.convo.greeting(), MP3)
        self.assertFalse(self.synth)

    async def test_asr_formatting_keeps_draft_and_final_transcript(self):
        for final, partial in (("喝茶。", "喝茶"), ("喝茶?", "喝茶？"), ("去 North   Park", "去 North Park")):
            with self.subTest(final=final):
                before = len(self.prompts)
                draft = await self.convo.draft(partial)
                await self.convo.reply_text(final, draft=(partial, draft))
                await self.convo.delivered()
                self.assertEqual(len(self.prompts), before + 1)
                self.assertEqual(self.convo._history[-1][0], final)
        for left, right in (("喝茶", "喝茶？"), ("喝茶", "不喝茶"), ("1.20", "120"),
                            ("喝茶……", "喝茶"), ("Ice tea", "Icetea")):
            self.assertFalse(call.spoken_equivalent(left, right))

    async def test_bound_profile_supplies_display_name_but_keeps_account_out_of_prompt(self):
        async with call.CallConversation(account="123451", peer="234562", nickname="小岚") as other:
            await other.greeting()
            other.opening_delivered()
            opening_text = self.answer
            self.answer = "听到了"
            await other.reply_text("刚才说什么")
            messages = self.prompts[-1]
            self.assertIn("小岚", str(messages))
            self.assertNotIn("234562", str(messages))
            self.assertIn({"role": "assistant", "content": opening_text}, messages)

    async def test_group_conversation_never_loads_a_friend_profile_or_attributes_mixed_speech(self):
        with self.assertRaisesRegex(call.CallError, "invalid_call_scope"):
            call.CallConversation(group_id="345673", peer="234562")
        with patch("call_memory.CallMemory") as memory:
            async with call.CallConversation(group_id="345673", account="123451", nickname="私聊备注") as group:
                self.answer = call.LISTEN
                self.assertEqual(await group.reply_text("我跟小李说点事"), b"")
                self.answer = "在呢"
                await group.reply_text("肥鱼，你在吗")
                await group.delivered()
                self.assertIn("发言人身份未知", self.prompts[-1][0]["content"])
                self.assertNotIn("私聊备注", str(self.prompts[-1]))
            memory.assert_not_called()

    async def test_partial_may_prepare_text_but_only_delivered_final_turn_enters_memory(self):
        note = SimpleNamespace(context="这个人喜欢雨天", reply="")
        mem = self.convo._memory = AsyncMock()
        mem.prepare.return_value = note
        text = "我今天带伞"
        draft = await self.convo.draft(text)
        self.assertFalse(self.synth)
        mem.commit.assert_not_awaited()
        self.assertEqual(await self.convo.reply_text(text, draft=(text, draft)), MP3)
        self.assertEqual(len(self.prompts), 1)
        mem.commit.assert_not_awaited()
        self.convo.discard()
        await self.convo.delivered()
        mem.commit.assert_not_awaited()
        await self.convo.reply_text("最后还是天晴了")
        await self.convo.delivered()
        await self.convo.delivered()
        mem.commit.assert_awaited_once_with(note)
        self.assertNotIn(text, [msg["content"] for msg in self.prompts[-1]])

    async def test_revised_sentence_or_changed_memory_invalidates_draft(self):
        mem = self.convo._memory = AsyncMock()
        mem.prepare.return_value = SimpleNamespace(context="", reply="")
        draft = await self.convo.draft("我想喝茶")
        self.answer = "那来杯咖啡"
        await self.convo.reply_text("我想喝咖啡", draft=("我想喝茶", draft))
        self.assertEqual(self.synth[-1]["input"], self.answer)
        self.convo.discard()
        text = "我平时喝什么"
        draft = await self.convo.draft(text)
        mem.prepare.return_value = SimpleNamespace(context="已知偏好红茶", reply="")
        self.answer = "红茶"
        await self.convo.reply_text(text, draft=(text, draft))
        self.assertEqual(self.synth[-1]["input"], "红茶")
        self.assertEqual(len(self.prompts), 4)

    async def test_model_can_keep_listening_and_use_the_finished_sentence_next_turn(self):
        text = "先听我说，我原本选了红色。"
        self.answer = call.LISTEN
        draft = await self.convo.draft(text)
        self.assertFalse(self.convo._history)
        self.assertEqual(await self.convo.reply_text(text, draft=(text, draft)), b"")
        await self.convo.delivered()
        self.assertFalse(self.synth)
        self.answer = "那就蓝色"
        await self.convo.reply_text("后来我改成了蓝色")
        self.assertIn({"role": "user", "content": text}, self.prompts[-1])
        self.assertNotIn({"role": "assistant", "content": call.LISTEN}, self.prompts[-1])

    async def test_rejects_invalid_and_empty_input(self):
        for data in (b"1", bytes(call.MAX_AUDIO + 2)):
            with self.assertRaisesRegex(call.CallError, "^invalid_pcm$"):
                await self.convo.reply(data)
        self.assertEqual(await self.convo.reply(BEEP), b"")
        self.text = "……"
        self.assertEqual(await self.convo.reply(BEEP * 10), b"")
        self.assertEqual(self.prompts, [])

    async def test_budget_and_failed_voice_do_not_commit_history(self):
        self.budget = True
        with self.assertRaisesRegex(call.CallError, "^qq_budget_exhausted$"):
            await self.convo.reply(BEEP * 10)
        self.assertFalse(self.synth)
        self.budget = False
        self.mp3 = b"not an audio reply"
        with self.assertRaisesRegex(call.CallError, "^tts_invalid_audio$"):
            await self.convo.reply(BEEP * 10)
        self.mp3 = MP3
        await self.convo.reply(BEEP * 10)
        self.assertEqual(len(self.prompts[-1]), 2)

    async def test_hangup_interrupts_pending_recognition(self):
        self.stt_gate = asyncio.Event()
        self.addCleanup(self.stt_gate.set)
        turn = asyncio.create_task(self.convo.reply(BEEP * 10))
        await asyncio.wait_for(self.stt_seen.wait(), 2)
        with self.assertRaisesRegex(call.CallError, "^call_turn_in_progress$"):
            await self.convo.reply(BEEP * 10)
        await asyncio.wait_for(self.convo.close(), 1)
        self.stt_gate.set()
        with self.assertRaises(asyncio.CancelledError):
            await turn
        self.assertFalse(self.prompts)
        with self.assertRaisesRegex(call.CallError, "^call_closed$"):
            await self.convo.reply(BEEP * 10)


if __name__ == "__main__":
    unittest.main()
