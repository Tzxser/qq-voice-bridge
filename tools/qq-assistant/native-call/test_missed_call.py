"""Synthetic QQ UI trees only; never read or control the desktop."""
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from missed_call import HEADER, INCOMING, OUTGOING, OUTGOING_TIMEOUT, MissedCallWatch, _Chat, open_manager_chat, open_numeric_chat, rows_after, system_card
from qq_ui import UIA_E_ELEMENTNOTAVAILABLE, UiUnavailable


class Element:
    def __init__(self, name="", classes="", kind=0, parent=None):
        self.CurrentName = name
        self.CurrentClassName = classes
        self.CurrentControlType = kind
        self.CurrentNativeWindowHandle = 50
        self.parent = parent
        self.children = []
        if parent is not None:
            parent.children.append(self)

    def descendants(self):
        for child in self.children:
            yield child
            yield from child.descendants()


class Desktop:
    def __init__(self):
        self.a = SimpleNamespace(CompareElements=lambda a, b: a is b,
                                 CreatePropertyCondition=lambda prop, value: value,
                                 RawViewWalker=SimpleNamespace(GetParentElement=lambda node: node.parent))
        self.u = SimpleNamespace(UIA_ControlTypePropertyId=1, UIA_TextControlTypeId=50020, UIA_ImageControlTypeId=50006)
        self.windows = {}

    def by_class(self, root, name):
        return [e for e in root.descendants() if e.CurrentClassName == name]

    def named(self, root, name):
        return [e for e in root.descendants() if e.CurrentName == name]

    def list(self, root, kind):
        return [e for e in root.descendants() if e.CurrentControlType == kind]

    def call_windows(self, binding):
        return self.windows.get(binding, [])

    def call_owner(self, window, binding):
        return window in self.call_windows(binding)


def native_result(outgoing, label, *, ordinary_text=False):
    row = Element(classes="ml-item")
    msg = Element(classes="message", parent=row)
    side = "self" if outgoing else "others"
    align = " message-container--align-right" if outgoing else ""
    container = Element(classes="message-container message-container--"+side+align, parent=msg)
    wrapper = Element(classes="message-content__wrapper", parent=container)
    classes = ("text" if ordinary_text else "msg-content-container container--"+side+
               " av-message__container can-click--"+("self" if outgoing else "other"))
    card = Element(classes=classes, parent=wrapper)
    Element(kind=50006, parent=card)
    Element(name=label, kind=50020, parent=card)
    return row, msg


