import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import group_call as group
from qq_ui import Binding, UiUnavailable


class Node:
    def __init__(self, parent=None, cls="", label="", kind=50026, automation_id="", hwnd=0):
        self.CurrentName, self.CurrentClassName, self.CurrentControlType = label, cls, kind
        self.CurrentAutomationId, self.CurrentNativeWindowHandle = automation_id, hwnd
        self.CurrentIsEnabled, self.CurrentIsOffscreen = True, False
        self.parent, self.children = parent, []
        if parent:
            parent.children.append(self)

    def descendants(self):
        for child in self.children:
            yield child
            yield from child.descendants()


class GroupCallTests(unittest.TestCase):
    def setUp(self):
        self.group_id = "123456"
        self.bot = Binding("234567", 234, 1234, 45, "bot")
        self.d = d = Mock()
        self.main = Node(hwnd=self.bot.hwnd)
        d.check_main.return_value = self.main
        d.a.CompareElements.side_effect = lambda a, b: a is b
        d.a.RawViewWalker.GetParentElement.side_effect = lambda e: e.parent
        d.a.RawViewWalker.GetFirstChildElement.side_effect = lambda e: next(iter(e.children), None)
        d.by_class.side_effect = lambda w, c: [e for e in w.descendants() if e.CurrentClassName == c]
        d.named.side_effect = lambda w, n: [e for e in w.descendants() if e.CurrentName == n]
        d.u.UIA_AutomationIdPropertyId = "CurrentAutomationId"
        d.u.UIA_ControlTypePropertyId = "CurrentControlType"
        d.a.CreatePropertyCondition.side_effect = lambda k, v: (k, v)
        d.list.side_effect = lambda w, spec: [e for e in w.descendants() if getattr(e, spec[0]) == spec[1]]
        self.popups, self.rooms = [], []
        d.call_owner.return_value = True
        d.cable_selected.return_value = True
        d.call_windows.side_effect = lambda binding: list(self.rooms)
        d.windows.side_effect = lambda: list(self.popups)
        self.aio = Node(self.main, "aio")
        self.header = Node(self.aio, "chat-header panel-header")
        self.title = Node(Node(self.header, "panel-header__title"), "chat-header__contact-name", kind=50000)
        Node(self.title, label="群聊", kind=50020)
        self.bar = Node(self.header, automation_id="id-func-bar-group_application")
        chain = self.aio
        for c in ("group-chat", "chat-msg-area need-inverted-colors", "chat-msg-area__tip--top", "av-call-btns"):
            chain = Node(chain, c)
        self.banner = Node(chain, "q-button q-button--primary q-button--small", "立即加入", 50000)
        self.card = Node(label="资料卡", hwnd=60)
        panel = Node(self.card, "buddy-profile")
        self.number = Node(Node(panel, "buddy-profile__header-uid"), label=self.group_id, kind=50020)
        self.go = Node(panel, "buddy-profile__contact-chat", "发消息", 50000)
        self.room = Node(label="语音通话", hwnd=70)
        self.leave = Node(self.room, "icon hangup-icon", "退出通话", 50000)
        self.timer = Node(Node(self.room, "receiverText"), label="00:03", kind=50020)
        Node(Node(self.room, "user-info"), kind=50020)
        d.click.side_effect = lambda m, target, **kw: self.popups.append(self.card) if target is self.title else None
        d.invoke.side_effect = self.on_invoked
        self.ui = group.NativeGroupCall.from_pair(SimpleNamespace(d=d, binding=self.bot, peer="345678"), self.group_id)
        self.friend = self.enter_patcher(patch.object(group, "_PairedFriend")).return_value
        self.friend.action.side_effect = lambda method, params: ({"group_id": self.group_id}
            if method == "get_group_info" else {"group_id": self.group_id, "user_id": self.bot.account})
        self.enter_patcher(patch.object(group.time, "sleep"))
        self.now = 0
        def advance():
            self.now += .25
            return self.now
        self.enter_patcher(patch.object(group.time, "monotonic", side_effect=advance))

    def enter_patcher(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def on_invoked(self, target):
        if target is self.go:
            self.popups.clear()
        if target is self.banner:
            self.rooms.append(self.room)
        if target is self.leave:
            self.rooms.clear()

    def test_own_numeric_profile_and_native_banner_join_and_leave_once(self):
        self.assertEqual(self.ui.inspect().phase, "idle")
        self.ui.join_verified()
        self.assertEqual(self.ui.inspect(), group.CallState("connected", True, True, 70))
        self.friend.verify_account.assert_called_once()
        self.assertEqual(self.friend.action.call_args.args[1]["user_id"], int(self.bot.account))
        self.ui.hangup_verified()
        self.ui.hangup_verified()
        self.assertEqual([c.args[0] for c in self.d.invoke.call_args_list], [self.go, self.banner, self.leave])
        self.assertEqual(self.ui.inspect().phase, "ended")

    def test_wrong_account_membership_or_wrong_numeric_card(self):
        self.friend.action.return_value = {}
        eligible = self.friend.action.side_effect
        self.friend.action.side_effect = None
        with self.assertRaisesRegex(UiUnavailable, "群的成员"):
            self.ui.join_verified()
        self.friend.action.side_effect = eligible
        self.ui = group.NativeGroupCall.from_pair(SimpleNamespace(d=self.d, binding=self.bot, peer="345678"), self.group_id)
        self.number.CurrentName = "456789"
        Node(self.card, label=self.group_id, kind=50020)
        with self.assertRaisesRegex(UiUnavailable, group.SELECT_GROUP):
            self.ui.join_verified()
        self.d.invoke.assert_not_called()

    def test_disappearing_notification_does_not_abort_profile_lookup(self):
        class Vanished(Exception):
            hresult = group.UIA_E_ELEMENTNOTAVAILABLE
        class Notification:
            @property
            def CurrentName(self):
                raise Vanished()
        self.popups.extend([Notification(), self.card])
        with patch.object(group, "UIA_COM_ERRORS", (Vanished,)):
            self.assertEqual(self.ui._cards(), [self.card])

    def test_an_ordinary_message_or_adjacent_group_banner_is_not_a_room(self):
        self.banner.parent.CurrentClassName = "message-content__wrapper"
        fake_aio = Node(self.main, "aio")
        branch = fake_aio
        for c in ("group-chat", "chat-msg-area", "chat-msg-area__tip--top", "av-call-btns"):
            branch = Node(branch, c)
        Node(branch, "q-button q-button--primary", "立即加入", 50000)
        with self.assertRaisesRegex(UiUnavailable, group.NO_ROOM):
            self.ui.join_verified()
        self.d.invoke.assert_called_once_with(self.go)

    def test_redrawn_timer_label_temporarily_withholds_connection(self):
        self.ui.join_verified()
        class Vanished(Exception):
            hresult = group.UIA_E_ELEMENTNOTAVAILABLE
        def refreshed_parent(element):
            if element is self.timer:
                raise Vanished()
            return element.parent
        walker = self.d.a.RawViewWalker
        with patch.object(group, "UIA_COM_ERRORS", (Vanished,)):
            walker.GetParentElement.side_effect = refreshed_parent
            self.assertEqual(self.ui.inspect().phase, "connecting")
            walker.GetParentElement.side_effect = lambda element: element.parent
            self.assertEqual(self.ui.inspect().phase, "connected")

    def test_existing_call_and_private_incoming_window_cannot_be_adopted(self):
        self.rooms.append(self.room)
        with self.assertRaisesRegex(UiUnavailable, "已有通话"):
            self.ui.join_verified()
        self.ui.hangup_verified()
        self.d.invoke.assert_not_called()
        self.rooms.clear()
        self.ui = group.NativeGroupCall.from_pair(SimpleNamespace(d=self.d, binding=self.bot, peer="345678"), self.group_id)
        Node(self.room, "icon pickup-icon", "接听", 50000)
        with self.assertRaisesRegex(UiUnavailable, group.CHANGED):
            self.ui.join_verified()
        self.ui.hangup_verified()
        self.assertEqual([c.args[0] for c in self.d.invoke.call_args_list], [self.go, self.banner])

    def test_room_identity_route_and_native_timer_required(self):
        self.ui.join_verified()
        self.timer.parent.CurrentClassName = "chat-message"
        self.assertEqual(self.ui.inspect().phase, "connecting")
        self.timer.parent.CurrentClassName = "receiverText"
        self.d.cable_selected.return_value = False
        self.assertFalse(self.ui.inspect().mic_is_cable)
        replacement = Node(label="语音通话", hwnd=self.room.CurrentNativeWindowHandle)
        self.rooms[:] = [replacement]
        self.assertEqual(self.ui.inspect().phase, "ended")
        self.ui.hangup_verified()
        self.assertNotIn(self.leave, [c.args[0] for c in self.d.invoke.call_args_list])

    def test_only_waits_for_original_group_invitation_to_disappear(self):
        invitation = Node(label="语音通话", hwnd=71)
        box = Node(invitation, "receiver-info")
        Node(Node(box, "name"), label="发起人", kind=50020)
        for label in ("邀请您加入“", "群名…", "”的语音通话"):
            Node(box, label=label, kind=50020)
        pickup = Node(invitation, "icon pickup-icon", "接听", 50000)
        self.rooms.append(invitation)
        group.time.sleep.side_effect = lambda seconds: self.rooms.remove(invitation) if invitation in self.rooms else None
        self.ui.join_verified()
        self.assertEqual(self.ui.inspect().phase, "connected")
        self.assertNotIn(pickup, [c.args[0] for c in self.d.invoke.call_args_list])
        self.rooms[:] = [invitation]
        replacement = Node(label="语音通话", hwnd=71)
        group.time.sleep.side_effect = lambda seconds: self.rooms.__setitem__(0, replacement)
        with self.assertRaisesRegex(UiUnavailable, "已有通话"):
            self.ui._wait_for_idle()

    def test_returns_from_numeric_card_before_group_toolbar_is_drawn(self):
        def redraw(button):
            self.on_invoked(button)
            if button is self.go:
                self.bar.CurrentAutomationId = ""
        self.d.invoke.side_effect = redraw
        group.time.sleep.side_effect = lambda _: setattr(self.bar, "CurrentAutomationId", "id-func-bar-group_application")
        self.ui.join_verified()
        self.assertEqual(self.ui.inspect().phase, "connected")

    def test_header_switch_during_profile_open_cannot_click_banner(self):
        def switch_chat(*args, **kwargs):
            self.popups.append(self.card)
            self.title.children[0].CurrentName = "另一群"
        self.d.click.side_effect = switch_chat
        with self.assertRaisesRegex(UiUnavailable, group.CHANGED):
            self.ui.join_verified()
        self.d.invoke.assert_not_called()

    def test_no_cable_no_join_and_no_group_id_coercion(self):
        self.d.cable_selected.return_value = False
        with self.assertRaisesRegex(UiUnavailable, "专用音频线"):
            self.ui.join_verified()
        self.d.invoke.assert_not_called()
        with self.assertRaisesRegex(UiUnavailable, "数字群号"):
            group.NativeGroupCall.from_pair(SimpleNamespace(d=self.d, binding=self.bot, peer="345678"), "群聊")


if __name__ == "__main__":
    unittest.main()
