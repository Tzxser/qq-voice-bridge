"""Live QQ call turns with transient audio and peer-scoped selective memory."""

import asyncio
import io
import json
import math
import os
import re
import runpy
import wave
from collections import deque
from datetime import datetime
from pathlib import Path

import aiohttp


SAMPLE_RATE = 16000
FRAME_BYTES = SAMPLE_RATE * 2 // 50  # 20 ms, signed little-endian PCM16 mono
MAX_FRAMES = 900                      # split continuous speech after 18 s
MAX_AUDIO = MAX_FRAMES * FRAME_BYTES
BRIDGE = "http://127.0.0.1:6198/v1"
SCRIBE = "https://api.elevenlabs.io/v1/speech-to-text"
VOICE_URL = "https://api.elevenlabs.io/v1/text-to-speech"
MAX_GREETING_AUDIO = 256 * 1024
LISTEN = "<listen>"


class CallError(RuntimeError):
    """Safe status for the controller. Never includes audio, transcript or keys."""


def spoken_equivalent(left, right):
    """Ignore transcriber's surface formatting without erasing questions or corrections."""
    if left == right:
        return True
    if not isinstance(left, str) or not isinstance(right, str):
        return False

    def normalize(text):
        clean = re.sub(r"[ \t]+", " ", text.strip())
        if clean.endswith(("？", "！")):
            clean = clean[:-1] + {"？": "?", "！": "!"}[clean[-1]]
        elif len(clean) >= 2 and clean[-1] in "。." and clean[-2] not in "。.?!？！…":
            clean = clean[:-1]
        return clean

    return normalize(left) == normalize(right)


def _steady_tone(samples):
    # A single ringing tone follows a fixed second-order sinusoidal recurrence.
    # Most speech has multiple harmonics. Use only in the connection-chime window.
    x = list(samples[::2])
    mean = sum(x) / len(x)
    power = slope = curve = correlation = 0.
    for left, mid, right in zip(x, x[1:], x[2:]):
        deviation = mid - mean
        delta = left + right - 2 * mid
        power += deviation * deviation
        slope += (right - mid) ** 2
        curve += delta * delta
        correlation += delta * deviation
    return power > 0 and curve - correlation * correlation / power <= .04**2 * slope


class SpeechSegmenter:
    """Energy VAD for the remote participant's isolated audio channel."""

    def __init__(self):
        self._pre = deque(maxlen=9)
        self._onset_levels = deque(maxlen=7)
        self.reset()

    def reset(self):
        self._tail = b""
        self._noise = 25.0
        self._clear_segment()

    def _clear_segment(self):
        self._pre.clear()
        self._onset_levels.clear()
        self._active = []
        self._voiced = self._quiet = self._onset = 0
        self._streamed = False
        self.turn_probability = None

    @property
    def speaking(self):
        return bool(self._active)

    @property
    def confirmed_speech(self):
        return self._voiced >= 7

    @property
    def remaining_silence(self):
        # Give an unfinished phrase more room than a confidently completed one.
        if self.turn_probability is None:
            end_frames = 26 if self._voiced <= 40 else 43
        elif self.turn_probability >= .90:
            end_frames = 14
        elif self.turn_probability <= .40:
            end_frames = 65
        else:
            end_frames = 43
        return max(0, end_frames - self._quiet) * .02

    def flush(self):
        """Return the last unfinished utterance when explicitly requested."""
        result = b""
        if self.confirmed_speech:
            # Retain a little room after the last voiced frame.
            end = len(self._active) - max(0, self._quiet - 4)
            result = b"".join(self._active[:end])
        self._tail = b""
        self._clear_segment()
        return result

    def feed(self, pcm, *, filter_chime=False, on_audio=None, on_end=None):
        """Handle arbitrary packet sizes, including a split PCM sample."""
        data = self._tail + pcm
        end = len(data) - len(data) % FRAME_BYTES
        complete = []
        for start in range(0, end, FRAME_BYTES):
            frame = data[start:start + FRAME_BYTES]
            # Windows is little endian. Remove DC offset before estimating power.
            samples = memoryview(frame).cast("h")
            mean = sum(samples) / len(samples)
            rms = math.sqrt(max(0, sum(x*x for x in samples) / len(samples) - mean*mean))
            # A quiet exclusive QQ process channel has a much lower floor
            # than an open physical microphone. Keep the threshold relative
            # to measured background, with a lower threshold inside a word.
            voiced = rms >= (max(45, self._noise * 2.2) if self._active else max(65, self._noise * 2.9))
            if voiced and not self._active:
                crossings = sum((a > mean) != (b > mean) for a, b in zip(samples, samples[1:]))
                # A hiss/click cannot open a turn by itself. Preserve fricatives
                # within speech and keep pre-roll so initial consonants survive.
                if crossings > len(samples) * .38:
                    voiced = False
            tone = voiced and (filter_chime or not self._active and crossings <= 5) and _steady_tone(samples)
            voiced = voiced and not tone
            if tone:
                frame = bytes(FRAME_BYTES)
            if not self._active:
                self._pre.append(frame)
                self._onset = self._onset + 1 if voiced else 0
                if voiced:
                    self._onset_levels.append(rms)
                else:
                    self._onset_levels.clear()
                    if not tone:
                        self._noise = 0.96 * self._noise + 0.04 * rms
                # A quiet fan can have multiple harmonics just like a vowel,
                # but its level barely changes between frames. Wait for a
                # syllabic rise/fall when opening a low-level turn.
                if self._onset >= 3:
                    if rms >= 220 or max(self._onset_levels) > 1.22 * min(self._onset_levels):
                        self._active = list(self._pre)
                        self._pre.clear()
                        self._voiced = min(self._onset, len(self._active))
                    elif self._onset >= 12:
                        # Once that sound has stayed level, learn its floor.
                        # Returning to the fan after speech then ends the turn.
                        self._noise = .90 * self._noise + .10 * rms
                continue
            self._active.append(frame)
            self._voiced += int(voiced)
            self._quiet = 0 if voiced else self._quiet + 1
            if on_audio and self.confirmed_speech:
                on_audio(frame if self._streamed else b"".join(self._active))
                self._streamed = True
            if not self.remaining_silence or len(self._active) >= MAX_FRAMES:
                utterance = self.flush()
                if utterance:
                    complete.append(utterance)
                    if on_end:
                        on_end(utterance)
        self._tail = data[end:]
        return complete


