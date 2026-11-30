"""Answer one attended, verified QQ call on the owner's Windows desktop."""
import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, closing, contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if (ROOT / "vendor").is_dir():
    sys.path.insert(0, str(ROOT / "vendor"))

from conversation import CallConversation, CallError, SpeechSegmenter
from realtime_turn import CallTurns
from friend_note import NoteUnavailable, _PairedFriend
from qq_ui import NativePeerCall, UIA_COM_ERRORS, UiUnavailable, may_answer


class AudioError(RuntimeError):
    pass


@asynccontextmanager
async def child(*args, **channels):
    process = await asyncio.create_subprocess_exec(
        *map(str, args), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **channels)
    try:
        yield process
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        # Drain pipes even on cancellation. A full capture pipe otherwise keeps
        # the asyncio transport alive while waiting for its process to exit.
        if process.stdin and not process.stdin.is_closing():
            process.stdin.close()
        streams = [stream for stream in (process.stdout, process.stderr) if stream]
        await asyncio.gather(*(stream.read() for stream in streams), return_exceptions=True)
        await process.wait()


class CableAudio:
    def __init__(self, helper, ffmpeg, endpoint):
        self.helper = helper
        self.ffmpeg = ffmpeg
        self.endpoint = endpoint
        self._first_stream = None
        self.on_mic_status = None
        self.mic_unavailable = False
        self._echo = None
        self._speaker = None

    @classmethod
    async def discover(cls):
        helper = ROOT / "life-qq-call-audio.exe"
        if not helper.is_file():
            raise AudioError("缺少通话音频组件，请重新安装融合版的 QQ 通话组件。")
        ffmpeg = shutil.which("ffmpeg") or str(Path(os.environ["LOCALAPPDATA"]) /
                                                "Microsoft/WinGet/Links/ffmpeg.exe")
        if not Path(ffmpeg).is_file():
            raise AudioError("未找到通话需要的 FFmpeg 音频解码器。")
        async with child(helper, "list-cables", stdout=asyncio.subprocess.PIPE) as proc:
            payload, _ = await asyncio.wait_for(proc.communicate(), 5)
            if proc.returncode:
                raise AudioError("读取 Windows 音频设备失败。")
        cables = json.loads(payload)
        exact = [ep for ep in cables if ep["name"].casefold() == "cable input (vb-audio virtual cable)"]
        if len(exact) != 1:
            raise AudioError("未找到唯一可用的 VB-CABLE 虚拟线输入。")
        route = cls(helper, ffmpeg, exact[0]["id"])
        await route.check_route()
        return route

    async def check_route(self):
        async with child(self.helper, "check-route", self.endpoint, stderr=asyncio.subprocess.DEVNULL) as proc:
            if await asyncio.wait_for(proc.wait(), 4):
                raise AudioError("无法确认音频线由肥鱼专用。请在 Windows 声音设置中选择原来的默认扬声器和默认通信播放设备。")

    async def wait_mic(self, pid, timeout_ms=2500, *, stable_ms=0):
        """Check whether the verified QQ process tree has opened the cable's microphone."""
        stability = [stable_ms] if stable_ms else []
        async with child(self.helper, "wait-call-mic", self.endpoint, pid, timeout_ms, *stability,
                         stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL) as proc:
            status, _ = await asyncio.wait_for(proc.communicate(), 3 + timeout_ms / 1000)
            if proc.returncode == 0:
                if status.strip() == b"READY":
                    return True
                if status.strip() == b"NO_ACTIVE_MIC":
                    return False
            raise AudioError("未能核实肥鱼 QQ 的通话麦克风状态。")

    async def frames(self, pid):
        async with child(self.helper, "capture-on-cable", pid, self.endpoint, stdout=asyncio.subprocess.PIPE,
                         stderr=asyncio.subprocess.PIPE) as proc:
            ready = await asyncio.wait_for(proc.stderr.readline(), 6)
            if ready.strip() != b"READY":
                raise AudioError("无法单独读取肥鱼 QQ 的通话声音。")
            while packet := await proc.stdout.read(3200):
                yield self._echo.filter(packet) if self._echo is not None else packet
            if await proc.wait():
                raise AudioError("通话音频设备已变化，肥鱼已停止采集。")

    async def _decode(self, mp3):
        pipes = dict(stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                     stderr=asyncio.subprocess.DEVNULL)
        async with child(self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-f", "mp3",
                         "-i", "pipe:0", "-t", "120", "-ac", "1", "-ar", "16000", "-f", "s16le",
                         "pipe:1", **pipes) as proc:
            pcm, _ = await asyncio.wait_for(proc.communicate(mp3), 12)
            if proc.returncode or not pcm:
                raise AudioError("无法解码肥鱼的通话回复。")
            return pcm

    async def speak(self, mp3):
        pcm = await self._decode(mp3)
        if self._echo is not None:
            return await self._play_pcm(pcm)
        async with child(self.helper, "play", self.endpoint, "-", stdin=asyncio.subprocess.PIPE,
                         stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE) as proc:
            _, confirmation = await asyncio.wait_for(proc.communicate(pcm), 10 + len(pcm) / 32000)
            if proc.returncode or confirmation.splitlines() != [b"PLAYING", b"PLAYED"]:
                raise AudioError("专用音频线播放失败。")

    @asynccontextmanager
    async def call_media(self, pid):
        """Keep one silent render stream alive until this call's first real utterance."""
        from call_echo import PlaybackEcho

        async with child(self.helper, "play-first", self.endpoint, stdin=asyncio.subprocess.PIPE,
                         stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE) as first:
            if (await asyncio.wait_for(first.stderr.readline(), 4)).strip() != b"PREROLL":
                raise AudioError("专用音频线未能为开场做好准备。")

            # QQ's active input may precede the remote media connection.
            # A short-lived input restarts the stability timer in the helper.
            state = [first, asyncio.create_task(self.wait_mic(pid, 14000, stable_ms=2000)), pid]
            self._first_stream = state
            self._echo = PlaybackEcho()
            try:
                yield
            finally:
                self._first_stream = None
                self._speaker = self._echo = None
                if state[1] is not None:
                    state[1].cancel()
                    await asyncio.gather(state[1], return_exceptions=True)

    def _mic_status(self, available):
        if self.mic_unavailable == (not available):
            return
        self.mic_unavailable = not available
        if not available:
            print("肥鱼 QQ 的专用麦克风未能稳定启用，这句没有播放。请在 QQ 通话中选择 CABLE Output，再说一句即可重试。",
                  file=sys.stderr, flush=True)
        if self.on_mic_status:
            self.on_mic_status(available)

    async def speak_opening(self, pid, get_greeting, ready):
        first = self._first_stream
        if first is None:
            async with self.call_media(pid):
                return await self.speak_opening(pid, get_greeting, ready)
        greeting = await get_greeting()
        if not greeting:
            return False
        pcm = await self._decode(greeting)
        if first[1] is not None:
            await asyncio.shield(first[1])
        if self._first_stream is not first or not await ready():
            return False
        return await self._play_pcm(pcm) is not False

    async def _play_pcm(self, pcm):
        async def packet():
            yield pcm
        return await self.speak_stream(packet())

    async def speak_stream(self, chunks, *, on_playing=None):
        """Play 16 kHz mono PCM as it arrives and return after the cable has drained."""
        first = self._first_stream
        if first is not None:
            proc, warm, pid = first
            if warm is None:
                first[1] = warm = asyncio.create_task(self.wait_mic(pid, 14000, stable_ms=2000))
            if not await asyncio.shield(warm) or not await self.wait_mic(pid, 150):
                first[1] = None  # This utterance ended; a later turn can retry.
                self._mic_status(False)
                return False
            if self._first_stream is first:
                self._first_stream = None
                await self._stream_to(proc, chunks, on_playing)
                self._mic_status(True)
                return
        async with child(self.helper, "play-stream", self.endpoint, stdin=asyncio.subprocess.PIPE,
                         stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE) as proc:
            await self._stream_to(proc, chunks, on_playing)

    async def _stream_to(self, proc, chunks, on_playing):
        limit = 120 * 32000
        echo = self._echo
        if echo is not None:
            self._speaker = proc
            echo.begin()

        async def supply():
            total = 0
            iterator = aiter(chunks)
            try:
                async for chunk in iterator:
                    if not isinstance(chunk, (bytes, bytearray, memoryview)):
                        raise AudioError("语音服务返回了无效的音频数据。")
                    data = memoryview(chunk).cast("B")
                    total += len(data)
                    if total > limit:
                        raise AudioError("通话回复超过两分钟。")
                    for offset in range(0, len(data), 16384):
                        packet = data[offset:offset + 16384]
                        proc.stdin.write(packet)
                        await proc.stdin.drain()
                        if echo is not None and self._speaker is proc:
                            echo.submitted(packet)
                if not total or total % 2:
                    raise AudioError("语音服务未返回完整的音频。")
                proc.stdin.close()
                await proc.stdin.wait_closed()
            finally:
                close = getattr(iterator, "aclose", None)
                if close:
                    await close()

        async def confirm():
            if (await proc.stderr.readline()).strip() != b"PLAYING":
                raise AudioError("专用音频线未能开始播放。")
            if echo is not None and self._speaker is proc:
                echo.started()
            if on_playing:
                on_playing()
            if (await proc.stderr.readline()).strip() != b"PLAYED" or await proc.wait():
                raise AudioError("专用音频线未能播完整段回复。")

        tasks = [asyncio.create_task(job()) for job in (supply, confirm)]
        try:
            await asyncio.wait_for(asyncio.gather(*tasks), 150)
        finally:
            if echo is not None and self._speaker is proc:
                echo.ended()
                self._speaker = None
            # Abort the device before waiting for an interrupted HTTP iterator to close.
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def verified(state):
    return state.phase == "connected" and state.peer_verified and state.mic_is_cable and state.hwnd


