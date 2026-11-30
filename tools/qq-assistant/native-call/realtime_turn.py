"""Stream one bounded, locally detected phone utterance to Scribe. No audio or text logs."""

import asyncio
import base64
import re
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass

import aiohttp

from conversation import CallError, spoken_equivalent

ENDPOINT = "wss://api.elevenlabs.io/v1/speech-to-text/realtime"
CHUNK = 3200  # 100 ms of PCM16/16 kHz mono
TRANSIENT = re.compile(r"(?:stt|chat|tts)_(?:unavailable|http_(?:408|425|429|5\d\d))")
# A vocative affects scheduling only. The model still decides whether to reply
# to every selected utterance, including ones that do not name Feiyu.
GROUP_ADDRESS = re.compile(r"(?:^|[，,。.!！?？、：:\n])\s*(?:(?:嘿|嗨|喂|哎|诶)\s*)?"
                           r"(?:[小大]?肥鱼|鲸鱼娘)(?=$|[，,。.!！?？、：:~～\s你能帮请在来听再等])")
GROUP_INTERRUPT = re.compile(r"(?:[小大]?肥鱼|鲸鱼娘)[，,、：:\s]*(?:等一?下|等一等|等等|先停|停一下|别说了|打断一下)")


def spoken_text(value):
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if (len(text) > 1500 or not any(c.isalnum() for c in text)
            or re.fullmatch(r"(?:[\[(（【][^\])）】]+[\])）】]\s*)+", text)):
        return ""
    return text


@dataclass
class PendingDraft:
    candidate: str
    task: asyncio.Task

    async def resolve(self):
        answer, = await asyncio.gather(self.task, return_exceptions=True)
        return (self.candidate, answer) if isinstance(answer, str) and answer else None

    def release(self, _):
        # The owner may be cancelled before its coroutine starts.
        if not self.task.done():
            self.task.cancel()
        elif not self.task.cancelled():
            self.task.exception()