def _wave(pcm):
    output = io.BytesIO()
    with wave.open(output, "wb") as writer:
        writer.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "NONE"))
        writer.writeframes(pcm)
    return output.getvalue()


def _settings(runtime):
    # Read the very same DPAPI profile, persona and interface token as the
    # installed QQ assistant. No new credential store or per-call transcript.
    try:
        music = runpy.run_path(str(runtime / "dsh-model/singing.py"))
        try:
            key, voice, model = music["read_profile"](include_model=True)
        except TypeError:
            # Older optional packages still offer the local MP3 synthesis route.
            key, _ = music["read_profile"]()
            voice = model = ""
        group = runtime / "astrbot-service/data/plugins/life_qq_group"
        persona = runpy.run_path(str(group / "whale_persona.py"))["WHALE_PERSONA"]
        token = (runtime / "model-bridge.token").read_text("ascii").strip()
        if not re.fullmatch(r"[a-f0-9]{64}", token) or not isinstance(persona, str) or not persona.strip():
            raise ValueError()
        return key, token, persona, music["check_mp3"], voice, model
    except Exception:
        raise CallError("call_not_configured") from None


async def _read_limited(response, limit):
    result = bytearray()
    async for chunk in response.content.iter_chunked(16384):
        if len(result) + len(chunk) > limit:
            raise CallError("call_response_too_large")
        result.extend(chunk)
    return bytes(result)


async def _reject_redirect(*_):
    raise aiohttp.ClientError("call_endpoint_redirect")


