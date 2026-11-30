"""Enter an existing QQ group voice room from its numerically verified chat."""
import re
import time
from dataclasses import dataclass

from friend_note import _PairedFriend, NoteUnavailable
from qq_ui import ACCOUNT, CallState, UIA_COM_ERRORS, UIA_E_ELEMENTNOTAVAILABLE, UiUnavailable


NO_ROOM = "这个群当前没有正在进行的 QQ 语音。"
SELECT_GROUP = "请先在肥鱼的电脑 QQ 中打开指定群的群聊或群资料，再试一次。"
BUSY = "肥鱼的 QQ 已有通话或来电。请等邀请消失或当前通话结束，再从目标群加入。"
CHANGED = "QQ 当前群聊或通话窗口已变化，请重试。"
TIMER = re.compile(r"(?:[0-9]{1,2}:)?[0-9]{1,2}:[0-5][0-9]")


def required(ok, message):
    if not ok:
        raise UiUnavailable(message)


def visible(element):
    return element.CurrentIsEnabled and not element.CurrentIsOffscreen


def ancestor(d, element, cls):
    parent = d.a.RawViewWalker.GetParentElement
    for _ in range(12):
        element = parent(element)
        if not element:
            return None
        if cls in element.CurrentClassName.split():
            return element
    return None


def same(d, a, b):
    return bool(a and b and d.a.CompareElements(a, b))


@dataclass(frozen=True)
class _GroupChat:
    title: object
    aio: object
    name: str

    def matches(self, d, other):
        return self.name == other.name and same(d, self.title, other.title) and same(d, self.aio, other.aio)


def selected_group(d, main):
    titles = [e for e in d.by_class(main, "chat-header__contact-name")
              if e.CurrentControlType == 50000 and visible(e)]
    bars = d.list(main, d.a.CreatePropertyCondition(d.u.UIA_AutomationIdPropertyId, "id-func-bar-group_application"))
    required(len(titles) == len(bars) == 1, SELECT_GROUP)
    title = titles[0]
    header = ancestor(d, title, "chat-header")
    required(same(d, header, ancestor(d, bars[0], "chat-header")), SELECT_GROUP)
    aio = ancestor(d, header, "aio")
    label = d.a.RawViewWalker.GetFirstChildElement(title)
    required(aio and label and label.CurrentName, SELECT_GROUP)
    return _GroupChat(title, aio, label.CurrentName)


def find_banner(d, main, chat):
    parent = d.a.RawViewWalker.GetParentElement
    matches = []
    for button in d.named(main, "立即加入"):
        if (button.CurrentControlType != 50000 or not visible(button)
                or "q-button--primary" not in button.CurrentClassName.split()):
            continue
        node = button
        for cls in ("av-call-btns", "chat-msg-area__tip--top", "chat-msg-area", "group-chat", "aio"):
            node = parent(node)
            if not node or cls not in node.CurrentClassName.split():
                break
        else:
            if same(d, node, chat.aio):
                matches.append(button)
    if len(matches) > 1:
        raise UiUnavailable(CHANGED)
    return matches[0] if matches else None


def profile_button(d, window, group_id, *, roster=False):
    field = "profile__info-uin" if roster else "buddy-profile__header-uid"
    container = "contact-profile" if roster else "buddy-profile"
    action = "profile__contact-chat" if roster else "buddy-profile__contact-chat"
    parent = d.a.RawViewWalker.GetParentElement
    numbers = [e for e in d.named(window, group_id) if e.CurrentControlType == 50020 and visible(e)
               and parent(e) and parent(e).CurrentClassName == field]
    if len(numbers) != 1:
        return None
    panel = ancestor(d, numbers[0], container)
    if not panel:
        return None
    buttons = d.list(panel, d.a.CreatePropertyCondition(d.u.UIA_ControlTypePropertyId, 50000))
    choices = [b for b in buttons if visible(b) and action in b.CurrentClassName.split()
               and (roster or b.CurrentName == "发消息")]
    return choices[0] if len(choices) == 1 else None


