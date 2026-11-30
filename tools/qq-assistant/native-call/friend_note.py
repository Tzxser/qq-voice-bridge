"""Read and compare a paired friend's exact SnowLuma remark. Never log it."""
import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path


class NoteUnavailable(RuntimeError):
    def __init__(self):
        super().__init__("无法核实配对好友的原始备注，请检查 SnowLuma 后重试。")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _PairedFriend:
    def __init__(self, account, peer):
        self.account, self.peer = str(account), str(peer)
        if self.account == self.peer or not all(re.fullmatch(r"[1-9][0-9]{4,14}", s) for s in (self.account, self.peer)):
            raise NoteUnavailable()
        self.root = Path(os.environ["LOCALAPPDATA"]) / "LIFE-QQ"
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def action(self, name, params):
        try:
            # These particular public actions target exactly one account or friend.
            token = (self.root / "onebot-http.token").read_text("ascii").strip()
            if not token:
                raise NoteUnavailable()
            req = urllib.request.Request("http://127.0.0.1:6197/" + name,
                                         json.dumps({**params, "self_id": int(self.account)}, ensure_ascii=False).encode(),
                                         headers={"Content-Type": "application/json", "Authorization": "Bearer " + token})
            with self.http.open(req, timeout=4) as response:
                payload = response.read(262145)
                if response.status != 200 or len(payload) > 262144:
                    raise NoteUnavailable()
            row = json.loads(payload)
            if not isinstance(row, dict) or row.get("status") != "ok" or row.get("retcode") != 0:
                raise NoteUnavailable()
            return row["data"]
        except (OSError, KeyError, TypeError, ValueError, urllib.error.URLError):
            raise NoteUnavailable() from None

    def verify_account(self):
        try:
            pair = json.loads((self.root / "native-call/pair.json").read_text("utf-8-sig"))
            if str(pair["account"]) != self.account or str(pair["peer"]) != self.peer:
                raise NoteUnavailable()
            info = self.action("get_login_info", {})
            if not isinstance(info, dict) or str(info.get("user_id")) != self.account:
                raise NoteUnavailable()
        except (OSError, KeyError, TypeError, ValueError):
            raise NoteUnavailable() from None

    def roster(self):
        # A single read-only row in the existing account-specific SnowLuma DB.
        # get_stranger_info alone may silently yield an empty or cached profile.
        path = self.root / "SnowLuma" / "data" / self.account / "snowluma_identity.db"
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                rows = db.execute("SELECT is_friend, remark, source, updated_at FROM users WHERE uin=? LIMIT 2",
                                  (int(self.peer),)).fetchall()
            if len(rows) != 1 or rows[0][0] != 1 or not isinstance(rows[0][1], str) or not isinstance(rows[0][3], int):
                raise NoteUnavailable()
            return rows[0][1:]
        except (OSError, sqlite3.Error, ValueError):
            raise NoteUnavailable() from None

    def snapshot(self):
        self.verify_account()
        previous_note, _, previous_stamp = self.roster()
        # Server profile refreshes persist this single row; SnowLuma's silent
        # cache fallback does not. Its writer timestamps updates in whole seconds.
        delay = previous_stamp + 1.02 - time.time()
        if delay > 1.1:
            raise NoteUnavailable()
        if delay > 0:
            time.sleep(delay)
        profile = self.action("get_stranger_info", {"user_id": int(self.peer)})
        if (not isinstance(profile, dict) or str(profile.get("user_id")) != self.peer or "qq_level" not in profile
                or not isinstance(profile.get("nickname"), str) or not profile["nickname"]
                or not isinstance(profile.get("remark"), str)):
            raise NoteUnavailable()
        expected = profile["remark"]
        # Require the roster's exact pre-existing value to agree too. On a
        # concurrent edit the caller can repeat after the roster has settled.
        if previous_note != expected:
            raise NoteUnavailable()
        deadline = time.monotonic() + 2
        while True:
            confirmed, source, stamp = self.roster()
            if confirmed == expected and source == "profile" and stamp > previous_stamp:
                return expected
            if time.monotonic() >= deadline:
                raise NoteUnavailable()
            time.sleep(.08)


def read(account, peer):
    """Return the exact remark, including '' for a confirmed friend without one."""
    return _PairedFriend(account, peer).snapshot()


def set_if_equal(account, peer, expected, new):
    """Check the observed value, issue at most one write, then verify convergence."""
    if not isinstance(expected, str) or not isinstance(new, str):
        raise NoteUnavailable()
    friend = _PairedFriend(account, peer)
    if friend.snapshot() != expected:
        return False
    if expected == new:
        return True
    friend.verify_account()
    if friend.roster()[0] != expected:
        return False
    # SnowLuma 2.4.2 explicitly implements the empty string as ClearFriendRemark.
    receipt = friend.action("set_friend_remark", {"user_id": int(friend.peer), "remark": new})
    if receipt is not None:
        raise NoteUnavailable()
    for _ in range(4):
        try:
            value = friend.snapshot()
        except NoteUnavailable:
            time.sleep(.18)
            continue
        if value == new:
            return True
        if value != expected:
            return False
        time.sleep(.18)
    # Remote write may have succeeded. Let the caller retain its recovery record.
    raise NoteUnavailable()