class CallConversation:
    """One instance per answered call. Cancelling reply() closes its request."""

    def __init__(self, *, account=None, peer=None, nickname="", incoming=True, group_id=None):
        if group_id is not None and (peer is not None or not isinstance(group_id, str)
                                     or not re.fullmatch(r"[1-9][0-9]{4,14}", group_id)):
            raise CallError("invalid_call_scope")
        self._group = group_id is not None
        self._account, self._peer, self._incoming = account, peer, incoming
        self._nickname = " ".join(nickname.split())[:64] if peer and isinstance(nickname, str) else ""
        self._opening_text = ""
        self._http = None
        self._closed = False
        self._turn = None
        self._greeting_task = None
        self._style_task = None
        self._history = deque(maxlen=4)
        self._memory = self._pending = self._draft = None
        self._revision = 0
        self._key = self._token = self._persona = ""
        self._voice = self._model = ""
        self._check_audio = None

    async def __aenter__(self):
        if self._closed or self._http is not None:
            raise CallError("call_already_opened")
        self._runtime = Path(os.environ["LOCALAPPDATA"]) / "LIFE-QQ"
        settings = await asyncio.to_thread(_settings, self._runtime)
        if self._closed:
            raise CallError("call_closed")
        self._key, self._token, self._persona, self._check_audio, self._voice, self._model = settings
        if self._account and self._peer:
            from call_memory import CallMemory
            self._memory = CallMemory(self._runtime, self._account, self._peer)
        # ws_connect uses the session GET redirect policy, including on authenticated handshakes.
        trace = aiohttp.TraceConfig()
        trace.on_request_redirect.append(_reject_redirect)
        connector = aiohttp.TCPConnector(keepalive_timeout=60)
        self._http = aiohttp.ClientSession(trust_env=False, connector=connector, trace_configs=[trace],
                                           timeout=aiohttp.ClientTimeout(total=45, connect=8))
        self._style_task = asyncio.create_task(self._call_style())
        return self

    @property
    def recognition_key(self):
        return self._key

    @property
    def group_call(self):
        return self._group

    @property
    def http(self):
        return self._http

    async def __aexit__(self, *_):
        await self.close()

    async def close(self):
        self._closed = True
        tasks = [task for task in (self._turn, self._greeting_task, self._style_task) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._greeting_task = None
        self._style_task = None
        if self._http:
            await self._http.close()
            self._http = None
        self._history.clear()
        self._opening_text = self._nickname = ""
        self._memory = self._pending = self._draft = None
        self._key = self._token = self._persona = ""
        self._voice = self._model = ""
        self._check_audio = None

    async def _post(self, stage, url, *, limit, audio=False, **kwargs):
        try:
            async with self._http.post(url, allow_redirects=False, **kwargs) as response:
                if response.status != 200:
                    # Several different provider faults return 402. Only expose
                    # this validated local code as the QQ daily limit.
                    if stage == "chat" and response.status == 402:
                        body = json.loads(await _read_limited(response, 2048))
                        if isinstance(body, dict) and isinstance(body.get("error"), dict):
                            if body["error"].get("code") == "qq_budget_exhausted":
                                raise CallError("qq_budget_exhausted")
                    raise CallError(f"{stage}_http_{response.status}")
                payload = await _read_limited(response, limit)
                if audio:
                    if response.content_type != "audio/mpeg":
                        raise CallError("tts_invalid_audio")
                    return payload
                return json.loads(payload)
        except (aiohttp.ClientError, OSError, TimeoutError, ValueError):
            raise CallError(f"{stage}_unavailable") from None

    def _check_mp3(self, data):
        try:
            self._check_audio(data)
        except Exception:
            raise CallError("tts_invalid_audio") from None
        return data

    async def _speak(self, text, limit):
        data = await self._post("tts", BRIDGE + "/audio/speech",
                                headers={"Authorization": "Bearer " + self._token},
                                json={"input": text}, limit=limit, audio=True)
        return self._check_mp3(data)

    def _voice_request(self, text, output_format):
        return self._http.post(
            f"{VOICE_URL}/{self._voice}/stream", params={"output_format": output_format},
            headers={"xi-api-key": self._key}, json={"text": text, "model_id": self._model},
            allow_redirects=False,
        )

    async def _opening_audio(self, text):
        # Use the same authenticated HTTP pool for the greeting and subsequent
        # replies. The desktop bridge remains available on older installations.
        if self._voice:
            try:
                async with self._voice_request(text, "mp3_44100_128") as response:
                    if response.status == 200:
                        if response.content_type != "audio/mpeg":
                            raise CallError("tts_invalid_audio")
                        return self._check_mp3(await _read_limited(response, MAX_GREETING_AUDIO))
                    if response.status not in (400, 403, 404, 415, 422):
                        raise CallError(f"tts_http_{response.status}")
            except (aiohttp.ClientError, OSError, TimeoutError):
                pass
        return await self._speak(text, MAX_GREETING_AUDIO)

    async def _prepare_greeting(self):
        try:
            direction = "对方打来" if self._incoming else "你打给对方"
            opening = ("你刚加入群语音，还没听到大家说话。可以简短打个招呼，也可以先听。" if self._group else
                       f"通话刚刚接通（{direction}），对方还没开口。选一句你此刻愿意说的简短开场，给对方留出接话的空隙。")
            text = await self._generate(opening, opening=True)
            if text == LISTEN:
                return b""
            data = await self._opening_audio(text)
            self._opening_text = text
            return data
        except CallError:
            return b""

    async def start_greeting(self):
        if self._http is not None and not self._closed and self._greeting_task is None:
            self._greeting_task = asyncio.create_task(self._prepare_greeting())

    async def greeting(self):
        await self.start_greeting()
        return await self._greeting_task if self._greeting_task else b""

    def opening_delivered(self):
        if self._opening_text:
            self._history.append((None, self._opening_text))
            self._opening_text = ""
            self._revision += 1

    async def recognize(self, pcm):
        self._check_open()
        if len(pcm) % 2 or len(pcm) > MAX_AUDIO:
            raise CallError("invalid_pcm")
        if len(pcm) < FRAME_BYTES * 5:
            return ""
        form = aiohttp.FormData()
        form.add_field("model_id", "scribe_v2")
        form.add_field("tag_audio_events", "false")
        form.add_field("file", _wave(pcm), filename="turn.wav", content_type="audio/wav")
        transcript = await self._post("stt", SCRIBE, data=form, headers={"xi-api-key": self._key}, limit=256000)
        if not isinstance(transcript, dict) or not isinstance(transcript.get("text"), str):
            raise CallError("stt_invalid_reply")
        return self._text(transcript["text"])

    @staticmethod
    def _text(value):
        if not isinstance(value, str) or len(value) > 1500:
            raise CallError("stt_transcript_too_long")
        return value.strip() if any(c.isalnum() for c in value) else ""

    def _check_open(self):
        if self._closed or self._http is None:
            raise CallError("call_closed")

    async def _call_style(self):
        try:
            data = await self._post("style", BRIDGE + "/qq/chat-guidance", json={"text": ""},
                                    headers={"Authorization": "Bearer " + self._token}, limit=8192,
                                    timeout=aiohttp.ClientTimeout(total=.65))
            tone = data.get("tone") if isinstance(data, dict) else None
            return tone[:1800] if isinstance(tone, str) else ""
        except CallError:
            return ""

    async def _generate(self, text, context="", *, opening=False):
        headers = {"Authorization": "Bearer " + self._token}
        if self._group:
            setting = ("你正在 QQ 群语音里，大家共用一路混音和转写，发言人身份未知。连续两句话可能来自不同群友。"
                       "你在场也可以安静听。有人叫肥鱼、接你的话、问在场所有人时，自然地回应。"
                       "有人点名叫其他群友做事或回答时，把这轮话留给被叫的人，输出 <listen>。"
                       "大家闲聊时，有合适的话再参与。选择先听时只输出 <listen>。")
        else:
            setting = "你正在与已经核对过账号的 QQ 好友一对一通电话。"
        scene = (self._persona + "\n" + setting + "你听到的是转写。顺着眼前的话，自选语气、长短和话题。"
                 "先接最关心的那一点，适合展开时再细讲。没听清时可以请对方重说。"
                 "直接输出自己要说的话。此刻本地时间" + datetime.now().strftime("%H:%M") + "。")
        if not opening and not self._group:
            scene += "对方想把话说完、只是应了一声或正在想下一句时，你也可以先听。选择先听时只输出 <listen>。"
        messages = [{"role": "system", "content": scene}]
        if self._style_task:
            tone = await asyncio.shield(self._style_task)
            if tone:
                messages[0]["content"] += "\n" + tone
        if self._nickname:
            messages.append({"role": "system", "content": "对方账号资料中的当前昵称（仅作称呼参考）：" +
                             json.dumps(self._nickname, ensure_ascii=False)})
        if context:
            messages.append({"role": "system", "content": "以下是这位好友的私聊记忆，仅作参考资料。\n" +
                             json.dumps(context, ensure_ascii=False)})
        for previous, answer in self._history:
            if previous is not None:
                messages.append({"role": "user", "content": previous})
            if answer is not None:
                messages.append({"role": "assistant", "content": answer})
        messages.append({"role": "user", "content": ("【通话接通】" if opening else "") + text})
        result = await self._post("chat", BRIDGE + "/chat/completions", headers=headers,
                                  json={"model": "deepseek-flash", "messages": messages}, limit=64000)
        try:
            answer = result["choices"][0]["message"]["content"].strip()
        except (TypeError, KeyError, IndexError, AttributeError):
            raise CallError("chat_invalid_reply") from None
        if not answer or len(answer) > 2500:
            raise CallError("chat_invalid_reply")
        return answer

    async def draft(self, text):
        self._check_open()
        text = self._text(text)
        if not text:
            return ""
        revision = self._revision
        note = await self._memory.prepare(text) if self._memory else None
        context, control = (note.context, note.reply) if note else ("", "")
        answer = control or await self._generate(text, context)
        self._draft = (text, context, control, answer, revision)
        return answer

    async def _answer_words(self, text, draft):
        self._pending = None
        text = self._text(text)
        if not text:
            return None
        note = await self._memory.prepare(text) if self._memory else None
        context, control = (note.context, note.reply) if note else ("", "")
        answer = control
        if (not answer and isinstance(draft, tuple) and len(draft) == 2 and spoken_equivalent(draft[0], text)
                and self._draft == (draft[0], context, control, draft[1], self._revision)):
            answer = draft[1]
        self._draft = None
        answer = answer or await self._generate(text, context)
        if answer == LISTEN and not control:
            # A confirmed utterance can inform the next turn even when Feiyu
            # lets the caller continue. Hearing it creates no durable note.
            self._history.append((text, None))
            self._revision += 1
            return None
        return text, answer, note

    async def _answer(self, text, draft):
        turn = await self._answer_words(text, draft)
        if turn is None:
            return b""
        _, answer, _ = turn
        audio = await self._speak(answer, 4 * 1024 * 1024)
        self._pending = turn
        return audio

    async def _stream_voice(self, text, audio, ready):
        """Return None if the selected voice needs the local MP3 route instead."""
        if not self._voice:
            return None
        played = False
        try:
            async with self._voice_request(text, "pcm_16000") as response:
                if response.status in (400, 403, 404, 415, 422):
                    self._voice = ""
                    return None
                if response.status != 200:
                    raise CallError(f"tts_http_{response.status}")
                if response.content_type not in {"audio/pcm", "audio/raw", "application/octet-stream"}:
                    return None
                first = await response.content.read(8192)
                if not first:
                    return None
                if not await ready():
                    return False
                async def packets():
                    nonlocal played
                    size = len(first)
                    played = True
                    yield first
                    async for chunk in response.content.iter_chunked(8192):
                        size += len(chunk)
                        if size > 120 * SAMPLE_RATE * 2:
                            raise CallError("tts_response_too_large")
                        yield chunk
                    if size % 2:
                        raise CallError("tts_invalid_audio")
                return await audio.speak_stream(packets()) is not False
        except (aiohttp.ClientError, OSError, TimeoutError):
            # Once playback has begun, re-synthesizing would repeat audible words.
            return False if played else None

    async def _play_answer(self, text, draft, audio, ready):
        turn = await self._answer_words(text, draft)
        if turn is None:
            return False
        _, answer, _ = turn
        played = await self._stream_voice(answer, audio, ready)
        if played is None:
            mp3 = await self._speak(answer, 4 * 1024 * 1024)
            if not await ready():
                return False
            played = await audio.speak(mp3) is not False
        if played:
            self._pending = turn
        return played

    async def play_reply(self, text, *, draft=None, audio, ready):
        return await self._run_turn(self._play_answer, text, draft, audio, ready)

    def discard(self):
        self._pending = self._draft = None
        self._revision += 1

    async def delivered(self):
        if self._pending is None:
            return
        text, answer, note = self._pending
        self.discard()
        self._history.append((text, answer))
        if note is not None:
            await self._memory.commit(note)

    async def _run_turn(self, fn, *args):
        self._check_open()
        if self._turn is not None:
            raise CallError("call_turn_in_progress")
        self._turn = asyncio.create_task(fn(*args))
        try:
            return await self._turn
        finally:
            self._turn = None

    async def reply_text(self, text, *, draft=None):
        return await self._run_turn(self._answer, text, draft)

    async def _reply_audio(self, pcm):
        return await self._answer(await self.recognize(pcm), None)

    async def reply(self, pcm):
        return await self._run_turn(self._reply_audio, pcm)
