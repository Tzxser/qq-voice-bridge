"""One local binding message per configured account pair, independent of any call."""
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing

from friend_note import NoteUnavailable, _PairedFriend
from qq_ui import UiUnavailable


ROW_ID = re.compile(r"[0-9]{19}")


def receipt_id(value):
    return str(value) if type(value) in (int, str) and re.fullmatch(r"-?[1-9][0-9]*", str(value)) else None


class ChatPairing:
    def __init__(self, friend):
        self.friend = friend
        self.key = friend.account, friend.peer
        self.db = friend.root / "native-call/chat-pairing.sqlite3"
        self.next_check = 0
        self.next_recovery = 0

    @classmethod
    def prepare(cls, ui, owner_chat, bot_chat):
        peer = ui.peer_binding
        if (not peer or peer.account != ui.peer or bot_chat.binding != ui.binding
                or owner_chat.binding != peer):
            raise UiUnavailable("请在两个 QQ 主窗口中选中相互的好友私聊。")
        friend = _PairedFriend(ui.binding.account, peer.account)
        friend.verify_account()
        if bot_chat.name != peer.nickname and (not bot_chat.name or bot_chat.name != friend.roster()[0]):
            raise UiUnavailable("肥鱼当前聊天的名称和数字好友的昵称、备注均不相符。")
        owner_chat.snapshot()
        bot_chat.snapshot()
        pairing = cls(friend)
        pairing.issue(bot_chat.ids, owner_chat.ids)
        return pairing

    def connection(self):
        conn = sqlite3.connect(self.db, timeout=3)
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("""CREATE TABLE IF NOT EXISTS chat_pairing (
            bot TEXT NOT NULL, owner TEXT NOT NULL, nonce TEXT NOT NULL UNIQUE,
            receipt TEXT, bot_baseline TEXT NOT NULL, owner_baseline TEXT NOT NULL,
            bot_row TEXT, owner_row TEXT, PRIMARY KEY(bot,owner))""")
        return conn

    @staticmethod
    def message(nonce):
        return "LIFE 本机 QQ 通话配对，无需回复。编号 " + nonce

    def issue(self, bot_ids, owner_ids):
        # Commit the attempt BEFORE submitting it. A lost response, a killed
        # process or another controller can only resume the same nonce.
        nonce = secrets.token_hex(16)
        if not all(ids and all(ROW_ID.fullmatch(x) for x in ids) for ids in (bot_ids, owner_ids)):
            raise UiUnavailable("配对聊天缺少原生消息锚点。")
        with closing(self.connection()) as conn, conn:
            inserted = conn.execute("""INSERT INTO chat_pairing(bot,owner,nonce,bot_baseline,owner_baseline)
                VALUES(?,?,?,?,?) ON CONFLICT(bot,owner) DO NOTHING""",
                (*self.key, nonce, json.dumps(bot_ids[-3:]), json.dumps(owner_ids[-3:]))).rowcount
        if not inserted:
            return
        try:
            self.friend.verify_account()
            response = self.friend.action("send_private_msg", {"user_id": int(self.friend.peer),
                "message": [{"type": "text", "data": {"text": self.message(nonce)}}]})
        except (NoteUnavailable, OSError):
            return
        receipt = receipt_id(response.get("message_id")) if isinstance(response, dict) else None
        if receipt is not None:
            self.remember_receipt(nonce, receipt)

    def remember_receipt(self, nonce, receipt):
        with closing(self.connection()) as conn, conn:
            conn.execute("""UPDATE chat_pairing SET receipt=? WHERE bot=? AND owner=?
                AND nonce=? AND receipt IS NULL""", (receipt, *self.key, nonce))

    def recover_receipt(self, nonce):
        # Only inspect history for the two configured accounts. Never resend.
        now = time.monotonic()
        if now < self.next_recovery:
            return False
        self.next_recovery = now + 60
        self.friend.verify_account()
        history = self.friend.action("get_friend_msg_history", {"user_id": int(self.friend.peer), "count": 50})
        records = history.get("messages", []) if isinstance(history, dict) else []
        matches = []
        for record in records:
            if (not isinstance(record, dict) or record.get("message_type") != "private"
                    or not isinstance(record.get("sender"), dict)
                    or str(record["sender"].get("user_id")) != self.friend.account):
                continue
            if record.get("target_id") and str(record["target_id"]) != self.friend.peer:
                continue
            if record.get("message") == [{"type": "text", "data": {"text": self.message(nonce)}}]:
                matches.append(receipt_id(record.get("message_id")))
        if len(matches) == 1 and matches[0]:
            self.remember_receipt(nonce, matches[0])
            return True
        return False

    @staticmethod
    def native_row(chat, marker, outgoing, baseline, recorded):
        """Find the literal in an ordinary first-party bubble of the required direction."""
        rows = chat.snapshot()
        d = chat.d
        matches = d.named(chat.list, marker)
        if not matches:
            return None
        if len(matches) != 1 or matches[0].CurrentControlType != d.u.UIA_TextControlTypeId:
            raise UiUnavailable("配对文字在当前私聊中不唯一。")
        obj = matches[0]
        side = "self" if outgoing else "others"
        direction = " message-container--self message-container--align-right" if outgoing else ""
        for name in ("message-content mix-message__inner",
                     f"msg-content-container container--{side} mix-message__container",
                     "message-content__wrapper", f"message-container{direction} message-container--mix-or-markdown",
                     "message", "ml-item"):
            obj = d.a.RawViewWalker.GetParentElement(obj)
            if not obj or obj.CurrentClassName != name:
                raise UiUnavailable("配对文字的原生来源或收发方向不符。")
        key = obj.CurrentAutomationId
        if key not in rows or not d.a.CompareElements(rows[key][0], obj):
            raise UiUnavailable("配对信息不在当前聊天的消息列表内。")
        if recorded:
            if recorded != key:
                raise UiUnavailable("配对文字和本机保存的原生记录不符。")
        else:
            tail = tuple(json.loads(baseline))
            ids = tuple(rows)
            if not tail or tail[-1] not in ids:
                return None
            end = ids.index(tail[-1]) + 1
            if ids[max(0, end-len(tail)):end] != tail or key not in ids[end:]:
                return None
        return key

    def confirmed(self, owner_chat, bot_chat, *, immediate=False, recover=False):
        now = time.monotonic()
        if not immediate and now < self.next_check:
            return False
        self.next_check = now + 4
        with closing(self.connection()) as conn:
            if self.previously_bound(conn, bot_chat):
                return True
            record = conn.execute("""SELECT nonce, receipt, bot_baseline, owner_baseline,
                bot_row, owner_row FROM chat_pairing WHERE bot=? AND owner=?""", self.key).fetchone()
        if not record:
            return False
        nonce, receipt, bot_tail, owner_tail, bot_row, owner_row = record
        if (not re.fullmatch("[a-f0-9]{32}", nonce)
                or not (receipt_id(receipt) or (recover and self.recover_receipt(nonce)))):
            return False
        marker = self.message(nonce)
        owner = self.native_row(owner_chat, marker, False, owner_tail, owner_row)
        bot = self.native_row(bot_chat, marker, True, bot_tail, bot_row)
        # Compatibility with delayed official QQ clients: each side may be
        # attested separately. Once stored, its ID can never be overwritten.
        if not ((bot and not bot_row) or (owner and not owner_row)):
            return bool(bot and bot_row == bot and owner_row)
        with closing(self.connection()) as conn, conn:
            conn.execute("""UPDATE chat_pairing SET bot_row=coalesce(bot_row,?),
                owner_row=coalesce(owner_row,?) WHERE bot=? AND owner=? AND nonce=?""",
                (bot, owner, *self.key, nonce))
            stored = conn.execute("SELECT bot_row,owner_row FROM chat_pairing WHERE bot=? AND owner=?",
                                  self.key).fetchone()
        return bool(bot is not None and stored[0] == bot and stored[1] and (owner is None or stored[1] == owner))

    def previously_bound(self, conn, bot_chat):
        """Read a completed, locally attested pair and check its original QQ row again."""
        if not conn.execute("""SELECT 1 FROM sqlite_master WHERE type='table'
                AND name='verified_chat_messages'""").fetchone():
            return False
        data = conn.execute("""SELECT text,receipt,bot_row,owner_row FROM verified_chat_messages
            WHERE bot=? AND owner=?""", self.key).fetchone()
        if data is None:
            return False
        marker, receipt, bot_row, owner_row = data
        if (not isinstance(marker, str) or not 20 <= len(marker) <= 180 or not receipt_id(receipt)
                or not ROW_ID.fullmatch(bot_row or "") or not ROW_ID.fullmatch(owner_row or "")):
            return False
        return self.native_row(bot_chat, marker, True, None, bot_row) == bot_row

    @classmethod
    def bound_bot_target(cls, ui, bot_chat):
        """Return the currently re-attested chat or None. Never create, send or repair a pairing."""
        peer = ui.peer_binding
        if (not peer or peer.account != ui.peer or bot_chat.binding != ui.binding
                or peer.pid == ui.binding.pid):
            return None
        try:
            friend = _PairedFriend(ui.binding.account, peer.account)
            friend.verify_account()
            if bot_chat.name != peer.nickname and (not bot_chat.name or bot_chat.name != friend.roster()[0]):
                return None
            p = cls(friend)
            if not p.db.is_file():
                return None
            with closing(sqlite3.connect(p.db.as_uri()+"?mode=ro", uri=True, timeout=1)) as conn:
                proven = p.previously_bound(conn, bot_chat)
                if not proven:
                    record = conn.execute("""SELECT nonce,receipt,bot_row,owner_row FROM chat_pairing
                        WHERE bot=? AND owner=?""", p.key).fetchone()
                    if record:
                        nonce, receipt, bot_row, owner_row = record
                        proven = (isinstance(nonce, str) and re.fullmatch("[a-f0-9]{32}", nonce)
                                  and receipt_id(receipt) and ROW_ID.fullmatch(bot_row or "")
                                  and ROW_ID.fullmatch(owner_row or "")
                                  and p.native_row(bot_chat, p.message(nonce), True, None, bot_row) == bot_row)
            if proven:
                def idle():
                    if ui.d.call_windows(ui.binding) or ui.d.call_windows(ui.peer_binding):
                        raise UiUnavailable("QQ 已开始另一通电话。")
                return bot_chat.target(time.monotonic() + 8, idle)
        except (NoteUnavailable, UiUnavailable, OSError, sqlite3.Error):
            pass
        return None