async def live_session(ui, audio, conversation, *, wall_limit=600, poll=.35, segmenter=None,
                       settle_seconds=1.25, initial_state=None, group_redraw_grace=0):
    first = initial_state or ui.inspect()
    if not verified(first):
        return "unverified"
    segmenter = segmenter or SpeechSegmenter()

    def same_call(state=None):
        state = state if state is not None else ui.inspect()
        return verified(state) and state.hwnd == first.hwnd

    loop = asyncio.get_running_loop()
    gap_timer = None
    last_packet = None

    def arm_endpoint():
        nonlocal gap_timer
        if gap_timer is not None:
            gap_timer.cancel()
        if last_packet is not None and segmenter.speaking:
            # A delayed semantic prediction can now shorten *or* extend an
            # already armed quiet timer, even when QQ stops producing frames.
            due = last_packet + segmenter.remaining_silence
            gap_timer = loop.call_at(max(loop.time(), due), finish_after_gap)

    def finish_after_gap(check_backlog=True):
        nonlocal gap_timer
        # After a stalled event loop, the deadline and buffered capture reads
        # can become runnable together. Let those reads rearm the real gap.
        if check_backlog and loop.time() - gap_timer.when() > .080:
            gap_timer = loop.call_later(.025, finish_after_gap, False)
            return
        turns.finish(segmenter.flush())

    turns = CallTurns(conversation, audio, same_call, segmenter, on_prediction=arm_endpoint)

    async def capture():
        nonlocal last_packet
        chime_until = loop.time() + settle_seconds

        try:
            async with aclosing(audio.frames(ui.root_pid)) as frames:
                async for packet in frames:
                    last_packet = loop.time()
                    segmenter.feed(packet, filter_chime=last_packet < chime_until,
                                   on_audio=turns.feed, on_end=turns.finish)
                    arm_endpoint()
        finally:
            if gap_timer is not None:
                gap_timer.cancel()
        return "audio_ended"

    async def greet():
        play_opening = getattr(audio, "speak_opening", None)
        if asyncio.iscoroutinefunction(play_opening):
            played = await play_opening(ui.root_pid, conversation.greeting, turns.opening_ready)
        else:
            greeting = await conversation.greeting()
            if not greeting:
                return
            if hasattr(audio, "wait_mic"):
                ready = await audio.wait_mic(ui.root_pid, timeout_ms=1500)
                if not ready:
                    ready = await audio.wait_mic(ui.root_pid, timeout_ms=1000)
                if not ready:
                    return
            await asyncio.sleep(.24)
            played = await turns.opening_ready()
            if played:
                await audio.speak(greeting)
        remember_opening = getattr(conversation, "opening_delivered", None)
        if played and remember_opening and same_call():
            remember_opening()

    async def watch():
        missing_since = None
        delay = poll
        while True:
            await asyncio.sleep(delay)
            state = ui.inspect()
            if same_call(state):
                missing_since = None
                delay = poll
                continue
            # QQ can briefly redraw the group timer or participant list. The
            # group adapter still proves its pinned room, exit button and route.
            if not (group_redraw_grace and state.phase == "connecting" and state.hwnd == first.hwnd
                    and state.peer_verified and state.mic_is_cable):
                return "ended"
            now = loop.time()
            if missing_since is None:
                missing_since = now
            remaining = group_redraw_grace - (now - missing_since)
            if remaining <= 0:
                return "ended"
            delay = min(poll, remaining)

    if turns.connection:
        turns.connection.warm()
    turns.opening = turns.run_job(greet())
    jobs = [asyncio.create_task(fn()) for fn in (watch, turns.respond, capture)]
    try:
        done, _ = await asyncio.wait([*jobs, turns.failure], timeout=wall_limit, return_when=asyncio.FIRST_COMPLETED)
        if turns.failure in done:
            raise turns.failure.result()
        return next((job.result() for job in jobs if job in done), "timeout")
    finally:
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        await turns.close()
        segmenter.reset()


