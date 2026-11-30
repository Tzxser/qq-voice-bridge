"""Attended binding and narrowly scoped controls for the official Windows QQ client."""
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import _ctypes
import ctypes
from ctypes import wintypes
import json
import os
import re
import secrets
import subprocess
import tempfile
import time


class UiUnavailable(RuntimeError):
    pass


class ProfileUnavailable(UiUnavailable):
    """QQ did not finish displaying a profile."""


UIA_COM_ERRORS = (_ctypes.COMError,) if hasattr(_ctypes, "COMError") else ()
UI_REBUILDING = (UiUnavailable,) + UIA_COM_ERRORS
UIA_E_ELEMENTNOTAVAILABLE = -2147220991


@dataclass(frozen=True)
class CallState:
    phase: str = "idle"
    peer_verified: bool = False
    mic_is_cable: bool = False
    hwnd: int = 0


@dataclass(frozen=True)
class Binding:
    account: str
    pid: int
    born: float
    hwnd: int
    nickname: str


ACCOUNT = re.compile(r"[1-9][0-9]{4,14}")
# Recognize both historical label formats only when recovering an old journal.
PRIVATE_MARK = re.compile(r"LF(?:[A-Za-z0-9_-]{16}|[0-9a-f]{24})")
CABLE_MIC = re.compile(r"^(?:麦克风\s*\(\s*)?CABLE Output\s*\(VB-Audio Virtual Cable\)\s*\)?$", re.I)
VOICE_LABELS = ("语音通话", "语音电话", "语音来电", "语音邀请", "邀请你进行语音通话", "邀请你语音通话")
CALL_TITLE_WORDS = ("通话", "来电", "语音邀请", "语音电话")
DWMWA_CLOAKED = 14
ANSWER_LABELS = {"接听", "接起", "接受", "语音接听", "接听语音", "接听语音通话"}
END_LABELS = {"拒绝", "拒接", "拒接来电", "拒绝来电", "挂断", "挂断通话"}
OTHER_INVITES = ("视频来电", "视频通话", "视频接听", "接听视频", "邀请你进行视频通话",
                 "群语音通话", "多人语音通话", "邀请你加入群语音", "邀请你加入群通话")


def exact_number(label, number):
    return set(re.findall(r"(?<![0-9])[0-9]{5,15}(?![0-9])", label or "")) == {number}


def may_answer(state):
    return state.phase == "ringing" and state.peer_verified and state.mic_is_cable and bool(state.hwnd)


@lru_cache(maxsize=8)
def _verified_image(path, modified):
    if Path(path).name.lower() != "qq.exe":
        return False
    cmd = ("$ErrorActionPreference='Stop';Import-Module (Join-Path $PSHOME"
           " 'Modules/Microsoft.PowerShell.Security/Microsoft.PowerShell.Security.psd1');"
           "$s=Get-AuthenticodeSignature -LiteralPath $env:LIFE_QQ_VERIFY_EXE;"
           "if ($s.Status -ne 'Valid' -or $s.SignerCertificate.GetNameInfo('SimpleName',$false)"
           " -ne 'Tencent Technology (Shenzhen) Company Limited') {exit 1}")
    win = Path(os.environ["SystemRoot"])
    shell = win / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command", cmd],
                            env={**os.environ, "LIFE_QQ_VERIFY_EXE": path},
                            capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=12)
    return result.returncode == 0


