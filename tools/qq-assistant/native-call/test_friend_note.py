import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import friend_note as note


BOT, OWNER = "51000001", "52000001"


class NoteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, LOCALAPPDATA=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        self.root = Path(tmp.name) / "LIFE-QQ"
        (self.root / "native-call").mkdir(parents=True)
        (self.root / "native-call/pair.json").write_text(json.dumps({"account": BOT, "peer": OWNER}))
        self.dbpath = self.root / f"SnowLuma/data/{BOT}/snowluma_identity.db"
        self.dbpath.parent.mkdir(parents=True)
        self.db = sqlite3.connect(self.dbpath)
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE users(uin INT, is_friend INT, remark TEXT, source TEXT, updated_at INT)")
        self.db.execute("INSERT INTO users VALUES (?,1,'','friends',7)", (int(OWNER),))
        self.db.execute("INSERT INTO users VALUES (58000001,1,'unrelated','friends',7)")
        self.db.commit()
        self.current = ""
        self.writes = 0
        self.refresh = True
        self.login = BOT
        self.conflict = False
        def action(client, kind, fields):
            if kind == "get_login_info":
                return {"user_id": self.login}
            self.assertEqual(fields["user_id"], int(OWNER))
            if kind == "get_stranger_info":
                if self.refresh:
                    self.db.execute("UPDATE users SET remark=?,source='profile',updated_at=updated_at+1 WHERE uin=?",
                                    (self.current, int(OWNER)))
                    self.db.commit()
                return {"user_id": OWNER, "qq_level": 6, "nickname": "nickname", "remark": self.current}
            self.assertEqual(kind, "set_friend_remark")
            self.writes += 1
            self.current = "external edit" if self.conflict else fields["remark"]
            self.db.execute("UPDATE users SET remark=? WHERE uin=?", (self.current, int(OWNER)))
            self.db.commit()
            return None
        mock = patch.object(note._PairedFriend, "action", action)
        mock.start()
        self.addCleanup(mock.stop)

    def test_read_set_clear_and_exact_text(self):
        self.assertEqual(note.read(BOT, OWNER), "")
        for value in ("nickname", " nickname  ", "token", ""):
            old = self.current
            self.assertTrue(note.set_if_equal(BOT, OWNER, old, value))
            self.assertEqual(note.read(BOT, OWNER), value)
        self.assertEqual(self.writes, 4)
        self.assertEqual(self.db.execute("SELECT remark FROM users WHERE uin=58000001").fetchone()[0], "unrelated")

    def test_mismatch_and_noop_cannot_write(self):
        self.assertFalse(note.set_if_equal(BOT, OWNER, "nickname", "token"))
        self.assertTrue(note.set_if_equal(BOT, OWNER, "", ""))
        self.assertEqual(self.writes, 0)

    def test_absent_friend_wrong_login_or_swapped_pair(self):
        with self.assertRaises(note.NoteUnavailable):
            note.read(OWNER, BOT)
        self.login = OWNER
        with self.assertRaises(note.NoteUnavailable):
            note.set_if_equal(BOT, OWNER, "", "token")
        self.login = BOT
        self.db.execute("UPDATE users SET is_friend=0 WHERE uin=?", (int(OWNER),))
        self.db.commit()
        with self.assertRaises(note.NoteUnavailable):
            note.set_if_equal(BOT, OWNER, "", "token")
        self.assertEqual(self.writes, 0)

    def test_even_populated_cached_profile_insufficient(self):
        self.refresh = False
        with patch.object(note.time, "monotonic", side_effect=[100, 103]):
            with self.assertRaises(note.NoteUnavailable):
                note.set_if_equal(BOT, OWNER, "", "token")
        self.assertEqual(self.writes, 0)

    def test_concurrent_edit_during_ack_never_overwritten_with_retry(self):
        self.conflict = True
        self.assertFalse(note.set_if_equal(BOT, OWNER, "", "token"))
        self.assertEqual(self.writes, 1)
        self.assertEqual(self.current, "external edit")


class TransportTests(unittest.TestCase):
    def test_every_route_pins_expected_account(self):
        import io
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, LOCALAPPDATA=tmp):
            client = note._PairedFriend(BOT, OWNER)
            client.root.mkdir()
            (client.root / "onebot-http.token").write_text("test-token")
            for name, params in (("get_login_info", {}), ("get_stranger_info", {"user_id": int(OWNER)}),
                                 ("set_friend_remark", {"user_id": int(OWNER), "remark": ""})):
                reply = io.BytesIO(b'{"status":"ok","retcode":0,"data":null}')
                reply.status = 200
                with patch.object(client.http, "open", return_value=reply) as http:
                    client.action(name, params)
                sent = json.loads(http.call_args.args[0].data)
                self.assertEqual(sent, {**params, "self_id": int(BOT)})


if __name__ == "__main__":
    unittest.main()
