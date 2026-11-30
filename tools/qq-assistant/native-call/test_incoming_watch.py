import datetime
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from incoming_watch import ReceiverWatch, _Ticket, attested_contact, claim, fresh_card, handoff, matches_tail, message_minute, missed_preview
from qq_ui import UiUnavailable
from test_missed_call import Desktop, Element, INCOMING, native_result


def row(label=INCOMING, stamp=None, *, outgoing=False, fake=False):
    original, message = native_result(outgoing, label, ordinary_text=fake)
    if stamp is not None:
        field = Element(classes="message__timestamp no-copy", parent=message)
        Element(name=stamp, kind=50020, parent=field)
    return original, message


class ReceiverTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        date = datetime.datetime(2026, 11, 29, 12, 1, 12)
        self.wall = date.timestamp()
        self.clock = self.enterContext(patch("incoming_watch.time.time", return_value=self.wall))
        self.mono = self.enterContext(patch("incoming_watch.time.monotonic", return_value=120.0))
        self.d = Desktop()
        self.d.check_main = Mock()
        self.d.call_windows = Mock(return_value=[])
        self.d.call_owner = Mock(return_value=False)
        self.bot = SimpleNamespace(account="543211", nickname="bot", hwnd=25, pid=133, born=100.5)
        self.peer = SimpleNamespace(account="123456", nickname="peer", hwnd=26, pid=134, born=101.2)
        self.ui = SimpleNamespace(d=self.d, binding=self.bot, peer=self.peer.account, peer_binding=self.peer)
        self.rows = {"1000000000000000001": row("旧消息", fake=True)}
        self.chat = Mock(ids=tuple(self.rows), seen=set(self.rows), selected=Element())
        self.chat.snapshot.side_effect = lambda: dict(self.rows)
        self.friend = Mock()
        self.friend.action.return_value = {"online": True}
        self.friend.roster.return_value = ("peer", "profile", 1)
        self.enabled = Mock(return_value=True)
        self.w = ReceiverWatch(self.ui, self.chat, self.friend, self.folder, self.enabled)
        self.w.started = self.wall - 19

    def add(self, **kwargs):
        key = str(int(next(reversed(self.rows))) + 1)
        self.rows[key] = row(**kwargs)
        return key

    def test_new_native_card_creates_single_use_ticket_and_rechecks_before_button(self):
        key = self.add(stamp="12:01")
        ticket = self.w.poll()
        self.assertIs(ticket.ui, self.ui)
        self.assertEqual(ticket.native_id, key)
        self.assertIsNone(self.w.poll())
        self.chat.target.side_effect = lambda expires, validate: ("window", "peer", validate)
        target = ticket.take_target()
        target[2]()
        self.assertFalse(claim(self.folder, self.bot, self.ui.peer, key))
        with self.assertRaises(UiUnavailable):
            ticket.take_target()
        self.enabled.return_value = False
        with self.assertRaises(UiUnavailable):
            target[2]()

    def test_only_genuine_incoming_missed_single_card(self):
        for extra in ({"fake": True}, {"outgoing": True}, {"label": "通话时长 01:12"},
                      {"label": "已拒绝"}, {"label":"已取消，点击重拨"}):
            self.add(stamp="12:01", **extra)
            self.assertIsNone(self.w.poll())
            self.assertIsNone(self.w.take_notice())
        self.add(stamp="12:01")
        self.add(stamp="12:01")
        self.assertIsNone(self.w.poll())
        self.assertIsNone(self.w.poll())

    def test_undated_row_requires_recent_trusted_earlier_qq_timestamp(self):
        self.add(stamp="11:58")
        key = self.add()
        self.assertFalse(fresh_card(self.d, self.rows, key, self.wall-3600, self.wall))
        self.add(stamp="12:01", fake=True)
        key = self.add()
        self.assertTrue(fresh_card(self.d, self.rows, key, self.wall-19, self.wall))
        self.assertFalse(fresh_card(self.d, self.rows, key, self.wall-2, self.wall))
        last = next(iter(self.rows))
        self.assertFalse(fresh_card(self.d, self.rows, last, self.wall-3600, self.wall))
        key = self.add(stamp="昨天 12:01")
        self.assertFalse(fresh_card(self.d, self.rows, key, self.wall-3600, self.wall))

    def test_quoted_or_user_typed_timestamp_is_not_a_native_timestamp(self):
        _, msg = row(fake=True)
        quoted = Element(classes="quoted-message", parent=msg)
        field = Element(classes="message__timestamp no-copy", parent=quoted)
        Element(name="12:01", kind=50020, parent=field)
        self.assertIsNone(message_minute(self.d, msg))

    def test_no_backfill_on_warmup_connection_gap_or_switch(self):
        self.w.started = self.wall
        self.add(stamp="12:01")
        self.assertFalse(self.w.ready)
        self.assertIsNone(self.w.poll())
        self.assertEqual(self.w.take_notice(), "unconfirmed_time")
        self.assertIsNone(self.w.take_notice())
        self.w.started -= 19
        self.assertTrue(self.w.ready)
        self.assertIsNone(self.w.poll())
        self.add(stamp="12:01")
        self.mono.return_value = 132.0
        with self.assertRaises(UiUnavailable):
            self.w.poll()
        self.assertTrue(self.w.closed)
        self.mono.return_value = 120.0
        with self.assertRaises(UiUnavailable):
            self.w.poll()

    def test_disabled_offline_or_active_call_never_retried_later(self):
        for event in ("switch", "offline", "busy", "disabled"):
            with self.subTest(event=event):
                w = ReceiverWatch(self.ui, self.chat, self.friend, self.folder, self.enabled)
                w.started = self.wall-19
                self.add(stamp="12:01")
                if event == "switch":
                    self.chat.snapshot.side_effect = UiUnavailable("switched")
                self.friend.action.return_value = {"online": event != "offline"}
                self.d.call_windows.return_value = [object()] if event=="busy" else []
                self.enabled.return_value = event != "disabled"
                if event == "busy":
                    self.assertIsNone(w.poll())
                    self.assertEqual(w.take_notice(), "busy")
                    self.assertFalse(w.closed)
                    self.d.call_windows.return_value = []
                    self.assertIsNone(w.poll())
                else:
                    with self.assertRaises(UiUnavailable):
                        w.poll()
                    self.assertTrue(w.closed)
                self.chat.snapshot.side_effect = lambda: dict(self.rows)
                self.chat.ids = tuple(self.rows)
                self.chat.seen.update(self.rows)

    def test_ticket_lost_card_or_expired_not_consumed_as_a_dial(self):
        key = self.add(stamp="12:01")
        stale = _Ticket(self.w,key)
        self.mono.return_value += 10
        with self.assertRaises(UiUnavailable):
            stale.take_target()
        replaced = _Ticket(self.w,key)
        self.rows[key] = row(fake=True)
        with self.assertRaises(UiUnavailable):
            replaced.take_target()
        self.chat.target.assert_not_called()

    def test_duplicate_remains_claimed_after_new_watcher_or_duplicate_delivery(self):
        key = self.add(stamp="12:01")
        first = self.w.poll()
        self.assertIsNotNone(first)
        self.assertFalse(claim(self.folder, self.bot, self.ui.peer, key))
        second_chat = Mock(ids=(next(iter(self.rows)),), seen={next(iter(self.rows))}, selected=Element())
        second_chat.snapshot.side_effect = lambda: dict(self.rows)
        second = ReceiverWatch(self.ui, second_chat, self.friend, self.folder, self.enabled)
        second.started = self.wall-19
        self.assertIsNone(second.poll())

    def test_tail_tracks_only_contiguous_fresh_rows_in_original_qq_windows(self):
        self.add(fake=True)
        self.add(fake=True)
        self.chat.ids = tuple(self.rows)
        self.assertIsNone(self.w.poll())
        self.assertFalse(matches_tail(self.folder, self.ui, self.chat.ids))
        self.add(fake=True)
        self.assertIsNone(self.w.poll())
        before, one, two, three = self.chat.ids
        self.assertTrue(matches_tail(self.folder, self.ui, (one,two,three)))
        self.assertFalse(matches_tail(self.folder, self.ui, (before,one,two)))
        self.assertFalse(matches_tail(self.folder, self.ui, (one,before,two,three)))
        self.peer.born += 1
        self.assertFalse(matches_tail(self.folder, self.ui, (one,two,three)))
        self.peer.born -= 1
        self.rows = {str(i): row(fake=True) for i in range(10,14)}
        with self.assertRaises(UiUnavailable):
            self.w.poll()
        self.assertTrue(matches_tail(self.folder, self.ui, (one,two,three)))

    def test_attended_number_confirmation_handoff_is_one_shot_and_expires(self):
        self.add(fake=True)
        self.add(fake=True)
        ids = tuple(self.rows)
        self.chat.ids, self.chat.seen = ids, set(ids)
        self.d.check_main.return_value = "main"
        original = Mock(return_value="card")
        private=Mock()
        private.matches.side_effect = lambda title,**kw: title=="精确的配对备注"
        private.enrolled_name.return_value = "精确的配对备注"
        with patch("incoming_watch._PairedFriend", return_value=self.friend), \
             patch("call_label.CallLabel",return_value=private), \
             patch.object(self.d, "by_class", return_value=[SimpleNamespace(CurrentName="精确的配对备注")]), \
             patch.object(self.d, "open_peer_card", original, create=True), \
             patch("incoming_watch._Chat", return_value=self.chat), \
             patch("incoming_watch.open_numeric_chat", return_value=self.chat) as open_friend, \
             patch("incoming_watch.ChatPairing.bound_bot_target", return_value=None):
            with self.assertRaises(UiUnavailable):
                ReceiverWatch.arm(self.ui, self.folder)
            original.assert_not_called()
            ReceiverWatch.arm(self.ui, self.folder, attended=True)
            open_friend.assert_called_once()
            self.assertIs(open_friend.call_args.kwargs["enrolled"],private)
            original.assert_called_once_with(self.bot,self.peer,display="精确的配对备注")
            ReceiverWatch.arm(self.ui, self.folder)
            with self.assertRaises(UiUnavailable):
                ReceiverWatch.arm(self.ui, self.folder)
            original.assert_called_once()
        self.assertFalse(matches_tail(self.folder, self.ui, ids))
        self.assertTrue(handoff(self.folder, self.ui, ids, issue=True))
        self.assertFalse(handoff(self.folder, self.ui, tuple(reversed(ids))))
        self.clock.return_value += 61
        self.assertFalse(handoff(self.folder, self.ui, ids))

    def test_latest_native_card_can_use_matching_selected_contact_clock(self):
        content = Element(classes="item__content item-dragging-over", parent=self.chat.selected)
        info = Element(classes="item__info", parent=content)
        summary = Element(classes="summary-main text-ellipsis", parent=info)
        label = Element(name="[语音通话] 未接听，点击回拨", kind=50020, parent=summary)
        field = Element(classes="secondary-info text-ellipsis", parent=info)
        Element(name="12:01", kind=50020, parent=field)
        self.add(label="旧消息", stamp="11:59", fake=True)
        key = self.add()
        self.assertEqual(missed_preview(self.d,self.chat.selected), (label.CurrentName, "12:01"))
        self.assertEqual(self.w.poll().native_id, key)
        self.add()
        self.assertIsNone(self.w.poll())  # unchanged preview can be for the previous call
        self.assertEqual(self.w.take_notice(),"unconfirmed_time")
        self.w.preview = None
        self.add(stamp="11:59")  # explicit older timestamp always wins
        self.assertIsNone(self.w.poll())
        label.CurrentName = "未接听，点击回拨"
        self.assertIsNone(missed_preview(self.d,self.chat.selected))
        label.CurrentName = "[语音通话] 未接听，点击回拨"
        field.parent = content  # clock belongs to a different item__info
        self.assertIsNone(missed_preview(self.d,self.chat.selected))

    def test_rebuilt_selected_row_requires_the_same_three_authenticated_ids(self):
        self.add(fake=True)
        self.add(fake=True)
        self.chat.ids = tuple(self.rows)
        self.chat.name = "peer"
        current = self.add(stamp="12:01")
        self.chat.snapshot.side_effect = UiUnavailable("QQ 当前私聊或选中的联系人已变化。")
        self.d.check_main.return_value = Element()
        Element(classes="chat-header__contact-name", name="peer", parent=self.d.check_main())
        replacement = Mock(selected=Element())
        replacement.snapshot.side_effect = lambda: dict(self.rows)
        with patch("incoming_watch._Chat", return_value=replacement), patch("incoming_watch.time.sleep"):
            self.assertEqual(self.w.poll().native_id, current)
            self.w.chat = self.chat
            self.rows.pop(self.chat.ids[0])
            with self.assertRaises(UiUnavailable):
                self.w.poll()

    def test_only_same_finishing_window_may_disappear_before_callback(self):
        for scenario in ("ended", "replaced", "another_card", "connected", "uncancelled", "cancelled"):
            with self.subTest(scenario=scenario):
                key = self.add(stamp="12:01")
                window = Element(name="语音通话")
                avatar = Element(classes="avatar-container", parent=window)
                Element(name="bot", kind=50020, parent=avatar)
                label = ("00:23" if scenario=="connected" else "等待对方接听..."
                         if scenario in ("uncancelled","cancelled") else "通话已结束")
                Element(name=label, kind=50020, parent=window)
                self.d.call_owner.return_value = True
                self.d.call_windows.side_effect = [[], [window], [], [Element()] if scenario=="replaced" else []]
                def change(_):
                    if scenario=="another_card":
                        self.add(stamp="12:01")
                with patch("incoming_watch.confirmed_owner_end", return_value=scenario=="cancelled"), \
                        patch("incoming_watch.time.sleep", side_effect=change):
                    answer = self.w.poll()
                self.assertEqual(answer.native_id if answer else None, key if scenario in ("ended","cancelled") else None)
                self.chat.ids, self.chat.seen = tuple(self.rows), set(self.rows)

    def test_contact_recovery_requires_prior_numeric_binding_and_live_private_label(self):
        labels=Mock()
        labels.matches.return_value=True
        with patch("incoming_watch.contact_identity",return_value="[3,5,122]") as shape:
            self.assertFalse(attested_contact(self.folder,self.ui,self.chat,labels))
            self.assertTrue(attested_contact(self.folder,self.ui,self.chat,labels,issue=True))
            self.assertTrue(attested_contact(self.folder,self.ui,self.chat,labels))
            self.bot.born+=1
            self.assertFalse(attested_contact(self.folder,self.ui,self.chat,labels))
            self.bot.born-=1
            shape.return_value="[3,5,123]"
            self.assertFalse(attested_contact(self.folder,self.ui,self.chat,labels))
            shape.return_value="[3,5,122]"
            labels.matches.return_value=False
            self.assertFalse(attested_contact(self.folder,self.ui,self.chat,labels))
