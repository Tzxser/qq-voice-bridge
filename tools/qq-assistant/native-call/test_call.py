"""Controller tests using synthetic process audio and a simulated QQ window."""

import asyncio
import io
import json
import math
import struct
import sys
import tempfile
import unittest
from contextlib import nullcontext, redirect_stderr
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import call
from call import child, live_session
from conversation import FRAME_BYTES
from qq_ui import CallState


CONNECTED = CallState("connected", peer_verified=True, mic_is_cable=True, hwnd=71)
FRAME = struct.pack("<320h", *(int(800 * math.sin(x * math.pi / 40)) for x in range(320)))
SPOKEN = FRAME * 15 + bytes(FRAME_BYTES * 38)
VOICE_FRAME = struct.pack("<320h", *(int(650 * math.sin(x * math.pi / 42) +
                                          290 * math.sin(x * math.pi / 11)) for x in range(320)))


class FakeUI:
    def __init__(self):
        self.root_pid = 178
        self.state = CONNECTED

    def inspect(self):
        return self.state


class FakeAudio:
    def __init__(self):
        self.source = asyncio.Queue()
        self.started = asyncio.Event()
        self.closed = asyncio.Event()
        self.playing = asyncio.Event()
        self.release = asyncio.Event()
        self.playback_cancelled = asyncio.Event()
        self.sent = []
        self.pids = []

    async def frames(self, pid):
        self.pids.append(pid)
        self.started.set()
        try:
            while True:
                frame = await self.source.get()
                if frame is None:
                    return
                yield frame
        finally:
            self.closed.set()

    async def speak(self, mp3):
        self.sent.append(mp3)
        self.playing.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.playback_cancelled.set()
            raise


class FakeChat:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.heard = []
        self.opening = b""
        self.recognized = "真人测试"
        self.deliveries = self.discards = 0

    async def greeting(self):
        return self.opening

    async def recognize(self, pcm):
        self.heard.append(pcm)
        return self.recognized

    async def reply_text(self, text, *, draft=None):
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        return b"synthetic-speaker-output"

    async def delivered(self):
        self.deliveries += 1

    def discard(self):
        self.discards += 1


class LiveSessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ui = FakeUI()
        self.audio = FakeAudio()
        self.chat = FakeChat()

    def start(self, **settings):
        settings.setdefault("settle_seconds", 0)
        task = asyncio.create_task(live_session(self.ui, self.audio, self.chat, poll=0.005, **settings))
        async def cleanup():
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.addAsyncCleanup(cleanup)
        return task

    async def wait(self, event):
        await asyncio.wait_for(event.wait(), 1)

    async def test_group_timer_redraw_does_not_end_same_room_or_allow_new_playback(self):
        task = self.start(group_redraw_grace=.25)
        self.audio.source.put_nowait(SPOKEN)
        await self.wait(self.chat.started)
        self.ui.state = replace(CONNECTED, phase="connecting")
        self.chat.release.set()
        await asyncio.sleep(.04)
        self.assertFalse(task.done())
        self.assertFalse(self.audio.sent)
        self.ui.state = CONNECTED
        await asyncio.sleep(.02)
        self.audio.source.put_nowait(None)
        self.assertEqual(await asyncio.wait_for(task, .4), "audio_ended")
        self.assertFalse(self.audio.sent)

    async def test_group_timer_redraw_waits_only_while_room_route_and_identity_hold(self):
        redraw = replace(CONNECTED, phase="connecting")
        for changed in (replace(redraw, hwnd=82), replace(redraw, mic_is_cable=False),
                        replace(redraw, peer_verified=False), replace(redraw, phase="ended")):
            with self.subTest(state=changed):
                self.ui.state = CONNECTED
                self.audio = FakeAudio()
                task = self.start(group_redraw_grace=1.0)
                await self.wait(self.audio.started)
                self.ui.state = redraw
                await asyncio.sleep(.02)
                self.ui.state = changed
                self.assertEqual(await asyncio.wait_for(task, .25), "ended")

    async def test_persistent_group_redraw_times_out_and_private_call_has_no_grace(self):
        for settings in ({"group_redraw_grace": .15}, {}):
            with self.subTest(settings=settings):
                self.ui.state = CONNECTED
                self.audio = FakeAudio()
                task = self.start(**settings)
                await self.wait(self.audio.started)
                self.ui.state = replace(CONNECTED, phase="connecting")
                if settings:
                    await asyncio.sleep(.03)
                    self.assertFalse(task.done())
                self.assertEqual(await asyncio.wait_for(task, .4 if settings else .1), "ended")

    async def test_segmented_audio_replies_once_to_bound_process(self):
        self.chat.release.set()
        self.audio.release.set()
        task = self.start()
        await self.wait(self.audio.started)
        for i in range(0, len(SPOKEN), 8191):
            self.audio.source.put_nowait(SPOKEN[i:i + 8191])
        await self.wait(self.audio.playing)
        self.ui.state = CallState("ended")
        self.assertEqual(await asyncio.wait_for(task, 1), "ended")
        self.assertEqual(self.audio.pids, [self.ui.root_pid])
        self.assertEqual(len(self.chat.heard), 1)
        self.assertIn(FRAME * 15, self.chat.heard[0])
        self.assertEqual(self.audio.sent, [b"synthetic-speaker-output"])
        self.assertTrue(self.audio.closed.is_set())

    async def stop_during_reply(self, state):
        task = self.start()
        self.audio.source.put_nowait(SPOKEN)
        await self.wait(self.chat.started)
        self.ui.state = state
        self.assertEqual(await asyncio.wait_for(task, 1), "ended")
        self.assertTrue(self.chat.cancelled.is_set())
        self.assertTrue(self.audio.closed.is_set())
        self.assertFalse(self.audio.sent)

    async def test_peer_changed_during_recognition_or_synthesis(self):
        await self.stop_during_reply(replace(CONNECTED, peer_verified=False))

    async def test_microphone_changed_during_recognition_or_synthesis(self):
        await self.stop_during_reply(replace(CONNECTED, mic_is_cable=False))

    async def test_other_verified_call_cannot_take_over(self):
        await self.stop_during_reply(replace(CONNECTED, hwnd=99))

    async def test_hangup_interrupts_playback(self):
        self.chat.release.set()
        task = self.start()
        self.audio.source.put_nowait(SPOKEN)
        await self.wait(self.audio.playing)
        self.ui.state = CallState("ended")
        self.assertEqual(await asyncio.wait_for(task, 1), "ended")
        self.assertTrue(self.audio.playback_cancelled.is_set())
        self.assertTrue(self.audio.closed.is_set())

    async def test_unverified_initial_state_never_captures(self):
        self.ui.state = replace(CONNECTED, peer_verified=False)
        self.assertEqual(await asyncio.wait_for(self.start(), 1), "unverified")
        self.assertFalse(self.audio.pids)
        self.assertFalse(self.chat.heard)
        self.assertFalse(self.audio.sent)

    async def test_connection_sound_is_discarded_before_the_first_spoken_turn(self):
        task = self.start(settle_seconds=.1)
        await self.wait(self.audio.started)
        self.audio.source.put_nowait(SPOKEN)
        await asyncio.sleep(.14)
        self.assertFalse(self.chat.heard)
        self.audio.source.put_nowait(SPOKEN)
        await self.wait(self.chat.started)
        self.ui.state = CallState("ended")
        self.assertEqual(await asyncio.wait_for(task, 1), "ended")
        self.assertEqual(len(self.chat.heard), 1)

    async def test_verified_idle_caller_hears_one_greeting_without_speaking(self):
        self.chat.opening = b"fixed-opening"
        task = self.start()
        await self.wait(self.audio.playing)
        self.assertEqual(self.audio.sent, [self.chat.opening])
        self.assertFalse(self.chat.heard)
        self.ui.state = CallState("ended")
        self.assertEqual(await asyncio.wait_for(task, 1), "ended")
        self.assertTrue(self.audio.playback_cancelled.is_set())

    async def test_early_voice_preempts_greeting_even_during_connection_chime_window(self):
        self.chat.opening = b"fixed-opening"
        self.chat.release.set()
        self.audio.release.set()
        task = self.start(settle_seconds=1.25)
        await self.wait(self.audio.started)
        self.audio.source.put_nowait(VOICE_FRAME * 15 + bytes(FRAME_BYTES * 50))
        await self.wait(self.audio.playing)
        self.assertEqual(self.audio.sent, [b"synthetic-speaker-output"])
        self.assertIn(VOICE_FRAME * 15, self.chat.heard[0])
        self.ui.state = CallState("ended")
        await task

    async def test_speech_gap_without_trailing_packets_and_background_cannot_cancel_greeting(self):
        self.chat.opening = b"fixed-opening"
        self.chat.recognized = ""
        task = self.start()
        await self.wait(self.audio.started)
        self.audio.source.put_nowait(VOICE_FRAME * 15)
        await self.wait(self.audio.playing)
        await asyncio.sleep(.72)
        self.assertEqual(self.audio.sent, [self.chat.opening])
        self.assertEqual(self.chat.heard, [VOICE_FRAME * 15])
        self.assertFalse(self.audio.playback_cancelled.is_set())
        self.assertFalse(self.chat.started.is_set())
        self.ui.state = CallState("ended")
        await task

    async def test_late_turn_end_prediction_rearms_timer_when_qq_sends_no_more_packets(self):
        # The initial incomplete prediction normally leaves 1.3s to continue.
        # A later strong end prediction should take effect without a new PCM packet.
        turns = []
        original = call.CallTurns
        def watch_turns(*args, **kwargs):
            lane = original(*args, **kwargs)
            turns.append(lane)
            return lane
        with patch.object(call, "CallTurns", side_effect=watch_turns):
            task = self.start()
            await self.wait(self.audio.started)
            self.audio.source.put_nowait(VOICE_FRAME * 20)
            lane = turns[0]
            async with asyncio.timeout(.45):
                while lane.current is None:
                    await asyncio.sleep(.005)
            lane.segmenter.turn_probability = .1
            lane.on_prediction()
            await asyncio.sleep(.08)
            self.assertFalse(self.chat.heard)
            lane.segmenter.turn_probability = .95
            lane.on_prediction()
            await asyncio.wait_for(self.chat.started.wait(), .60)
            self.assertEqual(self.chat.heard, [VOICE_FRAME * 20])
            self.ui.state = CallState("ended")
            await task

    async def capture_first_gap_deadline(self):
        loop = asyncio.get_running_loop()
        original_at = loop.call_at
        scheduled = []
        armed = asyncio.Event()

        def intercept(when, callback, *args, **kwargs):
            if getattr(callback, "__name__", "") != "finish_after_gap":
                return original_at(when, callback, *args, **kwargs)
            handle = Mock(_source_traceback=None)
            handle.when.return_value = when
            scheduled.append((handle, callback, args))
            armed.set()
            return handle

        self.enterContext(patch.object(loop, "call_at", intercept))
        self.start()
        await self.wait(self.audio.started)
        self.audio.source.put_nowait(VOICE_FRAME * 15)
        await self.wait(armed)
        return scheduled

    async def test_on_time_gap_ends_speech_immediately(self):
        scheduled = await self.capture_first_gap_deadline()
        timer, expire, args = scheduled[0]
        timer.when.return_value = asyncio.get_running_loop().time()
        expire(*args)
        await self.wait(self.chat.started)
        self.assertEqual(len(scheduled), 1)
        self.assertEqual(self.chat.heard, [VOICE_FRAME * 15])

    async def test_late_gap_allows_buffered_audio_to_continue_the_same_turn(self):
        scheduled = await self.capture_first_gap_deadline()
        timer, expire, args = scheduled[0]
        loop = asyncio.get_running_loop()
        timer.when.return_value = loop.time() - .3
        with patch.object(loop, "call_later", wraps=loop.call_later) as later:
            expire(*args)
            later.assert_called_once_with(.025, expire, False)
        self.assertEqual(len(scheduled), 2)
        grace, _, _ = scheduled[1]
        self.audio.source.put_nowait(VOICE_FRAME * 17 + bytes(FRAME_BYTES * 45))
        await self.wait(self.chat.started)
        grace.cancel.assert_called_once()
        self.assertEqual(len(self.chat.heard), 1)
        self.assertIn(VOICE_FRAME * 32, self.chat.heard[0])

    async def test_late_gap_with_empty_queue_waits_only_once(self):
        scheduled = await self.capture_first_gap_deadline()
        for index in range(2):
            timer, expire, args = scheduled[index]
            timer.when.return_value = asyncio.get_running_loop().time() - .3
            expire(*args)
        await self.wait(self.chat.started)
        self.assertEqual(len(scheduled), 2)
        self.assertEqual(self.chat.heard, [VOICE_FRAME * 15])

    async def test_caller_can_interrupt_opening_without_overlapping_audio(self):
        self.chat.opening = b"fixed-opening"
        task = self.start()
        await self.wait(self.audio.playing)
        self.audio.playing.clear()
        self.audio.source.put_nowait(SPOKEN)
        await self.wait(self.chat.started)
        self.assertTrue(self.audio.playback_cancelled.is_set())
        self.chat.release.set()
        self.audio.release.set()
        await self.wait(self.audio.playing)
        self.assertEqual(self.audio.sent, [self.chat.opening, b"synthetic-speaker-output"])
        self.ui.state = CallState("ended")
        await task

    async def test_time_limit_interrupts_idle_capture(self):
        task = self.start(wall_limit=0.08)
        await self.wait(self.audio.started)
        self.assertEqual(await asyncio.wait_for(task, 1), "timeout")
        self.assertTrue(self.audio.closed.is_set())
        self.assertFalse(self.audio.sent)

    async def test_unexpected_capture_end_stops_session(self):
        task = self.start()
        await self.wait(self.audio.started)
        self.audio.source.put_nowait(None)
        self.assertEqual(await asyncio.wait_for(task, 1), "audio_ended")
        self.assertTrue(self.audio.closed.is_set())
        self.assertFalse(self.audio.sent)


