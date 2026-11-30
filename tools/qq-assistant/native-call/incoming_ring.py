"""Answer an existing, individually authenticated QQ voice invitation."""
import sqlite3
import time

from call_label import CallLabel
from friend_note import NoteUnavailable
from qq_ui import ANSWER_LABELS, UiUnavailable


def require(value, message):
    if not value:
        raise UiUnavailable(message)


def voice_invite(ui, window):
    d = ui.d
    if not window.CurrentNativeWindowHandle or not d.call_owner(window, ui.binding) or not ui._voice_surface(window):
        return None
    answers, stops, unsupported = ui._call_buttons(window)
    avatars = d.by_class(window, "avatar-container")
    if unsupported or len(answers) != 1 or len(stops) != 1 or len(avatars) != 1:
        return None
    answer = answers[0]
    if ((answer.CurrentName or "").strip() not in ANSWER_LABELS
            or not answer.CurrentIsEnabled or answer.CurrentIsOffscreen):
        return None
    return avatars[0], answer


def caller_text(d, avatar):
    fields = d.list(avatar, d.a.CreatePropertyCondition(d.u.UIA_ControlTypePropertyId, d.u.UIA_TextControlTypeId))
    # QQ's UIA control view flattens the raw 'name' and 'tips' wrappers.
    # Only the native first caller label may supply the paired secret.
    if not fields or len(fields)>2:
        return ""
    first = fields[0]
    if first.CurrentClassName or getattr(first,"CurrentControlType",None) != d.u.UIA_TextControlTypeId:
        return ""
    parent = d.a.RawViewWalker.GetParentElement
    wrapper = parent(first)
    if not wrapper:
        return ""
    if not d.a.CompareElements(wrapper, avatar):
        if (wrapper.CurrentClassName != "name" or wrapper.CurrentControlType != d.u.UIA_GroupControlTypeId
                or not d.a.CompareElements(parent(wrapper), avatar)):
            return ""
    return first.CurrentName or ""


class RingWatch:
    def __init__(self, ui, *, is_enabled=lambda: True):
        self.ui, self.enabled = ui, is_enabled
        self.idle_seen = False
        self.window = self.avatar = None
        self.peeked = self.issued = self.checked_route = False
        self.known_profiles = set()
        self.started = self.last = time.monotonic()
        self.notice = self.last_notice = None
        self.labels = CallLabel(ui)
        self.private_label = None
        self.next_label_check = 0

    def take_notice(self):
        value, self.notice = self.notice, None
        return value

    def report(self, value):
        if self.last_notice != value:
            self.notice = self.last_notice = value

    def same_window(self, w):
        return (self.window is not None and w.CurrentNativeWindowHandle == self.window.CurrentNativeWindowHandle
                and self.ui.d.a.CompareElements(self.window, w))

    def profile_identity(self, avatar, *, open_if_needed, refresh=False):
        ui, d = self.ui, self.ui.d
        numbers = d.profile_numbers(avatar)
        if numbers:
            return numbers == {ui.peer}
        label = caller_text(d, avatar)
        if label and self.labels.matches(label, refresh=refresh or self.private_label is None):
            self.private_label = label
            return True
        # Inspect only a profile that THIS live invite explicitly opened.
        # A same-name contact in the main QQ, or another QQ-owned window,
        # cannot establish the identity of a ringing caller.
        if not self.peeked and open_if_needed and d.named(avatar, ui.peer_binding.nickname):
            buttons = [b for b in d.named(avatar, "查看资料") if b.CurrentControlType == d.u.UIA_ButtonControlTypeId
                       and b.CurrentIsEnabled and not b.CurrentIsOffscreen]
            if len(buttons) == 1:
                pid = self.window.CurrentProcessId
                self.known_profiles = {w.CurrentNativeWindowHandle for w in d.windows_of(pid, "资料卡")}
                self.peeked = True
                d.invoke(buttons[0])
        if not self.peeked:
            return False
        parent = self.window.CurrentNativeWindowHandle
        profiles = [w for w in d.windows_of(self.window.CurrentProcessId, "资料卡")
                    if w.CurrentNativeWindowHandle not in self.known_profiles
                    and d.user.GetWindow(w.CurrentNativeWindowHandle, 4) == parent
                    and d.call_owner(w, ui.binding)]
        if len(profiles) != 1:
            return False
        panels = d.by_class(profiles[0], "buddy-profile")
        return bool(len(panels) == 1 and not d.named(panels[0], "编辑资料")
                    and d.profile_numbers(panels[0]) == {ui.peer})

    def poll(self):
        ui = self.ui
        now = time.monotonic()
        if not self.enabled() or not 0 <= now - self.last < 8:
            self.idle_seen = False
        self.last = now
        if not self.enabled():
            return None
        require(ui.peer_binding and ui.peer == ui.peer_binding.account and ui.peer != ui.binding.account
                and ui.binding.pid != ui.peer_binding.pid, "请重新核实肥鱼和主号。")
        windows = ui._call_windows()
        if not windows:
            if now >= self.next_label_check:
                self.next_label_check = now + 45
                try:
                    self.labels.expire()
                except (UiUnavailable, NoteUnavailable, sqlite3.Error, OSError):
                    pass
            self.idle_seen = True
            self.window = self.avatar = None
            self.peeked = self.issued = self.checked_route = False
            self.known_profiles.clear()
            self.last_notice = None
            self.private_label = None
            return None
        if len(windows) != 1 or (self.window is not None and not self.same_window(windows[0])):
            self.idle_seen = False
        if not self.idle_seen or self.issued:
            return None
        w = windows[0]
        if self.window is None:
            self.window, self.started = w, now
        if now - self.started > 60:
            return None
        parts = voice_invite(ui, w)
        if not parts:
            return None
        avatar, _ = parts
        if self.avatar is None:
            self.avatar = avatar
        if not ui.d.a.CompareElements(self.avatar, avatar):
            self.idle_seen = False
            return None
        if not self.profile_identity(avatar, open_if_needed=True):
            self.report("ring_unverified")
            return None
        ui.d.check_main(ui.peer_binding)
        selected = ui.d.cable_selected(ui.binding)
        if not selected and not self.checked_route:
            self.checked_route = True
            selected = ui.d.cable_selected(ui.binding, open_window=True)
        if not selected:
            self.report("ring_no_cable")
            return None
        self.issued = True
        return RingTicket(self, w, avatar)