class NativeGroupCall:
    def __init__(self, pair_ui, group_id):
        self.d, self.binding = pair_ui.d, pair_ui.binding
        self.peer = pair_ui.peer
        self.group_id = str(group_id)
        required(ACCOUNT.fullmatch(self.group_id), "请输入完整的数字群号。")
        self.root_pid = self.binding.pid
        self.room = None
        self.ended = False
        self.attempted = False

    @classmethod
    def from_pair(cls, pair_ui, group_id):
        return cls(pair_ui, group_id)

    def _check_group(self):
        try:
            client = _PairedFriend(self.binding.account, self.peer)
            client.verify_account()
            group = client.action("get_group_info", {"group_id": int(self.group_id), "no_cache": True})
            member = client.action("get_group_member_info", {"group_id": int(self.group_id),
                                   "user_id": int(self.binding.account), "no_cache": True})
        except NoteUnavailable:
            raise UiUnavailable("SnowLuma 未能确认肥鱼所在的目标群，请检查登录后重试。") from None
        required(isinstance(group, dict) and str(group.get("group_id")) == self.group_id and
                 isinstance(member, dict) and str(member.get("group_id")) == self.group_id and
                 str(member.get("user_id")) == self.binding.account, "未能确认肥鱼是目标群的成员。")

    def _cards(self):
        cards = []
        for window in self.d.windows():
            try:
                if self.d.call_owner(window, self.binding) and window.CurrentName == "资料卡":
                    cards.append(window)
            except UIA_COM_ERRORS as error:
                # QQ notifications can disappear between enumerating top-level
                # windows and reading a property, especially after a new DM.
                if error.hresult != UIA_E_ELEMENTNOTAVAILABLE:
                    raise
        return cards

    def _assert_idle(self):
        required(not self.d.call_windows(self.binding), BUSY)

    def _group_invitation(self, room):
        d = self.d
        if room.CurrentName != "语音通话" or not d.call_owner(room, self.binding):
            return None
        boxes = d.by_class(room, "receiver-info")
        pickup = d.by_class(room, "icon pickup-icon")
        if len(boxes) != 1 or len(pickup) != 1:
            return None
        button = pickup[0]
        if button.CurrentName != "接听" or button.CurrentControlType != 50000 or not visible(button):
            return None
        fields = d.list(boxes[0], d.a.CreatePropertyCondition(d.u.UIA_ControlTypePropertyId, 50020))
        if (len(fields) != 4 or fields[1].CurrentName != "邀请您加入“" or fields[3].CurrentName != "”的语音通话"
                or not fields[0].CurrentName or not fields[2].CurrentName):
            return None
        parent = d.a.RawViewWalker.GetParentElement
        name = parent(fields[0])
        if not (name and name.CurrentClassName == "name" and same(d, parent(name), boxes[0])
                and all(same(d, parent(f), boxes[0]) for f in fields[1:])):
            return None
        return button, fields[0].CurrentName, fields[2].CurrentName

    def _wait_for_idle(self):
        rooms = self.d.call_windows(self.binding)
        if not rooms:
            return
        required(len(rooms) == 1, BUSY)
        original = rooms[0]
        invite = self._group_invitation(original)
        required(invite, BUSY)
        # This popup does not carry a group number. Wait without interacting,
        # then independently verify the target room through its numeric card.
        deadline = time.monotonic() + 65
        while time.monotonic() < deadline:
            time.sleep(.3)
            rooms = self.d.call_windows(self.binding)
            if not rooms:
                return
            required(len(rooms) == 1 and same(self.d, original, rooms[0]), BUSY)
            current = self._group_invitation(rooms[0])
            required(current and current[1:] == invite[1:] and same(self.d, current[0], invite[0]), BUSY)
        raise UiUnavailable(BUSY)

    def _chat_after_card(self):
        # QQ can draw the title before the group-only toolbar on navigation.
        deadline = time.monotonic() + 6
        while True:
            main = self.d.check_main(self.binding)
            try:
                return selected_group(self.d, main)
            except UiUnavailable as exc:
                if str(exc) != SELECT_GROUP or time.monotonic() >= deadline:
                    raise
                time.sleep(.12)

    def _verified_chat(self):
        d = self.d
        main = d.check_main(self.binding)
        # If the operator has already opened the numeric contact roster card,
        # use its local QQ button. Always repeat the proof from the group chat.
        roster = profile_button(d, main, self.group_id, roster=True)
        if roster:
            d.click(main, roster)
            chat = self._chat_after_card()
        else:
            chat = selected_group(d, main)
        main = d.check_main(self.binding)
        cards = self._cards()
        if not cards:
            d.click(main, chat.title, contact_title=True)
        deadline = time.monotonic() + 12
        while True:
            cards = self._cards()
            required(len(cards) <= 1, SELECT_GROUP)
            go = profile_button(d, cards[0], self.group_id) if cards else None
            if go:
                break
            if time.monotonic() >= deadline:
                raise UiUnavailable(SELECT_GROUP)
            time.sleep(.15)
        self._assert_idle()
        required(chat.matches(d, selected_group(d, d.check_main(self.binding))), CHANGED)
        d.invoke(go)
        # The originating card closes even when the same group was already selected.
        deadline = time.monotonic() + 4
        while self._cards():
            if time.monotonic() >= deadline:
                raise UiUnavailable(CHANGED)
            time.sleep(.08)
        current = self._chat_after_card()
        required(chat.name == current.name, CHANGED)
        return current

    def _exit_control(self, room):
        d = self.d
        if (room.CurrentName != "语音通话" or not d.call_owner(room, self.binding)
                or d.by_class(room, "icon pickup-icon") or d.by_class(room, "receiver-info")):
            return None
        leave = [b for b in d.by_class(room, "icon hangup-icon")
                 if b.CurrentName == "退出通话" and b.CurrentControlType == 50000 and visible(b)]
        return leave[0] if len(leave) == 1 else None

    def join_verified(self):
        required(not self.attempted, CHANGED)
        self.attempted = True
        self._check_group()
        self._wait_for_idle()
        d = self.d
        required(d.cable_selected(self.binding, open_window=True), "请先将肥鱼 QQ 的麦克风设为专用音频线。")
        chat = self._verified_chat()
        deadline = time.monotonic() + 1.5
        while True:
            main = d.check_main(self.binding)
            required(chat.matches(d, selected_group(d, main)), CHANGED)
            button = find_banner(d, main, chat)
            if button:
                break
            if time.monotonic() >= deadline:
                raise UiUnavailable(NO_ROOM)
            time.sleep(.1)
        self._assert_idle()
        main = d.check_main(self.binding)
        required(chat.matches(d, selected_group(d, main)) and same(d, button, find_banner(d, main, chat)), CHANGED)
        d.invoke(button)
        # Pin only a new, joined group room produced by our own banner click.
        deadline = time.monotonic() + 8
        candidate = None
        while time.monotonic() < deadline:
            rooms = d.call_windows(self.binding)
            required(len(rooms) <= 1, CHANGED)
            if rooms:
                room = rooms[0]
                required(room.CurrentName == "语音通话" and (candidate is None or same(d, candidate, room)), CHANGED)
                candidate = room
                required(not d.by_class(room, "icon pickup-icon") and not d.by_class(room, "receiver-info"), CHANGED)
                if self._exit_control(room):
                    self.room = room
                    return
            elif candidate is not None:
                raise UiUnavailable(CHANGED)
            time.sleep(.1)
        raise UiUnavailable("QQ 未显示从指定群加入的群语音窗口。")

    def _current_room(self):
        if self.ended or self.room is None:
            return None
        rooms = self.d.call_windows(self.binding)
        if (len(rooms) != 1 or not same(self.d, self.room, rooms[0])
                or not self._exit_control(rooms[0])):
            self.ended = True
            return None
        return rooms[0]

    def inspect(self):
        if self.room is None:
            return CallState("idle")
        room = self._current_room()
        if not room:
            return CallState("ended")
        d = self.d
        labels = d.list(room, d.a.CreatePropertyCondition(d.u.UIA_ControlTypePropertyId, 50020))
        members, timers = 0, 0
        for label in labels:
            try:
                parent = d.a.RawViewWalker.GetParentElement(label)
                kind = parent.CurrentClassName if parent else None
                if kind == "user-info":
                    members += 1
                elif kind == "receiverText" and TIMER.fullmatch(label.CurrentName or ""):
                    timers += 1
            except UIA_COM_ERRORS as exc:
                # QQ replaces individual labels when the timer or member list
                # redraws. Only surviving labels can attest a connected room.
                if exc.hresult != UIA_E_ELEMENTNOTAVAILABLE:
                    raise
        phase = "connected" if members and timers == 1 else "connecting"
        return CallState(phase, True, d.cable_selected(self.binding), int(room.CurrentNativeWindowHandle))

    def hangup_verified(self):
        room = self._current_room()
        if room:
            control = self._exit_control(room)
            required(control, CHANGED)
            self.ended = True
            self.d.invoke(control)
