import asyncio
import math
import random
import struct
import unittest
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from conversation import CallConversation, CallError, FRAME_BYTES, LISTEN, SpeechSegmenter
from realtime_turn import CallTurns, PendingDraft, ScribeConnection, StreamingTurn, spoken_text


class RealtimeTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, partials, final, *, denied=False):
        async def socket(request):
            self.assertEqual(request.query["filter_background_audio"], "true")
            self.assertEqual(request.headers["xi-api-key"], "fixture")
            if denied:
                raise web.HTTPForbidden()
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.send_json({"message_type": "session_started"})
            for text in partials:
                await ws.send_json({"message_type": "partial_transcript", "text": text,
                                    "turn_probability": .95})
                await asyncio.sleep(.005)
            async for frame in ws:
                if frame.json()["commit"]:
                    await ws.send_json({"message_type": "committed_transcript", "text": final})
                    break
            return ws

        app = web.Application()
        app.router.add_get("/scribe", socket)
        async with TestServer(app) as server, aiohttp.ClientSession() as http:
            conversation = Mock(http=http, recognition_key="fixture", draft=AsyncMock(return_value="拟稿"))
            heard = Mock()
            turn = StreamingTurn(conversation, heard, Mock(), endpoint=str(server.make_url("/scribe")))
            turn.audio(bytes(6400))
            try:
                result = await turn.result()
                return result, heard.call_count, conversation.draft.await_count
            finally:
                await turn.close()

    async def test_only_equivalent_spoken_final_reuses_draft(self):
        text = "请提醒我周末买梨。"
        self.assertEqual(await self.exercise([text, text], text), ((text, (text, "拟稿")), 1, 1))
        fixed = "不对，请提醒我周三买橘子。"
        self.assertEqual(await self.exercise([text, text, fixed], fixed), ((fixed, None), 1, 1))
        self.assertEqual(await self.exercise([text, text], text[:-1]), ((text[:-1], (text, "拟稿")), 1, 1))
        self.assertEqual(await self.exercise([text, text], text[:-1] + "？"), ((text[:-1] + "？", None), 1, 1))
        # A stable lexical prefix and strong acoustic turn-end prediction can
        # prepare the final spelling before a second identical partial arrives.
        self.assertEqual(await self.exercise([text[:-1], text], text), ((text, (text, "拟稿")), 0, 1))

    async def test_no_speech_permission_failure_and_bracketed_sounds(self):
        self.assertEqual(await self.exercise(["", "（音乐）"], ""), (("", None), 0, 0))
        self.assertEqual(await self.exercise([], "", denied=True), ((None, None), 0, 0))
        for text in ["[music]", "（背景音乐）", "(noise) [laughter]", "..."]:
            self.assertEqual(spoken_text(text), "")

    async def test_shared_socket_resets_at_each_commit_and_does_not_survive_idle_or_hangup(self):
        sockets, packets = [], []
        async def service(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            sockets.append(ws)
            await ws.send_json({"message_type": "session_started"})
            async for msg in ws:
                block = msg.json()
                packets.append(block["audio_base_64"])
                if block["commit"]:
                    await ws.send_json({"message_type": "committed_transcript", "text": str(len(packets))})
            return ws
        app = web.Application()
        app.router.add_get("/scribe", service)
        async with TestServer(app) as server, aiohttp.ClientSession() as http:
            convo = Mock(http=http, recognition_key="fixture")
            endpoint = str(server.make_url("/scribe"))
            async def test_turn(pool):
                child = StreamingTurn(convo, Mock(), Mock(), connection=pool)
                try:
                    child.audio(bytes(1600))
                    return (await child.result())[0]
                finally:
                    await child.close()
            pool = ScribeConnection(convo, endpoint, idle_seconds=.05)
            try:
                pool.warm()
                await pool.warmup
                self.assertEqual(packets, [])
                self.assertEqual(await test_turn(pool), "1")
                self.assertEqual(await test_turn(pool), "2")
                self.assertEqual(len(sockets), 1)
                await asyncio.sleep(.08)
                self.assertTrue(sockets[0].closed)
                self.assertEqual(await test_turn(pool), "3")
                self.assertEqual(len(sockets), 2)
            finally:
                await pool.close()
            another = ScribeConnection(convo, endpoint)
            try:
                self.assertEqual(await test_turn(another), "4")
                self.assertEqual(len(sockets), 3)
            finally:
                await another.close()

    async def test_accept_new_phrase_without_waiting_for_previous_matching_draft(self):
        first = "明早散步"
        second = "不对，下午再去"
        blocked = asyncio.create_task(asyncio.sleep(20, result="过时回答"))
        convo = Mock(recognition_key="", reply_text=AsyncMock(return_value=b"new"), delivered=AsyncMock())
        audio = Mock(speak=AsyncMock())
        turns = CallTurns(convo, audio, lambda: True, SpeechSegmenter())
        stream = Mock(result=AsyncMock(return_value=(first, PendingDraft(first, blocked))),
                      close=AsyncMock())
        try:
            turns.sequence = 1
            await turns._route(1, stream, b"one", asyncio.get_running_loop().time())
            await asyncio.sleep(0)
            turns.sequence = 2
            convo.recognize = AsyncMock(return_value=second)
            await turns._route(2, None, b"two", asyncio.get_running_loop().time())
            await asyncio.wait_for(turns.answer, 1)
            self.assertTrue(blocked.cancelled())
            convo.reply_text.assert_awaited_once_with(first + "\n" + second, draft=None)
        finally:
            await turns.close()
            blocked.cancel()
            await asyncio.gather(blocked, return_exceptions=True)

    async def test_speaking_answer_is_interrupted_by_new_topic_as_separate_turn(self):
        speaking = asyncio.Event()
        async def render(_):
            speaking.set()
            await asyncio.Future()
        audio = Mock(speak=AsyncMock(side_effect=render))
        convo = Mock(recognition_key="", recognize=AsyncMock(side_effect=["下午去哪", "今晚吃什么"]),
                     reply_text=AsyncMock(return_value=b"answer"), delivered=AsyncMock())
        turns = CallTurns(convo, audio, lambda: True, SpeechSegmenter())
        try:
            turns.run_job(turns.respond())
            turns.feed(b"first")
            turns.finish(b"first")
            await asyncio.wait_for(speaking.wait(), 1)
            speaking.clear()
            turns.feed(b"second")
            turns.finish(b"second")
            await asyncio.wait_for(speaking.wait(), 1)
            self.assertEqual(convo.reply_text.await_args.args, ("今晚吃什么",))
            convo.delivered.assert_not_awaited()
        finally:
            await turns.close()

    async def test_failed_realtime_retries_same_pcm_using_batch_once(self):
        speech = "想聊两句"
        convo = Mock(recognition_key="fixture", recognize=AsyncMock(return_value=speech),
                     reply_text=AsyncMock(return_value=b"answer"), delivered=AsyncMock())
        audio = Mock(speak=AsyncMock())
        turns = CallTurns(convo, audio, lambda: True, SpeechSegmenter())
        try:
            failed = Mock(result=AsyncMock(return_value=(None, None)), close=AsyncMock())
            with patch("realtime_turn.StreamingTurn", return_value=failed):
                turns.feed(b"pcm")
                turns.finish(b"same-pcm")
                job = turns.run_job(turns.respond())
                async with asyncio.timeout(1):
                    while not convo.delivered.await_count:
                        await asyncio.sleep(.005)
                convo.recognize.assert_awaited_once_with(b"same-pcm")
                convo.reply_text.assert_awaited_once_with(speech, draft=None)
                audio.speak.assert_awaited_once_with(b"answer")
                job.cancel()
        finally:
            await turns.close()

    async def test_spoken_correction_cancels_undelivered_audio_and_combines_the_question(self):
        first_started = asyncio.Event()
        delivered = asyncio.Event()
        async def answer(text, **_):
            if text == "周六去公园":
                first_started.set()
                await asyncio.Future()
            return b"corrected"
        convo = Mock(recognition_key="", recognize=AsyncMock(side_effect=["周六去公园", "不对，周日"]),
                     reply_text=AsyncMock(side_effect=answer),
                     delivered=AsyncMock(side_effect=delivered.set))
        audio = Mock(speak=AsyncMock())
        turns = CallTurns(convo, audio, lambda: True, SpeechSegmenter())
        try:
            turns.run_job(turns.respond())
            turns.feed(b"one"); turns.finish(b"one")
            await asyncio.wait_for(first_started.wait(), 1)
            turns.feed(b"two"); turns.finish(b"two")
            await asyncio.wait_for(delivered.wait(), 1)
            self.assertEqual(convo.reply_text.await_args.args, ("周六去公园\n不对，周日",))
            audio.speak.assert_awaited_once_with(b"corrected")
            convo.delivered.assert_awaited_once()
            convo.discard.assert_called_once()
        finally:
            await turns.close()

    async def test_mixed_group_channel_keeps_bystander_separate_and_direct_question_next(self):
        first, side, following = "肥鱼，图书馆几点开门？", "小李，你把伞递给我。", "肥鱼，几点关门？"
        for phase in ("generating", "playing"):
            with self.subTest(phase=phase):
                started, release = asyncio.Event(), asyncio.Event()
                prompts, played = [], []
                group = CallConversation(group_id="123456")
                group._http = Mock()  # no network or profile access
                group.recognize = AsyncMock(side_effect=[first, side, following])
                async def generate(text, context=""):
                    prompts.append(text)
                    if text == first and phase == "generating":
                        started.set()
                        await release.wait()
                    return LISTEN if text == side else text
                async def speak(pcm):
                    if pcm == first.encode() and phase == "playing":
                        started.set()
                        await release.wait()
                    played.append(pcm.decode())
                group._generate = generate
                group._speak = AsyncMock(side_effect=lambda text, limit: text.encode())
                turns = CallTurns(group, Mock(speak=AsyncMock(side_effect=speak)), lambda: True, SpeechSegmenter())
                try:
                    turns.run_job(turns.respond())
                    turns.feed(b"first")
                    turns.finish(b"first")
                    await asyncio.wait_for(started.wait(), 1)
                    turns.feed(b"side")
                    turns.finish(b"side")
                    turns.feed(b"following")
                    turns.finish(b"following")
                    async with asyncio.timeout(1):
                        while len(turns.group_queue) != 2:
                            await asyncio.sleep(.005)
                    self.assertEqual(prompts, [first])
                    release.set()
                    async with asyncio.timeout(1):
                        while len(group._history) < 3:
                            await asyncio.sleep(.005)
                    self.assertEqual(prompts, [first, following, side])
                    self.assertEqual(played, [first, following])
                    self.assertEqual(list(group._history), [(first, first), (following, following), (side, None)])
                    self.assertIsNone(group._memory)
                finally:
                    await turns.close()

    async def test_group_explicit_request_to_pause_can_interrupt_an_answer(self):
        started, interrupted, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        first, second = "肥鱼，讲个故事吧", "肥鱼，等一下，改讲个笑话"
        async def speak(pcm):
            if pcm == b"story":
                started.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    interrupted.set()
                    raise
        convo = Mock(group_call=True, recognition_key="", recognize=AsyncMock(side_effect=[first, second]),
                     reply_text=AsyncMock(side_effect=[b"story", b"joke"]), delivered=AsyncMock(side_effect=finished.set))
        turns = CallTurns(convo, Mock(speak=AsyncMock(side_effect=speak)), lambda: True, SpeechSegmenter())
        try:
            turns.run_job(turns.respond())
            turns.feed(b"one")
            turns.finish(b"one")
            await asyncio.wait_for(started.wait(), 1)
            turns.feed(b"two")
            turns.finish(b"two")
            await asyncio.wait_for(finished.wait(), 1)
            self.assertTrue(interrupted.is_set())
            self.assertEqual(convo.reply_text.await_args.args, (second,))
            convo.delivered.assert_awaited_once()
        finally:
            await turns.close()

    async def test_unclassified_followup_holds_playback_until_noise_is_excluded(self):
        answer_ready = asyncio.Event()
        send = asyncio.Event()
        classify_noise = asyncio.Event()
        async def recognition(pcm):
            if pcm == b"noise":
                await classify_noise.wait()
                return ""
            return "正常的一句话"
        async def play(text, *, draft, audio, ready):
            answer_ready.set()
            await send.wait()
            if await ready():
                await audio.speak_stream()
                return True
            return False
        convo = Mock(recognition_key="", recognize=AsyncMock(side_effect=recognition),
                     play_reply=AsyncMock(side_effect=play), delivered=AsyncMock())
        audio = Mock(speak_stream=AsyncMock())
        turns = CallTurns(convo, audio, lambda: True, SpeechSegmenter())
        try:
            turns.run_job(turns.respond())
            turns.feed(b"speech")
            turns.finish(b"speech")
            await asyncio.wait_for(answer_ready.wait(), 1)
            turns.feed(b"noise")
            turns.finish(b"noise")
            send.set()
            await asyncio.sleep(.03)
            audio.speak_stream.assert_not_awaited()
            self.assertFalse(turns.classified.is_set())
            classify_noise.set()
            async with asyncio.timeout(1):
                while not convo.delivered.await_count:
                    await asyncio.sleep(.005)
            audio.speak_stream.assert_awaited_once()
        finally:
            await turns.close()

    async def test_transient_provider_failure_silences_one_turn_but_budget_failure_surfaces(self):
        for failure in ["stt_http_503", "qq_budget_exhausted"]:
            with self.subTest(failure=failure):
                convo = Mock(recognition_key="", recognize=AsyncMock(side_effect=[CallError(failure), "重试"]),
                             reply_text=AsyncMock(return_value=b"answer"), delivered=AsyncMock())
                turns = CallTurns(convo, Mock(speak=AsyncMock()), lambda: True, SpeechSegmenter())
                try:
                    turns.run_job(turns.respond())
                    turns.feed(b"one")
                    turns.finish(b"one")
                    turns.feed(b"two")
                    turns.finish(b"two")
                    if failure == "qq_budget_exhausted":
                        error = await asyncio.wait_for(turns.failure, 1)
                        self.assertEqual(str(error), failure)
                    else:
                        async with asyncio.timeout(1):
                            while not convo.delivered.await_count:
                                await asyncio.sleep(.005)
                        convo.delivered.assert_awaited_once()
                finally:
                    await turns.close()


class EndpointTests(unittest.TestCase):
    def test_simultaneous_speech_on_one_channel_produces_one_anonymous_segment(self):
        mixed = struct.pack("<18240h", *(round(
            (500 * math.sin(n * .12) + 160 * math.sin(n * .32) if n < 14000 else 0) +
            (400 * math.sin(n * .20) + 210 * math.sin(n * .59) if n > 3200 else 0))
            for n in range(18240)))
        segments = SpeechSegmenter().feed(mixed + bytes(FRAME_BYTES * 66))
        self.assertEqual(len(segments), 1)
        self.assertIn(mixed, segments[0])

    def test_quiet_voiced_phrase_opens_without_converting_ambient_noise_to_speech(self):
        frames = []
        for level in (100, 115, 135, 150, 140, 120, 105) * 3:
            frames.append(struct.pack("<320h", *(round(level * (math.sin(x * .16) + .35 * math.sin(x * .42)))
                                                 for x in range(320))))
        segmenter = SpeechSegmenter()
        audio = Mock()
        pcm = bytes(FRAME_BYTES * 10) + b"".join(frames) + bytes(FRAME_BYTES * 30)
        out = segmenter.feed(pcm, filter_chime=True, on_audio=audio)
        self.assertEqual(len(out), 1)
        self.assertIn(b"".join(frames), out[0])
        self.assertTrue(audio.called)

    def test_ambient_hiss_hum_and_transient_click_do_not_start_a_turn(self):
        rand = random.Random(1)
        signal = struct.pack("<16000h", *(rand.randint(-600, 600) for _ in range(16000)))
        hum = struct.pack("<16000h", *(int(800 * math.sin(2 * math.pi * 60 * n / 16000))
                                      for n in range(16000)))
        for pcm in [signal, hum, b"\xff\x7f" * 128 + bytes(FRAME_BYTES * 50)]:
            with self.subTest(samples=len(pcm)):
                segmenter = SpeechSegmenter()
                audio = Mock()
                self.assertEqual(segmenter.feed(pcm + bytes(FRAME_BYTES * 70), on_audio=audio), [])
                audio.assert_not_called()

    def test_low_level_continuous_harmonic_fan_does_not_open_recognition(self):
        for hz in (60, 90, 140):
            rand = random.Random(hz)
            phase = math.tau * hz / 16000
            fan = struct.pack("<16000h", *(round(160 * (math.sin(phase * n) + .38 * math.sin(2 * phase * n)
                                                        + .18 * math.sin(4 * phase * n) + .04 * rand.uniform(-1, 1)))
                                           for n in range(16000)))
            with self.subTest(hz=hz):
                audio = Mock()
                segmenter = SpeechSegmenter()
                self.assertEqual(segmenter.feed(fan + bytes(FRAME_BYTES * 65), on_audio=audio), [])
                audio.assert_not_called()
                segmenter = SpeechSegmenter()
                self.assertEqual(segmenter.feed(fan), [])
                voice = struct.pack("<320h", *(round(700 * math.sin(x * .16) + 220 * math.sin(x * .42))
                                               for x in range(320)))
                self.assertEqual(segmenter.feed(voice * 20), [])
                finished = segmenter.feed(fan)
                self.assertEqual(len(finished), 1)
                self.assertIn(voice * 20, finished[0])
                self.assertFalse(segmenter.speaking)

    def test_low_end_probability_preserves_a_pause_and_high_confidence_commits(self):
        frame = struct.pack("<320h", *(int(900 * math.sin(x * .16) + 300 * math.sin(x * .42))
                                      for x in range(320)))
        segmenter = SpeechSegmenter()
        segmenter.feed(frame * 24)
        segmenter.turn_probability = .15
        self.assertEqual(segmenter.feed(bytes(FRAME_BYTES * 50)), [])
        self.assertEqual(segmenter.feed(frame * 18), [])
        segmenter.turn_probability = .95
        out = segmenter.feed(bytes(FRAME_BYTES * 20))
        self.assertEqual(len(out), 1)
        self.assertIn(frame * 24 + bytes(FRAME_BYTES * 50) + frame * 18, out[0])