class MissedCallTests(unittest.TestCase):
    def setUp(self):
        self.d = Desktop()
        self.ui = SimpleNamespace(d=self.d, binding="bot", peer_binding="owner")
        self.sender, self.receiver = Mock(), Mock()
        self.sender.name = "测试小号"
        self.sender.updates.return_value = []
        self.receiver.updates.return_value = []
        self.watch = MissedCallWatch(self.ui, self.receiver, self.sender)

    def outgoing(self, title="语音通话", target="测试小号"):
        w = Element(name=title)
        avatar = Element(classes="avatar-container", parent=w)
        Element(name=target, kind=50020, parent=avatar)
        Element(classes="icon hangup-icon", parent=w)
        Element(name="等待对方接听...", kind=50020, parent=w)
        self.d.windows["owner"] = [w]
        return w

    def test_new_sender_card_required_after_outgoing_voice_window(self):
        self.outgoing()
        self.assertFalse(self.watch.poll())
        self.d.windows["owner"] = []
        self.receiver.updates.return_value = [True]
        self.assertFalse(self.watch.poll())
        self.receiver.updates.return_value = []
        self.sender.updates.return_value = [True]
        self.assertTrue(self.watch.poll())
        self.assertFalse(self.watch.poll())

    def test_unsynchronized_bot_requires_separate_dial_identity_check(self):
        self.receiver.updates.side_effect = UiUnavailable("bot contact changed")
        self.outgoing()
        self.assertFalse(self.watch.poll())
        self.d.windows["owner"] = []
        self.sender.updates.return_value = [True]
        self.assertTrue(self.watch.poll())
        self.sender.updates.return_value = []
        final_check = Mock()
        self.sender.target.return_value = ("owner-main", "配对好友", final_check)
        with self.assertRaises(UiUnavailable):
            self.watch.take_numeric_recheck()
        self.assertIsNone(self.watch.take_target())
        self.assertIs(self.watch.take_numeric_recheck(), final_check)
        with self.assertRaises(UiUnavailable):
            self.watch.take_numeric_recheck()
        with self.assertRaises(UiUnavailable):
            self.watch.take_target()

    def test_missing_wrong_or_changed_voice_window_never_confirms(self):
        for kind in ("absent", "video", "wrong-peer", "changed", "accepted"):
            with self.subTest(kind=kind):
                self.setUp()
                if kind != "absent":
                    w = self.outgoing("视频通话" if kind == "video" else "语音通话",
                                      "另一好友" if kind == "wrong-peer" else "测试小号")
                    if kind in ("changed", "accepted"):
                        self.assertFalse(self.watch.poll())
                        if kind == "changed":
                            self.outgoing()
                        else:
                            Element(name="00:01", kind=50020, parent=w)
                self.receiver.updates.return_value = [True]
                with self.assertRaises(UiUnavailable):
                    self.watch.poll()
                self.assertFalse(self.watch.poll())

    def test_partial_first_frame_is_only_provisional(self):
        w = Element()
        self.d.windows["owner"] = [w]
        self.assertFalse(self.watch.poll())
        self.assertIsNone(self.watch.owner_window)
        full = self.outgoing()
        self.d.windows["owner"] = [w]
        w.CurrentName, w.children = full.CurrentName, full.children
        self.assertFalse(self.watch.poll())
        self.assertIs(self.watch.owner_window, w)

    def test_provisional_window_has_an_expiry(self):
        self.d.windows["owner"] = [Element()]
        when = self.watch.last_poll
        with patch("missed_call.time.monotonic", side_effect=[when, when+3.1]):
            self.assertFalse(self.watch.poll())
            with self.assertRaises(UiUnavailable):
                self.watch.poll()

    def test_timeout_reject_or_second_attempt_cannot_reuse_observed_window(self):
        self.outgoing()
        self.assertFalse(self.watch.poll())
        self.d.windows["owner"] = []
        self.assertFalse(self.watch.poll())
        with patch("missed_call.time.monotonic", return_value=self.watch.finished_at+25):
            with self.assertRaises(UiUnavailable):
                self.watch.poll()

    def test_changed_chat_or_unexplained_result_invalidates_watch(self):
        self.outgoing()
        self.assertFalse(self.watch.poll())
        self.sender.updates.return_value = [False]
        with self.assertRaises(UiUnavailable):
            self.watch.poll()
        self.assertFalse(self.watch.poll())

    def test_history_window_requires_uninterrupted_tail_and_new_id(self):
        prev = ("1","2","3","4")
        self.assertEqual(rows_after(prev, ("2","3","4","5"), set(prev)), ("5",))
        for current in (("2","3"), ("3","2","4","5"), ("2","3","4","1"), ("2","3","4","4")):
            with self.subTest(current=current), self.assertRaises(UiUnavailable):
                rows_after(prev, current, set(prev))

    def test_only_native_result_card_with_fixed_direction_and_wording(self):
        for outgoing, label in ((True, OUTGOING), (True, OUTGOING_TIMEOUT), (False, INCOMING)):
            with self.subTest(label=label):
                row, msg = native_result(outgoing, label)
                self.assertIs(system_card(self.d, row, msg, outgoing), True)
                self.assertIs(system_card(self.d, row, msg, not outgoing), False)
                row, msg = native_result(outgoing, label, ordinary_text=True)
                self.assertIsNone(system_card(self.d, row, msg, outgoing))
        for outcome in ("对方已拒绝", "通话时长 00:12", "对方未接听，点击重拨"):
            row, msg = native_result(True, outcome)
            self.assertIs(system_card(self.d, row, msg, True), False)

    def test_card_in_quoted_message_has_wrong_ancestry(self):
        row, msg = native_result(False, INCOMING)
        msg.CurrentClassName = "quoted-message"
        self.assertIs(system_card(self.d, row, msg, False), False)

    def test_target_profile_requires_its_own_message_button_and_main_header(self):
        self.d.u.UIA_ButtonControlTypeId = 50000
        profile = Element()
        panel = Element(classes="buddy-profile", parent=profile)
        control = Element(name="发消息", kind=50000, classes="q-button q-button--primary q-button--middle", parent=panel)
        main = Element()
        self.d.owned = Mock(return_value=True)
        self.d.invoke = Mock()
        self.d.profile_numbers = Mock(return_value={"222222"})
        self.d.visible_friend_card = Mock(return_value=None)
        self.d.check_main = Mock(return_value=main)
        self.d.user = SimpleNamespace(GetForegroundWindow=lambda: 25)
        header = Element(name="paired", classes=HEADER, kind=50000, parent=main)
        binding = SimpleNamespace(hwnd=25, account="111111")
        peer = SimpleNamespace(account="222222", nickname="paired")
        bound = SimpleNamespace(name="paired",header=header)
        with patch("missed_call._Chat", return_value=bound):
            self.assertIs(open_numeric_chat(self.d, binding, peer, (profile, panel)),bound)
        self.d.invoke.assert_called_once_with(control)
        matched = Mock(key=(binding.account,peer.account))
        matched.matches.side_effect = lambda presented, **kw: presented=="paired-private"
        bound.name = header.CurrentName = "paired-private"
        with patch("missed_call._Chat", return_value=bound):
            self.assertIs(open_numeric_chat(self.d,binding,peer,(profile,panel),enrolled=matched),bound)
            for key, presented in (((binding.account,"777777"),"paired-private"),(matched.key,"普通同名备注")):
                matched.key, bound.name, header.CurrentName = key, presented, presented
                with patch("missed_call.time.monotonic",side_effect=(0,1,5)),patch("missed_call.time.sleep"),self.assertRaises(UiUnavailable):
                    open_numeric_chat(self.d,binding,peer,(profile,panel),enrolled=matched)
        self.d.invoke.reset_mock()
        self.d.profile_numbers.return_value = {"333333"}
        with self.assertRaises(UiUnavailable):
            open_numeric_chat(self.d, binding, peer, (profile, panel))
        self.d.invoke.assert_not_called()

    def test_verified_private_manager_row_opens_only_its_own_profile_menu(self):
        d=Mock()
        bot,peer = SimpleNamespace(account="111111"),SimpleNamespace(account="222222",nickname="peer")
        window,row,menu,item = Mock(),Mock(),Mock(CurrentControlType=50009),Mock(CurrentControlType=50011,
                CurrentClassName="q-context-menu-item q-context-menu-item--normal")
        d.u.UIA_MenuControlTypeId,d.u.UIA_MenuItemControlTypeId=50009,50011
        d.a.CompareElements.side_effect=lambda x,y:x is y
        d.a.RawViewWalker.GetParentElement.return_value=menu
        d.call_windows.return_value=[]
        d._manager_search.return_value.CurrentValue=peer.account
        d._remark_cell.return_value=(object(),"private")
        d.friend_manager.return_value,d.manager_friend.return_value=nullcontext(window),nullcontext(row)
        d.by_class.side_effect=lambda obj,name: [row] if name=="table__row" else ([menu] if row.QueryInterface.return_value.ShowContextMenu.called else [])
        d.named.return_value=[item]
        card=(Mock(),Mock())
        d.visible_friend_card.side_effect=lambda *args: card if d.invoke.called else None
        enrolled=Mock(key=(bot.account,peer.account))
        enrolled.enrolled_name.return_value="private"
        with patch("missed_call.open_numeric_chat",return_value="chat") as opened:
            self.assertEqual(open_manager_chat(d,bot,peer,enrolled),"chat")
            opened.assert_called_once_with(d,bot,peer,card,enrolled=enrolled)
        d.invoke.assert_called_once_with(item)
        d.invoke.reset_mock()
        d._remark_cell.return_value=(object(),"different")
        with self.assertRaises(UiUnavailable):
            open_manager_chat(d,bot,peer,enrolled)
        d.invoke.assert_not_called()

    def test_confirmed_target_consumed_once_and_rechecked(self):
        self.outgoing()
        self.assertFalse(self.watch.poll())
        self.d.windows["owner"] = []
        self.sender.updates.return_value = self.receiver.updates.return_value = [True]
        self.assertTrue(self.watch.poll())
        self.sender.updates.return_value = self.receiver.updates.return_value = []
        self.receiver.name = "本人"
        self.d.check_main = Mock(return_value="paired chat")
        callback = Mock()
        self.receiver.target.return_value = ("paired chat", "本人", callback)
        self.assertEqual(self.watch.take_target(), ("paired chat", "本人", callback))
        with self.assertRaises(UiUnavailable):
            self.watch.take_numeric_recheck()
        with self.assertRaises(UiUnavailable):
            self.watch.take_target()
        self.watch.confirmed_at = self.watch.last_poll
        self.sender.updates.side_effect = UiUnavailable("changed chat")
        with self.assertRaises(UiUnavailable):
            self.watch.take_target()
        self.assertIsNone(self.watch.confirmed_at)

    def test_button_recheck_one_shot_stale_or_same_name_different_chat(self):
        d = self.d
        d.check_main = Mock(return_value=Element())
        self.receiver.d, self.receiver.name = d, "同名好友"
        original = {key: (Element(), Element()) for key in ("1","2","3")}
        self.receiver.snapshot.return_value = original
        self.receiver.ids, self.receiver.seen = tuple(original), set(original)
        peer = Mock()
        now = self.watch.last_poll
        _, _, recheck = _Chat.target(self.receiver, now+8, peer)
        recheck()
        with self.assertRaises(UiUnavailable):
            recheck()
        self.receiver.snapshot.return_value = original
        _, _, recheck = _Chat.target(self.receiver, now+8, peer)
        self.receiver.snapshot.return_value = {"4": (Element(), Element())}
        with self.assertRaises(UiUnavailable):
            recheck()
        with self.assertRaises(UiUnavailable):
            _Chat.target(self.receiver, now+8, peer)
        self.receiver.snapshot.return_value = original
        _, _, recheck = _Chat.target(self.receiver, now+8, peer)
        with patch("missed_call.time.monotonic", return_value=now+9), self.assertRaises(UiUnavailable):
            recheck()

    def delayed_target(self, at_take, at_button):
        self.d.check_main = Mock(return_value=Element())
        receiver = _Chat.__new__(_Chat)
        receiver.d, receiver.binding, receiver.name = self.d, "bot", "配对好友"
        initial = {"1": (Element(),Element()), "2": (Element(),Element()), "3": (Element(),Element())}
        receiver.ids, receiver.seen = tuple(initial), set(initial)
        receiver.snapshot = Mock(return_value=initial)
        self.watch.receiver = receiver
        self.outgoing()
        self.assertFalse(self.watch.poll())
        self.d.windows["owner"] = []
        self.sender.updates.return_value = [True]
        self.assertTrue(self.watch.poll())
        self.sender.updates.return_value = []
        first = dict(initial, **at_take)
        final = dict(first, **at_button)
        receiver.snapshot.side_effect = [initial, first, final]
        return self.watch.take_target()[2]

    def test_one_receiver_missed_card_may_arrive_at_target_or_at_final_button(self):
        for stage in ("target", "button"):
            with self.subTest(stage=stage):
                self.setUp()
                late = {"4": native_result(False, INCOMING)}
                final_check = self.delayed_target(late if stage=="target" else {}, late if stage=="button" else {})
                final_check()
                self.assertTrue(self.watch.got_received)

    def test_receiver_card_budget_shared_across_stages_and_other_calls_still_rejected(self):
        missed = {"4": native_result(False, INCOMING)}
        final_check = self.delayed_target(missed, {"5": native_result(False, INCOMING)})
        with self.assertRaises(UiUnavailable):
            final_check()
        for outgoing, label in ((True,OUTGOING), (False,"通话时长 00:02"), (False,"已拒绝")):
            with self.subTest(outgoing=outgoing, label=label):
                self.setUp()
                final_check = self.delayed_target({}, {"4": native_result(outgoing, label)})
                with self.assertRaises(UiUnavailable):
                    final_check()

    def test_transiently_removed_native_row_is_reclassified_before_advancing_cursor(self):
        class Removed(Exception):
            hresult = UIA_E_ELEMENTNOTAVAILABLE
        old = {"1":(Element(),Element()), "2":(Element(),Element()), "3":(Element(),Element())}
        changed = {**old, "4": native_result(True, OUTGOING)}
        chat = _Chat.__new__(_Chat)
        chat.d, chat.ids, chat.seen = self.d, tuple(old), set(old)
        chat.snapshot = Mock(side_effect=[changed, changed])
        with patch("missed_call.UIA_COM_ERRORS", (Removed,)), patch("missed_call.time.sleep"), \
                patch("missed_call.system_card", side_effect=[Removed(), True]) as classify:
            self.assertEqual(chat.updates(True), [True])
            self.assertEqual(classify.call_count, 2)
        self.assertEqual(chat.ids, tuple(changed))
        for rows in (old, {"x": (Element(),Element())}):
            chat.ids, chat.seen = tuple(old), set(old)
            chat.snapshot.side_effect = [changed, rows]
            with patch("missed_call.UIA_COM_ERRORS", (Removed,)), patch("missed_call.time.sleep"), \
                    patch("missed_call.system_card", side_effect=Removed()), self.assertRaises(UiUnavailable):
                chat.updates(True)
            self.assertEqual((chat.ids, chat.seen), (tuple(old), set(old)))

    def test_persistently_stale_or_other_native_error_never_commits_a_message(self):
        class Unavailable(Exception):
            def __init__(self, hresult):
                self.hresult = hresult
        for code, attempts in ((UIA_E_ELEMENTNOTAVAILABLE,2), (-1,1)):
            chat = _Chat.__new__(_Chat)
            chat.d, chat.ids, chat.seen = self.d, ("1",), {"1"}
            chat.snapshot = Mock(return_value={"1": (Element(),Element()), "2": native_result(True, OUTGOING)})
            with self.subTest(code=code), patch("missed_call.UIA_COM_ERRORS", (Unavailable,)), \
                    patch("missed_call.time.sleep"), patch("missed_call.system_card", side_effect=Unavailable(code)), \
                    self.assertRaises(Unavailable):
                chat.updates(True)
            self.assertEqual(chat.snapshot.call_count, attempts)
            self.assertEqual((chat.ids, chat.seen), (("1",), {"1"}))

if __name__ == "__main__":
    unittest.main()
