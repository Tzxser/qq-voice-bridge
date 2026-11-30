import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import call
import call_service
from qq_ui import Binding, UiUnavailable


@unittest.skipUnless(sys.platform == "win32", "Windows background controller")
class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.directory = Path(self.temp) / "LIFE-QQ/native-call"
        self.service = call_service.Service(self.directory)
        self.addCleanup(self.service.close)
        self.bindings = [
            dict(account="123450", pid=1, hwnd=2, born=1, nickname="bot"),
            dict(account="678910", pid=3, hwnd=4, born=2, nickname="owner"),
        ]
        self.pair = self.directory / "pair.json"
        self.pair.write_text(json.dumps({"account": "123450", "peer": "678910"}), encoding="utf-8")
        self.ring = Mock()
        self.ring.poll.return_value = None
        self.ring.take_notice.return_value = None
        self.ring_factory = Mock(return_value=self.ring)
        self.enterContext(patch.dict(sys.modules, incoming_ring=SimpleNamespace(RingWatch=self.ring_factory)))

    def enable(self):
        self.service.enable(self.service.settings()[1], self.bindings)
        _, revision, saved, _ = self.service.settings()
        return revision, saved

    def test_pause_during_account_verification_cancels_older_start(self):
        revision = self.service.settings()[1]
        self.service.pause()
        with self.assertRaises(RuntimeError):
            self.service.enable(revision, self.bindings)
        self.assertEqual(self.service.status()["state"], "off")

    def test_start_and_resume_share_one_guard_independent_of_manual_phone(self):
        self.enable()
        with call_service.lock(self.service.guard) as acquired:
            self.assertTrue(acquired)
            with patch.object(call_service, "start_background") as spawn:
                self.service.ensure()
                spawn.assert_not_called()
            with call_service.lock(self.directory / "listener.lock") as free:
                self.assertTrue(free)
            self.assertTrue(self.service.status()["running"])
        self.assertEqual(self.service.status()["state"], "stopped")

    def test_resume_when_disabled_never_launches_or_reactivates(self):
        with patch.object(call_service, "start_background") as spawn:
            self.service.ensure()
            spawn.assert_not_called()
        self.assertFalse(self.service.status()["enabled"])

    def test_status_only_records_known_failure_categories(self):
        self.assertEqual(call_service.observation_failure(UiUnavailable("两端有通话正在进行。")), "windows_busy")
        self.assertEqual(call_service.observation_failure(UiUnavailable("QQ 当前私聊或选中的联系人已变化。")), "chat_changed")
        self.assertEqual(call_service.observation_failure(RuntimeError("private sample not for storage")), "view_unconfirmed")

    def test_only_manual_setup_can_open_the_numeric_profile(self):
        ui = SimpleNamespace(binding=Binding(**self.bindings[0]), peer_binding=Binding(**self.bindings[1]))
        observer = Mock()
        with patch.dict(os.environ, LOCALAPPDATA=self.temp), \
             patch.dict(sys.modules, incoming_watch=SimpleNamespace(ReceiverWatch=observer)), \
             patch.object(call, "read_pair", return_value=ui) as bind, patch.object(self.service, "ensure") as save:
            with call.single_listener():
                with self.assertRaises(UiUnavailable):
                    call_service.start(self.service)
                bind.assert_not_called()
            call_service.start(self.service)
        self.assertTrue(observer.arm.call_args.kwargs["attended"])
        self.assertTrue(observer.arm.call_args.kwargs["is_enabled"]())
        self.assertEqual(save.call_args.kwargs["binding"], self.bindings)

    def test_stale_worker_cannot_overwrite_new_revision(self):
        old, _ = self.enable()
        self.service.pause()
        new, _ = self.enable()
        self.service.publish(new, "listening")
        self.service.publish(old, "fault")
        self.service.record(old, "ended")
        self.assertEqual(self.service.settings()[-1], "listening")
        self.assertIsNone(self.service.status()["result"])

    def test_attended_restart_reuses_current_verified_windows_or_rechecks_numeric_profiles(self):
        _, saved = self.enable()
        self.service.pause()
        ui = SimpleNamespace(binding=Binding(**self.bindings[0]), peer_binding=Binding(**self.bindings[1]))
        for stale in (False, True):
            with self.subTest(stale=stale), patch.dict(os.environ, LOCALAPPDATA=self.temp), \
                 patch.object(call_service, "restore_windows", return_value=ui,
                              side_effect=UiUnavailable("QQ 已经重新登录") if stale else None) as restore, \
                 patch.object(call, "read_pair", return_value=ui) as reopen, \
                 patch("incoming_watch.ReceiverWatch.arm") as arm, patch.object(self.service, "ensure") as ensure:
                call_service.start(self.service)
                restore.assert_called_once_with(self.directory, saved)
                self.assertEqual(reopen.call_count, int(stale))
                self.assertTrue(arm.call_args.kwargs["attended"])
                self.assertEqual(ensure.call_args.kwargs["binding"], self.bindings)

    def test_watch_never_opens_profiles_and_rearms_from_fresh_baseline_after_losing_chat(self):
        revision, saved = self.enable()
        ui, ticket = Mock(), object()
        watches = [Mock(), Mock()]
        watches[0].poll.side_effect = UiUnavailable("chat changed")
        watches[1].poll.return_value = ticket
        receiver = Mock()
        receiver.arm.side_effect = watches
        def advance(seconds):
            if watches[1].poll.called:
                self.service.pause()
        async def placed(original, evidence, *, on_dialed, on_connected, on_mic_status=None):
            self.assertIs(original, ui)
            self.assertIs(evidence, ticket)
            on_dialed()
            self.assertEqual(self.service.settings()[-1], "ringing")
            on_connected()
            self.assertEqual(self.service.settings()[-1], "connected")
            with call_service.lock(self.service.guard), patch.object(call, "read_pair") as reopen:
                call_service.start(self.service)
                reopen.assert_not_called()
            return 0
        with patch.dict(sys.modules, incoming_watch=SimpleNamespace(ReceiverWatch=receiver)), \
             patch.object(call_service, "restore_windows", return_value=ui), \
             patch.object(call, "read_pair") as active_binding, \
             patch.object(call, "answer_missed_ticket", new=AsyncMock(side_effect=placed)) as dial, \
             patch.object(call_service.time, "monotonic", side_effect=range(1000, 9000, 5)), \
             patch.object(call_service.time, "sleep", side_effect=advance):
            call_service.observe(self.service, revision, saved)
        self.assertEqual(receiver.arm.call_count, 2)
        self.assertFalse(receiver.arm.call_args.kwargs["is_enabled"]())
        active_binding.assert_not_called()
        dial.assert_awaited_once()
        self.assertEqual(self.service.status()["result"], "ended")

    def test_native_dial_ended_before_connecting_is_no_answer(self):
        revision, saved = self.enable()
        watch = Mock()
        watch.poll.return_value = object()
        receiver = Mock()
        receiver.arm.return_value = watch
        async def missed(ui, ticket, *, on_dialed, on_connected, on_mic_status=None):
            on_dialed()
            return 0
        with patch.dict(sys.modules, incoming_watch=SimpleNamespace(ReceiverWatch=receiver)), \
             patch.object(call_service, "restore_windows", return_value=Mock()), \
             patch.object(call, "answer_missed_ticket", new=AsyncMock(side_effect=missed)), \
             patch.object(call_service.time, "sleep", side_effect=lambda _: self.service.pause()):
            call_service.observe(self.service, revision, saved)
        self.assertEqual(self.service.status()["result"], "no_answer")

    def test_genuine_inbound_has_priority_over_the_chat_and_never_dials(self):
        revision, saved = self.enable()
        ticket = object()
        self.ring.poll.return_value = ticket
        ui, receiver = Mock(), Mock()
        async def answer(bound, original, *, on_answered, on_connected, on_mic_status=None):
            self.assertIs(bound, ui)
            self.assertIs(original, ticket)
            self.assertEqual(self.service.settings()[-1], "incoming_answering")
            on_answered()
            self.assertEqual(self.service.settings()[-1], "incoming_answered")
            on_connected()
            self.assertEqual(self.service.settings()[-1], "incoming_connected")
            return 0
        with patch.dict(sys.modules, incoming_watch=SimpleNamespace(ReceiverWatch=receiver)), \
             patch.object(call_service, "restore_windows", return_value=ui), \
             patch.object(call, "answer_ring_ticket", new=AsyncMock(side_effect=answer), create=True), \
             patch.object(call, "answer_missed_ticket", new=AsyncMock()) as dial, \
             patch.object(call_service.time, "sleep", side_effect=lambda _: self.service.pause()):
            call_service.observe(self.service, revision, saved)
        dial.assert_not_awaited()
        receiver.arm.assert_not_called()
        self.assertEqual(self.service.status()["result"], "incoming_ended")

    def test_chat_unavailable_keeps_native_ringing_watch_armed(self):
        revision, saved = self.enable()
        self.ring.poll.side_effect = [None, object()]
        self.ring.take_notice.side_effect = ["ring_unverified", None]
        receiver = Mock()
        receiver.arm.side_effect = UiUnavailable("no verified private chat")
        async def answer(ui, ticket, *, on_answered, on_connected, on_mic_status=None):
            self.assertEqual(self.service.status()["result"], "ring_unverified")
            on_answered()
            return 0  # no verified connected event
        def advance(_):
            if self.ring.poll.call_count >= 2:
                self.service.pause()
        with patch.dict(sys.modules, incoming_watch=SimpleNamespace(ReceiverWatch=receiver)), \
             patch.object(call_service, "restore_windows", return_value=Mock()), \
             patch.object(call, "answer_ring_ticket", new=AsyncMock(side_effect=answer), create=True), \
             patch.object(call, "answer_missed_ticket", new=AsyncMock()) as dial, \
             patch.object(call_service.time, "sleep", side_effect=advance):
            call_service.observe(self.service, revision, saved)
        self.ring_factory.assert_called_once()
        receiver.arm.assert_called_once()
        dial.assert_not_awaited()
        self.assertEqual(self.service.status()["result"], "incoming_unconfirmed")

    def test_changed_pair_never_honors_a_previously_returned_ticket(self):
        revision, saved = self.enable()
        def repoint():
            self.pair.write_text(json.dumps({"account": "123450", "peer": "678911"}), encoding="utf-8")
            return object()
        watch = Mock()
        watch.poll.side_effect = repoint
        receiver = Mock()
        receiver.arm.return_value = watch
        with patch.dict(sys.modules, incoming_watch=SimpleNamespace(ReceiverWatch=receiver)), \
             patch.object(call_service, "restore_windows", return_value=Mock()), \
             patch.object(call, "answer_missed_ticket", new=AsyncMock()) as dial, \
             patch.object(call_service.time, "sleep", side_effect=lambda _: self.service.pause()):
            call_service.observe(self.service, revision, saved)
        dial.assert_not_awaited()

    def test_background_worker_lifetime_in_isolated_windows_profile(self):
        self.enable()
        self.pair.unlink()  # the isolated worker must never access a live QQ window
        with patch.dict(os.environ, LOCALAPPDATA=self.temp):
            try:
                self.service.ensure()
                self.assertTrue(self.service.status()["running"])
                self.service.ensure()
            finally:
                self.service.pause()
                until = time.monotonic() + 9
                while self.service.running() and time.monotonic() < until:
                    time.sleep(.06)
        self.assertFalse(self.service.running())
        self.assertEqual(self.service.status()["state"], "off")


if __name__ == "__main__":
    unittest.main()
