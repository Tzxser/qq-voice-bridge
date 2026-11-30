"""Observe one new unanswered Windows QQ call from the numerically paired owner."""
import re
import sqlite3
import time

from friend_note import NoteUnavailable
from pairing_chat import ChatPairing
from qq_ui import UIA_COM_ERRORS, UIA_E_ELEMENTNOTAVAILABLE, UiUnavailable


LIST = "q-scroll-view scroll-view--hide-scrollbar ml-container ml-root container"
HEADER = "chat-header__contact-name"
INCOMING = "未接听，点击回拨"
OUTGOING = "已取消，点击重拨"
OUTGOING_TIMEOUT = "对方未接听"
MSG_ID = re.compile(r"[0-9]{19}")


def require(condition, message):
    if not condition:
        raise UiUnavailable(message)


def only(elements, message):
    require(len(elements) == 1, message)
    return elements[0]


def selected_contact(d, main, name):
    candidates = []
    parent = d.a.RawViewWalker.GetParentElement
    for label in d.named(main, name):
        info = parent(label)
        if info and info.CurrentClassName == "item__info":
            content = parent(info)
            row = parent(content) if content else None
            if row and "recent-contact-item--selected" in (row.CurrentClassName or "").split():
                candidates.append(row)
    return only(candidates, "请在两个 QQ 主窗口中都选中对方的私聊。")


def rows_after(previous, current, seen):
    # Virtualized history may discard old rows at the top. It may not lose
    # the tail we observed, move it, or reintroduce a previously seen ID.
    require(previous and current and len(set(current)) == len(current), "无法确认 QQ 聊天末尾的消息。")
    tail = previous[-min(3, len(previous)):]
    require(tail[-1] in current, "QQ 聊天末尾已经变化，请重新等候。")
    end = current.index(tail[-1]) + 1
    require(current[max(0, end-len(tail)):end] == tail, "QQ 聊天记录缺少连续的末端标记。")
    appended = current[end:]
    require(not seen.intersection(appended), "QQ 重新显示了已见过的历史消息。")
    return appended


def system_card(d, row, message, outgoing):
    """Return None for non-call messages, or a boolean for a native call result."""
    role = "self" if outgoing else "others"
    other = "others" if outgoing else "self"
    def card_class(side):
        click = "self" if side == "self" else "other"
        return f"msg-content-container container--{side} av-message__container can-click--{click}"
    if d.by_class(message, card_class(other)):
        return False
    nodes = d.by_class(message, card_class(role))
    if not nodes:
        return None
    if len(nodes) != 1:
        return False
    node = nodes[0]
    parent = node
    for name in ("message-content__wrapper", "message-container message-container--" + role +
                 (" message-container--align-right" if outgoing else ""), "message", "ml-item"):
        parent = d.a.RawViewWalker.GetParentElement(parent)
        if not parent or parent.CurrentClassName != name:
            return False
    if not d.a.CompareElements(parent, row):
        return False
    def controls(kind):
        return d.list(node, d.a.CreatePropertyCondition(d.u.UIA_ControlTypePropertyId, kind))
    images, labels = controls(d.u.UIA_ImageControlTypeId), controls(d.u.UIA_TextControlTypeId)
    accepted = (OUTGOING, OUTGOING_TIMEOUT) if outgoing else (INCOMING,)
    return len(images) == len(labels) == 1 and labels[0].CurrentName in accepted


