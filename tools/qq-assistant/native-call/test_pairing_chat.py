"""Isolated accounts, UIA trees and temporary local databases only."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from pairing_chat import ChatPairing
from qq_ui import UiUnavailable
from test_missed_call import Desktop, Element


def ids(n):
    return [f"{i:019d}" for i in range(n, n+5)]


def bubble(chat, row_id, text, outgoing, nested=False):
    row = Element(classes="ml-item", parent=chat.list)
    row.CurrentAutomationId = row_id
    msg = Element(classes="message", parent=row)
    side = "self" if outgoing else "others"
    direction = " message-container--self message-container--align-right" if outgoing else ""
    container = Element(classes=f"message-container{direction} message-container--mix-or-markdown", parent=msg)
    wrapper = Element(classes="message-content__wrapper", parent=container)
    outer = Element(classes=f"msg-content-container container--{side} mix-message__container", parent=wrapper)
    inner = Element(classes="message-content mix-message__inner", parent=outer)
    if nested:
        inner = Element(classes="quote", parent=inner)
    Element(name=text, kind=50020, parent=inner)
    chat.rows[row_id] = (row, msg)


def client(d, baseline):
    chat = SimpleNamespace(d=d, list=Element(), rows={n: (Element(), Element()) for n in baseline})
    chat.snapshot = lambda: chat.rows
    return chat


class PairingTests(TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        root = Path(self.folder.name)
        (root / "native-call").mkdir()
        self.friend = Mock(account="111111", peer="222222", root=root)
        self.friend.action.return_value = {"message_id": -1000}
        self.p = ChatPairing(self.friend)
        self.bot_base, self.owner_base = ids(10), ids(30)
        self.bot, self.owner = client(Desktop(), self.bot_base), client(Desktop(), self.owner_base)

    def issue(self):
        self.p.issue(self.bot_base, self.owner_base)
        return self.friend.action.call_args.args[1]["message"][0]["data"]["text"]

    def test_concurrent_issuers_and_restart_send_exactly_once(self):
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda _: ChatPairing(self.friend).issue(self.bot_base, self.owner_base), range(10)))
        ChatPairing(self.friend).issue(self.bot_base, self.owner_base)
        self.friend.action.assert_called_once()
        action, params = self.friend.action.call_args.args
        self.assertEqual((action, params["user_id"]), ("send_private_msg", int(self.friend.peer)))

    def test_prepare_accepts_current_numeric_friend_remark_but_not_unrelated_chats(self):
        bot = SimpleNamespace(account=self.friend.account)
        owner = SimpleNamespace(account=self.friend.peer, nickname="主号")
        ui = SimpleNamespace(binding=bot, peer_binding=owner, peer=self.friend.peer)
        self.bot.binding, self.owner.binding = bot, owner
        self.bot.ids, self.owner.ids = self.bot_base, self.owner_base
        self.friend.roster.return_value = ("本人的备注", "profile", 0)
        with patch("pairing_chat._PairedFriend", return_value=self.friend):
            self.bot.name = "另一个会话"
            with self.assertRaises(UiUnavailable):
                ChatPairing.prepare(ui, self.owner, self.bot)
            self.friend.action.assert_not_called()
            self.bot.name = "本人的备注"
            ChatPairing.prepare(ui, self.owner, self.bot)
            self.friend.action.assert_called_once()

    def test_ambiguous_send_never_retried_and_recovery_reads_only_paired_history(self):
        self.friend.action.side_effect = OSError("lost response")
        marker = self.issue()
        self.friend.action.side_effect = None
        self.friend.action.return_value = {"messages": [{"message_type": "private", "sender": {"user_id": 111111},
            "target_id": 222222, "message_id": -321, "message": [{"type": "text", "data": {"text": marker}}]}]}
        self.p.issue(self.bot_base, self.owner_base)
        self.assertFalse(self.p.confirmed(self.owner, self.bot, immediate=True, recover=True))
        self.assertEqual([call.args[0] for call in self.friend.action.call_args_list],
                         ["send_private_msg", "get_friend_msg_history"])
        with closing(self.p.connection()) as conn:
            self.assertEqual(conn.execute("SELECT receipt FROM chat_pairing").fetchone(), ("-321",))

    def test_untrusted_receipt_or_changed_accounts_do_not_reuse_binding(self):
        self.friend.action.side_effect = OSError("lost response")
        marker = self.issue()
        self.friend.action.side_effect = None
        self.friend.action.return_value = {"messages": [{"message_type": "private", "sender": {"user_id": 111111},
            "target_id": 333333, "message_id": -321, "message": [{"type": "text", "data": {"text": marker}}]}]}
        self.assertFalse(self.p.confirmed(self.owner, self.bot, immediate=True, recover=True))
        with closing(self.p.connection()) as conn:
            self.assertIsNone(conn.execute("SELECT receipt FROM chat_pairing").fetchone()[0])
        other = Mock(account="111111", peer="333333", root=self.friend.root)
        self.assertFalse(ChatPairing(other).confirmed(self.owner, self.bot, immediate=True))
        other.action.assert_not_called()

    def test_delayed_second_gui_can_resume_but_local_native_id_must_match(self):
        marker = self.issue()
        bid, oid = ids(60)[0], ids(70)[0]
        bubble(self.owner, oid, marker, False)
        self.assertFalse(self.p.confirmed(self.owner, self.bot, immediate=True))
        self.owner = client(Desktop(), ids(80))  # owner-side proof already persisted
        bubble(self.bot, bid, marker, True)
        resumed = ChatPairing(self.friend)
        self.assertTrue(resumed.confirmed(self.owner, self.bot, immediate=True))
        self.assertTrue(resumed.confirmed(self.owner, self.bot, immediate=True))
        self.bot = client(Desktop(), self.bot_base)
        bubble(self.bot, ids(100)[0], marker, True)
        with self.assertRaises(UiUnavailable):
            resumed.confirmed(self.owner, self.bot, immediate=True)

    def test_read_only_preverified_target_requires_same_row_and_complete_pair(self):
        marker = self.issue()
        bot_id, owner_id = ids(60)[0], ids(70)[0]
        bubble(self.bot, bot_id, marker, True)
        peer = SimpleNamespace(account=self.friend.peer, nickname="主号", pid=2)
        binding = SimpleNamespace(account=self.friend.account, pid=1)
        ui = SimpleNamespace(binding=binding, peer=peer.account, peer_binding=peer, d=Mock())
        self.bot.name, self.bot.binding = peer.nickname, binding
        ui.d.check_main.return_value = "numeric-bot-main"
        final_check = Mock()
        self.bot.target = Mock(return_value=("numeric-bot-main", "主号", final_check))
        with patch("pairing_chat._PairedFriend", return_value=self.friend):
            self.assertIsNone(ChatPairing.bound_bot_target(ui, self.bot))
            bubble(self.owner, owner_id, marker, False)
            self.assertTrue(self.p.confirmed(self.owner, self.bot, immediate=True))
            self.friend.action.reset_mock()
            self.assertEqual(ChatPairing.bound_bot_target(ui, self.bot), ("numeric-bot-main", "主号", final_check))
            self.friend.action.assert_not_called()

    def test_independently_stored_pair_rejects_copy_with_different_native_id(self):
        self.issue()
        marker = "LIFE " + "a"*32
        bot_id, owner_id = ids(60)[0], ids(70)[0]
        bubble(self.bot, bot_id, marker, True)
        with closing(self.p.connection()) as conn, conn:
            conn.execute("""CREATE TABLE verified_chat_messages(bot,owner,text,receipt,bot_row,owner_row,
                PRIMARY KEY(bot,owner))""")
            conn.execute("INSERT INTO verified_chat_messages VALUES(?,?,?,?,?,?)",
                         (*self.p.key, marker, "-1", bot_id, owner_id))
        self.assertTrue(self.p.confirmed(self.owner, self.bot, immediate=True))
        self.bot = client(Desktop(), self.bot_base)
        bubble(self.bot, ids(100)[0], marker, True)
        with self.assertRaises(UiUnavailable):
            self.p.confirmed(self.owner, self.bot, immediate=True)

    def test_no_first_attestation_from_older_row_wrong_side_quote_or_duplicate(self):
        marker = self.issue()
        for kind in ("older", "other", "quoted", "duplicate", "copied"):
            self.bot = client(Desktop(), self.bot_base if kind != "older" else ids(100))
            text = marker if kind != "copied" else marker[:-1]+"other"
            bubble(self.bot, ids(60)[0], text, kind != "other", nested=kind == "quoted")
            if kind == "duplicate":
                bubble(self.bot, ids(70)[0], marker, True)
            with self.subTest(kind=kind):
                if kind in ("older", "copied"):
                    self.assertFalse(self.p.confirmed(self.owner, self.bot, immediate=True))
                else:
                    with self.assertRaises(UiUnavailable):
                        self.p.confirmed(self.owner, self.bot, immediate=True)
