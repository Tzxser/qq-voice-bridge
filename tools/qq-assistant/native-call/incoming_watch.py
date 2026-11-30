"""Watch new, first-party missed-call cards in one already authenticated QQ friend chat."""
from contextlib import closing
from datetime import datetime, timedelta
import hashlib
import json
import re
import sqlite3
import time

from friend_note import _PairedFriend
from missed_call import HEADER, _Chat, open_manager_chat, open_numeric_chat, rows_after, system_card
from pairing_chat import ChatPairing, ROW_ID, receipt_id
from qq_ui import UIA_COM_ERRORS, UIA_E_ELEMENTNOTAVAILABLE, UiUnavailable


def require(condition, message):
    if not condition:
        raise UiUnavailable(message)


def message_minute(d, message):
    # A quoted message can carry its own timestamps. Only the actual QQ
    # row's timestamp, a direct child of its 'message', dates this card.
    fields = d.by_class(message, "message__timestamp no-copy")
    fields = [field for field in fields
              if d.a.CompareElements(d.a.RawViewWalker.GetParentElement(field), message)]
    if not fields:
        return None
    if len(fields) != 1:
        return ""
    text = d.list(fields[0], d.a.CreatePropertyCondition(
        d.u.UIA_ControlTypePropertyId, d.u.UIA_TextControlTypeId))
    return (text[0].CurrentName or "").strip() if len(text) == 1 else ""


def fresh_minute(label, began, now):
    match = re.fullmatch(r"(?:(今天|昨天)\s*)?([01]?\d|2[0-3]):([0-5]\d)", label or "")
    if not match:
        return False
    current = datetime.fromtimestamp(now)
    minute = current.replace(hour=int(match[2]), minute=int(match[3]), second=0, microsecond=0)
    if match[1] == "昨天" or (not match[1] and minute > current):
        minute -= timedelta(days=1)
    stamp = minute.timestamp()
    return began <= stamp <= now and now - stamp <= 100


def missed_preview(d, selected):
    # Inspect only QQ's own selected-contact metadata, never message text
    # from another chat. The summary and the time share a native item__info.
    for summary in ("[语音通话] 未接听，点击回拨", "[视频通话] 未接听，点击回拨"):
        labels = d.named(selected, summary)
        if len(labels) != 1:
            continue
        parent = d.a.RawViewWalker.GetParentElement
        wrapper = parent(labels[0])
        if not wrapper or wrapper.CurrentClassName != "summary-main text-ellipsis":
            continue
        info = parent(wrapper)
        content = parent(info) if info else None
        item = parent(content) if content else None
        if (not info or info.CurrentClassName != "item__info" or not content or not item
                or "item__content" not in (content.CurrentClassName or "").split()
                or not d.a.CompareElements(item, selected)):
            continue
        fields = d.list(selected, d.a.CreatePropertyCondition(d.u.UIA_ControlTypePropertyId, d.u.UIA_TextControlTypeId))
        clocks = []
        for field in fields:
            wrapper = parent(field)
            if (wrapper and wrapper.CurrentClassName == "secondary-info text-ellipsis"
                    and d.a.CompareElements(parent(wrapper), info)):
                clocks.append((field.CurrentName or "").strip())
        if len(clocks) == 1:
            return summary, clocks[0]
    return None


def fresh_card(d, rows, card, began, now, preview=None):
    # Consecutive QQ rows share a timestamp until the next time divider.
    # A previous divider is only a lower bound, never evidence of a newer
    # time than it actually displays. Reject unrecognised/date-only labels.
    keys = tuple(rows)
    for key in reversed(keys[:keys.index(card) + 1]):
        label = message_minute(d, rows[key][1])
        if label is None:
            continue
        fresh = fresh_minute(label, began, now)
        if key == card or fresh:
            return fresh
        break
    return bool(preview and keys[-1] == card and fresh_minute(preview[1], began, now))