class _Chat:
    def __init__(self, d, binding, peer):
        self.d, self.binding = d, binding
        main = d.check_main(binding)
        self.header = only(d.by_class(main, HEADER), "请在两个 QQ 主窗口中都打开对方的私聊。")
        self.name = self.header.CurrentName
        require(self.name, "无法识别当前私聊。")
        self.selected = selected_contact(d, main, self.name)
        self.list = only(d.by_class(main, LIST), "未找到 QQ 私聊的消息列表。")
        self.ids = tuple(self.snapshot())
        require(bool(self.ids), "请在两个私聊中都打开已有记录的最新位置。")
        self.seen = set(self.ids)

    def snapshot(self):
        d = self.d
        main = d.check_main(self.binding)
        title = only(d.by_class(main, HEADER), "QQ 已离开原来的私聊。")
        chat = only(d.by_class(main, LIST), "QQ 已离开原来的消息列表。")
        require(d.a.CompareElements(title, self.header) and title.CurrentName == self.name
                and d.a.CompareElements(selected_contact(d, main, self.name), self.selected)
                and d.a.CompareElements(chat, self.list), "QQ 当前私聊或选中的联系人已变化。")
        scroll = chat.GetCurrentPattern(d.u.UIA_ScrollPatternId)
        require(scroll, "无法确认 QQ 消息列表位于最新位置。")
        scrolling = scroll.QueryInterface(d.u.IUIAutomationScrollPattern)
        percent = scrolling.CurrentVerticalScrollPercent
        require(percent == 100.0 or (not scrolling.CurrentVerticallyScrollable and percent == -1.0),
                "请保持两个私聊均停在最新消息处。")
        rows = {}
        # The Chromium UIA control view can omit ml-item; its raw parent is
        # accessible from the presentation of each actual message.
        for message in d.by_class(chat, "message"):
            row = d.a.RawViewWalker.GetParentElement(message)
            require(row and row.CurrentClassName == "ml-item", "QQ 消息行结构已变化。")
            key = row.CurrentAutomationId
            require(key and MSG_ID.fullmatch(key) and key not in rows, "消息行缺少唯一的 QQ 标记。")
            rows[key] = (row, message)
        return rows

    def updates(self, outgoing):
        observed = ()
        for attempt in range(2):
            try:
                rows = self.snapshot()
                current = tuple(rows)
                added = rows_after(self.ids, current, self.seen)
                require(added[:len(observed)] == observed, "QQ 重绘后未保留本次新消息，请重新等候。")
                observed = added
                results = [system_card(self.d, *rows[key], outgoing) for key in added]
                break
            except UIA_COM_ERRORS as error:
                if attempt or error.hresult != UIA_E_ELEMENTNOTAVAILABLE:
                    raise
                time.sleep(.02)
        # Re-reading a stale QQ row must start from the same verified tail.
        # Commit the cursor only after every new row has been classified.
        self.ids = current
        self.seen.update(current)
        return [result for result in results if result is not None]

    def target(self, expires, check_peer, accept_receiver=None):
        def check_added(rows, added):
            results = [system_card(self.d, *rows[key], False) for key in added]
            calls = [result for result in results if result is not None]
            if accept_receiver:
                accept_receiver(calls)
            else:
                require(not calls, "QQ 目标聊天内已有另一通电话。")
        main = self.d.check_main(self.binding)
        rows = self.snapshot()
        original = tuple(rows)
        added = rows_after(self.ids, original, self.seen)
        check_added(rows, added)
        used = False
        def recheck():
            nonlocal used
            require(not used and time.monotonic() <= expires, "配对拨号资格已失效或已使用。")
            used = True
            check_peer()
            rows = self.snapshot()
            # Even if Chromium recycled same-name header and selection objects,
            # this exact account-scoped tail must still precede any newer rows.
            newer = rows_after(original, tuple(rows), set(original))
            check_added(rows, newer)
            require(self.d.a.CompareElements(main, self.d.check_main(self.binding))
                    and time.monotonic() <= expires, "拨号窗口或资格已变化。")
        return main, self.name, recheck