class _Desktop:
    def __init__(self):
        import comtypes.client
        import psutil
        self.ps = psutil
        self.u = comtypes.client.GetModule("UIAutomationCore.dll")
        self.a = comtypes.client.CreateObject(self.u.CUIAutomation, interface=self.u.IUIAutomation)
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self._enum_callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        self.user.EnumWindows.argtypes = [self._enum_callback, wintypes.LPARAM]
        self.user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self.user.GetPropW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
        self.user.GetPropW.restype = wintypes.HANDLE
        self.user.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self.user.IsWindowVisible.argtypes = [wintypes.HWND]
        self.user.IsIconic.argtypes = [wintypes.HWND]
        self.user.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        self.dwm = ctypes.WinDLL("dwmapi")
        self.dwm.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        self.user.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        self.user.WindowFromPoint.argtypes = [wintypes.POINT]
        self.user.WindowFromPoint.restype = wintypes.HWND
        self.user.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        self.user.GetAncestor.restype = wintypes.HWND
        self.user.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        self.user.GetWindow.restype = wintypes.HWND
        self.user.GetForegroundWindow.restype = wintypes.HWND

    def list(self, root, condition, scope=None):
        rows = root.FindAll(scope or self.u.TreeScope_Descendants, condition)
        return [rows.GetElement(i) for i in range(rows.Length)]

    def named(self, root, name):
        return self.list(root, self.a.CreatePropertyCondition(self.u.UIA_NamePropertyId, name))

    def by_class(self, root, name):
        return self.list(root, self.a.CreatePropertyCondition(self.u.UIA_ClassNamePropertyId, name))

    def windows(self):
        return self.list(self.a.GetRootElement(), self.a.CreateTrueCondition(), self.u.TreeScope_Children)

    def windows_of(self, pid, title=None):
        from _ctypes import COMError
        if title == "设置":
            settings = self._native_settings_windows(pid)
            if settings:
                return settings
        result = []
        for w in self.windows():
            try:
                if w.CurrentProcessId == pid and (title is None or w.CurrentName == title):
                    result.append(w)
            except COMError:
                # A transient notification can disappear between enumeration and reading.
                continue
        return result

    def _top_level_handles(self):
        candidates = []
        @self._enum_callback
        def collect(hwnd, _):
            owner = wintypes.DWORD()
            self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value:
                candidates.append((hwnd, owner.value))
            return True
        if not self.user.EnumWindows(collect, 0):
            return None
        return candidates

    def _native_settings_windows(self, pid):
        # Include hidden settings windows. UIA still attests the HWND, PID and title.
        windows = []
        for hwnd, owner in self._top_level_handles() or ():
            if owner != pid:
                continue
            try:
                win = self.a.ElementFromHandle(hwnd)
                if (win and win.CurrentNativeWindowHandle == hwnd and win.CurrentProcessId == pid
                        and win.CurrentName == "设置"):
                    windows.append(win)
            except UIA_COM_ERRORS:
                continue
        return windows

    def qq_main_windows(self):
        matches = self.a.CreatePropertyCondition(self.u.UIA_NamePropertyId, "QQ")
        return [w for w in self.list(self.a.GetRootElement(), matches, self.u.TreeScope_Children)
                if self.by_class(w, "user-profile-card topbar-profile")]

    def invoke(self, element):
        if not element.CurrentIsEnabled:
            raise UiUnavailable("QQ 按钮不可用")
        action = element.GetCurrentPattern(self.u.UIA_InvokePatternId)
        if not action:
            raise UiUnavailable("QQ 按钮未提供操作接口")
        action.QueryInterface(self.u.IUIAutomationInvokePattern).Invoke()

    def birth(self, pid):
        p = self.ps.Process(pid)
        path = p.exe()
        if not _verified_image(path, os.stat(path).st_mtime_ns):
            raise UiUnavailable("窗口不属于已验证的腾讯 QQ")
        return p.create_time()

    def owned(self, window, binding):
        try:
            p = self.ps.Process(window.CurrentProcessId)
            if p.pid != binding.pid and not any(pp.pid == binding.pid for pp in p.parents()):
                return False
            return self.ps.Process(binding.pid).create_time() == binding.born
        except (self.ps.NoSuchProcess, self.ps.AccessDenied):
            return False

    def call_owner(self, window, binding):
        if not self.owned(window, binding):
            return False
        try:
            # QQ can move a popup to a renderer. A launched browser or helper
            # belonging to the same process tree must not become a call control.
            if window.CurrentProcessId != binding.pid:
                self.birth(window.CurrentProcessId)
        except (UiUnavailable, OSError, self.ps.Error):
            return False
        return True

    def call_windows(self, binding):
        candidates = self._native_call_candidates(binding)
        if candidates is not None:
            found = self._find_call_windows(candidates, binding)
            if all(self._is_desktop_surface(w) for w in found):
                return found
        return self._find_call_windows(self.windows(), binding)

    def _native_call_candidates(self, binding):
        handles = self._top_level_handles()
        if handles is None or (binding.hwnd, binding.pid) not in handles:
            return None
        try:
            root = self.ps.Process(binding.pid)
            if root.create_time() != binding.born:
                raise UiUnavailable("QQ 账号进程已经更换，请重新绑定")
            pids = {binding.pid, *(p.pid for p in root.children(recursive=True))}
        except self.ps.Error:
            return None
        candidates = []
        for hwnd, pid in handles:
            if pid not in pids or hwnd == binding.hwnd:
                continue
            # UIA providers can explicitly override native visibility. Use the
            # original UIA tree for unusual windows, including hidden call titles.
            if self.user.GetPropW(hwnd, "UIA_WindowVisibilityOverridden"):
                return None
            if not self.user.IsWindowVisible(hwnd):
                title = ctypes.create_unicode_buffer(256)
                length = self.user.GetWindowTextW(hwnd, title, len(title))
                if (self.user.IsIconic(hwnd) or length == len(title)-1
                        or any(word in title.value for word in CALL_TITLE_WORDS)):
                    return None
                continue
            try:
                win = self.a.ElementFromHandle(hwnd)
                if not win or win.CurrentNativeWindowHandle != hwnd or win.CurrentProcessId != pid:
                    return None
                candidates.append(win)
            except UIA_COM_ERRORS:
                return None
        return candidates

    def _is_desktop_surface(self, window):
        try:
            hwnd = window.CurrentNativeWindowHandle
            rect, cloaked = wintypes.RECT(), wintypes.DWORD()
            if (not self.user.IsWindowVisible(hwnd) or not self.user.GetWindowRect(hwnd, ctypes.byref(rect))
                    or rect.right <= rect.left or rect.bottom <= rect.top
                    or self.dwm.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) != 0
                    or cloaked.value):
                return False
            parent = self.a.RawViewWalker.GetParentElement(window)
            return bool(parent and self.a.CompareElements(parent, self.a.GetRootElement()))
        except UIA_COM_ERRORS:
            return False

    def _find_call_windows(self, windows, binding):
        found = []
        for window in windows:
            try:
                hwnd = window.CurrentNativeWindowHandle
                if not hwnd or hwnd == binding.hwnd:
                    continue
                title = (window.CurrentName or "").strip()
                titled_call = any(word in title for word in CALL_TITLE_WORDS)
                if not titled_call and title not in ("", "QQ"):
                    continue
                if not self.call_owner(window, binding):
                    continue
                # Generic QQ popups must expose an actual call control or
                # voice invitation. Never search the user's main chat page.
                if titled_call or self.by_class(window, "icon hangup-icon") or any(
                        self.named(window, label) for label in VOICE_LABELS):
                    found.append(window)
            except UIA_COM_ERRORS:
                continue
        return found

    def check_main(self, binding):
        main = self.a.ElementFromHandle(binding.hwnd)
        if (main.CurrentNativeWindowHandle != binding.hwnd or main.CurrentProcessId != binding.pid
                or main.CurrentName != "QQ" or not self.owned(main, binding)):
            raise UiUnavailable("QQ 窗口已变化，请重新绑定")
        profile = self.by_class(main, "user-profile-card topbar-profile")
        if len(profile) != 1 or not self.named(profile[0], binding.nickname):
            raise UiUnavailable("QQ 当前账号身份已变化，请重新绑定")
        return main

    def foreground(self, hwnd):
        if self.user.IsIconic(hwnd):
            self.user.ShowWindowAsync(hwnd, 9)
        self.user.SetForegroundWindow(hwnd)
        if self.user.GetForegroundWindow() != hwnd:
            self.a.ElementFromHandle(hwnd).SetFocus()
        limit = time.monotonic() + 0.8
        while self.user.GetForegroundWindow() != hwnd and time.monotonic() < limit:
            time.sleep(.04)
        if self.user.GetForegroundWindow() != hwnd:
            raise UiUnavailable("QQ 窗口未获得前台，已停止操作")

    def point_on(self, window, element, *, profile_avatar=False, contact_title=False):
        hwnd = window.CurrentNativeWindowHandle
        self.foreground(hwnd)
        rect = element.CurrentBoundingRectangle
        if rect.right <= rect.left or rect.bottom <= rect.top or not element.CurrentIsEnabled:
            raise UiUnavailable("QQ 控件当前无法操作")
        pos = wintypes.POINT((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
        target_hwnd = self.user.WindowFromPoint(pos)
        if self.user.GetAncestor(target_hwnd, 2) != hwnd:
            raise UiUnavailable("QQ 控件被其他窗口遮挡")
        hit = self.a.ElementFromPoint(pos)
        # Chromium can return the native frame for the avatar drawn in QQ's
        # custom title bar. Permit this only for opening the read-only profile.
        title_control = ((profile_avatar and element.CurrentClassName == "avatar user-avatar user-avatar--clip")
                         or (contact_title and element.CurrentClassName == "chat-header__contact-name"))
        native_avatar = (title_control and hit and hit.CurrentClassName == "View"
                         and hit.CurrentProcessId == window.CurrentProcessId)
        for _ in range(12):
            if not hit:
                break
            if self.a.CompareElements(element, hit):
                break
            hit = self.a.RawViewWalker.GetParentElement(hit)
        else:
            hit = None
        if not hit and not native_avatar:
            raise UiUnavailable("QQ 窗口中的目标控件已变化")
        return pos

    def click(self, window, element, *, contact_title=False):
        hwnd = window.CurrentNativeWindowHandle
        pos = self.point_on(window, element, contact_title=contact_title)
        self.user.SetCursorPos(pos.x, pos.y)
        time.sleep(.08)
        if self.user.GetForegroundWindow() != hwnd or self.user.GetAncestor(self.user.WindowFromPoint(pos), 2) != hwnd:
            raise UiUnavailable("QQ 窗口已切换")
        self.user.mouse_event(2, 0, 0, 0, 0)
        time.sleep(.05)
        self.user.mouse_event(4, 0, 0, 0, 0)

    def hover_own_avatar(self, main, avatar):
        point = self.point_on(main, avatar, profile_avatar=True)
        rect = main.CurrentBoundingRectangle
        offset = wintypes.POINT(min(rect.right - 4, point.x + 110), point.y)
        if self.user.GetAncestor(self.user.WindowFromPoint(offset), 2) != main.CurrentNativeWindowHandle:
            raise UiUnavailable("QQ 顶栏已被其他窗口遮挡")
        # The self profile in QQ's title bar is opened on pointer-enter.
        # Clicking after hovering can instead dismiss that same popup.
        self.user.SetCursorPos(offset.x, offset.y)
        time.sleep(.18)
        self.user.SetCursorPos(point.x, point.y)

    def own_card(self, account, hwnd, *, paired_peer=None):
        main = self.a.ElementFromHandle(hwnd)
        if main.CurrentName != "QQ" or main.CurrentNativeWindowHandle != hwnd:
            raise UiUnavailable("请选择 QQ 主窗口")
        pid = main.CurrentProcessId
        born = self.birth(pid)
        # QQ reuses its profile popup. A previously opened card for the verified
        # other member of our pair blocks hover until dismissed. Leave all
        # other contacts and unrelated windows alone.
        if paired_peer:
            for popup in self.windows_of(pid, "资料卡"):
                panels = self.by_class(popup, "buddy-profile")
                if len(panels) == 1 and self.profile_numbers(panels[0]) == {paired_peer}:
                    action = popup.GetCurrentPattern(self.u.UIA_WindowPatternId)
                    if action:
                        action.QueryInterface(self.u.IUIAutomationWindowPattern).Close()
                        time.sleep(.15)
        profile = self.by_class(main, "user-profile-card topbar-profile")
        if len(profile) != 1:
            raise UiUnavailable("无法确认 QQ 顶栏")
        avatar = self.by_class(profile[0], "avatar user-avatar user-avatar--clip")
        nickname_parent = self.by_class(profile[0], "no-drag-region text-ellipsis profile-nickname__text")
        if len(nickname_parent) != 1 or len(avatar) != 1:
            raise UiUnavailable("QQ 资料按钮不可验证")
        texts = self.list(nickname_parent[0], self.a.CreatePropertyCondition(
            self.u.UIA_ControlTypePropertyId, self.u.UIA_TextControlTypeId))
        if len(texts) != 1 or not texts[0].CurrentName:
            raise UiUnavailable("无法确认当前 QQ 用户")
        binding = Binding(account, pid, born, hwnd, texts[0].CurrentName)
        existing = {w.CurrentNativeWindowHandle for w in self.windows_of(pid)
                    if self.by_class(w, "buddy-profile") and self.named(w, "编辑资料")}
        if not existing:
            self.foreground(hwnd)
            time.sleep(.18)
            self.hover_own_avatar(main, avatar[0])
        started = time.monotonic()
        retried = False
        deadline = started + 20
        while time.monotonic() < deadline:
            for w in self.windows_of(pid):
                if w.CurrentNativeWindowHandle == hwnd:
                    continue
                panels = self.by_class(w, "buddy-profile")
                if len(panels) != 1 or not self.named(panels[0], "编辑资料"):
                    continue
                if not self.by_class(panels[0], "buddy-profile__header-online header-online--self"):
                    continue
                numbers = self.profile_numbers(panels[0])
                if not numbers:
                    continue
                try:
                    if len(numbers) != 1 or account is not None and numbers != {account}:
                        raise UiUnavailable("自己的资料卡与要绑定的 QQ 号不符")
                    return Binding(numbers.pop(), binding.pid, binding.born, binding.hwnd, binding.nickname)
                finally:
                    if w.CurrentNativeWindowHandle not in existing:
                        w.GetCurrentPattern(self.u.UIA_WindowPatternId).QueryInterface(self.u.IUIAutomationWindowPattern).Close()
            if not existing and not retried and time.monotonic() >= started + 2.6:
                retried = True
                if not self.windows_of(pid, "资料卡"):
                    self.hover_own_avatar(main, avatar[0])
            time.sleep(.08)
        raise ProfileUnavailable("未能读取自己的 QQ 资料卡")

    def profile_numbers(self, panel):
        # QQ's numeric field container isn't always a UIA control. Its text is
        # exposed, with the labelled UID container as its immediate raw parent.
        numbers = set()
        for item in self.list(panel, self.a.CreatePropertyCondition(
                self.u.UIA_ControlTypePropertyId, self.u.UIA_TextControlTypeId)):
            ids = re.findall(r"(?<![0-9])[1-9][0-9]{4,14}(?![0-9])", item.CurrentName or "")
            if ids:
                parent = self.a.RawViewWalker.GetParentElement(item)
                if parent and parent.CurrentClassName == "buddy-profile__header-uid":
                    numbers.update(ids)
        return numbers

    def settings(self, binding, *, open_window):
        def visible():
            return [w for w in self.windows_of(binding.pid, "设置") if self.named(w, "设置类型列表")]
        windows = visible()
        if not windows and open_window:
            main = self.check_main(binding)
            self.foreground(binding.hwnd)
            more = [e for e in self.named(main, "更多") if e.CurrentClassName == "icon-item sidebar-icon"]
            if len(more) != 1:
                raise UiUnavailable("无法确认 QQ 设置入口")
            self.invoke(more[0])
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                items = [e for e in self.named(main, "设置") if e.CurrentClassName.startswith("q-context-menu-item ")]
                if len(items) == 1:
                    self.invoke(items[0])
                    break
                time.sleep(.08)
            while not windows and time.monotonic() < deadline:
                time.sleep(.08)
                windows = visible()
        if len(windows) != 1:
            raise UiUnavailable("需要打开该账号的 QQ 设置以核验麦克风")
        w = windows[0]
        if open_window and not self.named(w, "音频设置"):
            nav = self.named(w, "设置类型列表")
            tabs = self.named(nav[0], "音视频通话") if len(nav) == 1 else []
            if not tabs:
                raise UiUnavailable("QQ 音视频设置不可用")
            self.click(w, tabs[-1])
            deadline = time.monotonic() + 2
            while not self.named(w, "音频设置") and time.monotonic() < deadline:
                time.sleep(.08)
        return w

    def cable_selected(self, binding, *, open_window=False):
        try:
            w = self.settings(binding, open_window=open_window)
        except UiUnavailable:
            return False
        if not self.named(w, "音频设置"):
            return False
        markers = self.named(w, "麦克风")
        if len(markers) > 1:
            return False
        if markers:
            walker = self.a.RawViewWalker
            mic = markers[0]
            title = walker.GetParentElement(mic)
            if title and title.CurrentClassName == "setting-item__title":
                if mic.CurrentControlType != self.u.UIA_TextControlTypeId:
                    return False
                menu = walker.GetNextSiblingElement(title)
                if not menu or "q-pulldown-menu" not in (menu.CurrentClassName or "").split():
                    return False
                boundary = walker.GetNextSiblingElement(menu)
                if not boundary or boundary.CurrentClassName != "setting-item__title":
                    return False
                volume = walker.GetFirstChildElement(boundary)
                buttons = self.by_class(menu, "q-pulldown-menu-button")
                if (not volume or volume.CurrentControlType != self.u.UIA_TextControlTypeId
                        or (volume.CurrentName or "").strip() != "输入音量" or len(buttons) != 1
                        or buttons[0].CurrentControlType != self.u.UIA_ButtonControlTypeId):
                    return False
                return self._selected_cable(buttons[0])
        # Older QQ builds lack the titled settings rows. Locate the microphone
        # and the input-volume boundary in their original controls.
        # QQ exposes speaker and microphone as separate adjacent selectors.
        # Read just the selected button between the microphone and input-volume labels.
        mic_field = False
        for e in self.list(w, self.a.CreateTrueCondition()):
            if e.CurrentControlType == self.u.UIA_TextControlTypeId and e.CurrentName == "麦克风":
                mic_field = True
            elif mic_field and e.CurrentName == "输入音量":
                return False
            elif mic_field and e.CurrentClassName == "q-pulldown-menu-button":
                return self._selected_cable(e)
        return False

    @staticmethod
    def _selected_cable(button):
        label = (button.CurrentName or "").strip()
        prefix = "已选中 "
        return label.startswith(prefix) and bool(CABLE_MIC.fullmatch(label[len(prefix):]))

    def visible_friend_card(self, binding, peer):
        from _ctypes import COMError
        windows = self.windows_of(binding.pid)
        try:
            foreground = self.a.ElementFromHandle(self.user.GetForegroundWindow())
            if foreground.CurrentProcessId == binding.pid:
                windows.insert(0, foreground)
        except (COMError, ValueError):
            pass
        for w in windows:
            try:
                for panel in self.by_class(w, "buddy-profile"):
                    if not self.named(panel, "编辑资料") and self.profile_numbers(panel) == {peer.account}:
                        return w, panel
            except COMError:
                continue
        return None

    def open_peer_card(self, binding, peer, display=None):
        main = self.check_main(binding)
        card = self.visible_friend_card(binding, peer)
        if card:
            return card
        self.foreground(binding.hwnd)
        names = {peer.nickname}
        if display:
            names.update([display] if isinstance(display, str) else display)
        def header():
            rows = self.by_class(main, "chat-header__contact-name")
            return rows[0] if len(rows) == 1 and rows[0].CurrentName in names else None
        if not header():
            matches = []
            for item in (i for name in names for i in self.named(main, name)):
                info = self.a.RawViewWalker.GetParentElement(item)
                if info and info.CurrentClassName == "item__info":
                    content = self.a.RawViewWalker.GetParentElement(info)
                    row = self.a.RawViewWalker.GetParentElement(content)
                    if row and row.CurrentClassName.startswith("recent-contact-item"):
                        matches.append(row)
            if len(matches) != 1:
                raise UiUnavailable("请先在肥鱼 QQ 中打开与本机主号的私聊")
            # QQ can keep a pinned recent contact off-screen in a virtual
            # scrolling list. Invoke the contact row's own native action.
            self.invoke(matches[0])
            deadline = time.monotonic() + 2
            while not header() and time.monotonic() < deadline:
                time.sleep(.08)
        title = header()
        if not title:
            raise UiUnavailable("请打开与本人主号的私聊")
        rect = title.CurrentBoundingRectangle
        centre = wintypes.POINT((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
        if self.user.GetAncestor(self.user.WindowFromPoint(centre), 2) == binding.hwnd:
            # The QQ contact popup dismisses itself when the real pointer is
            # left over an unrelated control during an accessibility invoke.
            self.user.SetCursorPos(centre.x, centre.y)
            time.sleep(.18)
        self.click(main, title, contact_title=True)
        started = time.monotonic()
        # QQ paints a skeleton while its profile data loads. Re-invoking the
        # title in that state restarts or closes the actual pending profile.
        deadline = started + 22
        retried = False
        while time.monotonic() < deadline:
            found = self.visible_friend_card(binding, peer)
            if found:
                return found
            if not retried and time.monotonic() >= started + 2.4:
                retried = True
                title = header()
                if title and not self.windows_of(binding.pid, "资料卡"):
                    self.click(main, title, contact_title=True)
            time.sleep(.1)
        raise ProfileUnavailable("无法从联系人资料卡确认本机主号的数字 QQ 号")

    @contextmanager
    def friend_manager(self, binding):
        main = self.check_main(binding)
        previous = contacts = opened = None
        opened_hwnd = 0
        def managers():
            return self.windows_of(binding.pid, "好友管理器")
        def toggle(button):
            return button.GetCurrentPattern(self.u.UIA_TogglePatternId).QueryInterface(self.u.IUIAutomationTogglePattern)
        try:
            windows = managers()
            if not windows:
                nav = self.list(main, self.a.CreatePropertyCondition(
                    self.u.UIA_ControlTypePropertyId, self.u.UIA_ButtonControlTypeId))
                nav = [item for item in nav if "nav-item" in (item.CurrentClassName or "").split()]
                contact_nav = [item for item in nav if item.CurrentName == "联系人"]
                if len(contact_nav) != 1:
                    raise UiUnavailable("无法核实肥鱼 QQ 的联系人页")
                contacts = toggle(contact_nav[0])
                if contacts.CurrentToggleState == 0:
                    active = [item for item in nav if re.fullmatch(r"消息(?:\s*\d+条未读)?", item.CurrentName or "")
                              and toggle(item).CurrentToggleState == 1]
                    if len(active) != 1:
                        raise UiUnavailable("请先在肥鱼 QQ 中打开消息或联系人页")
                    previous = toggle(active[0])
                    contacts.Toggle()
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline:
                    buttons = [b for b in self.named(main, "好友管理器")
                               if "entrance-btn" in (b.CurrentClassName or "").split()]
                    if len(buttons) == 1:
                        parent = self.a.RawViewWalker.GetParentElement(buttons[0])
                        if parent and parent.CurrentClassName == "contact-management-entrance":
                            self.invoke(buttons[0])
                            break
                    time.sleep(.1)
                deadline = time.monotonic() + 4
                while not windows and time.monotonic() < deadline:
                    windows = managers()
                    if not windows:
                        time.sleep(.1)
                if len(windows) == 1:
                    opened = windows[0]
                    opened_hwnd = opened.CurrentNativeWindowHandle
            if len(windows) != 1 or not self.owned(windows[0], binding):
                raise UiUnavailable("无法核实小号的好友管理器")
            yield windows[0]
        finally:
            try:
                if opened is not None and self.user.IsWindow(opened_hwnd) and self.owned(opened, binding):
                    opened.GetCurrentPattern(self.u.UIA_WindowPatternId).QueryInterface(self.u.IUIAutomationWindowPattern).Close()
            finally:
                if previous is not None and contacts.CurrentToggleState == 1 and previous.CurrentToggleState == 0:
                    previous.Toggle()

    def _manager_search(self, window, *, editing=False):
        edits = self.list(window, self.a.CreatePropertyCondition(self.u.UIA_ControlTypePropertyId,
                                                                self.u.UIA_EditControlTypeId))
        searches = [e for e in edits if {"q-input", "size-small", "q-search__input"}.issubset(
            (self.a.RawViewWalker.GetParentElement(e).CurrentClassName or "").split())]
        if len(searches) != 1 or (not editing and len(edits) != 1):
            raise UiUnavailable("无法确认好友管理器的搜索框")
        return searches[0].GetCurrentPattern(self.u.UIA_ValuePatternId).QueryInterface(self.u.IUIAutomationValuePattern)

    def _all_category(self, window):
        rows = []
        for label in self.named(window, "全部好友"):
            parent = self.a.RawViewWalker.GetParentElement(label)
            if parent and {"category-item", "all-contact"}.issubset((parent.CurrentClassName or "").split()):
                rows.append(parent)
        if len(rows) != 1:
            raise UiUnavailable("无法核实好友管理器的全部好友范围")
        return rows[0]

    def _all_friends(self, window):
        return "category-item--selected" in (self._all_category(window).CurrentClassName or "").split()

    def _selected_categories(self, window):
        groups = self.list(window, self.a.CreatePropertyCondition(self.u.UIA_ControlTypePropertyId,
                                                                  self.u.UIA_GroupControlTypeId))
        return [c for c in groups if {"category-item", "category-item--selected"}.issubset(
            (c.CurrentClassName or "").split())]

    def _manager_result_scope(self, window, row, peer):
        numbers = self.profile_numbers(row)
        if numbers:
            return numbers == {peer.account}
        # QQ 9.9.22 clears the All selection when typing enters search mode.
        # manager_friend verified All before it began typing, and any actual
        # selected subgroup or change of search text invalidates that proof.
        selected = self._selected_categories(window)
        return not selected or (len(selected) == 1 and self._all_friends(window))

    def _manager_nickname_matches(self, row, nickname):
        # The native row's direct text is its nickname. Remarks live below a
        # separate cell, and can have exactly the same text as somebody's name.
        names = [label for label in self.named(row, nickname) if label.CurrentControlType == self.u.UIA_TextControlTypeId
                 and self.a.CompareElements(self.a.RawViewWalker.GetParentElement(label), row)]
        return len(names) == 1

    @contextmanager
    def manager_friend(self, window, binding, peer):
        """Scope a read to the paired friend's unique result, restoring the search afterwards."""
        if window.CurrentName != "好友管理器" or not self.call_owner(window, binding):
            raise UiUnavailable("无法确认小号的好友管理器")
        hwnd = window.CurrentNativeWindowHandle
        search = self._manager_search(window)
        previous = current = search.CurrentValue
        saved_category = None
        try:
            if not self._all_friends(window):
                active = self._selected_categories(window)
                if len(active) > 1:
                    raise UiUnavailable("好友管理器的当前分组不明确")
                saved_category = active[0] if active else None
                self.invoke(self._all_category(window))
                until = time.monotonic() + 2
                while not self._all_friends(window) and time.monotonic() < until:
                    time.sleep(.08)
                if not self._all_friends(window):
                    raise UiUnavailable("无法从全部好友范围查找配对账号")
                current = search.CurrentValue
            # An unmatchable query makes a stale, previously selected friend
            # distinguishable from the subsequent number search.
            for query in ("LIFE" + secrets.token_hex(12), peer.account):
                search = self._manager_search(window)
                if search.CurrentValue != current:
                    raise UiUnavailable("好友管理器中的搜索已变化")
                old_query = current
                search.SetValue(query)
                current = query
                started = time.monotonic()
                until = started + 4
                while time.monotonic() < until:
                    if not self.call_owner(window, binding):
                        raise UiUnavailable("好友管理器中的账号或搜索已变化")
                    try:
                        search = self._manager_search(window)
                        actual = search.CurrentValue
                    except UI_REBUILDING:
                        time.sleep(.08)
                        continue
                    if actual not in (query, old_query):
                        raise UiUnavailable("好友管理器中的搜索已变化")
                    if actual != query or time.monotonic() < started + .7:
                        time.sleep(.1)
                        continue
                    rows = self.by_class(window, "table__row")
                    if query != peer.account and not rows:
                        break
                    if query == peer.account and len(rows) == 1 and self._manager_nickname_matches(rows[0], peer.nickname):
                        if not self._manager_result_scope(window, rows[0], peer):
                            raise UiUnavailable("未能从全部好友或 QQ 号字段核实数字好友")
                        yield rows[0]
                        return
                    time.sleep(.12)
                else:
                    raise UiUnavailable("未能按数字 QQ 号找到唯一匹配的好友")
        finally:
            if self.user.IsWindow(hwnd) and self.call_owner(window, binding):
                try:
                    search = self._manager_search(window)
                except UI_REBUILDING:
                    search = None
                if search is not None and search.CurrentValue == current:
                    if saved_category is not None and self._all_friends(window):
                        self.invoke(saved_category)
                    search.SetValue(previous)

    def _remark_cell(self, row):
        cells = self.by_class(row, "remark-col__text text-ellipsis")
        if len(cells) != 1:
            raise UiUnavailable("无法核实数字好友的备注列")
        cell = cells[0]
        values = self.list(cell, self.a.CreatePropertyCondition(self.u.UIA_ControlTypePropertyId, self.u.UIA_TextControlTypeId))
        if len(values) > 1 or (not values and cell.CurrentName):
            raise UiUnavailable("无法读取好友备注列的确切值")
        return cell, values[0].CurrentName if values else ""

    def native_note(self, binding, peer):
        with self.friend_manager(binding) as window, self.manager_friend(window, binding, peer) as row:
            return self._remark_cell(row)[1]

    def change_friend_remark_in_qq(self, binding, peer, old, new):
        """Edit the official manager's remark field for the one verified friend."""
        import friend_note
        if friend_note.read(binding.account, peer.account) != old:
            return False
        with self.friend_manager(binding) as window, self.manager_friend(window, binding, peer) as row:
            cell, value = self._remark_cell(row)
            if value != old:
                return False
            self.invoke(cell)
            until = time.monotonic() + 3
            while time.monotonic() < until:
                edits = [e for e in self.by_class(row, "q-input__inner")
                         if {"q-input", "remark-col__input"}.issubset(
                             (self.a.RawViewWalker.GetParentElement(e).CurrentClassName or "").split())]
                if len(edits) == 1:
                    break
                time.sleep(.08)
            else:
                raise UiUnavailable("好友管理器没有显示备注编辑框")
            field = edits[0]
            value = field.GetCurrentPattern(self.u.UIA_ValuePatternId).QueryInterface(self.u.IUIAutomationValuePattern)
            if value.CurrentValue != old:
                return False
            hwnd = window.CurrentNativeWindowHandle
            self.foreground(hwnd)
            field.SetFocus()
            def focused():
                rows = self.by_class(window, "table__row")
                return (self._manager_search(window, editing=True).CurrentValue == peer.account and len(rows) == 1
                        and self.a.CompareElements(rows[0], row) and self._manager_nickname_matches(row, peer.nickname)
                        and self._manager_result_scope(window, row, peer)
                        and self.user.GetForegroundWindow() == hwnd and self.owned(window, binding)
                        and self.a.CompareElements(self.a.GetFocusedElement(), field))
            if not focused() or value.CurrentValue != old:
                raise UiUnavailable("备注编辑框的焦点或原值已变化")
            value.SetValue(new)
            if not focused() or value.CurrentValue != new:
                raise UiUnavailable("无法在数字好友的备注编辑框核实输入")
            self.user.keybd_event(13, 0, 0, 0)
            self.user.keybd_event(13, 0, 2, 0)
            # The manager can paint an optimistic change while its save is
            # still pending. Keep this editor's window open through a fresh
            # server read; closing/remounting early can discard that change.
            until = time.monotonic() + 12
            while time.monotonic() < until:
                rows = self.by_class(window, "table__row")
                try:
                    query = self._manager_search(window, editing=True).CurrentValue
                except UI_REBUILDING:
                    time.sleep(.08)
                    continue
                if (query != peer.account or len(rows) != 1
                        or not self._manager_nickname_matches(rows[0], peer.nickname)):
                    raise UiUnavailable("保存好友备注时搜索结果已变化")
                if self.by_class(rows[0], "remark-col__text text-ellipsis") and self._remark_cell(rows[0])[1] == new:
                    try:
                        confirmed = friend_note.read(binding.account, peer.account)
                    except friend_note.NoteUnavailable:
                        confirmed = None
                    if confirmed == new:
                        return True
                    if confirmed not in (None, old):
                        raise UiUnavailable("保存时好友备注被其他操作修改")
                time.sleep(.12)
            raise UiUnavailable("QQ 好友管理器和好友资料未共同确认备注已保存")


class NativePeerCall:
    """Bind to one live QQ login; allow only a named peer with a verified numeric ID."""
    def __init__(self, desktop, binding, peer, peer_binding=None):
        self.d = desktop
        self.binding = binding
        self.root_pid = binding.pid
        self.peer = peer
        self.peer_binding = peer_binding
        self._active_hwnd = 0
        self._active_element = None
        self._ended = False
        self._incoming_expires = 0
        self._active_label = ""
        self._numeric_inbound = False
        self._answered_ring_avatar = None
        self._answered_call_label = None

    @property
    def remark_journal(self):
        return Path(os.environ["LOCALAPPDATA"]) / "LIFE-QQ/native-call/pending-incoming-remark.json"

    def _start_legacy_restoration(self, record):
        path = self.remark_journal
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=".incoming-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({**record, "phase": "restoring"}, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            if json.loads(path.read_text("utf-8")) != record:
                raise UiUnavailable("旧的备注恢复记录已变化")
            os.replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)

    def recover_incoming(self):
        path = self.remark_journal
        if not path.exists():
            return True
        record = json.loads(path.read_text("utf-8"))
        old, token = record.get("previous"), record.get("temporary")
        method = record.get("method", "qq")
        if (not self.peer_binding or record.get("account") != self.binding.account or record.get("peer") != self.peer
                or not isinstance(old, str) or not isinstance(token, str) or not PRIVATE_MARK.fullmatch(token)
                or method not in ("qq", "onebot") or (method == "onebot" and not old)
                or record.get("phase") not in (None, "restoring")):
            raise UiUnavailable("本机有待恢复的好友备注，当前 QQ 配对尚未核实")
        actual = self._confirmed_note()
        if record.get("phase") != "restoring":
            # QQ may apply an old request many minutes after reporting the
            # original value on both ends. Seeing an earlier or third-party
            # value is never evidence that the recorded request cannot land.
            if actual != token:
                return False
            self._start_legacy_restoration(record)
            if method == "onebot":
                import friend_note
                friend_note.set_if_equal(self.binding.account, self.peer, token, old)
            else:
                self.d.change_friend_remark_in_qq(self.binding, self.peer_binding, token, old)
            actual = self._confirmed_note()
        if actual != old:
            return False
        if json.loads(path.read_text("utf-8")) != {**record, "phase": "restoring"}:
            raise UiUnavailable("旧的备注恢复记录已变化")
        path.unlink()
        return True

    def _confirmed_note(self):
        import friend_note
        displayed = self.d.native_note(self.binding, self.peer_binding)
        for _ in range(3):
            try:
                if friend_note.read(self.binding.account, self.peer) == displayed:
                    return displayed
            except friend_note.NoteUnavailable:
                pass
            time.sleep(.25)
        raise UiUnavailable("QQ 好友管理器和配对好友资料尚未确认相同的备注")

    def prepare_incoming(self):
        if self.peer_binding is None or self.peer_binding.account != self.peer:
            raise UiUnavailable("请先核实本机主号和肥鱼的两个数字 QQ 号")
        self.d.check_main(self.peer_binding)
        if self._call_windows() or self.d.call_windows(self.peer_binding) or not self.d.cable_selected(self.binding, open_window=True):
            raise UiUnavailable("请先结束当前通话，并在肥鱼的 QQ 音视频设置中选中 CABLE Output")
        self._incoming_expires = time.monotonic() + 120
        self._ended = False

    def finish_incoming(self):
        self._incoming_expires = 0

    @classmethod
    def main_windows(cls):
        """Candidate main windows only. Their titles, names and IDs are not proof of login."""
        d = _Desktop()
        options = []
        for window in d.qq_main_windows():
            try:
                d.birth(window.CurrentProcessId)
            except (UiUnavailable, OSError, d.ps.Error):
                continue
            options.append((window.CurrentNativeWindowHandle, window.CurrentProcessId))
        return options

    @classmethod
    def bind(cls, account: str, peer: str, main_hwnd: int | None = None, *, peer_main_hwnd: int | None = None):
        if not ACCOUNT.fullmatch(account) or not ACCOUNT.fullmatch(peer) or account == peer:
            raise ValueError("请选择两个不同的 QQ 号")
        d = _Desktop()
        known = {w.CurrentNativeWindowHandle for w in d.qq_main_windows()}
        need_peer = main_hwnd is None or bool(peer_main_hwnd)
        if main_hwnd not in known or (peer_main_hwnd and peer_main_hwnd not in known):
            if len(known) > 2 or not known:
                raise UiUnavailable("请在本人 QQ 和肥鱼的 QQ 窗口重新绑定")
            records = [d.own_card(None, hwnd) for hwnd in known]
            matches = [entry for entry in records if entry.account == account]
            peers = [entry for entry in records if entry.account == peer]
            if len(matches) != 1 or (need_peer and len(peers) != 1):
                raise UiUnavailable("无法从已登录的 QQ 资料卡核实两端身份")
            binding = matches[0]
            other = peers[0] if need_peer else None
        else:
            binding = d.own_card(account, main_hwnd, paired_peer=peer)
            other = d.own_card(peer, peer_main_hwnd, paired_peer=account) if peer_main_hwnd else None
        if other and (binding.pid == other.pid or
                      other.pid in (p.pid for p in d.ps.Process(binding.pid).parents()) or
                      binding.pid in (p.pid for p in d.ps.Process(other.pid).parents())):
            raise UiUnavailable("两个 QQ 账号共用进程树，无法隔离音频")
        return cls(d, binding, peer, other)

    def _call_windows(self):
        self.d.check_main(self.binding)
        return self.d.call_windows(self.binding)

    def _voice_surface(self, w):
        title = (w.CurrentName or "").strip()
        if any(word in title for word in ("视频", "群通话", "群聊", "群语音", "多人", "频道")):
            return False
        if any(word in title for word in VOICE_LABELS):
            return True
        if (self._active_element is not None and w.CurrentNativeWindowHandle == self._active_hwnd
                and self.d.a.CompareElements(self._active_element, w)):
            return True
        return any(self.d.named(w, label) for label in VOICE_LABELS)

    def _call_buttons(self, w):
        d = self.d
        # The named UIA Button search follows OhWhale's call_agent.py (MIT,
        # chauko0423/ohwhale-deploy@8988070). Only an unambiguous voice
        # invitation from our paired QQ can pass the checks below.
        buttons = d.list(w, d.a.CreatePropertyCondition(d.u.UIA_ControlTypePropertyId, d.u.UIA_ButtonControlTypeId))
        answers, stops = [], []
        unsupported_mode = False
        for button in buttons:
            label = (button.CurrentName or "").strip()
            classes = (button.CurrentClassName or "").split()
            if "视频" in label and any(word in label for word in ("接", "接受", "关闭", "结束")):
                unsupported_mode = True
            if label in ANSWER_LABELS or "pickup-icon" in classes:
                answers.append(button)
            if label in END_LABELS or "hangup-icon" in classes:
                stops.append(button)
        # Some QQ 9.9.22 controls expose Invoke through a custom UIA element.
        if not stops:
            stops = d.by_class(w, "icon hangup-icon")
        if not answers:
            answers = d.by_class(w, "icon pickup-icon")
        if answers and not unsupported_mode:
            # A video invite can offer voice-only pickup; a group invite
            # can show just the inviter before the other participants join.
            unsupported_mode = any(d.named(w, label) for label in OTHER_INVITES)
        return answers, stops, unsupported_mode

    def _call_state(self, w):
        # QQ replaces the timer text as the seconds tick. A stale element
        # never proves that audio may continue. Only re-read the previously
        # locked call, from a fresh UIA enumeration, for this specific error.
        active = self._active_element
        hwnd = self._active_hwnd
        try:
            return self._read_call_state(w)
        except UIA_COM_ERRORS as error:
            if error.hresult != UIA_E_ELEMENTNOTAVAILABLE:
                raise
        unknown = CallState("unknown")
        if active is None or not hwnd:
            return unknown
        deadline = time.monotonic() + .25
        for _ in range(2):
            time.sleep(.02)
            try:
                if (time.monotonic() >= deadline or w.CurrentNativeWindowHandle != hwnd
                        or not self.d.a.CompareElements(active, w)):
                    break
                windows = self._call_windows()
                if (len(windows) != 1 or windows[0].CurrentNativeWindowHandle != hwnd
                        or not self.d.a.CompareElements(active, windows[0])):
                    break
                state = self._read_call_state(windows[0])
                return state if time.monotonic() < deadline else unknown
            except UIA_COM_ERRORS as error:
                if error.hresult != UIA_E_ELEMENTNOTAVAILABLE:
                    raise
        return unknown

    def _read_call_state(self, w):
        d = self.d
        hwnd = w.CurrentNativeWindowHandle
        if not hwnd or not d.call_owner(w, self.binding) or not self._voice_surface(w):
            return CallState("unknown", hwnd=hwnd)
        answers, stops, unsupported_mode = self._call_buttons(w)
        avatars = d.by_class(w, "avatar-container")
        if unsupported_mode or len(stops) != 1 or len(avatars) != 1:
            return CallState("unknown", hwnd=hwnd)
        if answers:
            if (len(answers) != 1 or (answers[0].CurrentName or "").strip() not in ANSWER_LABELS
                    or not answers[0].CurrentIsEnabled or answers[0].CurrentIsOffscreen):
                return CallState("unknown", hwnd=hwnd)
            # Only a native QQ-number field inside this call's participant
            # identifies the caller. Names, user-written numbers, and chat
            # history are not credentials.
            verified = (self.peer_binding and self.peer_binding.account == self.peer
                        and time.monotonic() < self._incoming_expires and d.profile_numbers(avatars[0]) == {self.peer})
            return CallState("ringing", bool(verified), d.cable_selected(self.binding), hwnd)
        verified = bool(hwnd == self._active_hwnd and self._active_element is not None
                        and d.a.CompareElements(self._active_element, w) and self.peer_binding)
        if verified and self._numeric_inbound:
            numbers = d.profile_numbers(avatars[0])
            # QQ may dismiss the profile after pickup. The same authenticated
            # call window AND original participant control may survive pickup.
            verified = numbers == {self.peer} or (not numbers and self._answered_ring_avatar is not None
                and d.a.CompareElements(self._answered_ring_avatar, avatars[0])
                and bool(d.named(avatars[0], self.peer_binding.nickname)))
            if not numbers and self._answered_call_label is not None:
                from incoming_ring import caller_text
                labels, token = self._answered_call_label
                # A fresh avatar may be rendered after pickup. Only accept the
                # exact recipient-owned private label in the original call.
                verified = caller_text(d, avatars[0]) == token and labels.matches(token)
        elif verified:
            verified = bool(d.named(avatars[0], self._active_label or self.peer_binding.nickname))
        if d.named(w, "等待对方接听..."):
            return CallState("dialing", bool(verified), d.cable_selected(self.binding), hwnd)
        # A live clock is independent evidence that this is past the invitation stage.
        texts = d.list(w, d.a.CreatePropertyCondition(d.u.UIA_ControlTypePropertyId, d.u.UIA_TextControlTypeId))
        connected = any(re.fullmatch(r"(?:\d{1,2}:)?\d{1,2}:\d{2}", (x.CurrentName or "").strip()) for x in texts)
        phase = "connected" if connected else ("connecting" if verified else "unknown")
        return CallState(phase, bool(verified), d.cable_selected(self.binding), hwnd)

    def inspect(self):
        states = [s for w in self._call_windows() if (s := self._call_state(w))]
        if len(states) > 1:
            return CallState("unknown")
        if states:
            return states[0]
        if self._active_hwnd:
            self._ended = True
            self._active_hwnd = 0
            self._active_element = None
            self._active_label = ""
        return CallState("ended" if self._ended else "idle")

    def dial_verified(self, *, before_dial=None):
        from missed_call import verified_bot_target
        if self.peer_binding is None or self.peer != self.peer_binding.account:
            raise UiUnavailable("请先核实本机主号和肥鱼的两个数字 QQ 号")
        if self._call_windows() or self.d.call_windows(self.peer_binding):
            raise UiUnavailable("QQ 已有通话窗口")
        self.d.check_main(self.peer_binding)
        if not self.d.cable_selected(self.binding, open_window=True):
            raise UiUnavailable("请在肥鱼 QQ 的音视频设置中选中 CABLE Output 麦克风")
        # Independent dial requests can use the paired chat. A missed call
        # without a verified recipient chat must use the numeric profile.
        if before_dial is None:
            target = verified_bot_target(self)
            if target is not None:
                return self._dial_chat_header(*target)
        current = self.d.own_card(self.binding.account, self.binding.hwnd, paired_peer=self.peer)
        if (current.pid, current.born) != (self.binding.pid, self.binding.born):
            raise UiUnavailable("肥鱼的 QQ 登录已变化")
        window, panel = self.d.open_peer_card(self.binding, self.peer_binding)
        actions = self.d.named(panel, "音视频通话")
        if (len(actions) != 1 or self._call_windows() or self.d.call_windows(self.peer_binding)
                or not self.d.cable_selected(self.binding) or not self.d.owned(window, self.binding)
                or self.d.profile_numbers(panel) != {self.peer}):
            raise UiUnavailable("呼叫前无法核实对方资料、专线和空闲状态")
        if before_dial is not None:
            before_dial()
        self.d.invoke(actions[0])
        self._lock_outgoing(self.peer_binding.nickname)

    def dial_from_missed(self, watch):
        """Consume an attested missed call and dial from the same QQ chat header."""
        if watch.ui is not self or self.peer_binding is None or self.peer_binding.account != self.peer:
            raise UiUnavailable("未接通话记录与当前 QQ 配对不一致")
        d = self.d
        d.check_main(self.peer_binding)
        if (not d.cable_selected(self.binding, open_window=True) or self._call_windows()
                or d.call_windows(self.peer_binding)):
            raise UiUnavailable("回拨需要两个 QQ 都处于空闲状态，且肥鱼已选专用麦克风")
        target = watch.take_target()
        if target is None:
            # The sender's native call was proven, but its recipient's chat
            # was not. Dial again only through the exact numeric profile.
            return self.dial_verified(before_dial=watch.take_numeric_recheck())
        self._dial_chat_header(*target)

    def _dial_chat_header(self, main, name, recheck):
        d = self.d
        if (not name or not d.a.CompareElements(main, d.check_main(self.binding))
                or main.CurrentNativeWindowHandle != self.binding.hwnd):
            raise UiUnavailable("原来的肥鱼私聊窗口已变化")
        header = d.by_class(main, "chat-header__contact-name")
        if len(header) != 1 or header[0].CurrentName != name:
            raise UiUnavailable("肥鱼的私聊已离开本轮配对好友")
        buttons = []
        for button in d.named(main, "语音通话"):
            if (button.CurrentClassName != "icon-item" or button.CurrentControlType != d.u.UIA_ButtonControlTypeId
                    or not button.CurrentIsEnabled or button.CurrentIsOffscreen):
                continue
            parent = d.a.RawViewWalker.GetParentElement(button)
            if parent and parent.CurrentClassName == "bar-icon normal enable":
                buttons.append(button)
        if len(buttons) != 1:
            raise UiUnavailable("未能在当前好友私聊中核实唯一的语音通话按钮")
        current = d.by_class(main, "chat-header__contact-name")
        if len(current) != 1 or current[0].CurrentName != name or not d.a.CompareElements(header[0], current[0]):
            raise UiUnavailable("准备回拨时肥鱼的好友私聊已切换")
        if self._call_windows() or d.call_windows(self.peer_binding) or not d.cable_selected(self.binding):
            raise UiUnavailable("回拨前通话状态或专用麦克风已变化")
        # The native toolbar can be reused for two friends with the same
        # name. Recheck the originally attested conversation immediately
        # before invoking the button, after all other window/route queries.
        recheck()
        d.invoke(buttons[0])
        self._lock_outgoing(name)

    def _lock_outgoing(self, name):
        # A QQ window can appear before its voice controls and participant
        # are painted. Wait for this exact window, never a replacement call.
        deadline = time.monotonic() + 25
        candidate = None
        self._ended = False
        while time.monotonic() < deadline:
            calls = self._call_windows()
            if len(calls) == 1:
                w = calls[0]
                if candidate is None:
                    candidate = w
                elif not self.d.a.CompareElements(candidate, w):
                    break
                state = self._call_state(w)
                if state.phase in ("ringing", "connected"):
                    # No outgoing waiting state was witnessed on this window.
                    break
                avatars = self.d.by_class(w, "avatar-container")
                if (state.phase == "dialing" and state.mic_is_cable and len(avatars) == 1
                        and self.d.named(avatars[0], name) and time.monotonic() < deadline):
                    self._active_hwnd = w.CurrentNativeWindowHandle
                    self._active_element = w
                    self._active_label = name
                    self._numeric_inbound = False
                    return
            elif calls or candidate is not None:
                break
            time.sleep(.1)
        raise UiUnavailable("已请求通话，但未能核实 QQ 呼出窗口。请在 QQ 中查看电话是否仍在响铃或已接通。")

    def accept_verified(self):
        state = self.inspect()
        if not may_answer(state):
            raise UiUnavailable("当前来电未匹配本轮已核实的主号与专用麦克风")
        windows = self._call_windows()
        if (len(windows) != 1 or windows[0].CurrentNativeWindowHandle != state.hwnd
                or not self.d.owned(windows[0], self.binding) or self._call_state(windows[0]) != state):
            raise UiUnavailable("QQ 来电窗口已经变化")
        w = windows[0]
        buttons, stops, unsupported_mode = self._call_buttons(w)
        if (unsupported_mode or len(stops) != 1 or len(buttons) != 1 or (buttons[0].CurrentName or "").strip() not in ANSWER_LABELS
                or not buttons[0].CurrentIsEnabled or buttons[0].CurrentIsOffscreen):
            raise UiUnavailable("无法确认这通来电的接听按钮")
        self.d.invoke(buttons[0])
        self._active_hwnd = state.hwnd
        self._active_element = w
        self._numeric_inbound = True
        self._answered_ring_avatar = None
        self._answered_call_label = None
        self._active_label = ""
        self._incoming_expires = 0

    def hangup_verified(self):
        state = self.inspect()
        if (not self._active_hwnd or not state.peer_verified or state.hwnd != self._active_hwnd
                or state.phase not in ("connected", "connecting", "dialing")):
            raise UiUnavailable("没有可确认属于当前会话的通话")
        w = self.d.a.ElementFromHandle(state.hwnd)
        answers, button, unsupported_mode = self._call_buttons(w)
        if unsupported_mode or answers or len(button) != 1 or self._call_state(w) != state:
            raise UiUnavailable("无法确认挂断按钮")
        self.d.invoke(button[0])
        self._active_hwnd = 0
        self._active_element = None
        self._active_label = ""
        self._ended = True
