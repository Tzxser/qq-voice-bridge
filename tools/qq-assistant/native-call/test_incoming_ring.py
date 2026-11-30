import unittest
from unittest.mock import Mock, patch

from incoming_ring import RingWatch
from qq_ui import Binding, NativePeerCall, UiUnavailable
from test_qq_ui import call_button


class RingTests(unittest.TestCase):
    def setUp(self):
        self.d = Mock()
        self.bot = Binding("123451", 17, 99, 30, "bot")
        self.peer = Binding("654321", 18, 89, 40, "owner")
        self.ui = NativePeerCall(self.d, self.bot, self.peer.account, self.peer)
        self.enabled = Mock(return_value=True)
        self.watch = RingWatch(self.ui, is_enabled=self.enabled)
        self.watch.labels = Mock()
        self.watch.labels.matches.return_value = False
        self.window = Mock(CurrentName="语音来电", CurrentNativeWindowHandle=555, CurrentProcessId=17)
        self.avatar = object()
        self.answer, self.stop = call_button("接听"), call_button("拒绝")
        self.profile_button = Mock(CurrentControlType=50000, CurrentIsEnabled=True, CurrentIsOffscreen=False)
        self.card = Mock(CurrentNativeWindowHandle=660)
        self.panel = object()
        self.numbers = {self.peer.account}
        self.card_numbers = {self.peer.account}
        self.windows, self.cards = [], []
        self.buttons = [self.answer, self.stop]
        self.profile_link = False
        self.d.u.UIA_ButtonControlTypeId = 50000
        self.d.u.UIA_TextControlTypeId = 50020
        self.d.u.UIA_GroupControlTypeId = 50026
        self.d.call_windows.side_effect = lambda _: self.windows
        self.d.a.CompareElements.side_effect = lambda left, right: left is right
        self.d.call_owner.return_value = True
        self.d.user.GetWindow.return_value = self.window.CurrentNativeWindowHandle
        self.d.by_class.side_effect = lambda w, name: (
            [self.avatar] if name=="avatar-container" and w is self.window else
            [self.panel] if name=="buddy-profile" and w is self.card else [])
        self.d.named.side_effect = lambda w, name: ([self.profile_button] if w is self.avatar
            and name=="查看资料" and self.profile_link else [object()] if w is self.avatar and name=="owner" else [])
        self.d.windows_of.side_effect = lambda *args: self.cards
        self.d.profile_numbers.side_effect = lambda x: self.card_numbers if x is self.panel else self.numbers
        self.d.list.side_effect = lambda *args: self.buttons
        self.d.cable_selected.return_value = True
        self.assertIsNone(self.watch.poll())

    def test_same_new_paired_invite_answered_once_without_dialling(self):
        self.windows.append(self.window)
        ticket = self.watch.poll()
        self.assertIs(ticket.ui, self.ui)
        self.d.invoke.assert_not_called()
        self.assertIsNone(self.watch.poll())
        ticket.accept()
        self.d.invoke.assert_called_once_with(self.answer)
        self.assertIs(self.ui._active_element, self.window)
        with self.assertRaises(UiUnavailable):
            ticket.accept()

    def test_existing_swapped_video_and_denied_identity_never_answered(self):
        self.windows = [self.window]
        restarted = RingWatch(self.ui)
        self.assertIsNone(restarted.poll())
        self.assertIsNone(restarted.poll())
        self.numbers = {"777770"}
        self.assertIsNone(self.watch.poll())
        self.assertEqual(self.watch.take_notice(), "ring_unverified")
        self.assertIsNone(self.watch.poll())
        self.assertIsNone(self.watch.take_notice())
        self.numbers={self.peer.account}
        self.window.CurrentName = "视频来电"
        self.assertIsNone(self.watch.poll())
        self.window.CurrentName = "群语音通话"
        self.assertIsNone(self.watch.poll())
        self.window.CurrentName = "语音通话"
        self.windows.append(Mock())
        self.assertIsNone(self.watch.poll())
        self.windows.pop()
        self.assertIsNone(self.watch.poll())
        self.d.invoke.assert_not_called()

    def test_profile_must_be_new_and_owned_by_that_actual_invitation(self):
        self.windows = [self.window]
        self.numbers = set()
        self.profile_link = True
        old = Mock(CurrentNativeWindowHandle=999)
        self.cards = [old]
        self.assertIsNone(self.watch.poll())
        self.d.invoke.assert_called_once_with(self.profile_button)
        self.cards.append(self.card)
        self.d.user.GetWindow.return_value = self.bot.hwnd
        self.assertIsNone(self.watch.poll())
        self.d.user.GetWindow.return_value = self.window.CurrentNativeWindowHandle
        self.card_numbers = {"111110"}
        self.assertIsNone(self.watch.poll())
        self.card_numbers = {self.peer.account}
        ticket = self.watch.poll()
        self.assertIsNotNone(ticket)
        self.d.user.GetWindow.return_value = self.bot.hwnd
        with self.assertRaises(UiUnavailable):
            ticket.accept()
        self.d.invoke.assert_called_once_with(self.profile_button)

    def test_disabled_audio_change_or_replaced_control_cancel_pending_ticket(self):
        for reason in ("revoked","route","identity","window","button","expired"):
            with self.subTest(reason=reason):
                self.windows = []
                self.numbers = {self.peer.account}
                self.enabled.return_value = True
                self.buttons = [self.answer,self.stop]
                self.d.cable_selected.return_value = True
                self.watch.poll()
                self.windows = [self.window]
                ticket = self.watch.poll()
                if reason=="revoked":
                    self.enabled.return_value = False
                elif reason=="route":
                    self.d.cable_selected.return_value = False
                elif reason=="identity":
                    self.numbers = {"555551"}
                elif reason=="window":
                    self.windows = [Mock(CurrentNativeWindowHandle=555)]
                elif reason=="button":
                    self.buttons = [call_button("视频接听"),self.stop]
                else:
                    ticket.deadline = 0
                with self.assertRaises(UiUnavailable):
                    ticket.accept()
                self.d.invoke.assert_not_called()

    def test_identity_continues_only_on_original_call_and_same_participant(self):
        self.windows = [self.window]
        self.watch.poll().accept()
        self.numbers = set()
        self.buttons = [self.stop]
        # No timer yet: the same verified caller is still connecting.
        self.assertTrue(self.ui.inspect().peer_verified)
        self.numbers = {"777770"}
        self.assertFalse(self.ui.inspect().peer_verified)
        self.numbers = set()
        self.avatar = object()
        self.assertFalse(self.ui.inspect().peer_verified)

    def test_closed_settings_rechecked_only_after_original_number_confirmed(self):
        self.windows = [self.window]
        self.numbers = set()
        self.d.cable_selected.return_value = False
        self.assertIsNone(self.watch.poll())
        self.d.cable_selected.assert_not_called()
        self.numbers = {self.peer.account}
        self.assertIsNone(self.watch.poll())
        self.assertEqual(self.watch.take_notice(),"ring_no_cable")
        self.d.cable_selected.assert_called_with(self.bot,open_window=True)
        self.assertIsNone(self.watch.poll())
        self.d.invoke.assert_not_called()

    def test_only_first_native_caller_text_can_prove_private_label(self):
        self.windows = [self.window]
        self.numbers = set()
        label, plain = Mock(CurrentName="private-trial",CurrentClassName="",CurrentControlType=50020), Mock(CurrentName="ordinary",CurrentClassName="",CurrentControlType=50020)
        name = Mock(CurrentClassName="name",CurrentControlType=50026)
        tips = Mock(CurrentClassName="tips",CurrentControlType=50026)
        self.watch.labels.matches.side_effect = lambda name, **kw: name=="private-trial"
        parents={label:tips,plain:name,name:self.avatar,tips:self.avatar}
        self.d.a.RawViewWalker.GetParentElement.side_effect = lambda x: parents[x]
        fields = [plain,label]
        self.d.list.side_effect = lambda w,*args: fields if w is self.avatar else self.buttons
        self.assertIsNone(self.watch.poll())
        self.assertEqual(self.watch.take_notice(),"ring_unverified")
        fields.reverse()
        self.assertIsNone(self.watch.poll())  # first Text is still inside description
        parents[label],parents[plain]=name,tips
        ticket=self.watch.poll()
        self.assertIsNotNone(ticket)
        self.watch.labels.connected.assert_not_called()
        ticket.accept()
        self.d.invoke.assert_called_once_with(self.answer)
        self.watch.labels.connected.assert_not_called()
        ticket.confirm_connected()
        self.watch.labels.connected.assert_called_once_with("private-trial")
