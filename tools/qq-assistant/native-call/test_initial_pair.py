"""First-use account pairing with synthetic desktop profiles and OneBot responses."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import call
from qq_ui import Binding, NativePeerCall, UiUnavailable


class FirstPairTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())) / "native-call"
        self.bot = Binding("12345678", 10, 20, 30, "助手")
        self.owner = Binding("87654321", 11, 21, 31, "主号")
        self.d = self.enterContext(patch("qq_ui._Desktop")).return_value
        self.d.qq_main_windows.return_value = [Mock(CurrentNativeWindowHandle=b.hwnd)
                                               for b in (self.owner, self.bot)]
        self.d.ps.Process.return_value.parents.return_value = []
        self.d.own_card.side_effect = lambda _, hwnd: self.bot if hwnd == self.bot.hwnd else self.owner
        self.action = self.enterContext(patch.object(call._PairedFriend, "action"))
        self.action.return_value = {"user_id": int(self.bot.account)}

    def pair(self):
        call.create_pair(self.folder, self.bot.account, self.owner.account)

    def test_first_pair_checks_both_qq_windows_and_login(self):
        self.pair()
        pair = json.loads((self.folder / "pair.json").read_bytes())
        self.assertEqual(pair, {"account": self.bot.account, "peer": self.owner.account,
                                "main_hwnd": self.bot.hwnd, "peer_main_hwnd": self.owner.hwnd})
        self.assertEqual(self.d.own_card.call_count, 2)
        self.assertEqual(self.d.check_main.call_count, 2)
        self.assertEqual(self.action.call_count, 2)
        self.action.assert_called_with("get_login_info", {})

    def test_mismatched_or_changed_login_leaves_no_pair(self):
        for responses in ([{"user_id": 1}], [{"user_id": self.bot.account}, {"user_id": 2}]):
            self.action.side_effect = responses
            with self.assertRaisesRegex(UiUnavailable, "不符"):
                self.pair()
            self.assertFalse((self.folder / "pair.json").exists())

    def test_missing_or_shared_profile_fails(self):
        self.d.own_card.side_effect = lambda _, hwnd: self.bot
        with self.assertRaisesRegex(UiUnavailable, "两端"):
            self.pair()
        self.d.own_card.side_effect = [self.bot, Binding(self.owner.account, self.bot.pid, 21, 31, "主号")]
        with self.assertRaisesRegex(UiUnavailable, "进程树"):
            self.pair()
        self.assertFalse((self.folder / "pair.json").exists())

    def test_existing_pair_or_racing_create_is_preserved(self):
        self.folder.mkdir()
        target = self.folder / "pair.json"
        target.write_bytes(b"existing")
        with self.assertRaisesRegex(UiUnavailable, "已有"):
            self.pair()
        self.action.assert_not_called()
        target.unlink()
        link = call.os.link
        def concurrent_create(temporary, final):
            final.write_bytes(b"winner")
            link(temporary, final)
        with patch.object(call.os, "link", side_effect=concurrent_create), self.assertRaisesRegex(UiUnavailable, "已有"):
            self.pair()
        self.assertEqual(list(self.folder.iterdir()), [target])
        self.assertEqual(target.read_bytes(), b"winner")

    def test_invalid_numeric_ids_never_query_services(self):
        for bot, owner in (("123",self.owner.account), (self.bot.account,self.bot.account)):
            with self.assertRaises(UiUnavailable):
                call.create_pair(self.folder, bot, owner)
        self.action.assert_not_called()