def check_request_pair(account, peer):
    expected = os.environ.get("LIFE_QQ_CALLBACK_PAIR")
    if expected is not None and hashlib.sha256(f"{account}:{peer}".encode("ascii")).hexdigest() != expected:
        raise UiUnavailable("QQ 配对已经变化，请用主号重新发送通话指令。")


def create_pair(directory, account, peer):
    """Publish one complete binding only after both desktop profiles and OneBot agree."""
    target = directory / "pair.json"
    exists_message = "本机已有通话配对，本次没有更改。"
    if target.exists():
        raise UiUnavailable(exists_message)
    if not all(re.fullmatch(r"[1-9][0-9]{4,14}", value) for value in (account, peer)) or account == peer:
        raise UiUnavailable("请输入助手和主号的两个不同数字 QQ 号。")
    friend = _PairedFriend(account, peer)

    def verify_login():
        info = friend.action("get_login_info", {})
        if not isinstance(info, dict) or str(info.get("user_id")) != account:
            raise UiUnavailable("消息服务的登录账号与输入的助手 QQ 号不符。")

    verify_login()
    ui = NativePeerCall.bind(account, peer)
    verify_login()
    ui.d.check_main(ui.binding)
    ui.d.check_main(ui.peer_binding)
    record = {"account": account, "peer": peer, "main_hwnd": ui.binding.hwnd,
              "peer_main_hwnd": ui.peer_binding.hwnd}
    directory.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=directory, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(record, stream)
            stream.flush()
            os.fsync(stream.fileno())
        # A same-volume link becomes visible as one complete file and fails if
        # another setup process has already published its own verified binding.
        os.link(temporary, target)
    except FileExistsError:
        raise UiUnavailable(exists_message) from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def read_pair():
    path = Path(os.environ["LOCALAPPDATA"]) / "LIFE-QQ/native-call/pair.json"
    if not path.is_file():
        raise UiUnavailable("尚未在本机核验肥鱼和主号的资料，请先绑定两端。")
    pair = json.loads(path.read_text(encoding="utf-8-sig"))
    check_request_pair(pair["account"], pair["peer"])
    return NativePeerCall.bind(str(pair["account"]), str(pair["peer"]), int(pair["main_hwnd"]),
                               peer_main_hwnd=int(pair["peer_main_hwnd"]))