def open_numeric_chat(d, binding, peer, card, *, enrolled=None):
    window, panel = card
    require(d.owned(window, binding) and window.CurrentNativeWindowHandle != binding.hwnd
            and d.profile_numbers(panel) == {peer.account} and not d.named(panel, "编辑资料"),
            "无法从 QQ 好友资料确认配对的数字账号。")
    button = only(d.named(panel, "发消息"), "QQ 好友资料未提供唯一的发消息按钮。")
    require(button.CurrentControlType == d.u.UIA_ButtonControlTypeId
            and button.CurrentClassName == "q-button q-button--primary q-button--middle"
            and d.a.CompareElements(d.a.RawViewWalker.GetParentElement(button), panel),
            "无法确认此按钮对应已核实的好友。")
    require(d.profile_numbers(panel) == {peer.account} and d.owned(window, binding),
            "数字好友资料在打开私聊前发生了变化。")
    # The button opens the peer conversation. No chat message is composed.
    d.invoke(button)
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        foreground = d.user.GetForegroundWindow() == binding.hwnd
        if (foreground or enrolled is not None) and not d.visible_friend_card(binding, peer):
            main = d.check_main(binding)
            headers = d.by_class(main, HEADER)
            if len(headers) == 1 and headers[0].CurrentControlType == d.u.UIA_ButtonControlTypeId:
                name = headers[0].CurrentName
                if ((foreground and name == peer.nickname) or (enrolled is not None and enrolled.key == (binding.account,peer.account)
                        and enrolled.matches(name,refresh=True))):
                    chat = _Chat(d, binding, peer)
                    if chat.name == name and d.a.CompareElements(chat.header, headers[0]):
                        return chat
        time.sleep(.09)
    raise UiUnavailable("QQ 主窗口未打开已核实数字好友的私聊。")


def open_manager_chat(d, binding, peer, enrolled):
    """Open the exact numeric friend's chat via QQ's own manager and profile."""
    mark = enrolled.enrolled_name()
    require(enrolled.key == (binding.account,peer.account) and mark, "尚未核实当前数字好友的私有备注。")
    existing = d.visible_friend_card(binding,peer)
    if existing:
        return open_numeric_chat(d,binding,peer,existing,enrolled=enrolled)
    with d.friend_manager(binding) as window, d.manager_friend(window,binding,peer) as row:
        def check():
            rows = d.by_class(window,"table__row")
            require(d.call_owner(window,binding) and d._manager_search(window).CurrentValue == peer.account
                    and len(rows)==1 and d.a.CompareElements(rows[0],row)
                    and d._manager_nickname_matches(row,peer.nickname) and d._remark_cell(row)[1]==mark
                    and not d.call_windows(binding) and not d.call_windows(peer),
                    "数字好友搜索或当前通话已经变化。")
        menu_class = "q-context-menu q-context-menu__mixed-type"
        check()
        require(not d.by_class(window,menu_class), "请先关闭好友管理器中的菜单。")
        row.QueryInterface(d.u.IUIAutomationElement3).ShowContextMenu()
        deadline = time.monotonic()+2
        while time.monotonic() < deadline:
            menus = d.by_class(window,menu_class)
            if len(menus)==1 and menus[0].CurrentControlType==d.u.UIA_MenuControlTypeId:
                items = d.named(menus[0],"查看资料")
                if (len(items)==1 and items[0].CurrentControlType==d.u.UIA_MenuItemControlTypeId
                        and items[0].CurrentClassName=="q-context-menu-item q-context-menu-item--normal"
                        and d.a.CompareElements(d.a.RawViewWalker.GetParentElement(items[0]),menus[0])):
                    check()
                    d.invoke(items[0])
                    break
            time.sleep(.06)
        else:
            raise UiUnavailable("该数字好友的原生菜单未提供可核实的查看资料入口。")
        deadline=time.monotonic()+5
        while time.monotonic()<deadline:
            card=d.visible_friend_card(binding,peer)
            if card:
                return open_numeric_chat(d,binding,peer,card,enrolled=enrolled)
            time.sleep(.1)
    raise UiUnavailable("好友管理器未打开包含配对 QQ 号的资料卡。")


def verified_bot_target(ui):
    """Read a completed QQ chat pairing for an independently authorized outgoing call."""
    if not ui.peer_binding or ui.peer_binding.account != ui.peer:
        return None
    try:
        if ui.d.call_windows(ui.binding) or ui.d.call_windows(ui.peer_binding):
            return None
        return ChatPairing.bound_bot_target(ui, _Chat(ui.d, ui.binding, ui.peer_binding))
    except (UiUnavailable, OSError):
        return None