class ScribeConnection:
    """One private socket for nearby turns in this call. Never send silence to keep it alive."""

    def __init__(self, conversation, endpoint=ENDPOINT, idle_seconds=8):
        self.conversation = conversation
        self.endpoint = endpoint
        self.idle_seconds = idle_seconds
        self.socket = self.timer = self.warmup = None
        self.lock = asyncio.Lock()
        self.closing = set()

    def _retire(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        if self.socket is not None:
            close = asyncio.create_task(self.socket.close())
            self.socket = None
            self.closing.add(close)
            close.add_done_callback(self._closed)

    def _closed(self, task):
        self.closing.discard(task)
        if not task.cancelled():
            task.exception()

    async def _open(self):
        if self.socket is None or self.socket.closed:
            params = {"model_id": "scribe_v3_live", "audio_format": "pcm_16000",
                      "commit_strategy": "manual", "filter_background_audio": "true"}
            self.socket = await self.conversation.http.ws_connect(
                self.endpoint, params=params, max_msg_size=32768,
                timeout=aiohttp.ClientWSTimeout(ws_close=.45),
                headers={"xi-api-key": self.conversation.recognition_key})
            if (await self.socket.receive_json()).get("message_type") != "session_started":
                raise aiohttp.ClientError("scribe_session_unavailable")

    @asynccontextmanager
    async def use(self):
        # A commit has no client-supplied turn ID. Only hand the stream to the
        # next turn after the preceding committed_transcript has been consumed.
        async with self.lock:
            if self.timer is not None:
                self.timer.cancel()
            try:
                await self._open()
                yield self.socket
            except BaseException:
                self._retire()  # A disrupted commit is never reused.
                raise
            else:
                self.timer = asyncio.get_running_loop().call_later(self.idle_seconds, self._retire)

    def warm(self):
        async def connect():
            try:
                async with asyncio.timeout(1.4), self.use():
                    pass
            except (aiohttp.ClientError, OSError, ValueError, TypeError, TimeoutError):
                pass
        if self.warmup is None:
            self.warmup = asyncio.create_task(connect())

    async def close(self):
        if self.warmup:
            self.warmup.cancel()
            await asyncio.gather(self.warmup, return_exceptions=True)
        self._retire()
        await asyncio.gather(*self.closing, return_exceptions=True)


class StreamingTurn:
    def __init__(self, conversation, on_speech, on_probability, endpoint=ENDPOINT, *, connection=None):
        self.conversation = conversation
        self.on_speech = on_speech
        self.on_probability = on_probability
        self.connection = connection or ScribeConnection(conversation, endpoint)
        self.owns_connection = connection is None
        self.buffer = bytearray()
        self.changed = asyncio.Event()
        self.ended = False
        self.partial = self.draft_text = ""
        self.draft_attempts = 0
        self.draft = None
        self.recognized = False
        self.runner = asyncio.create_task(self._run())

    def audio(self, chunk):
        if not self.runner.done() and not self.ended:
            self.buffer.extend(chunk)
            if len(self.buffer) >= CHUNK:
                self.changed.set()

    def end(self):
        self.ended = True
        self.changed.set()

    def _partial(self, event):
        text = spoken_text(event.get("text"))
        probability = event.get("turn_probability")
        if isinstance(probability, (float, int)) and 0 <= probability <= 1:
            self.on_probability(float(probability))
        stable = bool(text and text == self.partial)
        if self.draft and not spoken_equivalent(self.draft_text, text):
            self.draft.cancel()
        if stable and not self.recognized:
            self.recognized = True
            self.on_speech()
        # At a strong predicted turn end Scribe often adds final punctuation
        # one packet before it repeats the exact text. Start on that packet;
        # A change to the words or to the question still invalidates it.
        prefix = self.partial.rstrip("，。！？、,.!?… ")
        confident_end = (isinstance(probability, (int, float)) and probability >= .88
                         and len(prefix) >= 5 and text.startswith(prefix[:max(5, len(prefix) * 4 // 5)]))
        candidate = stable and (probability is None or isinstance(probability, (int, float)) and probability >= .65)
        if (len(text) >= 6 and not spoken_equivalent(text, self.draft_text) and self.draft_attempts < 2
                and (candidate or confident_end and not self.draft_attempts)):
            if self.draft is not None:
                self.draft.add_done_callback(lambda task: None if task.cancelled() else task.exception())
            self.draft_attempts += 1
            self.draft_text = text
            self.draft = asyncio.create_task(self.conversation.draft(text))
        self.partial = text

    async def _send(self, ws):
        while True:
            await self.changed.wait()
            self.changed.clear()
            while len(self.buffer) >= CHUNK or self.ended:
                packet = self.buffer[:CHUNK]
                del self.buffer[:CHUNK]
                commit = self.ended and not self.buffer
                # Official clients send an empty commit when all PCM was already streamed.
                await ws.send_json({"message_type": "input_audio_chunk", "sample_rate": 16000,
                                    "audio_base_64": base64.b64encode(packet).decode("ascii"), "commit": commit})
                if commit:
                    return

    async def _run(self):
        try:
            async with asyncio.timeout(25):
                async with self.connection.use() as ws:
                    send = asyncio.create_task(self._send(ws))
                    try:
                        async for frame in ws:
                            if frame.type != aiohttp.WSMsgType.TEXT:
                                break
                            event = frame.json()
                            kind = event.get("message_type")
                            if kind == "partial_transcript":
                                self._partial(event)
                            elif kind == "committed_transcript" and self.ended:
                                await send
                                return spoken_text(event.get("text"))
                            elif kind != "warning":
                                break
                        raise aiohttp.ClientError("scribe_commit_missing")
                    finally:
                        send.cancel()
                        await asyncio.gather(send, return_exceptions=True)
        except (aiohttp.ClientError, OSError, ValueError, TypeError, AttributeError, TimeoutError):
            pass
        return None  # HTTP fallback keeps the untouched PCM from the local segmenter.

    async def result(self, *, detach_draft=False):
        self.end()
        try:
            text = await asyncio.wait_for(self.runner, 1.65)
        except TimeoutError:
            text = None
        draft = None
        if self.draft and text and spoken_equivalent(text, self.draft_text) and not self.draft.cancelled():
            pending = PendingDraft(self.draft_text, self.draft)
            if detach_draft:
                # The answer owns the matching in-flight generation. Recognition
                # of the next utterance can now proceed immediately.
                self.draft = None
                return text, pending
            try:
                async with asyncio.timeout(1.5):
                    draft = await pending.resolve()
            except TimeoutError:
                pass
        return text, draft

    async def close(self):
        tasks = [self.runner]
        if self.draft is not None:
            tasks.append(self.draft)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.owns_connection:
            await self.connection.close()
        self.buffer.clear()


class CallTurns:
    """One speech lane. Recognition stays live while a previous answer is being prepared or played."""

    def __init__(self, conversation, audio, verify, segmenter, *, on_prediction=None):
        self.conversation = conversation
        self.audio = audio
        self.verify = verify
        self.segmenter = segmenter
        self.on_prediction = on_prediction
        self.connection = ScribeConnection(conversation) if getattr(conversation, "recognition_key", None) else None
        self.sequence = self.confirmed = 0
        self.current = None
        self.ready = asyncio.Queue(maxsize=3)
        self.quiet = asyncio.Event()
        self.quiet.set()
        self.classified = asyncio.Event()
        self.classified.set()
        self.opening = self.answer = None
        self.answer_text = self.continuation = ""
        self.started_answer = 0.
        self.playback_authorized = False
        self.group_call = getattr(conversation, "group_call", False) is True
        self.group_queue = deque()
        self.group_worker = None
        self.group_addressed = self.group_heard = False
        self.streams = set()
        self.jobs = set()
        self.failure = asyncio.get_running_loop().create_future()
        self.fallback_until = 0.

    def run_job(self, coro):
        task = asyncio.create_task(coro)
        self.jobs.add(task)
        def done(completed):
            self.jobs.discard(completed)
            error = None if completed.cancelled() else completed.exception()
            if error is not None and not self.failure.done():
                self.failure.set_result(error)
        task.add_done_callback(done)
        return task

    def heard(self, number):
        if self.group_call:
            self.group_heard = True
            if self.opening and not self.opening.done():
                self.opening.cancel()
            # A partial from the mixed channel has no speaker identity. Wait
            # for the final words before deciding who should yield the floor.
            return
        if number <= self.confirmed:
            return
        self.confirmed = number
        for stream in self.streams:
            if stream.number < number and stream.draft:
                stream.draft.cancel()
        if self.opening and not self.opening.done():
            self.opening.cancel()
        if self.answer and not self.answer.done():
            if not self.playback_authorized and asyncio.get_running_loop().time() - self.started_answer < 5:
                self.continuation = self.answer_text
            self.answer.cancel()

    def feed(self, chunk):
        self.quiet.clear()
        if self.current is None:
            self.classified.clear()
            self.sequence += 1
            number = self.sequence
            stream = None
            if self.connection and asyncio.get_running_loop().time() >= self.fallback_until:
                def probability(value):
                    if self.current is not None and self.current[0] == number:
                        self.segmenter.turn_probability = value
                        if self.on_prediction:
                            self.on_prediction()
                stream = StreamingTurn(self.conversation, lambda: self.heard(number), probability, connection=self.connection)
                stream.number = number
                self.streams.add(stream)
            self.current = number, stream
        if self.current[1]:
            self.current[1].audio(chunk)

    def finish(self, pcm):
        self.quiet.set()
        if self.current is None:
            return
        number, stream = self.current
        self.current = None
        if not pcm:
            if stream:
                self.run_job(self.release(stream))
            self.classified.set()
            return
        if stream:
            stream.end()
        if self.ready.full():
            _, old, _, _ = self.ready.get_nowait()
            if old:
                self.run_job(self.release(old))
        self.ready.put_nowait((number, stream, pcm, asyncio.get_running_loop().time()))

    async def release(self, stream):
        await stream.close()
        self.streams.discard(stream)

    async def opening_ready(self):
        # A real voice can have started before Scribe has a stable partial.
        # Do not let an unrecognizable connection sound suppress the whole hello.
        if not self.classified.is_set():
            try:
                await asyncio.wait_for(self.classified.wait(), 1.25)
            except TimeoutError:
                if any(s.partial for s in self.streams):
                    try:
                        await asyncio.wait_for(self.classified.wait(), 1.)
                    except TimeoutError:
                        pass
        return not self.confirmed and not self.group_heard and self.verify()

    async def _answer(self, number, text, draft):
        delivered = False
        async def ready():
            while True:
                await self.quiet.wait()
                await self.classified.wait()
                if self.quiet.is_set() and self.classified.is_set():
                    self.playback_authorized = self.confirmed == number and self.verify()
                    return self.playback_authorized
        try:
            if isinstance(draft, PendingDraft):
                draft = await draft.resolve()
            streaming = getattr(self.conversation, "play_reply", None)
            if asyncio.iscoroutinefunction(streaming) and asyncio.iscoroutinefunction(
                    getattr(self.audio, "speak_stream", None)):
                played = await streaming(text, draft=draft, audio=self.audio, ready=ready)
            else:
                reply = await self.conversation.reply_text(text, draft=draft)
                played = bool(reply and await ready())
                if played:
                    await self.audio.speak(reply)
            if played and self.verify():
                await self.conversation.delivered()
                delivered = True
        except CallError as exc:
            if not TRANSIENT.fullmatch(str(exc)):
                raise
        finally:
            if not delivered:
                self.conversation.discard()

    async def respond(self):
        while True:
            await self._route(*await self.ready.get())

    def _queue_group(self, number, text, draft):
        self.heard(number)
        addressed = bool(GROUP_ADDRESS.search(text))
        if addressed and self.answer and not self.answer.done():
            if not self.group_addressed or GROUP_INTERRUPT.search(text):
                self.answer.cancel()
        # Direct questions keep their order ahead of incidental conversation.
        # Bound the backlog during a lively call, keeping direct questions first.
        self.group_queue.append((number, text, draft, addressed))
        if addressed:
            self.group_queue = deque(sorted(self.group_queue, key=lambda item: not item[3]))
        if len(self.group_queue) > 3:
            _, _, dropped, _ = self.group_queue.pop()
            if isinstance(dropped, PendingDraft):
                dropped.release(None)
        if self.group_worker is None or self.group_worker.done():
            self.group_worker = self.run_job(self._respond_group())

    async def _respond_group(self):
        if self.opening:
            await asyncio.gather(self.opening, return_exceptions=True)
        while self.group_queue:
            number, text, draft, self.group_addressed = self.group_queue.popleft()
            self.confirmed = number
            self._start_answer(number, text, draft)
            await asyncio.gather(self.answer, return_exceptions=True)
            if self.failure.done():
                return

    def _start_answer(self, number, text, draft):
        self.answer_text = text
        self.started_answer = asyncio.get_running_loop().time()
        self.playback_authorized = False
        self.answer = self.run_job(self._answer(number, text, draft))
        if isinstance(draft, PendingDraft):
            self.answer.add_done_callback(draft.release)

    async def _route(self, number, stream, pcm, ended):
        text, draft = None, None
        try:
            if stream:
                try:
                    text, draft = await stream.result(detach_draft=True)
                    if text is None:
                        self.fallback_until = asyncio.get_running_loop().time() + 30
                finally:
                    await self.release(stream)
            if not self.verify():
                return
            if not self.group_call and number + 1 < self.confirmed:
                return
            if text is None:
                try:
                    text = spoken_text(await self.conversation.recognize(pcm))
                except CallError as exc:
                    if not TRANSIENT.fullmatch(str(exc)):
                        raise
                    text = ""
            if number == self.sequence:
                self.classified.set()
            if not text:
                return
            if self.group_call:
                self._queue_group(number, text, draft)
                draft = None  # owned by the group queue or current answer
                return
            if number < self.confirmed:
                # A quick second sentence can be recognized before its
                # predecessor has finished transcribing or started an answer.
                if number + 1 == self.confirmed and asyncio.get_running_loop().time() - ended < 5:
                    self.continuation = (self.continuation + "\n" + text).strip()[-1500:]
                return
            self.heard(number)
            previous = [job for job in (self.opening, self.answer) if job is not None]
            await asyncio.gather(*previous, return_exceptions=True)
            if number != self.confirmed:
                return
            if self.continuation:
                text = (self.continuation + "\n" + text)[-1500:]
                self.continuation = ""
                if isinstance(draft, PendingDraft):
                    draft.task.cancel()
                    await asyncio.gather(draft.task, return_exceptions=True)
                draft = None
            self._start_answer(number, text, draft)
            draft = None
        finally:
            if isinstance(draft, PendingDraft):
                draft.task.cancel()
                await asyncio.gather(draft.task, return_exceptions=True)

    async def close(self):
        for task in self.jobs:
            task.cancel()
        await asyncio.gather(*self.jobs, return_exceptions=True)
        for _, _, draft, _ in self.group_queue:
            if isinstance(draft, PendingDraft):
                draft.release(None)
        self.group_queue.clear()
        await asyncio.gather(*(s.close() for s in self.streams), return_exceptions=True)
        self.streams.clear()
        if self.connection:
            await self.connection.close()