def pending_remark():
    return Path(os.environ["LOCALAPPDATA"]) / "LIFE-QQ/native-call/pending-incoming-remark.json"


def restore_after_exit(pid, created):
    import psutil
    try:
        waiter = psutil.Process(int(pid))
        if waiter.create_time() == float(created):
            waiter.wait()
    except psutil.NoSuchProcess:
        pass
    if pending_remark().is_file():
        # If the next call won the lock, its own recovery checks the same journal.
        with single_listener():
            if pending_remark().is_file():
                read_pair().recover_incoming()


async def wait_for_missed_call(ui, *, timeout=120, interval=.35):
    from missed_call import MissedCallWatch

    watch = MissedCallWatch.arm(ui)
    print("已就绪。请在两分钟内从这台电脑的主号向肥鱼拨打语音电话。", flush=True)
    if watch.receiver is None:
        print("肥鱼端的好友资料还待核对。如果 QQ 尚未同步资料或首次配对消息，本轮可能只能确认未接。", flush=True)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if watch.poll() and loop.time() < deadline:
            return watch
        await asyncio.sleep(interval)
    raise UiUnavailable("两分钟已过，没有核实到本轮主号的未接语音来电。")


async def run(wait, *, dial=False, missed=False):
    if not (wait or dial or missed):
        if pending_remark().is_file():
            with single_listener():
                read_pair().recover_incoming()
                if pending_remark().is_file():
                    print("上次测试的好友备注仍在等待 QQ 同步。")
                else:
                    print("上次测试的好友备注已核对。")
        await CableAudio.discover()
        pair = Path(os.environ["LOCALAPPDATA"]) / "LIFE-QQ/native-call/pair.json"
        print("专用音频线和解码器可用，Windows 默认声音走其他扬声器。")
        print("已保存主号和肥鱼的配对，接电话时会复核。" if pair.is_file() else "本机还没有保存账号配对。")
        return 0
    ui = read_pair()
    ui.recover_incoming()
    audio = await CableAudio.discover()
    missed_watch = await wait_for_missed_call(ui) if missed else None
    if missed_watch is not None:
        print("已确认主号刚才的语音呼叫未接通，正在核对回拨对象。", flush=True)
    place_call = None
    if missed:
        place_call = lambda: ui.dial_from_missed(missed_watch)
    elif dial:
        place_call = ui.dial_verified
    return await conduct_call(ui, audio, place_call)