def confirmed_owner_end(ui, friend, began, now):
    # Optional corroboration for a *local* outgoing window that QQ leaves
    # briefly on screen after writing both missed/cancelled native records.
    # This path is never required for a phone call with both PCs idle.
    db = ChatPairing(friend)
    if not db.db.is_file():
        return False
    d = ui.d
    header = d.by_class(d.check_main(ui.peer_binding), HEADER)
    if len(header) != 1 or header[0].CurrentName != ui.binding.nickname:
        return False
    sender = _Chat(d, ui.peer_binding, ui.binding)
    with closing(sqlite3.connect(db.db.as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
        markers = []
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='verified_chat_messages'").fetchone():
            markers.extend(conn.execute("""SELECT text,receipt,owner_row FROM verified_chat_messages
                WHERE bot=? AND owner=?""", db.key))
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='chat_pairing'").fetchone():
            for nonce, receipt, row in conn.execute("""SELECT nonce,receipt,owner_row FROM chat_pairing
                    WHERE bot=? AND owner=?""", db.key):
                if re.fullmatch("[a-f0-9]{32}", nonce or ""):
                    markers.append((db.message(nonce), receipt, row))
    if not any(isinstance(text, str) and 20 <= len(text) <= 180 and receipt_id(receipt)
               and ROW_ID.fullmatch(key or "") and db.native_row(sender, text, False, None, key) == key
               for text, receipt, key in markers):
        return False
    rows = sender.snapshot()
    key = next(reversed(rows), None)
    return bool(key and system_card(d, *rows[key], True) is True and fresh_card(d, rows, key, began, now))


def claim(directory, binding, peer, card):
    key = (binding.account, peer, card)
    with closing(sqlite3.connect(directory / "received-calls.sqlite3", timeout=2)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS received_calls(
            bot TEXT NOT NULL, owner TEXT NOT NULL, native_id TEXT NOT NULL, seen INTEGER NOT NULL,
            PRIMARY KEY(bot,owner,native_id))""")
        now = int(time.time())
        db.execute("DELETE FROM received_calls WHERE seen < ?", (now - 7 * 86400,))
        return db.execute("INSERT OR IGNORE INTO received_calls VALUES(?,?,?,?)", (*key, now)).rowcount == 1


def window_session(ui):
    return json.dumps([(binding.pid, binding.born, binding.hwnd)
                       for binding in (ui.binding, ui.peer_binding)])


def contact_identity(ui, chat):
    d = ui.d
    parent = d.a.RawViewWalker.GetParentElement
    title = parent(chat.header)
    panel = parent(title) if title else None
    if (not panel or title.CurrentClassName != "panel-header__title"
            or "chat-header" not in (panel.CurrentClassName or "").split()):
        return None
    for label, feature in (("发起群聊","id-func-bar-group_building"),("语音通话","id-func-bar-telephone")):
        buttons = d.named(panel,label)
        if len(buttons)!=1:
            return None
        button = buttons[0]
        item = parent(button)
        bar = parent(item) if item else None
        action = parent(bar) if bar else None
        if (button.CurrentControlType != d.u.UIA_ButtonControlTypeId or button.CurrentClassName != "icon-item"
                or not item or item.CurrentAutomationId != feature or not bar or bar.CurrentClassName != "func-bar-native func-bar-top"
                or not action or action.CurrentClassName != "panel-header__action" or not d.a.CompareElements(parent(action),panel)):
            return None
    # Runtime IDs identify UIA elements within the current Windows desktop.
    # A private account-scoped label and the bound QQ process/window are
    # also required; an ID by itself is not an enduring contact credential.
    rid = tuple(chat.selected.GetRuntimeId())
    if 2 <= len(rid) <= 32 and all(type(n) is int for n in rid):
        return json.dumps(rid)
    return None


def attested_contact(directory, ui, chat, labels, *, issue=False):
    if not labels.matches(chat.name,refresh=True):
        return False
    contact = contact_identity(ui,chat)
    if not contact:
        return False
    path = directory / "received-calls.sqlite3"
    keys = ui.binding.account, ui.peer, window_session(ui), contact
    if issue:
        with closing(sqlite3.connect(path,timeout=2)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS attested_contact(bot TEXT,owner TEXT,windows TEXT,
                         contact TEXT,PRIMARY KEY(bot,owner))""")
            db.execute("INSERT OR REPLACE INTO attested_contact VALUES(?,?,?,?)",keys)
        return True
    if not path.is_file():
        return False
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=2)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='attested_contact'").fetchone():
            return False
        return bool(db.execute("""SELECT 1 FROM attested_contact WHERE bot=? AND owner=? AND windows=? AND contact=?""",keys).fetchone())


def remember_tail(directory, ui, ids):
    tail = ids[-3:]
    if len(tail) != 3 or len(set(tail)) != 3 or not all(re.fullmatch(r"[0-9]{19}", key) for key in tail):
        return
    with closing(sqlite3.connect(directory / "received-calls.sqlite3", timeout=2)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS receiver_tail(
            bot TEXT NOT NULL, owner TEXT NOT NULL, windows TEXT NOT NULL,
            first TEXT NOT NULL, second TEXT NOT NULL, third TEXT NOT NULL,
            PRIMARY KEY(bot,owner))""")
        db.execute("INSERT OR REPLACE INTO receiver_tail VALUES(?,?,?,?,?,?)",
                   (ui.binding.account, ui.peer, window_session(ui), *tail))


def matches_tail(directory, ui, ids):
    path = directory / "received-calls.sqlite3"
    if not path.is_file():
        return False
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='receiver_tail'").fetchone():
            return False
        tail = db.execute("""SELECT first,second,third FROM receiver_tail
            WHERE bot=? AND owner=? AND windows=?""", (ui.binding.account, ui.peer, window_session(ui))).fetchone()
    if not tail or len(set(tail)) != 3 or not all(isinstance(s, str) and re.fullmatch(r"[0-9]{19}", s) for s in tail):
        return False
    if tail[0] not in ids:
        return False
    offset = ids.index(tail[0])
    return tuple(ids[offset:offset + 3]) == tail


def handoff(directory, ui, ids, *, issue=False):
    # The attended menu and the passive worker run in different processes.
    # Pass a single expiring fingerprint from the exact numeric profile, not
    # a durable binding to an unobserved ID or a display name.
    path = directory / "received-calls.sqlite3"
    if len(ids) < 3 or (not issue and not path.is_file()):
        return False
    keys = (ui.binding.account, ui.peer, window_session(ui))
    def digest(tail):
        return hashlib.sha256(":".join(tail).encode("ascii")).hexdigest()
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        if issue:
            db.execute("""CREATE TABLE IF NOT EXISTS receiver_handoff(
                bot TEXT NOT NULL, owner TEXT NOT NULL, windows TEXT NOT NULL, digest TEXT NOT NULL,
                expires REAL NOT NULL, PRIMARY KEY(bot,owner))""")
            db.execute("INSERT OR REPLACE INTO receiver_handoff VALUES(?,?,?,?,?)",
                       (*keys, digest(ids[-3:]), time.time() + 60))
            return True
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='receiver_handoff'").fetchone():
            return False
        record = db.execute("""SELECT digest,expires FROM receiver_handoff
            WHERE bot=? AND owner=? AND windows=?""", keys).fetchone()
        if not record or not 0 <= record[1] - time.time() <= 60:
            return False
        if not any(digest(ids[i:i + 3]) == record[0] for i in range(len(ids) - 2)):
            return False
        return db.execute("""DELETE FROM receiver_handoff WHERE bot=? AND owner=?
            AND windows=? AND digest=? AND expires=?""", (*keys, *record)).rowcount == 1


class _Ticket:
    def __init__(self, watch, native_id):
        self.ui = watch.ui
        self.watch = watch
        self.native_id = native_id
        self.deadline = time.monotonic() + 8
        self.used = False

    def take_target(self):
        require(not self.used, "本轮未接回拨已使用。")
        self.used = True
        watch = self.watch
        def validate():
            require(not watch.closed and watch.enabled() and time.monotonic() <= self.deadline,
                    "自动回拨已停止或本轮资格已过期。")
            watch.idle()
            watch.online()
            rows = watch.chat.snapshot()
            original = rows.get(self.native_id)
            require(original and system_card(self.ui.d, *original, False) is True,
                    "原来电记录或配对私聊已经变化。")
        validate()
        return watch.chat.target(self.deadline, validate)


class ReceiverWatch:
    @classmethod
    def arm(cls, ui, directory, *, is_enabled=lambda: True, attended=False):
        from call_label import CallLabel
        peer = ui.peer_binding
        require(peer and peer.account == ui.peer and peer.account != ui.binding.account and
                peer.pid != ui.binding.pid and is_enabled(), "请先启用通话并核实配对的账号。")
        friend = _PairedFriend(ui.binding.account, peer.account)
        friend.verify_account()
        main = ui.d.check_main(ui.binding)
        header = ui.d.by_class(main, HEADER)
        chat = None
        numeric = False
        previous_binding = False
        labels = CallLabel(ui,directory)
        if len(header) == 1 and header[0].CurrentName and (
                header[0].CurrentName == peer.nickname or header[0].CurrentName == friend.roster()[0]
                or labels.matches(header[0].CurrentName,refresh=True)):
            candidate = _Chat(ui.d, ui.binding, peer)
            previous_binding = (matches_tail(directory,ui,candidate.ids) or handoff(directory,ui,candidate.ids)
                                or ChatPairing.bound_bot_target(ui,candidate) is not None)
            if previous_binding or attested_contact(directory,ui,candidate,labels):
                chat = candidate
        if chat is None and attended and is_enabled():
            # This may show QQ's profile to the person who explicitly
            # started the listener. A background reconnect must stay passive.
            require(not ui.d.call_windows(ui.binding) and not ui.d.call_windows(peer),
                    "请在两端没有通话时核对好友资料。")
            selected_name = labels.enrolled_name()
            if selected_name:
                try:
                    chat = open_manager_chat(ui.d,ui.binding,peer,labels)
                except (UiUnavailable,) + UIA_COM_ERRORS:
                    card = ui.d.open_peer_card(ui.binding, peer, display=selected_name)
                    chat = open_numeric_chat(ui.d,ui.binding,peer,card,enrolled=labels)
            else:
                card = ui.d.open_peer_card(ui.binding, peer, display=friend.roster()[0])
                chat = open_numeric_chat(ui.d, ui.binding, peer, card, enrolled=labels)
            numeric = True
        require(chat is not None, "请在肥鱼 QQ 中打开已配对的好友私聊，或点 5 重新核实数字资料。")
        watch = cls(ui, chat, friend, directory, is_enabled)
        watch.online()
        watch.idle()
        # Binding and service verification can take time. Start strictly
        # after those complete, with everything already displayed as history.
        tail = tuple(chat.snapshot())
        rows_after(chat.ids, tail, chat.seen)
        chat.ids = tail
        chat.seen = set(chat.ids)
        watch.preview = missed_preview(ui.d, chat.selected)
        if numeric and is_enabled():
            handoff(directory, ui, tail, issue=True)
        if (numeric or previous_binding) and is_enabled():
            attested_contact(directory,ui,chat,labels,issue=True)
        watch.started = watch.last_wall = time.time()
        watch.last_poll = watch.last_online = time.monotonic()
        return watch

    def __init__(self, ui, chat, friend, directory, enabled):
        self.ui, self.chat, self.friend = ui, chat, friend
        self.directory, self.enabled = directory, enabled
        self.started = self.last_wall = time.time()
        self.last_poll = self.last_online = time.monotonic()
        self.closed = False
        self._notice = None
        self.preview = None

    @property
    def ready(self):
        return not self.closed and int(time.time() / 60) > int(self.started / 60)

    def take_notice(self):
        notice, self._notice = self._notice, None
        return notice

    def idle(self):
        d = self.ui.d
        d.check_main(self.ui.peer_binding)
        require(not d.call_windows(self.ui.binding) and not d.call_windows(self.ui.peer_binding),
                "两端有通话正在进行。")

    def online(self):
        self.friend.verify_account()
        status = self.friend.action("get_status", {})
        require(isinstance(status, dict) and status.get("online") is True,
                "QQ 连接尚未就绪。")

    def read_rows(self):
        try:
            return self.chat.snapshot()
        except UiUnavailable as error:
            if str(error) not in ("请保持两个私聊均停在最新消息处。", "QQ 当前私聊或选中的联系人已变化。"):
                raise
        except UIA_COM_ERRORS as error:
            if error.hresult != UIA_E_ELEMENTNOTAVAILABLE:
                raise
        # QQ can replace the selected row/header or briefly auto-scroll when
        # appending a call. Re-bind only on the original authenticated tail.
        old = self.chat
        require(len(old.ids) >= 3, "QQ 消息列表重绘后缺少连续的末端标记。")
        for delay in (.1, .25, .4):
            time.sleep(delay)
            require(self.enabled(), "自动回拨已停止。")
            main = self.ui.d.check_main(self.ui.binding)
            headers = self.ui.d.by_class(main, HEADER)
            require(len(headers) == 1 and headers[0].CurrentName == old.name, "QQ 已离开原来的私聊。")
            try:
                replacement = _Chat(self.ui.d, self.ui.binding, self.ui.peer_binding)
                rows = replacement.snapshot()
            except UiUnavailable as error:
                if str(error) == "请保持两个私聊均停在最新消息处。":
                    continue
                raise
            except UIA_COM_ERRORS as error:
                if error.hresult == UIA_E_ELEMENTNOTAVAILABLE:
                    continue
                raise
            rows_after(old.ids, tuple(rows), old.seen)
            replacement.ids, replacement.seen = old.ids, old.seen
            self.chat = replacement
            return rows
        raise UiUnavailable("请保持两个私聊均停在最新消息处。")

    def wait_for_close(self, key, current):
        ui, d = self.ui, self.ui.d
        original = [d.call_windows(ui.binding), d.call_windows(ui.peer_binding)]
        if not any(original):
            return True
        if any(len(windows) > 1 for windows in original):
            return False
        deadline = time.monotonic() + 3
        peer_end = None
        def ending(w, binding, other):
            nonlocal peer_end
            if not d.call_owner(w, binding) or w.CurrentName not in ("语音通话", "视频通话"):
                return False
            avatars = d.by_class(w, "avatar-container")
            if len(avatars) != 1 or not d.named(avatars[0], other.nickname):
                return False
            labels = [node.CurrentName or "" for node in d.list(w, d.a.CreatePropertyCondition(
                d.u.UIA_ControlTypePropertyId, d.u.UIA_TextControlTypeId))]
            if d.by_class(w, "icon pickup-icon") or any(
                    re.fullmatch(r"(?:\d{1,2}:)?\d{1,2}:\d{2}", label) or
                    label in ("对方已拒绝", "已拒绝", "已接通") for label in labels):
                return False
            if any(label in ("通话已结束", "通话已取消", "已挂断", "已取消", "对方未接听", "无人接听")
                   for label in labels):
                return True
            if binding is ui.peer_binding and "等待对方接听..." in labels:
                if peer_end is None:
                    peer_end = confirmed_owner_end(ui, self.friend, self.started, time.time())
                return peer_end
            return False

        for _ in range(16):
            if not self.enabled() or time.monotonic() >= deadline:
                return False
            for windows, binding, other in zip(original, (ui.binding, ui.peer_binding), (ui.peer_binding, ui.binding)):
                if windows and not ending(windows[0], binding, other):
                    return False
            time.sleep(.15)
            if not self.enabled() or time.monotonic() >= deadline:
                return False
            rows = self.read_rows()
            more = rows_after(current, tuple(rows), set(current))
            if (key not in rows or system_card(d, *rows[key], False) is not True
                    or any(system_card(d, *rows[k], False) is not None for k in more)):
                return False
            remaining = [d.call_windows(ui.binding), d.call_windows(ui.peer_binding)]
            if not any(remaining):
                return time.monotonic() < deadline
            if any(w and (len(w) != 1 or not old or not d.a.CompareElements(w[0], old[0]))
                   for old, w in zip(original, remaining)):
                return False
            original = remaining
        return False

    def poll(self):
        try:
            try:
                return self._poll()
            except UIA_COM_ERRORS as error:
                if error.hresult != UIA_E_ELEMENTNOTAVAILABLE:
                    raise
                # Retry a read on the same bound object and unchanged
                # committed cursor. A replaced chat still fails identity or
                # continuity checks and is never treated as a new call.
                time.sleep(.05)
                return self._poll()
        except Exception:
            self.closed = True
            raise

    def _poll(self):
        now, wall = time.monotonic(), time.time()
        require(not self.closed and self.enabled() and 0 <= now - self.last_poll < 8 and
                0 <= wall - self.last_wall < 8, "等候已中断，请重新核对私聊。")
        self.last_poll, self.last_wall = now, wall
        if now - self.last_online >= 5:
            self.online()
            self.last_online = now
        rows = self.read_rows()
        current = tuple(rows)
        added = rows_after(self.chat.ids, current, self.chat.seen)
        results = [(key, result) for key in added
                   if (result := system_card(self.ui.d, *rows[key], False)) is not None]
        previous_preview = self.preview
        preview = missed_preview(self.ui.d, self.chat.selected) if added else previous_preview
        fresh = False
        if len(results) == 1 and results[0][1] is True:
            key = results[0][0]
            exact_preview = (preview if preview != previous_preview and key == current[-1]
                             and tuple(self.read_rows()) == current else None)
            fresh = fresh_card(self.ui.d, rows, key, self.started, wall, exact_preview)
        idle = not fresh or self.wait_for_close(results[0][0], current)
        if added:
            remember_tail(self.directory, self.ui, current)
        self.preview = preview
        self.chat.ids = current
        self.chat.seen.update(added)
        if len(results) != 1 or results[0][1] is not True:
            return None
        key = results[0][0]
        if not fresh:
            self._notice = "unconfirmed_time"
            return None
        if not idle:
            self._notice = "busy"
            return None
        self.online()
        if not self.enabled() or not claim(self.directory, self.ui.binding, self.ui.peer, key):
            return None
        return _Ticket(self, key)