class RingTicket:
    def __init__(self, watch, window, avatar):
        self.watch, self.ui = watch, watch.ui
        self.window, self.avatar = window, avatar
        self.deadline = min(time.monotonic() + 8, watch.started + 60)
        self.used = False
        self.private_label = watch.private_label

    def confirm_connected(self):
        if self.used and self.private_label:
            self.watch.labels.connected(self.private_label)

    def accept(self):
        require(not self.used, "这通来电已处理。")
        self.used = True
        ui, d = self.ui, self.ui.d
        d.check_main(ui.peer_binding)
        windows = ui._call_windows()
        require(self.watch.enabled() and time.monotonic() < self.deadline and len(windows) == 1
                and self.watch.same_window(windows[0]) and d.a.CompareElements(windows[0], self.window),
                "配对设置或原来电窗口已变化。")
        parts = voice_invite(ui, windows[0])
        require(parts and d.a.CompareElements(self.avatar, parts[0]) and
                self.watch.profile_identity(parts[0], open_if_needed=False, refresh=True), "未能重新核实原来电主号。")
        require(d.cable_selected(ui.binding), "肥鱼 QQ 当前没有选中专用麦克风。")
        # The account, voice invitation and control still have to be live
        # after the separate route check. Never press a replacement button.
        final = ui._call_windows()
        require(len(final) == 1 and self.watch.same_window(final[0]), "QQ 来电窗口已变化。")
        verified = voice_invite(ui, final[0])
        require(verified and d.a.CompareElements(verified[0], self.avatar)
                and d.a.CompareElements(verified[1], parts[1]) and self.watch.profile_identity(
                    verified[0], open_if_needed=False) and self.watch.enabled() and time.monotonic() < self.deadline,
                "原来的主号邀请已结束或发生变化。")
        d.invoke(verified[1])
        ui._active_element, ui._active_hwnd = final[0], final[0].CurrentNativeWindowHandle
        ui._numeric_inbound, ui._incoming_expires, ui._ended = True, 0, False
        ui._active_label = ""
        ui._answered_ring_avatar = self.avatar
        ui._answered_call_label = (self.watch.labels, self.private_label) if self.private_label else None