async def answer_missed_ticket(ui, ticket, *, on_dialed=None, on_connected=None, on_mic_status=None):
    """Return one confirmed incoming call using the same lock and voice path as manual dialing."""
    with single_listener():
        if ticket.ui is not ui or not ui.peer_binding or ui.peer_binding.account != ui.peer:
            raise UiUnavailable("未接来电与当前已配对的主号不一致。")
        audio = await CableAudio.discover()
        audio.on_mic_status = on_mic_status

        def place_call():
            if not ui.d.cable_selected(ui.binding, open_window=True):
                raise UiUnavailable("肥鱼的 QQ 尚未选中专用麦克风。")
            ui._dial_chat_header(*ticket.take_target())

        return await conduct_call(ui, audio, place_call, on_started=on_dialed, on_connected=on_connected)


async def answer_ring_ticket(ui, ticket, *, on_answered=None, on_connected=None, on_mic_status=None):
    """Pick up the verified live invitation itself, then use the normal duplex audio path."""
    with single_listener():
        if ticket.ui is not ui or not ui.peer_binding or ui.peer_binding.account != ui.peer:
            raise UiUnavailable("当前来电与已配对的主号不一致。")
        audio = await CableAudio.discover()
        audio.on_mic_status = on_mic_status

        def connected():
            try:
                ticket.confirm_connected()
            except (OSError, sqlite3.Error, UiUnavailable, NoteUnavailable):
                pass  # A missed status write must not interrupt the answered call.
            if on_connected is not None:
                on_connected()

        return await conduct_call(ui, audio, ticket.accept, incoming=True,
                                  on_started=on_answered, on_connected=connected)