class IncomingControllerTests(unittest.IsolatedAsyncioTestCase):
    def test_window_close_recovers_only_after_the_owner_process_exits(self):
        import psutil
        waiter, ui, pending = Mock(), Mock(), Mock()
        waiter.create_time.return_value = 123.5
        trail = []
        waiter.wait.side_effect = lambda: trail.append("exited")
        ui.recover_incoming.side_effect = lambda: trail.append("restore")
        with patch.object(psutil, "Process", return_value=waiter), \
             patch.object(call, "pending_remark", return_value=pending), \
             patch.object(call, "single_listener") as lock, \
             patch.object(call, "read_pair", return_value=ui):
            pending.is_file.return_value = False
            call.restore_after_exit("321", "123.5")
            lock.assert_not_called()
            pending.is_file.return_value = True
            call.restore_after_exit("321", "123.5")
        self.assertEqual(trail, ["exited", "exited", "restore"])
        lock.assert_called_once_with()

    async def test_cancel_after_an_unknown_caller_leaves_restores_without_capturing(self):
        ui, audio = Mock(), AsyncMock()
        vanished = asyncio.Event()
        states = iter([CallState("ringing", False, True, 70), CallState("idle")])

        def inspect():
            state = next(states)
            if state.phase == "idle":
                vanished.set()
            return state

        ui.inspect.side_effect = inspect
        with patch.object(call, "read_pair", return_value=ui), \
             patch.object(call.CableAudio, "discover", new=AsyncMock(return_value=audio)), \
             patch.object(call, "CallConversation", return_value=AsyncMock()), \
             patch.object(call, "live_session", new=AsyncMock()) as exchange, patch("builtins.print"):
            task = asyncio.create_task(call.run(True))
            try:
                await asyncio.wait_for(vanished.wait(), 2)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        ui.prepare_incoming.assert_called_once()
        ui.finish_incoming.assert_called_once()
        ui.accept_verified.assert_not_called()
        ui.hangup_verified.assert_not_called()
        exchange.assert_not_awaited()
        audio.frames.assert_not_called()

    async def test_caller_vanishes_at_pickup_then_next_wait_can_accept_the_owner(self):
        ui, audio = Mock(), AsyncMock()
        attested = replace(CONNECTED, phase="ringing")
        ui.inspect.side_effect = [attested, CallState("ringing", False, True, 72), attested, CONNECTED]
        ui.accept_verified.side_effect = [call.UiUnavailable("来电已结束"), None]
        with patch.object(call, "read_pair", return_value=ui), \
             patch.object(call, "single_listener"), \
             patch.object(call.CableAudio, "discover", new=AsyncMock(return_value=audio)), \
             patch.object(call, "CallConversation", return_value=AsyncMock()), \
             patch.object(call.asyncio, "sleep", new=AsyncMock()), \
             patch.object(call, "live_session", new=AsyncMock(return_value="ended")) as exchange, \
             patch("builtins.print"):
            with self.assertRaises(call.UiUnavailable):
                await call.run(True)
            ui.finish_incoming.assert_called_once()
            ui.hangup_verified.assert_not_called()
            exchange.assert_not_awaited()
            audio.frames.assert_not_called()
            self.assertEqual(await call.run(True), 0)
        self.assertEqual(ui.prepare_incoming.call_count, 2)
        self.assertEqual(ui.finish_incoming.call_count, 2)
        self.assertEqual(ui.accept_verified.call_count, 2)
        ui.hangup_verified.assert_called_once()
        exchange.assert_awaited_once()

    async def test_outbound_callback_keeps_the_original_friend_remark(self):
        ui, audio = Mock(), AsyncMock()
        ui.inspect.return_value = CONNECTED
        with patch.object(call, "read_pair", return_value=ui), \
             patch.object(call.CableAudio, "discover", new=AsyncMock(return_value=audio)), \
             patch.object(call, "CallConversation", return_value=AsyncMock()), \
             patch.object(call, "live_session", new=AsyncMock(return_value="ended")) as exchange, \
             patch("builtins.print"):
            self.assertEqual(await call.run(False, dial=True), 0)
        ui.dial_verified.assert_called_once()
        ui.prepare_incoming.assert_not_called()
        ui.finish_incoming.assert_not_called()
        ui.accept_verified.assert_not_called()
        ui.hangup_verified.assert_called_once()
        exchange.assert_awaited_once()

    async def test_missed_call_is_confirmed_before_exactly_one_outbound_call(self):
        ui = Mock()
        ui.inspect.return_value = CONNECTED
        visits = []
        watch = object()
        def dial_from_watch(proof):
            self.assertIs(proof, watch)
            visits.append("dial")
        ui.dial_from_missed.side_effect = dial_from_watch
        async def confirm(bound):
            self.assertIs(bound, ui)
            visits.append("confirmed")
            return watch
        with patch.object(call, "read_pair", return_value=ui), \
             patch.object(call.CableAudio, "discover", new=AsyncMock()), \
             patch.object(call, "CallConversation", return_value=AsyncMock()), \
             patch.object(call, "wait_for_missed_call", side_effect=confirm), \
             patch.object(call, "live_session", new=AsyncMock(return_value="ended")), patch("builtins.print"):
            self.assertEqual(await call.run(False, missed=True), 0)
        self.assertEqual(visits, ["confirmed", "dial"])
        ui.dial_verified.assert_not_called()
        ui.prepare_incoming.assert_not_called()
        ui.accept_verified.assert_not_called()

    async def test_background_ticket_uses_verified_recipient_and_normal_audio_session(self):
        ui, ticket = Mock(), Mock()
        ui.peer = ui.peer_binding.account = "67890"
        ticket.ui = ui
        ui.inspect.return_value = CONNECTED
        ticket.take_target.return_value = (object(), "主号", Mock())
        events = []
        with patch.object(call, "single_listener") as lock, \
             patch.object(call.CableAudio, "discover", new=AsyncMock()), \
             patch.object(call, "CallConversation", return_value=AsyncMock()), \
             patch.object(call, "live_session", new=AsyncMock(return_value="ended")) as exchange, patch("builtins.print"):
            self.assertEqual(await call.answer_missed_ticket(ui, ticket,
                             on_dialed=lambda: events.append("dialed"),
                             on_connected=lambda: events.append("connected")), 0)
        self.assertEqual(events, ["dialed", "connected"])
        lock.assert_called_once()
        ui._dial_chat_header.assert_called_once_with(*ticket.take_target.return_value)
        ui.hangup_verified.assert_called_once()
        exchange.assert_awaited_once()

    async def test_background_ticket_from_another_account_never_opens_audio(self):
        with patch.object(call, "single_listener"), patch.object(call.CableAudio, "discover") as discover:
            with self.assertRaises(call.UiUnavailable):
                await call.answer_missed_ticket(Mock(), Mock())
        discover.assert_not_called()

    async def test_live_invitation_is_answered_without_dialing(self):
        ui, ticket, audio = Mock(), Mock(), AsyncMock()
        ticket.ui = ui
        ui.peer = ui.peer_binding.account = "67890"
        ui.inspect.return_value = CONNECTED
        changes = []
        with patch.object(call, "single_listener"), \
             patch.object(call.CableAudio, "discover", new=AsyncMock(return_value=audio)), \
             patch.object(call, "CallConversation", return_value=AsyncMock()), \
             patch.object(call, "live_session", new=AsyncMock(return_value="ended")), patch("builtins.print"):
            result = await call.answer_ring_ticket(ui, ticket,
                on_answered=lambda: changes.append("answered"), on_connected=lambda: changes.append("connected"))
        self.assertEqual(result, 0)
        self.assertEqual(changes, ["answered", "connected"])
        ticket.accept.assert_called_once_with()
        audio.check_route.assert_awaited_once()
        ui.dial_verified.assert_not_called()
        ui._dial_chat_header.assert_not_called()
        ui.hangup_verified.assert_called_once()

    async def test_unconfirmed_missed_call_never_opens_a_voice_session(self):
        ui = Mock()
        with patch.object(call, "read_pair", return_value=ui), \
             patch.object(call.CableAudio, "discover", new=AsyncMock()), \
             patch.object(call, "wait_for_missed_call", side_effect=call.UiUnavailable("timeout")), \
             patch.object(call, "CallConversation") as conversation:
            with self.assertRaises(call.UiUnavailable):
                await call.run(False, missed=True)
        ui.dial_verified.assert_not_called()
        ui.dial_from_missed.assert_not_called()
        conversation.assert_not_called()

    async def test_only_the_attested_incoming_call_is_answered(self):
        ui, audio = Mock(), AsyncMock()
        unverified = CallState("ringing", False, True, 70)
        attested = CallState("ringing", True, True, CONNECTED.hwnd)
        ui.inspect.side_effect = [unverified, attested, CONNECTED]
        trace = []
        def answer():
            self.assertEqual(ui.inspect.call_count, 2)
            trace.append("answer")
        ui.accept_verified.side_effect = answer
        ui.finish_incoming.side_effect = lambda: trace.append("finish")
        with patch.object(call, "read_pair", return_value=ui), \
             patch.object(call.CableAudio, "discover", new=AsyncMock(return_value=audio)), \
             patch.object(call, "CallConversation", return_value=AsyncMock()), \
             patch.object(call.asyncio, "sleep", new=AsyncMock()), \
             patch.object(call, "live_session", new=AsyncMock(return_value="ended")) as exchange, \
             patch("builtins.print"):
            self.assertEqual(await call.run(True), 0)
        self.assertEqual(trace, ["answer", "finish"])
        ui.prepare_incoming.assert_called_once()
        audio.check_route.assert_awaited_once()
        exchange.assert_awaited_once()
        ui.hangup_verified.assert_called_once()

    async def test_failed_incoming_preparation_cleans_up_without_answering(self):
        ui = Mock()
        ui.prepare_incoming.side_effect = call.UiUnavailable("setup failed")
        with patch.object(call, "read_pair", return_value=ui), \
             patch.object(call.CableAudio, "discover", new=AsyncMock()), \
             patch.object(call, "CallConversation", return_value=AsyncMock()):
            with self.assertRaises(call.UiUnavailable):
                await call.run(True)
        ui.finish_incoming.assert_called_once()
        ui.accept_verified.assert_not_called()
        ui.hangup_verified.assert_not_called()


class GroupControllerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ui, self.audio = Mock(), AsyncMock()
        self.ui.binding.account, self.ui.group_id = "123451", "345673"
        self.ui.root_pid = 178
        self.ui.inspect.return_value = CONNECTED
        self.audio.call_media = Mock(return_value=AsyncMock())

    async def test_uses_group_scope_and_same_live_audio_pipeline_after_join(self):
        with patch.object(call, "CallConversation", return_value=AsyncMock()) as make_session, \
                patch.object(call, "live_session", new_callable=AsyncMock, return_value="ended") as live:
            result = await call.conduct_group_call(self.ui, self.audio)
        self.assertEqual(result, 0)
        make_session.assert_called_once_with(account="123451", group_id="345673")
        self.ui.join_verified.assert_called_once_with()
        self.audio.call_media.assert_called_once_with(178)
        live.assert_awaited_once_with(self.ui, self.audio, make_session.return_value.__aenter__.return_value,
                                      initial_state=CONNECTED, group_redraw_grace=1.0)
        self.ui.hangup_verified.assert_called_once_with()

    async def test_group_verification_failure_never_opens_audio(self):
        self.ui.inspect.return_value = replace(CONNECTED, peer_verified=False)
        with patch.object(call, "CallConversation", return_value=AsyncMock()), \
                patch.object(call, "live_session", new_callable=AsyncMock) as live:
            with self.assertRaises(call.UiUnavailable):
                await call.conduct_group_call(self.ui, self.audio)
        live.assert_not_awaited()
        self.audio.call_media.assert_not_called()
        self.ui.hangup_verified.assert_called_once_with()

    async def test_capture_stopping_during_a_live_group_call_reports_audio_failure(self):
        with patch.object(call, "CallConversation", return_value=AsyncMock()), \
                patch.object(call, "live_session", new_callable=AsyncMock, return_value="audio_ended"):
            with self.assertRaises(call.AudioError) as failure:
                await call.conduct_group_call(self.ui, self.audio)
        self.assertEqual(call.group_fault_code(failure.exception), "audio")
        self.ui.hangup_verified.assert_called_once_with()

    async def test_request_from_an_old_account_pair_never_touches_the_group(self):
        service = Mock()
        service.settings.return_value = (1, 2, "saved binding", "waiting")
        with patch("call_service.Service", return_value=service), \
                patch("call_service.restore_windows", return_value=self.ui), \
                patch.object(call.os, "environ", {"LOCALAPPDATA": ".", "LIFE_QQ_CALLBACK_PAIR": "old"}), \
                patch("group_call.NativeGroupCall.from_pair") as bind_group:
            with self.assertRaisesRegex(call.UiUnavailable, "配对"):
                await call.join_group("345673")
        bind_group.assert_not_called()