class MissedCallWatch:
    """Anchor the owner's QQ chat through its target's numeric profile. poll() is read-only."""
    @classmethod
    def arm(cls, ui):
        peer = ui.peer_binding
        require(peer and peer.account == ui.peer and peer.account != ui.binding.account
                and peer.pid != ui.binding.pid, "请先在本机验证两个独立的 QQ 账号。")
        d = ui.d
        require(not d.call_windows(peer) and not d.call_windows(ui.binding), "请先结束已有的 QQ 通话。")
        try:
            receiver = None
            receiver_card = d.visible_friend_card(ui.binding, peer)
            if receiver_card:
                try:
                    receiver = open_numeric_chat(d, ui.binding, peer, receiver_card)
                except UiUnavailable:
                    pass
            sender_card = d.open_peer_card(peer, ui.binding)
            sender = open_numeric_chat(d, peer, ui.binding, sender_card)
            require(not (receiver and receiver.updates(False)) and not sender.updates(True)
                    and not d.call_windows(peer) and not d.call_windows(ui.binding),
                    "准备期间出现通话记录，请重新等候。")
            watch = cls(ui, receiver, sender)
            if receiver is None:
                try:
                    candidate = _Chat(d, ui.binding, peer)
                    watch.pairing = ChatPairing.prepare(ui, sender, candidate)
                    watch.candidate = candidate
                    watch.check_pairing(immediate=True, recover=True)
                except (UiUnavailable, NoteUnavailable, OSError, sqlite3.Error):
                    pass
            require(not sender.updates(True) and not d.call_windows(peer) and not d.call_windows(ui.binding),
                    "准备期间出现了新的通话，请重新等候。")
            watch.last_poll = time.monotonic()
            watch.deadline = watch.last_poll + 120
            return watch
        except UiUnavailable:
            raise
        except Exception:
            raise UiUnavailable("无法读取配对的 QQ 私聊控件。") from None

    def __init__(self, ui, receiver, sender):
        self.ui = ui
        self.receiver, self.sender = receiver, sender
        self.pairing = self.candidate = None
        self.owner_window = None
        self.pending_window = None
        self.pending_since = None
        self.finished_at = None
        self.confirmed_at = None
        self._numeric_check = None
        self.got_sent = self.got_received = self.done = False
        self.last_poll = time.monotonic()
        self.deadline = self.last_poll + 120

    def poll(self):
        if self.done:
            return False
        try:
            return self._poll()
        except UiUnavailable:
            self.done = True
            raise
        except UIA_COM_ERRORS as error:
            self.done = True
            raise UiUnavailable(f"本轮 QQ 控件读取中断（UIA 0x{error.hresult & 0xffffffff:08X}），请重新等候。") from None
        except Exception as error:
            self.done = True
            raise UiUnavailable(f"QQ 窗口或消息列表读取中断（{type(error).__name__}），请重新等候。") from None

    def _poll(self):
        now = time.monotonic()
        require(now <= self.deadline and now - self.last_poll < 8, "QQ 通话观察已中断或到时。")
        self.last_poll = now
        d = self.ui.d
        calls = d.call_windows(self.ui.peer_binding)
        require(len(calls) <= 1, "主号出现多个通话窗口。")
        if calls:
            w = calls[0]
            require(self.finished_at is None and d.call_owner(w, self.ui.peer_binding)
                    and w.CurrentName in ("", "QQ", "语音通话") and w.CurrentNativeWindowHandle,
                    "不能确认本轮主号的一对一语音呼出窗口。")
            if self.pending_window is None:
                self.pending_window, self.pending_since = w, now
            require(d.a.CompareElements(self.pending_window, w), "主号已经切换了通话。")
            avatars = d.by_class(w, "avatar-container")
            text_nodes = d.a.CreatePropertyCondition(d.u.UIA_ControlTypePropertyId, d.u.UIA_TextControlTypeId)
            labels = [node.CurrentName for node in d.list(w, text_nodes)]
            require(not d.by_class(w, "icon pickup-icon") and not any(
                label and (re.fullmatch(r"(?:\d{1,2}:)?\d{1,2}:\d{2}", label)
                           or label in ("拒接来电", "对方已拒绝", "已拒绝", "已接通", "视频通话", "视频来电"))
                for label in labels), "本轮并非主号未接通的语音呼叫。")
            names = [node.CurrentName for a in avatars for node in d.list(a, text_nodes) if node.CurrentName]
            require(len(avatars) <= 1 and (not names or names == [self.sender.name]),
                    "主号语音窗口显示了不同的通话对象。")
            ready = (w.CurrentName == "语音通话" and names == [self.sender.name]
                     and len(d.by_class(w, "icon hangup-icon")) == 1 and "等待对方接听..." in labels)
            if ready:
                self.owner_window = w
            else:
                require(self.owner_window is None and now - self.pending_since <= 3,
                        "主号通话对象、语音类型或未接状态无法核实。")
        elif self.owner_window is not None and self.finished_at is None:
            self.finished_at = now
        elif self.pending_window is not None and self.owner_window is None:
            raise UiUnavailable("主号的呼出窗口在核验前已消失。")
        if self.finished_at is not None:
            require(now - self.finished_at <= 20, "没有及时取得主号本轮的未接通话记录。")
        sent = self.sender.updates(True)
        received = self.receiver_results()
        self.check_pairing()
        if sent or received:
            require(self.owner_window is not None and sent in ([], [True])
                    and not (sent and self.got_sent),
                    "出现不同方向、拒接、已接或无法对应本轮的通话记录。")
            self.got_sent |= bool(sent)
            self.accept_receiver(received)
        if self.finished_at is None or not self.got_sent:
            return False
        require(not d.call_windows(self.ui.peer_binding) and not d.call_windows(self.ui.binding),
                "通话尚未结束，无法确认本轮漏接。")
        self.done = True
        self.confirmed_at = time.monotonic()
        return True

    def check_pairing(self, *, immediate=False, recover=False):
        if self.pairing is None:
            return
        try:
            if self.pairing.confirmed(self.sender, self.candidate, immediate=immediate, recover=recover):
                rows = self.candidate.snapshot()
                self.candidate.ids = tuple(rows)
                self.candidate.seen.update(rows)
                self.receiver = self.candidate
                self.pairing = self.candidate = None
        except (UiUnavailable, NoteUnavailable, OSError, sqlite3.Error):
            self.pairing = self.candidate = None

    def receiver_results(self):
        if self.receiver is not None:
            try:
                return self.receiver.updates(False)
            except (UiUnavailable, OSError):
                # The independent receiver is optional. If its original chat
                # is lost, force a new numeric lookup before dialing.
                self.receiver = None
        return []

    def accept_receiver(self, records):
        if records:
            require(self.owner_window is not None and not self.got_received and records == [True],
                    "小号出现了其他通话记录。")
            self.got_received = True

    def take_target(self):
        confirmed = self.confirmed_at
        self.confirmed_at = None
        require(confirmed is not None and time.monotonic() - confirmed <= 8,
                "本轮漏接回拨资格未确认、已失效或已使用。")
        try:
            ui, d = self.ui, self.ui.d
            require(not self.sender.updates(True)
                    and not d.call_windows(ui.peer_binding) and not d.call_windows(ui.binding),
                    "配对私聊或通话情况有变，请重新等候。")
            self.check_pairing(immediate=True)
            records = self.receiver_results()
            def check_peer():
                require(not self.sender.updates(True) and not d.call_windows(ui.peer_binding)
                        and not d.call_windows(ui.binding), "主号私聊或通话情况已经变化。")
            if self.receiver is None:
                self._numeric_check = self.sender.target(confirmed + 8, check_peer)[2]
                return None
            self.accept_receiver(records)
            return self.receiver.target(confirmed + 8, check_peer, self.accept_receiver)
        except UiUnavailable:
            raise
        except Exception:
            raise UiUnavailable("无法重新确认本轮配对私聊。") from None

    def take_numeric_recheck(self):
        check, self._numeric_check = self._numeric_check, None
        require(check is not None, "本轮数字资料卡回拨资格未确认或已使用。")
        return check