async def conduct_call(ui, audio, begin_call, *, incoming=False, on_started=None, on_connected=None):
    wait = begin_call is None
    # Only the contact already bound to the two QQ processes may supply the
    # memory identity. A window title or a name heard over audio cannot set it.
    peer = ui.peer_binding.account if ui.peer_binding and ui.peer_binding.account == ui.peer else None
    session = CallConversation(account=ui.binding.account, peer=peer,
                               nickname=ui.peer_binding.nickname if peer else "", incoming=incoming or wait)
    async with session as conversation, AsyncExitStack() as cleanup:
        if wait:
            cleanup.callback(ui.finish_incoming)
            ui.prepare_incoming()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 120
        accepted = False
        last_notice = ""
        try:
            if begin_call is not None:
                await audio.check_route()
                begin_call()
                accepted = True
                if on_started is not None:
                    on_started()
                if incoming:
                    deadline = loop.time() + 10
                await conversation.start_greeting()
                print("已按接听，正在连接主号的原来电。" if incoming else
                      "肥鱼正在呼叫已配对的主号，可在主号的 QQ 中接听。", flush=True)
            else:
                print("已就绪，请在两分钟内用已绑定的主号给肥鱼打 QQ 语音电话。", flush=True)
            while loop.time() < deadline:
                state = ui.inspect()
                if not accepted and may_answer(state):
                    await audio.check_route()
                    ui.accept_verified()
                    accepted = True
                    deadline = loop.time() + 10
                    await conversation.start_greeting()
                elif not accepted and state.phase == "ringing":
                    notice = ("请在肥鱼的 QQ 通话设置里选中 CABLE Output。"
                              if state.peer_verified else "来电窗口没有确认是已绑定的主号。")
                    if last_notice != notice:
                        print(notice, flush=True)
                        last_notice = notice
                elif accepted and verified(state):
                    if on_connected is not None:
                        on_connected()
                    async with AsyncExitStack() as media:
                        if isinstance(audio, CableAudio):
                            await media.enter_async_context(audio.call_media(ui.root_pid))
                        reason = await live_session(ui, audio, conversation, initial_state=state)
                    print({"timeout": "本次通话已到时。", "ended": "通话已结束。",
                           "audio_ended": "本次 QQ 音频采集已结束。",
                           "unverified": "通话信息已变化。"}[reason])
                    return 0
                elif not wait and not incoming and state.phase == "ended":
                    print("主号未接听，本次呼叫已结束。")
                    return 0
                elif accepted and state.phase in ("ended", "unknown"):
                    raise UiUnavailable("接听后通话已结束或无法继续核验。")
                elif accepted and state.phase == "connected":
                    raise UiUnavailable("通话身份或专用麦克风已发生变化。")
                await asyncio.sleep(.35)
            if (wait or incoming) and accepted:
                raise UiUnavailable("已按接听，QQ 未在十秒内建立可核验的语音连接。")
            if wait and not last_notice:
                raise UiUnavailable("等候结束，肥鱼的电脑上没有出现可接听的 QQ 语音来电。")
            raise UiUnavailable("等候已结束。未建立已核验的主号通话。")
        finally:
            if accepted:
                try:
                    ui.hangup_verified()
                except UiUnavailable:
                    pass