class GroupFaultTests(unittest.TestCase):
    def test_actual_group_cli_sanitizes_every_output_and_overwrites_only_one_fault(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / "LIFE-QQ/native-call"
            folder.mkdir(parents=True)
            for exc, expected in ((call.CallError("chat_http_502"), "chat"),
                                  (call.CallError("qq_budget_exhausted"), "budget"),
                                  (RuntimeError("private-value C:/private/file"), "other")):
                output = io.StringIO()
                with patch.dict(call.os.environ, {"LOCALAPPDATA": root}), patch.object(sys, "argv",
                        ["call.py", "--join-group", "123456"]), patch.object(call, "single_listener",
                        return_value=nullcontext()), patch.object(call, "join_group", new=AsyncMock(side_effect=exc)), \
                        redirect_stderr(output):
                    self.assertEqual(call.main(), 1)
                state = json.loads((folder / "last-group-fault.json").read_text())
                self.assertEqual(set(state), {"time", "code", "source", "line"})
                self.assertEqual((state["code"], state["source"]), (expected, "call"))
                self.assertGreater(state["line"], 0)
                self.assertEqual(output.getvalue().splitlines(), [call.GROUP_FAULT_TEXT[expected],
                                 f"LIFE_GROUP_FAULT {expected} call {state['line']}"])
                self.assertEqual(len(list(folder.iterdir())), 1)

    def test_group_codes_remain_narrow_and_do_not_turn_any_402_into_budget(self):
        for exc, code in ((call.CallError("chat_http_402"), "chat"), (call.CallError("tts_invalid_audio"), "tts"),
                          (call.CallError("stt_unavailable"), "stt"), (call.AudioError("secret"), "audio"),
                          (call.UiUnavailable("secret"), "ui"), (OSError("secret"), "system"),
                          (TimeoutError("secret"), "timeout"), (call.CallError("stt_secret"), "other")):
            self.assertEqual(call.group_fault_code(exc), code)


class ChildProcessTests(unittest.IsolatedAsyncioTestCase):
    async def test_interrupt_full_stdin_and_stdout_pipes(self):
        # A synthetic helper whose stdout fills up and which never reads stdin.
        # A session must still stop without leaving the child behind.
        spawned = asyncio.Event()
        process = None
        async def worker():
            nonlocal process
            script = ("import sys,time; print('ready',flush=True); "
                      "sys.stdout.buffer.write(bytes(512*1024)); sys.stdout.flush(); time.sleep(30)")
            async with child(sys.executable, "-I", "-c", script, stdin=asyncio.subprocess.PIPE,
                             stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE) as proc:
                process = proc
                self.assertEqual((await proc.stdout.readline()).strip(), b"ready")
                spawned.set()
                await proc.communicate(bytes(1024*1024))
        job = asyncio.create_task(worker())
        try:
            await asyncio.wait_for(spawned.wait(), 2)
            await asyncio.sleep(.03)
        finally:
            job.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(job, 3)
        self.assertIsNotNone(process.returncode)
        self.assertTrue(process.stdin.is_closing())
        self.assertTrue(process.stdout.at_eof())
        self.assertTrue(process.stderr.at_eof())

    async def test_early_child_exit_with_closed_stdin(self):
        async def run():
            async with child(sys.executable, "-I", "-c", "import sys; sys.exit(3)",
                             stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE) as proc:
                await proc.wait()
                out, _ = await proc.communicate(bytes(65536))
            self.assertEqual((out, proc.returncode), (b"", 3))
        await asyncio.wait_for(run(), 3)


if __name__ == "__main__":
    unittest.main()
