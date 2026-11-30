import unittest
import ctypes
import json
import os
import sys
import tempfile
import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from qq_ui import (Binding, CABLE_MIC, CallState, NativePeerCall, UiUnavailable, _Desktop,
                   exact_number, may_answer)


def call_button(name, classes=""):
    return SimpleNamespace(CurrentName=name, CurrentClassName=classes, CurrentIsEnabled=True, CurrentIsOffscreen=False)


def legacy_journal(ui, previous, token, method="qq"):
    ui.remark_journal.parent.mkdir(parents=True, exist_ok=True)
    ui.remark_journal.write_text(json.dumps({"account": ui.binding.account, "peer": ui.peer,
                                            "previous": previous, "temporary": token, "method": method}), "utf8")


class CallUiTests(unittest.TestCase):
    def test_mic_row_is_bounded_by_its_title_and_input_volume(self):
        d = object.__new__(_Desktop)
        d.u = SimpleNamespace(UIA_TextControlTypeId=50020, UIA_ButtonControlTypeId=50000)
        d.a = Mock()
        d.settings = Mock(return_value=object())
        mic = SimpleNamespace(CurrentControlType=50020, CurrentName="麦克风")
        title = SimpleNamespace(CurrentClassName="setting-item__title")
        menu = SimpleNamespace(CurrentClassName="q-pulldown-menu small-size")
        boundary = SimpleNamespace(CurrentClassName="setting-item__title")
        volume = SimpleNamespace(CurrentControlType=50020, CurrentName=" 输入音量 ")
        route = "已选中 CABLE Output (VB-Audio Virtual Cable)"
        button = SimpleNamespace(CurrentControlType=50000, CurrentClassName="q-pulldown-menu-button", CurrentName=route)
        d.named = Mock(side_effect=lambda root, name: [mic] if name == "麦克风" else [object()])
        walker = d.a.RawViewWalker
        walker.GetParentElement.return_value = title
        walker.GetNextSiblingElement.side_effect = lambda row: menu if row is title else boundary
        walker.GetFirstChildElement.return_value = volume
        d.by_class = Mock(return_value=[button])
        d.list = Mock(side_effect=AssertionError("recognized rows must not fall back to unrelated selectors"))

        self.assertTrue(d.cable_selected(object()))
        d.by_class.assert_called_once_with(menu, "q-pulldown-menu-button")
        for name, control, count, end in ((route, 50000, 1, "输出音量"), (route, 50000, 2, "输入音量"),
                                           (route, 50020, 1, "输入音量"), ("已选中 其他麦克风", 50000, 1, "输入音量")):
            with self.subTest(name=name, control=control, count=count, end=end):
                button.CurrentName, button.CurrentControlType, volume.CurrentName = name, control, end
                d.by_class.return_value = [button] * count
                self.assertFalse(d.cable_selected(object()))
        d.named.side_effect = lambda root, name: [mic, mic] if name == "麦克风" else [object()]
        self.assertFalse(d.cable_selected(object()))
        d.list.assert_not_called()

    def test_older_mic_layout_checks_microphone_not_speaker(self):
        d = object.__new__(_Desktop)
        d.u, d.a = SimpleNamespace(UIA_TextControlTypeId=50020), Mock()
        d.settings = Mock(return_value=object())
        mic = SimpleNamespace(CurrentControlType=50020, CurrentName="麦克风", CurrentClassName="text")
        speaker_choice = SimpleNamespace(CurrentControlType=50000, CurrentClassName="q-pulldown-menu-button",
                                         CurrentName="已选中 CABLE Output (VB-Audio Virtual Cable)")
        mic_choice = SimpleNamespace(CurrentControlType=50000, CurrentClassName="q-pulldown-menu-button",
                                     CurrentName="已选中 其他麦克风")
        d.named = Mock(return_value=[mic])
        d.a.RawViewWalker.GetParentElement.return_value = SimpleNamespace(CurrentClassName="legacy")
        d.list = Mock(return_value=[speaker_choice, mic, mic_choice])
        self.assertFalse(d.cable_selected(object()))
        mic_choice.CurrentName = speaker_choice.CurrentName
        self.assertTrue(d.cable_selected(object()))

    def test_native_settings_lookup_rechecks_exact_window_title_pid_and_handle(self):
        d = object.__new__(_Desktop)
        d._enum_callback = lambda callback: callback
        d.user, d.a = Mock(), Mock()
        owners = {10: 11, 20: 21, 30: 11, 40: 11, 50: 11, 60: 11}
        def pid_for(hwnd, dest):
            ctypes.cast(dest, ctypes.POINTER(ctypes.c_ulong)).contents.value = owners[hwnd]
        def enumerate_windows(callback, param):
            return all(callback(handle, param) for handle in owners)
        d.user.GetWindowThreadProcessId.side_effect = pid_for
        d.user.EnumWindows.side_effect = enumerate_windows
        def element(h):
            return SimpleNamespace(CurrentName="QQ" if h==30 else "设置", CurrentProcessId=21 if h==40 else owners[h],
                                   CurrentNativeWindowHandle=99 if h==50 else h)
        d.a.ElementFromHandle.side_effect = element
        found = d._native_settings_windows(11)
        self.assertEqual([w.CurrentNativeWindowHandle for w in found], [10, 60])
        self.assertEqual([c.args[0] for c in d.a.ElementFromHandle.call_args_list], [10, 30, 40, 50, 60])

    def test_number_not_nickname_or_partial_number(self):
        self.assertTrue(exact_number("QQ号：12345678", "12345678"))
        self.assertFalse(exact_number("肥鱼", "12345678"))
        self.assertFalse(exact_number("QQ号：123456789", "12345678"))
        self.assertFalse(exact_number("QQ号：12345678，另一个是87654321", "12345678"))

    def test_only_verified_ringing_call_on_cable_can_be_answered(self):
        self.assertTrue(may_answer(CallState("ringing", True, True, 123)))
        for state in (CallState("connected", True, True, 123),
                      CallState("ringing", False, True, 123), CallState("ringing", True, False, 123),
                      CallState("unknown", True, True, 123), CallState("ringing", True, True, 0)):
            self.assertFalse(may_answer(state))
        self.assertTrue(CABLE_MIC.fullmatch("CABLE Output (VB-Audio Virtual Cable)"))
        self.assertFalse(CABLE_MIC.fullmatch("CABLE Input (VB-Audio Virtual Cable)"))
        self.assertFalse(CABLE_MIC.fullmatch("麦克风 (ToDesk Virtual Audio)"))

    def test_unverified_or_ambiguous_call_never_clicks(self):
        for state in (CallState("unknown"), CallState("ringing", False, False, 700)):
            d = Mock()
            c = NativePeerCall(d, Binding("12345678", 1, 123, 42, "测试"), "87654321")
            with patch.object(c, "inspect", return_value=state):
                with self.assertRaises(UiUnavailable):
                    c.accept_verified()
                with self.assertRaises(UiUnavailable):
                    c.hangup_verified()
            d.click.assert_not_called()

    def test_changed_window_rejected_before_answer(self):
        d = Mock()
        c = NativePeerCall(d, Binding("12345678", 1, 123, 42, "测试"), "87654321")
        other = Mock(CurrentNativeWindowHandle=710)
        with patch.object(c, "inspect", return_value=CallState("ringing", True, True, 700)), \
             patch.object(c, "_call_windows", return_value=[other]):
            with self.assertRaises(UiUnavailable):
                c.accept_verified()
        d.invoke.assert_not_called()

    def test_only_native_account_field_in_the_caller_panel_can_verify_an_invite(self):
        d = Mock()
        w = Mock(CurrentNativeWindowHandle=510, CurrentName="语音通话", CurrentProcessId=1)
        avatar = object()
        peer = Binding("87654321", 2, 456, 43, "好友")
        ui = NativePeerCall(d, Binding("12345678", 1, 123, 42, "肥鱼"), peer.account, peer)
        d.by_class.side_effect = lambda _, name: [avatar] if name == "avatar-container" else []
        d.list.return_value = [call_button("接听"), call_button("拒绝")]
        d.named.return_value = []
        d.cable_selected.return_value = True
        d.profile_numbers.return_value = {peer.account}
        self.assertFalse(may_answer(ui._call_state(w)))
        ui._incoming_expires = time.monotonic() + 20
        self.assertTrue(may_answer(ui._call_state(w)))
        d.profile_numbers.assert_called_with(avatar)
        for numbers in (set(), {"55555000"}, {peer.account, "55555000"}):
            d.profile_numbers.return_value = numbers
            self.assertFalse(may_answer(ui._call_state(w)))

    def test_numeric_nickname_outside_qq_identity_field_is_ignored(self):
        d = Mock()
        node = Mock(CurrentName="87654321")
        d.list.return_value = [node]
        parent = d.a.RawViewWalker.GetParentElement.return_value
        parent.CurrentClassName = "nickname"
        self.assertEqual(_Desktop.profile_numbers(d, object()), set())
        parent.CurrentClassName = "buddy-profile__header-uid"
        self.assertEqual(_Desktop.profile_numbers(d, object()), {"87654321"})

    def test_child_process_popup_with_semantic_controls_and_verified_caller(self):
        d = Mock()
        peer = Binding("87654321", 20, 71, 540, "主号")
        bot = Binding("12345678", 10, 70, 510, "肥鱼")
        ui = NativePeerCall(d, bot, peer.account, peer)
        incoming = Mock(CurrentNativeWindowHandle=610, CurrentName="QQ 通话邀请", CurrentProcessId=11)
        avatar = object()
        d.profile_numbers.side_effect = lambda node: {peer.account} if node is avatar else set()
        ui._incoming_expires = time.monotonic() + 60
        d.call_owner.side_effect = lambda w, b: w is incoming and b == bot
        d.call_windows.return_value = [incoming]
        d.u.UIA_TextControlTypeId = 50020
        d.by_class.side_effect = lambda w, key: [avatar] if key == "avatar-container" else []
        def named(element, name):
            if element is incoming and name == "邀请你进行语音通话":
                return [Mock(CurrentControlType=50020)]
            return []
        d.named.side_effect = named
        d.cable_selected.return_value = True
        accept, stop = call_button("接起"), call_button("拒接")
        d.list.return_value = [accept, stop]

        self.assertTrue(may_answer(ui.inspect()))
        for controls, title in (([accept, call_button("视频接听"), stop], "QQ 通话邀请"),
                                ([accept, stop], "视频通话邀请"), ([accept, stop], "群语音通话"),
                                ([accept, call_button("语音接听"), stop], "语音来电")):
            with self.subTest(title=title, controls=len(controls)):
                d.list.return_value = controls
                incoming.CurrentName = title
                with self.assertRaises(UiUnavailable):
                    ui.accept_verified()
        d.invoke.assert_not_called()
        d.list.return_value = [accept, stop]
        incoming.CurrentName = "QQ 通话邀请"
        d.named.side_effect = lambda w, label: ([object()] if w is incoming and label == "邀请你加入群语音"
                                                else named(w, label))
        self.assertFalse(may_answer(ui.inspect()))
        d.named.side_effect = named
        accept.CurrentIsOffscreen = True
        self.assertFalse(may_answer(ui.inspect()))
        accept.CurrentIsOffscreen = False
        d.cable_selected.return_value = False
        self.assertFalse(may_answer(ui.inspect()))
        d.cable_selected.return_value = True
        ui.accept_verified()
        d.invoke.assert_called_once_with(accept)

    def test_window_discovery_filters_unrelated_accounts_popups_and_main_chat(self):
        d = Mock()
        bot = Binding("12345678", 10, 70, 510, "肥鱼")
        def window(handle, pid, title):
            return Mock(CurrentNativeWindowHandle=handle, CurrentName=title, CurrentProcessId=pid)
        main = window(510, 10, "QQ")
        child = window(630, 12, "QQ 语音来电")
        unnamed = window(631, 12, "")
        other_account = window(780, 18, "语音通话")
        ordinary = window(632, 12, "QQ")
        d.windows.return_value = [main, child, unnamed, other_account, ordinary]
        d.call_owner.side_effect = lambda w, _: w.CurrentProcessId in (10, 12)
        d.by_class.side_effect = lambda w, label: [object()] if w is unnamed else []
        d.named.return_value = []
        self.assertEqual(_Desktop._find_call_windows(d, d.windows(), bot), [child, unnamed])
        inspected = [args[0] for args, _ in d.by_class.call_args_list + d.named.call_args_list]
        self.assertNotIn(main, inspected)
        self.assertNotIn(other_account, inspected)

    def test_native_call_windows_include_all_live_windows_and_recheck_owner_and_controls(self):
        bot = Binding("12345678", 10, 70, 500, "肥鱼")
        d = object.__new__(_Desktop)
        d.ps, d.user, d.a = Mock(), Mock(), Mock()
        d.ps.Error = OSError
        root = d.ps.Process.return_value
        root.create_time.return_value = bot.born
        root.children.return_value = [SimpleNamespace(pid=12), SimpleNamespace(pid=13)]
        windows = {
            500: (10, "QQ"), 510: (10, "语音通话"), 520: (12, ""), 530: (13, "语音电话"),
            540: (12, "QQ"), 550: (20, "语音通话"), 560: (12, "QQ"),
        }
        def element(handle):
            pid, title = windows[handle]
            return SimpleNamespace(CurrentNativeWindowHandle=handle, CurrentProcessId=pid, CurrentName=title)
        d._top_level_handles = lambda: [(h, pid) for h, (pid, _) in windows.items()]
        d.a.ElementFromHandle.side_effect = element
        d.user.GetPropW.return_value = 0
        d.user.IsWindowVisible.return_value = True
        d.user.IsIconic.side_effect = lambda h: h == 510
        d._is_desktop_surface = Mock(return_value=True)
        d.call_owner = Mock(side_effect=lambda w, _: w.CurrentProcessId != 13)
        d.by_class = Mock(return_value=[])
        d.named = Mock(side_effect=lambda w, label: [1] if w.CurrentNativeWindowHandle == 520 and label == "语音邀请" else [])
        d.windows = Mock(side_effect=AssertionError("no fallback expected"))

        self.assertEqual([w.CurrentNativeWindowHandle for w in d.call_windows(bot)], [510, 520])
        self.assertEqual([c.args[0] for c in d.a.ElementFromHandle.call_args_list], [510, 520, 530, 540, 560])
        self.assertIn(530, [c.args[0].CurrentNativeWindowHandle for c in d.call_owner.call_args_list])
        del windows[510]
        windows[570] = (12, "新来电")
        self.assertEqual([w.CurrentNativeWindowHandle for w in d.call_windows(bot)], [520, 570])
        root.create_time.return_value += 1
        with self.assertRaises(UiUnavailable):
            d.call_windows(bot)

    def test_native_call_discovery_falls_back_for_ambiguous_or_hidden_windows(self):
        bot = Binding("12345678", 10, 70, 500, "肥鱼")
        d = object.__new__(_Desktop)
        d.ps, d.user, d.a = Mock(), Mock(), Mock()
        d.ps.Error = OSError
        root = d.ps.Process.return_value
        root.create_time.return_value = bot.born
        root.children.return_value = []
        room = SimpleNamespace(CurrentNativeWindowHandle=510, CurrentProcessId=10, CurrentName="语音通话")
        d.windows = Mock(return_value=[room])
        d.call_owner = Mock(return_value=True)
        def hidden_call(_, buf, __):
            buf.value = "语音通话"
            return len(buf.value)
        d.user.GetWindowTextW.side_effect = hidden_call
        for mode in ("enum_failed", "missing_main", "override", "hidden_title", "pid_changed", "hwnd_changed", "reparented"):
            with self.subTest(mode=mode):
                rows = [] if mode == "missing_main" else [(500, 10), (510, 10)]
                d._top_level_handles = Mock(return_value=None if mode == "enum_failed" else rows)
                d.user.GetPropW.return_value = 1 if mode == "override" else 0
                d.user.IsWindowVisible.return_value = mode != "hidden_title"
                d.user.IsIconic.return_value = False
                d.a.ElementFromHandle.return_value = SimpleNamespace(
                    CurrentProcessId=11 if mode == "pid_changed" else 10, CurrentName="来电",
                    CurrentNativeWindowHandle=511 if mode == "hwnd_changed" else 510)
                d._is_desktop_surface = Mock(return_value=False)
                d.windows.reset_mock()
                self.assertEqual(d.call_windows(bot), [room])
                d.windows.assert_called_once_with()

    def test_native_call_surfaces_verify_nonempty_rect_cloaking_and_direct_parent(self):
        from ctypes import wintypes
        d = object.__new__(_Desktop)
        d.a, d.user, d.dwm = Mock(), Mock(), Mock()
        w = SimpleNamespace(CurrentNativeWindowHandle=510)
        for mode in ("visible", "hidden", "empty", "cloaked", "unavailable", "nested"):
            with self.subTest(mode=mode):
                def rect(_, out):
                    target = ctypes.cast(out, ctypes.POINTER(wintypes.RECT)).contents
                    target.right, target.bottom = (0 if mode == "empty" else 300), 200
                    return True
                def cloak(_, attribute, out, size):
                    ctypes.cast(out, ctypes.POINTER(wintypes.DWORD)).contents.value = int(mode == "cloaked")
                    return -1 if mode == "unavailable" else 0
                d.user.IsWindowVisible.return_value = mode != "hidden"
                d.user.GetWindowRect.side_effect = rect
                d.dwm.DwmGetWindowAttribute.side_effect = cloak
                d.a.CompareElements.return_value = mode != "nested"
                self.assertEqual(d._is_desktop_surface(w), mode == "visible")

    def test_recovery_uses_numeric_friend_and_preserves_later_edits(self):
        for current, should_restore in (("LF" + "a" * 24, True), ("用户改的备注", False), ("", False)):
            with self.subTest(current=current), tempfile.TemporaryDirectory() as directory, \
                 patch.dict(os.environ, LOCALAPPDATA=directory):
                d = Mock()
                note = Mock()
                note.read.side_effect = [current, ""] if should_restore else [current]
                d.native_note.side_effect = [current, ""] if should_restore else [current]
                d.change_friend_remark_in_qq.return_value = True
                peer = Binding("87654321", 2, 456, 43, "主号")
                ui = NativePeerCall(d, Binding("12345678", 1, 123, 42, "肥鱼"), peer.account, peer)
                token = "LF" + "a" * 24
                legacy_journal(ui, "", token)
                with patch.dict(sys.modules, friend_note=note):
                    ui.recover_incoming()
                self.assertEqual(ui.remark_journal.exists(), not should_restore)
                if should_restore:
                    d.change_friend_remark_in_qq.assert_called_once_with(ui.binding, peer, token, "")
                else:
                    d.change_friend_remark_in_qq.assert_not_called()

    def test_other_accounts_journal_is_never_applied(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, LOCALAPPDATA=directory):
            peer = Binding("87654321", 2, 456, 43, "主号")
            ui = NativePeerCall(Mock(), Binding("12345678", 1, 123, 42, "肥鱼"), peer.account, peer)
            legacy_journal(ui, "原备注", "LF" + "a" * 24)
            record = json.loads(ui.remark_journal.read_text("utf8"))
            record["peer"] = "77889900"
            ui.remark_journal.write_text(json.dumps(record), "utf8")
            with self.assertRaises(UiUnavailable):
                ui.recover_incoming()
            self.assertTrue(ui.remark_journal.exists())

    def test_delayed_legacy_write_is_kept_and_recovery_is_issued_at_most_once(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, LOCALAPPDATA=directory):
            d = Mock()
            peer = Binding("87654321", 2, 456, 43, "主号")
            ui = NativePeerCall(d, Binding("12345678", 1, 123, 42, "肥鱼"), peer.account, peer)
            token, original = "LF" + "x" * 16, "原备注"
            legacy_journal(ui, original, token)
            with patch.object(ui, "_confirmed_note", side_effect=[original, token, token, token, original]):
                self.assertFalse(ui.recover_incoming())
                d.change_friend_remark_in_qq.assert_not_called()
                self.assertFalse(ui.recover_incoming())
                self.assertEqual(json.loads(ui.remark_journal.read_text())["phase"], "restoring")
                self.assertFalse(ui.recover_incoming())
                self.assertTrue(ui.recover_incoming())
            d.change_friend_remark_in_qq.assert_called_once_with(ui.binding, peer, token, original)
            self.assertFalse(ui.remark_journal.exists())

    def test_manager_distinguishes_actual_empty_from_explicit_nickname(self):
        d = Mock()
        cell = Mock(CurrentName="")
        d.by_class.return_value = [cell]
        for values, expected in (([], ""), ([Mock(CurrentName="主号")], "主号")):
            d.list.return_value = values
            self.assertEqual(_Desktop._remark_cell(d, Mock()), (cell, expected))

    def test_manager_search_requires_numeric_unique_result_and_restores_filter(self):
        d = Mock()
        peer = Binding("87654321", 2, 2, 90, "主号")
        window = Mock(CurrentName="好友管理器", CurrentNativeWindowHandle=35)
        class Search:
            CurrentValue = "原搜索"
            def SetValue(self, new):
                self.CurrentValue = new
        search = Search()
        matched = object()
        d._manager_search.return_value = search
        d.by_class.side_effect = lambda w, key: [matched] if search.CurrentValue == peer.account else []
        d.named.side_effect = lambda row, label: [object()] if row is matched and label == peer.nickname else []
        d.profile_numbers.return_value = set()
        d._all_friends.return_value = True
        with _Desktop.manager_friend(d, window, object(), peer) as row:
            self.assertIs(row, matched)
            self.assertEqual(search.CurrentValue, peer.account)
        self.assertEqual(search.CurrentValue, "原搜索")
        d._manager_result_scope.return_value = False
        with self.assertRaises(UiUnavailable), _Desktop.manager_friend(d, window, object(), peer):
            self.fail("a partial group result cannot identify the friend")

    def test_manager_result_must_not_still_be_filtered_to_another_group(self):
        d = Mock()
        peer = Binding("87654321", 2, 2, 90, "主号")
        window, row = Mock(), Mock()
        d.profile_numbers.return_value = set()
        d._all_friends.return_value = False
        d._selected_categories.return_value = []
        self.assertTrue(_Desktop._manager_result_scope(d, window, row, peer))
        d._selected_categories.return_value = [Mock()]
        self.assertFalse(_Desktop._manager_result_scope(d, window, row, peer))
        d.profile_numbers.return_value = {"12345678"}
        self.assertFalse(_Desktop._manager_result_scope(d, window, row, peer))

    def test_manager_edit_checks_exact_selected_row_before_any_write(self):
        d = Mock()
        window, row = Mock(), Mock()
        d.friend_manager.return_value = nullcontext(window)
        d.manager_friend.return_value = nullcontext(row)
        d._remark_cell.return_value = (object(), "other edit")
        peer = Binding("87654321", 2, 2, 90, "主号")
        with patch("friend_note.read", return_value=""):
            self.assertFalse(_Desktop.change_friend_remark_in_qq(d, Mock(), peer, "", "LF" + "a" * 24))
        d.invoke.assert_not_called()
        d.user.keybd_event.assert_not_called()

    def test_manager_submits_only_to_the_still_focused_numeric_friend(self):
        peer = Binding("87654321", 2, 2, 90, "主号")
        for focus_changes in (False, True):
            with self.subTest(focus_changes=focus_changes):
                d = Mock()
                window, row, field, cell = Mock(CurrentNativeWindowHandle=31), Mock(), Mock(), Mock()
                d.friend_manager.return_value = nullcontext(window)
                d.manager_friend.return_value = nullcontext(row)
                d._manager_search.return_value.CurrentValue = peer.account
                d._remark_cell.side_effect = [(cell, ""), (cell, "新备注")]
                d.by_class.side_effect = lambda root, name: {"table__row": [row], "q-input__inner": [field],
                                                              "remark-col__text text-ellipsis": [cell]}[name]
                d.a.RawViewWalker.GetParentElement.return_value.CurrentClassName = "q-input remark-col__input"
                d.a.CompareElements.side_effect = lambda a, b: a is b
                d.a.GetFocusedElement.side_effect = [field, Mock() if focus_changes else field]
                d.user.GetForegroundWindow.return_value = 31
                value = field.GetCurrentPattern.return_value.QueryInterface.return_value
                value.CurrentValue = ""
                value.SetValue.side_effect = lambda new: setattr(value, "CurrentValue", new)
                with patch("friend_note.read", side_effect=["", "新备注"]):
                    if focus_changes:
                        with self.assertRaises(UiUnavailable):
                            _Desktop.change_friend_remark_in_qq(d, Mock(), peer, "", "新备注")
                        d.user.keybd_event.assert_not_called()
                    else:
                        self.assertTrue(_Desktop.change_friend_remark_in_qq(d, Mock(), peer, "", "新备注"))
                        self.assertEqual([c.args for c in d.user.keybd_event.call_args_list],
                                         [(13, 0, 0, 0), (13, 0, 2, 0)])

    def test_new_incoming_watch_never_edits_a_friend_or_creates_a_journal(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, LOCALAPPDATA=directory):
            peer = Binding("87654321", 2, 456, 43, "主号")
            d = Mock()
            ui = NativePeerCall(d, Binding("12345678", 1, 123, 42, "肥鱼"), peer.account, peer)
            d.call_windows.return_value = []
            with patch("friend_note.read") as read, patch("friend_note.set_if_equal") as write:
                ui.prepare_incoming()
                self.assertGreater(ui._incoming_expires, time.monotonic())
                ui.finish_incoming()
                read.assert_not_called()
                write.assert_not_called()
            d.native_note.assert_not_called()
            d.change_friend_remark_in_qq.assert_not_called()
            self.assertFalse(ui.remark_journal.exists())

    def test_old_onebot_journal_with_nonempty_original_restores_via_its_own_channel(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, LOCALAPPDATA=directory):
            peer = Binding("87654321", 2, 456, 43, "主号")
            binding = Binding("12345678", 1, 123, 42, "肥鱼")
            d = Mock()
            d.call_windows.return_value = []
            d.windows_of.return_value = []
            ui = NativePeerCall(d, binding, peer.account, peer)
            current = "LF" + "e" * 24
            legacy_journal(ui, peer.nickname, current, "onebot")
            d.native_note.side_effect = lambda *args: current
            def cas(account, other, before, after):
                nonlocal current
                self.assertEqual((account, other, current), (binding.account, peer.account, before))
                current = after
                return True
            with patch("friend_note.read", side_effect=lambda *args: current), patch("friend_note.set_if_equal", side_effect=cas) as write:
                self.assertEqual(json.loads(ui.remark_journal.read_text())["method"], "onebot")
                restarted = NativePeerCall(d, binding, peer.account, peer)
                restarted.recover_incoming()
                self.assertEqual(write.call_count, 1)
            self.assertEqual(current, peer.nickname)
            self.assertFalse(ui.remark_journal.exists())
            d.change_friend_remark_in_qq.assert_not_called()

    def test_does_not_hangup_unowned_connected_call(self):
        d = Mock()
        c = NativePeerCall(d, Binding("12345678", 1, 123, 42, "测试"), "87654321")
        c._active_hwnd = 700
        with patch.object(c, "inspect", return_value=CallState("connected", True, True, 800)):
            with self.assertRaises(UiUnavailable):
                c.hangup_verified()
        d.click.assert_not_called()

    def test_cannot_dial_an_unverified_profile_or_physical_microphone(self):
        for mic, profile in ((False, {"87654321"}), (True, {"99999999"})):
            d = Mock()
            self_account = Binding("12345678", 81, 1, 123, "肥鱼")
            peer = Binding("87654321", 82, 1, 456, "主号")
            c = NativePeerCall(d, self_account, peer.account, peer)
            d.call_windows.return_value = []
            d.own_card.return_value = self_account
            d.open_peer_card.return_value = (Mock(), Mock())
            d.cable_selected.return_value = mic
            d.profile_numbers.return_value = profile
            d.named.return_value = [Mock()]
            with patch("missed_call.verified_bot_target", return_value=None), self.assertRaises(UiUnavailable):
                c.dial_verified()
            d.invoke.assert_not_called()

    def test_disappearance_clears_previous_call_identity(self):
        c = NativePeerCall(Mock(), Binding("12345678", 1, 123, 42, "肥鱼"), "87654321")
        c._active_hwnd = 700
        c._active_element = object()
        with patch.object(c, "_call_windows", return_value=[]):
            self.assertEqual(c.inspect(), CallState("ended"))
            self.assertIsNone(c._active_element)
            self.assertEqual(c._active_hwnd, 0)

    def test_connected_timer_repaint_must_be_reread_on_the_original_qq_window(self):
        class StaleTimer(Exception):
            hresult = -2147220991
        class ReplacedText:
            @property
            def CurrentName(self):
                raise StaleTimer()
        peer = Binding("87654321", 2, 2, 90, "主号")
        w = Mock(CurrentNativeWindowHandle=27, CurrentName="语音通话")
        avatar = object()
        for scenario in ("tick", "changed", "gone", "persistent", "wrong caller", "lost cable"):
            with self.subTest(scenario=scenario):
                d = Mock()
                ui = NativePeerCall(d, Binding("12345678", 1, 1, 80, "肥鱼"), peer.account, peer)
                ui._active_hwnd, ui._active_element, ui._active_label = 27, w, peer.nickname
                d.a.CompareElements.side_effect = lambda a, b: a is b
                d.named.side_effect = lambda obj, name: [object()] if obj is avatar and scenario != "wrong caller" else []
                d.by_class.return_value = [avatar]
                d.cable_selected.return_value = scenario != "lost cable"
                d.list.side_effect = [[ReplacedText()]] * 3 if scenario == "persistent" else [[ReplacedText()], [Mock(CurrentName="00:02")]]
                subsequent = [] if scenario == "gone" else ([Mock(CurrentNativeWindowHandle=27)] if scenario == "changed" else [w])
                with patch("qq_ui.UIA_COM_ERRORS", (StaleTimer,)), patch("qq_ui.time.sleep"), \
                     patch.object(ui, "_call_windows", return_value=subsequent), \
                     patch.object(ui, "_call_buttons", return_value=([], [object()], False)):
                    state = ui._call_state(w)
                self.assertEqual(state.phase == "connected" and state.peer_verified and state.mic_is_cable, scenario == "tick")
                if scenario == "tick":
                    self.assertEqual(d.call_owner.call_count, 2)
                if scenario == "persistent":
                    self.assertEqual(d.list.call_count, 3)
                d.invoke.assert_not_called()

    def test_missed_call_uses_verified_chat_toolbar_and_actual_display_name_once(self):
        d = Mock()
        bot = Binding("12345678", 1, 1, 80, "肥鱼")
        peer = Binding("87654321", 2, 2, 90, "主号")
        ui = NativePeerCall(d, bot, peer.account, peer)
        main = Mock(CurrentNativeWindowHandle=80)
        watch = Mock(ui=ui)
        recheck = Mock()
        watch.take_target.side_effect = [(main, "主号备注", recheck), UiUnavailable("already consumed")]
        d.cable_selected.return_value = True
        d.call_windows.return_value = []
        header = Mock(CurrentName="主号备注")
        d.by_class.return_value = [header]
        d.u.UIA_ButtonControlTypeId = 50000
        button = call_button("语音通话", "icon-item")
        button.CurrentControlType = 50000
        d.named.return_value = [button, Mock(CurrentClassName="message")]
        d.a.RawViewWalker.GetParentElement.return_value.CurrentClassName = "bar-icon normal enable"
        operations = []
        d.cable_selected.side_effect = lambda *args, **kwargs: operations.append("cable") or True
        recheck.side_effect = lambda: operations.append("original chat")
        d.invoke.side_effect = lambda item: operations.append("invoke")
        with patch.object(ui, "_lock_outgoing") as lock:
            ui.dial_from_missed(watch)
            self.assertEqual(operations[-3:], ["cable", "original chat", "invoke"])
            with self.assertRaises(UiUnavailable):
                ui.dial_from_missed(watch)
        lock.assert_called_once_with("主号备注")
        d.invoke.assert_called_once_with(button)
        d.open_peer_card.assert_not_called()
        d.invoke.reset_mock()
        changed = Mock(side_effect=UiUnavailable("切到了另一个同名好友"))
        with self.assertRaises(UiUnavailable):
            ui._dial_chat_header(main, "主号备注", changed)
        d.invoke.assert_not_called()

    def test_missed_call_rejects_changed_target_before_invoking(self):
        d = Mock()
        ui = NativePeerCall(d, Binding("12345678", 1, 1, 80, "肥鱼"), "87654321",
                            Binding("87654321", 2, 2, 90, "主号"))
        watch = Mock(ui=ui)
        watch.take_target.return_value = (Mock(CurrentNativeWindowHandle=80), "朋友", Mock())
        d.cable_selected.return_value = True
        d.call_windows.return_value = []
        d.by_class.return_value = [Mock(CurrentName="另一个人")]
        with self.assertRaises(UiUnavailable):
            ui.dial_from_missed(watch)
        d.invoke.assert_not_called()

    def test_authorized_dial_can_reuse_the_exact_paired_chat_without_opening_profile(self):
        bot = Binding("12345678", 1, 1, 80, "肥鱼")
        peer = Binding("87654321", 2, 2, 90, "主号")
        d = Mock()
        ui = NativePeerCall(d, bot, peer.account, peer)
        d.call_windows.return_value = []
        target = Mock(), "显示名", Mock()
        with patch("missed_call.verified_bot_target", return_value=target), patch.object(ui, "_dial_chat_header") as dial:
            ui.dial_verified()
        dial.assert_called_once_with(*target)
        d.own_card.assert_not_called()

    def test_outgoing_window_must_name_the_peer_inside_its_participant(self):
        d = Mock()
        bot, peer = Binding("12345678", 1, 1, 80, "肥鱼"), Binding("87654321", 2, 2, 90, "主号")
        ui = NativePeerCall(d, bot, peer.account, peer)
        w, avatar = Mock(CurrentNativeWindowHandle=27), object()
        d.by_class.return_value = [avatar]
        with patch.object(ui, "_call_windows", return_value=[w]), \
             patch.object(ui, "_call_state", return_value=CallState("dialing", False, True, 27)):
            d.named.side_effect = lambda node, name: [object()] if node is w else []
            with patch("qq_ui.time.monotonic", side_effect=[1, 1, 27]), patch("qq_ui.time.sleep"), self.assertRaises(UiUnavailable):
                ui._lock_outgoing("实际显示名")
            self.assertEqual(ui._active_hwnd, 0)
            d.named.side_effect = lambda node, name: [object()] if node is avatar and name == "实际显示名" else []
            ui._lock_outgoing("实际显示名")
            self.assertEqual(ui._active_hwnd, 27)
            self.assertEqual(ui._active_label, "实际显示名")

    def test_outgoing_lock_waits_for_delayed_qq_controls_on_one_window(self):
        d = Mock()
        peer = Binding("87654321", 2, 2, 90, "主号")
        ui = NativePeerCall(d, Binding("12345678", 1, 1, 80, "肥鱼"), peer.account, peer)
        w = Mock(CurrentNativeWindowHandle=27)
        avatar = object()
        clock = [0]
        def advance(seconds):
            clock[0] += 3
        d.a.CompareElements.side_effect = lambda a, b: a is b
        d.by_class.return_value = [avatar]
        d.named.return_value = [object()]
        with patch("qq_ui.time.monotonic", side_effect=lambda: clock[0]), patch("qq_ui.time.sleep", side_effect=advance), \
             patch.object(ui, "_call_windows", side_effect=lambda: [] if clock[0] < 9 else [w]), \
             patch.object(ui, "_call_state", side_effect=lambda _: CallState("unknown" if clock[0] < 21 else "dialing", False, True, 27)):
            ui._lock_outgoing("主号")
        self.assertEqual(clock[0], 21)
        self.assertIs(ui._active_element, w)

    def test_outgoing_lock_cannot_switch_candidates_or_adopt_connected_or_incoming_call(self):
        peer = Binding("87654321", 2, 2, 90, "主号")
        w = Mock(CurrentNativeWindowHandle=27)
        for later, phase in (([], "unknown"), ([Mock(CurrentNativeWindowHandle=27)], "unknown"),
                             ([w], "ringing"), ([w], "connected")):
            with self.subTest(phase=phase, later=later):
                d = Mock()
                ui = NativePeerCall(d, Binding("12345678", 1, 1, 80, "肥鱼"), peer.account, peer)
                d.a.CompareElements.side_effect = lambda a, b: a is b
                d.by_class.return_value = []
                with patch.object(ui, "_call_windows", side_effect=[[w], later]), \
                     patch.object(ui, "_call_state", side_effect=[CallState("unknown"), CallState(phase, False, True, 27)]), \
                     patch("qq_ui.time.sleep"), self.assertRaisesRegex(UiUnavailable, "请在 QQ 中查看"):
                    ui._lock_outgoing("主号")
                self.assertIsNone(ui._active_element)

    def test_sender_only_evidence_requires_the_existing_numeric_dial_path(self):
        d = Mock()
        ui = NativePeerCall(d, Binding("12345678", 1, 1, 80, "肥鱼"), "87654321",
                            Binding("87654321", 2, 2, 90, "主号"))
        watch = Mock(ui=ui)
        watch.take_target.return_value = None
        d.cable_selected.return_value = True
        d.call_windows.return_value = []
        with patch.object(ui, "dial_verified") as dial:
            ui.dial_from_missed(watch)
        dial.assert_called_once_with(before_dial=watch.take_numeric_recheck.return_value)
        watch.take_numeric_recheck.assert_called_once_with()
        d.named.assert_not_called()
        d.invoke.assert_not_called()

    def test_missed_call_numeric_fallback_rechecks_original_call_after_reading_profile(self):
        bot = Binding("12345678", 1, 1, 80, "肥鱼")
        peer = Binding("87654321", 2, 2, 90, "主号")
        d = Mock()
        ui = NativePeerCall(d, bot, peer.account, peer)
        d.call_windows.return_value = []
        d.own_card.return_value = bot
        d.open_peer_card.return_value = Mock(), Mock()
        d.named.return_value = [object()]
        order = []
        d.profile_numbers.side_effect = lambda panel: order.append("number") or {peer.account}
        d.invoke.side_effect = lambda button: order.append("invoke")
        watch = Mock(ui=ui)
        watch.take_target.return_value = None
        def expired():
            order.append("expired call")
            raise UiUnavailable("本轮漏接已失效")
        watch.take_numeric_recheck.return_value = expired
        with patch("missed_call.verified_bot_target") as bound_chat, patch.object(ui, "_lock_outgoing"):
            with self.assertRaises(UiUnavailable):
                ui.dial_from_missed(watch)
            self.assertEqual(order, ["number", "expired call"])
            d.invoke.assert_not_called()
            watch.take_numeric_recheck.return_value = lambda: order.append("current call")
            ui.dial_from_missed(watch)
            self.assertEqual(order[-3:], ["number", "current call", "invoke"])
            bound_chat.assert_not_called()

    def test_failure_to_verify_missed_peer_cannot_modify_remarks_or_dial(self):
        bot = Binding("12345678", 1, 1, 80, "肥鱼")
        peer = Binding("87654321", 2, 2, 90, "主号")
        d = Mock()
        ui = NativePeerCall(d, bot, peer.account, peer)
        watch = Mock(ui=ui)
        watch.take_target.return_value = None
        d.call_windows.return_value = []
        d.own_card.side_effect = UiUnavailable("资料卡未显示")
        with patch("missed_call.verified_bot_target", return_value=None), self.assertRaises(UiUnavailable):
            ui.dial_from_missed(watch)
        d.invoke.assert_not_called()
        d.change_friend_remark_in_qq.assert_not_called()


if __name__ == "__main__":
    unittest.main()