async def conduct_group_call(ui, audio, *, connect_timeout=15, poll=.25):
    """Join the selected group's active voice room using its verified native control."""
    session = CallConversation(account=ui.binding.account, group_id=ui.group_id)
    async with session as conversation:
        await audio.check_route()
        try:
            ui.join_verified()
            await conversation.start_greeting()
            loop = asyncio.get_running_loop()
            deadline = loop.time() + connect_timeout
            while loop.time() < deadline:
                state = ui.inspect()
                if verified(state):
                    print("肥鱼已加入所选群的 QQ 语音。", flush=True)
                    async with audio.call_media(ui.root_pid):
                        reason = await live_session(ui, audio, conversation, initial_state=state,
                                                    group_redraw_grace=1.0)
                    if reason == "unverified":
                        raise UiUnavailable("当前群通话或麦克风已变化。")
                    if reason == "audio_ended" and ui.inspect().phase != "ended":
                        raise AudioError("群通话仍在进行，但本机音频采集已结束。")
                    if reason == "timeout":
                        raise TimeoutError("群通话已达到单次时限。")
                    print("本次群通话已结束。", flush=True)
                    return 0
                if state.phase in ("ended", "unknown", "connected"):
                    raise UiUnavailable("未能核实所选群的语音连接和专用麦克风。")
                await asyncio.sleep(poll)
            raise UiUnavailable("等待 QQ 建立群语音连接超时。")
        finally:
            # The adapter may own a room even when joining failed partway.
            # It may only leave the same native window it joined.
            try:
                ui.hangup_verified()
            except UiUnavailable:
                pass


async def join_group(group_id):
    from call_service import Service, restore_windows
    from group_call import NativeGroupCall
    from qq_ui import ACCOUNT, UIA_COM_ERRORS
    import psutil

    if not ACCOUNT.fullmatch(group_id):
        raise UiUnavailable("请输入完整的数字群号。")
    directory = Path(os.environ["LOCALAPPDATA"]) / "LIFE-QQ/native-call"
    with closing(Service(directory)) as service:
        _, _, saved, _ = service.settings()
    paired = None
    if saved:
        try:
            paired = restore_windows(directory, saved)
        except (UiUnavailable, psutil.Error, OSError, ValueError, TypeError, KeyError) + UIA_COM_ERRORS:
            pass
    # Rechecking the live account cards is necessary only after a QQ restart or a new pairing.
    paired = paired or read_pair()
    check_request_pair(paired.binding.account, paired.peer)
    audio = await CableAudio.discover()
    return await conduct_group_call(NativeGroupCall.from_pair(paired, group_id), audio)


@contextmanager
def single_listener():
    # Windows releases the byte-range lock even if the user closes the window.
    import msvcrt
    folder = Path(os.environ["LOCALAPPDATA"]) / "LIFE-QQ/native-call"
    folder.mkdir(exist_ok=True, parents=True)
    with (folder / "listener.lock").open("a+b") as handle:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise UiUnavailable("已经有一个窗口在等候或处理肥鱼的 QQ 通话。") from None
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


GROUP_FAULT_TEXT = {
    "budget": "QQ 助手的每日费用已达上限。", "chat": "对话模型请求失败。",
    "stt": "语音识别失败。", "tts": "语音合成失败。", "audio": "通话音频设备或音频处理失败。",
    "ui": "QQ 通话窗口已变化或无法核实。", "binding": "未能核实 QQ 账号或目标群的绑定。",
    "no_room": "这个群当前没有正在进行的 QQ 语音。", "busy": "肥鱼的 QQ 已有通话或来电。",
    "select_group": "请先在肥鱼的电脑 QQ 中打开指定群的群聊或群资料，再试一次。",
    "foreground": "肥鱼的 QQ 未获得前台，或目标控件受到遮挡。", "join_timeout": "群语音连接超时。",
    "config": "本机通话服务的配置不可用。", "storage": "读写本机通话状态失败。",
    "timeout": "通话操作等待超时。", "system": "Windows 或本机服务连接发生错误。",
    "other": "通话组件发生了尚未分类的错误。",
}


