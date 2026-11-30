from pathlib import Path
from contextlib import nullcontext
import tempfile
import unittest
from unittest.mock import Mock, patch

from call_label import CallLabel, NoteUnavailable, new_label
from qq_ui import Binding, UiUnavailable


class LabelTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ui = Mock()
        self.ui.binding = Binding("123456",1,0.,1,"肥鱼")
        self.ui.peer = "234567"
        self.labels = CallLabel(self.ui, folder)
        self.labels.friend = Mock()
        self.original = self.remark = "主号原备注"
        self.ui.d.native_note.side_effect = lambda *args: self.remark
        self.writes=[]
        def action(name,params):
            if name == "get_friend_list":
                self.assertEqual(params,{"no_cache":True})
                return [{"user_id":999999,"remark":"其他人的备注","nickname":"主号"},
                        {"user_id":int(self.ui.peer),"remark":self.remark,"nickname":"主号"}]
            self.assertEqual(name,"set_friend_remark")
            self.assertEqual(params["user_id"],int(self.ui.peer))
            self.writes.append((self.remark,params["remark"]))
            self.remark=params["remark"]
        self.labels.friend.action.side_effect=action

    def test_marker_is_private_unpredictable_and_preserves_the_entire_remark(self):
        for old in ("", self.original, "test long11"):
            new=new_label(old)
            self.assertTrue(new.startswith(old+"·"))
            self.assertLessEqual(len(new.encode("utf-16le"))//2,20)
            self.assertNotEqual(new,new_label(old))
        with self.assertRaises(UiUnavailable):
            new_label("这是一个没有剩余空间用来安全添加新标识的旧备注")

    def test_keep_requires_proven_call_and_matching_server_remark(self):
        self.labels.start()
        self.assertEqual(self.labels.state()["phase"],"trial")
        token=self.remark
        self.assertFalse(self.labels.matches("主号",refresh=True))
        self.assertFalse(self.labels.matches(token[1:]))
        self.assertTrue(self.labels.matches(token,refresh=True))
        with self.assertRaises(UiUnavailable):
            self.labels.keep()
        self.labels.connected(token)
        self.labels.keep()
        self.assertEqual(self.labels.state()["phase"],"active")
        self.labels.restore()
        self.assertIsNone(self.labels.state())
        self.assertEqual(self.remark,self.original)
        self.assertFalse(self.labels.matches(token))

    def test_changed_or_expired_trial_is_disabled_and_does_not_overwrite_user_edit(self):
        self.labels.start()
        token=self.remark
        with patch("call_label.time.time",return_value=self.labels.state()["expires"]+1):
            self.assertFalse(self.labels.matches(token))
        self.remark="用户另存的新备注"
        self.assertFalse(self.labels.matches(token,refresh=True))
        with self.assertRaises(UiUnavailable):
            self.labels.restore()
        self.assertEqual(len(self.writes),1)

    def test_unconfirmed_write_is_never_reissued_or_discarded_on_old_read(self):
        self.api=self.enterContext(patch.object(self.labels,"set_if_current",return_value=False))
        with self.assertRaises(UiUnavailable):
            self.labels.start()
        row=self.labels.state()
        self.assertEqual(row["phase"],"preparing")
        self.labels.restore()
        self.assertEqual(self.labels.state()["phase"],"pending_revert")
        with self.assertRaises(UiUnavailable):
            self.labels.start()
        self.api.assert_called_once()

    def test_retired_label_recovers_a_delayed_write_without_changing_user_edits(self):
        self.labels.start()
        token=self.remark
        self.labels.restore()
        self.ui._call_windows.return_value = self.ui.d.call_windows.return_value = []
        with patch("call.single_listener",return_value=nullcontext()):
            self.remark = "另改的值"
            self.labels.expire()
            self.assertEqual(self.remark,"另改的值")
            self.remark = token
            self.assertFalse(self.labels.matches(token))
            self.labels.expire()
            self.assertEqual(self.remark,self.original)

    def test_missing_or_duplicate_friend_row_never_verifies(self):
        row={"user_id":int(self.ui.peer),"remark":"same","nickname":"主号"}
        for data in ([],[row,row],[{"user_id":999999,"remark":"same","nickname":"主号"}]):
            self.labels.friend.action.side_effect=lambda *args: data
            with self.assertRaises(NoteUnavailable):
                self.labels.remote_friend()

    def test_proven_timer_begins_at_actual_connection_only_once(self):
        self.labels.start()
        expiry = self.labels.state()["expires"]
        with patch("call_label.time.time",return_value=expiry-4):
            self.labels.connected(self.remark)
        self.assertEqual(self.labels.state()["expires"],expiry-4+900)
        with patch("call_label.time.time",return_value=expiry+300):
            self.labels.connected(self.remark)
        self.assertEqual(self.labels.state()["expires"],expiry-4+900)
