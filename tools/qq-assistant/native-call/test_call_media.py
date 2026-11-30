"""A caller may take the first turn while the same QQ media channel is warming."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from call import CableAudio


class FirstCallAudio(unittest.IsolatedAsyncioTestCase):
    async def test_inactive_microphone_ends_one_turn_then_retries_next_on_same_renderer(self):
        audio = CableAudio("helper", "ffmpeg", "cable")
        proc = SimpleNamespace(stderr=SimpleNamespace(readline=AsyncMock(return_value=b"PREROLL\n")))
        notices, written = [], []
        audio.on_mic_status = notices.append
        audio.wait_mic = AsyncMock(side_effect=[False, True, True])

        @asynccontextmanager
        async def create(*args, **kwargs):
            yield proc

        async def render(process, chunks, on_playing):
            self.assertIs(proc, process)
            written.extend([chunk async for chunk in chunks])

        audio._stream_to = render
        with patch("call.child", create), patch("sys.stderr"):
            async with audio.call_media(123):
                self.assertIs(await audio._play_pcm(b"not ready"), False)
                self.assertEqual(written, [])
                self.assertIsNot(await audio._play_pcm(b"second attempt"), False)
        self.assertEqual(written, [b"second attempt"])
        self.assertEqual(notices, [False, True])
        self.assertEqual([args.args[1] for args in audio.wait_mic.await_args_list], [14000, 14000, 150])

    async def test_caller_interrupts_opening_and_uses_warmed_first_renderer(self):
        stable = asyncio.Event()
        priming = asyncio.Event()
        voice_ready = asyncio.Event()
        renderers = []
        sent = []
        audio = CableAudio("helper", "ffmpeg", "cable")

        @asynccontextmanager
        async def create(helper, command, endpoint, **pipes):
            proc = SimpleNamespace(stderr=SimpleNamespace(readline=AsyncMock(return_value=b"PREROLL\n")))
            renderers.append((command, proc))
            yield proc

        async def mic(pid, timeout_ms, *, stable_ms=0):
            self.assertEqual(pid, 123)
            if stable_ms:
                self.assertEqual(stable_ms, 2000)
                priming.set()
                await stable.wait()
            return True

        async def encode_greeting(_):
            voice_ready.set()
            return b"old greeting"

        async def stream(proc, chunks, on_playing):
            for_data = [bytes(data) async for data in chunks]
            sent.append((proc, b"".join(for_data)))

        async def reply(data):
            yield data

        audio.wait_mic = mic
        audio._decode = encode_greeting
        audio._stream_to = stream
        with patch("call.child", create):
            async with audio.call_media(123):
                await asyncio.wait_for(priming.wait(), 1)
                opening = asyncio.create_task(audio.speak_opening(123, AsyncMock(return_value=b"mp3"),
                                                                 AsyncMock(return_value=True)))
                await asyncio.wait_for(voice_ready.wait(), 1)
                opening.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await opening
                first_reply = asyncio.create_task(audio.speak_stream(reply(b"first reply")))
                await asyncio.sleep(0)
                self.assertFalse(first_reply.done())
                self.assertEqual(len(renderers), 1)
                stable.set()
                await first_reply
                await audio.speak_stream(reply(b"next reply"))
        self.assertEqual([cmd for cmd, _ in renderers], ["play-first", "play-stream"])
        self.assertEqual(sent, [(renderers[0][1], b"first reply"), (renderers[1][1], b"next reply")])