def group_fault_code(exc):
    if isinstance(exc, CallError):
        value = str(exc)
        if value == "qq_budget_exhausted":
            return "budget"
        if value == "call_not_configured":
            return "config"
        stage = re.fullmatch(r"(chat|tts|stt)_(?:http_[1-5][0-9]{2}|unavailable|invalid_reply|invalid_audio|response_too_large|transcript_too_long)", value)
        if stage:
            return stage[1]
    if isinstance(exc, UiUnavailable):
        value = str(exc)
        for code, terms in (
            ("no_room", ("没有正在进行的 QQ 语音",)), ("busy", ("已有通话或来电", "已经有一个窗口")),
            ("select_group", ("打开指定群的群聊或群资料",)), ("foreground", ("未获得前台", "遮挡")),
            ("join_timeout", ("未显示从指定群加入", "群语音连接超时")),
            ("binding", ("绑定", "配对", "群的成员", "所在的目标群")),
        ):
            if any(term in value for term in terms):
                return code
        if value == "请先将肥鱼 QQ 的麦克风设为专用音频线。":
            return "audio"
        return "ui"
    for error_type, code in ((UIA_COM_ERRORS, "ui"), (AudioError, "audio"), (NoteUnavailable, "binding"),
                             (sqlite3.Error, "storage"), (TimeoutError, "timeout"), (OSError, "system")):
        if isinstance(exc, error_type):
            return code
    return "other"


def report_group_fault(exc):
    code = group_fault_code(exc)
    source, line = "unknown", 0
    allowed = {ROOT / (name + ".py"): name for name in
               ("call", "group_call", "qq_ui", "realtime_turn", "conversation", "friend_note", "call_service")}
    trace = exc.__traceback__
    while trace:
        name = allowed.get(Path(trace.tb_frame.f_code.co_filename))
        if name:
            source, line = name, trace.tb_lineno
        trace = trace.tb_next
    print(GROUP_FAULT_TEXT[code], file=sys.stderr, flush=True)
    print(f"LIFE_GROUP_FAULT {code} {source} {line}", file=sys.stderr, flush=True)
    if not os.environ.get("LOCALAPPDATA"):
        return
    path = Path(os.environ["LOCALAPPDATA"]) / "LIFE-QQ/native-call/last-group-fault.json"
    temporary = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as f:
            temporary = Path(f.name)
            json.dump(dict(time=int(time.time()), code=code, source=source, line=line), f)
        os.replace(temporary, path)
        temporary = None
    except OSError:
        pass
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--wait", action="store_true")
    group.add_argument("--dial", action="store_true")
    group.add_argument("--return-missed", action="store_true")
    group.add_argument("--join-group", metavar="QQ_GROUP", help="加入指定 QQ 群的语音通话")
    group.add_argument("--check", action="store_true")
    group.add_argument("--pair", action="store_true", help="首次核验并保存通话配对")
    group.add_argument("--restore-on-exit", nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.pair:
            directory = Path(os.environ["LOCALAPPDATA"]) / "LIFE-QQ/native-call"
            if (directory / "pair.json").exists():
                print("本机已有通话配对，本次没有更改。")
                return 0
            print("请在本机分别登录助手和主号的电脑 QQ，只保留这两个账号的主窗口。")
            account = input("助手 QQ 号：").strip()
            peer = input("主号 QQ 号：").strip()
            create_pair(directory, account, peer)
            print("已核实并保存两个账号。可从主号私聊发送 /QQ电话。")
            return 0
        if args.restore_on_exit:
            restore_after_exit(*args.restore_on_exit)
            return 0
        if args.join_group is not None:
            try:
                with single_listener():
                    return asyncio.run(join_group(args.join_group))
            except Exception as exc:
                # The owner can ask for a group call remotely. Only fixed
                # categories and known source locations may leave this process.
                report_group_fault(exc)
                return 1
        if args.wait or args.dial or args.return_missed:
            with single_listener():
                return asyncio.run(run(args.wait, dial=args.dial, missed=args.return_missed))
        return asyncio.run(run(False))
    except (AudioError, UiUnavailable, CallError, NoteUnavailable) as exc:
        print(str(exc), file=sys.stderr)
    except UIA_COM_ERRORS:
        print("QQ 通话窗口已变化，请回到目标聊天后再试一次。", file=sys.stderr)
    except (KeyError, ValueError, TypeError, OSError, TimeoutError):
        print("无法核验本机通话配置或音频设备，请检查 QQ 和虚拟线。", file=sys.stderr)
    except EOFError:
        print("首次配对需要在交互式终端输入两个 QQ 号。", file=sys.stderr)
    except KeyboardInterrupt:
        print("已停止接听。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
