"""Enroll a private, high-entropy QQ friend remark for one paired voice caller."""
from contextlib import closing
import argparse
import hmac
import os
from pathlib import Path
import secrets
import sqlite3
import sys
import time

from friend_note import _PairedFriend, NoteUnavailable
from qq_ui import UiUnavailable


def require(ok, message):
    if not ok:
        raise UiUnavailable(message)


def new_label(previous):
    units = len(previous.encode("utf-16le")) // 2
    marker = secrets.token_urlsafe(12) if units <= 3 else "".join(chr(0x4e00 + secrets.randbelow(8192)) for _ in range(8))
    require(units + len(marker) + 1 <= 20, "原备注太长，无法完整保留并附加私有识别码。")
    return previous + "·" + marker


class CallLabel:
    def __init__(self, ui, directory=None):
        self.ui = ui
        self.key = ui.binding.account, ui.peer
        self.directory = directory or Path(os.environ["LOCALAPPDATA"]) / "LIFE-QQ/native-call"
        self.path = self.directory / "private-call-label.sqlite3"
        self.friend = _PairedFriend(*self.key)
        self.last_friend = None
        self.checked = 0

    def remote_friend(self, *, refresh=True):
        now=time.monotonic()
        if not refresh and self.last_friend is not None and 0 <= now-self.checked < 8:
            return self.last_friend
        self.friend.verify_account()
        records=self.friend.action("get_friend_list",{"no_cache":True})
        rows=[r for r in records if isinstance(r,dict) and str(r.get("user_id")) == self.key[1]] if isinstance(records,list) else []
        if len(rows)!=1 or not isinstance(rows[0].get("remark"),str) or not isinstance(rows[0].get("nickname"),str):
            self.last_friend=None
            raise NoteUnavailable()
        # Only the two fields from the unique, numerically paired friend leave
        # this lookup. Never save or emit the rest of the friend list.
        self.last_friend=(rows[0]["remark"],rows[0]["nickname"])
        self.checked=now
        return self.last_friend

    def set_if_current(self,old,new):
        if self.remote_friend()[0]!=old:
            return False
        response=self.friend.action("set_friend_remark",{"user_id":int(self.key[1]),"remark":new})
        if response is not None:
            raise NoteUnavailable()
        self.last_friend=None
        for _ in range(6):
            observed=self.remote_friend()[0]
            if observed==new:
                return True
            if observed!=old:
                return False
            time.sleep(.4)
        raise NoteUnavailable()

    def state(self):
        if not self.path.is_file():
            return None
        with closing(sqlite3.connect(self.path.as_uri()+"?mode=ro", uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            return db.execute("SELECT * FROM private_label WHERE bot=? AND owner=?", self.key).fetchone()

    def update(self, before, after):
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            require(db.execute("UPDATE private_label SET phase=? WHERE bot=? AND owner=? AND phase=?",
                               (after, *self.key, before)).rowcount == 1, "试验状态已变化，请重新核对。")

    def authoritative_remark(self):
        self.friend.verify_account()
        # The official QQ manager is checked only during an attended change,
        # never while the phone rings or the two parties are speaking.
        current = self.ui.d.native_note(self.ui.binding, self.ui.peer_binding)
        require(self.remote_friend()[0] == current, "官方 QQ 与好友名单显示的备注还不一致。")
        return current

    def start(self):
        require(not (self.directory / "pending-incoming-remark.json").exists(), "请先恢复上次尚未确认的好友备注。")
        require(self.state() is None, "已存在一次配对标识设置，请查看状态。")
        previous = self.authoritative_remark()
        marked = new_label(previous)
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS private_label(bot TEXT,owner TEXT,previous TEXT,
                       marked TEXT,phase TEXT,expires REAL,PRIMARY KEY(bot,owner))""")
            db.execute("INSERT INTO private_label VALUES(?,?,?,?,?,?)",
                       (*self.key, previous, marked, "preparing", time.time() + 900))
        # Journal first. On timeout the same attempt can be rechecked, never
        # re-issued blind: the server may still commit an earlier write.
        if not self.set_if_current(previous, marked):
            raise UiUnavailable("好友备注未同步，请核对本次设置。")
        self.verify()

    def verify(self):
        entry = self.state()
        require(entry and entry["phase"] == "preparing" and 0 < entry["expires"] - time.time() <= 900,
                "当前没有可核对的试验。")
        require(self.authoritative_remark() == entry["marked"], "官方 QQ 尚未显示本次设置。")
        self.update("preparing", "trial")

    @staticmethod
    def eligible(entry):
        return bool(entry and (entry["phase"] == "active" or
                    (entry["phase"] in ("trial", "proven") and 0 < entry["expires"]-time.time() <= 900)))

    def matches(self, presented, *, refresh=False):
        entry = self.state()
        if not self.eligible(entry) or not isinstance(presented, str):
            return False
        marked = entry["marked"]
        if not hmac.compare_digest(presented.encode("utf8"), marked.encode("utf8")):
            return False
        remark,nickname=self.remote_friend(refresh=refresh)
        return remark==marked and nickname!=marked

    def enrolled_name(self):
        entry = self.state()
        if self.eligible(entry) and self.matches(entry["marked"], refresh=True):
            return entry["marked"]
        return None

    def connected(self, presented):
        entry = self.state()
        if self.eligible(entry) and entry["phase"] == "trial" and self.matches(presented):
            now = time.time()
            with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
                # The first verified connection gets a full call plus time to
                # keep/restore after hangup. Further observations cannot renew it.
                db.execute("""UPDATE private_label SET phase='proven',expires=? WHERE bot=? AND owner=?
                           AND phase='trial' AND marked=? AND expires>? AND expires<=?""",
                           (now + 900, *self.key, presented, now, now + 900))

    def keep(self):
        entry = self.state()
        require(self.eligible(entry) and entry["phase"] == "proven",
                "尚未通过原来电实际接听并确认通话计时。")
        require(self.authoritative_remark() == entry["marked"], "官方 QQ 好友备注已变化。")
        self.update("proven", "active")

    def restore(self):
        entry = self.state()
        if not entry:
            return
        before = entry["phase"]
        if before not in ("restoring","pending_revert"):
            self.update(before, "pending_revert" if before == "preparing" else "restoring")
        stage = self.state()["phase"]
        current = self.authoritative_remark()
        if current == entry["previous"] and stage == "pending_revert":
            # An unconfirmed first write could still arrive after the read.
            # Leave a disabled recovery record until that write is witnessed.
            return
        if current == entry["marked"]:
            if stage == "pending_revert":
                self.update(stage, "restoring")
            require(self.set_if_current(entry["marked"], entry["previous"]), "请稍后再次核实原备注。")
        elif current != entry["previous"]:
            raise UiUnavailable("备注已被另行修改，本次设置已停用。")
        require(self.authoritative_remark() == entry["previous"], "原备注尚未在两端核实。")
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            # A timed-out pending server write can land after an attended
            # restoration via Windows QQ. The nonce is permanently retired
            # as proof of identity. Watch only for its exact reappearance.
            db.execute("""CREATE TABLE IF NOT EXISTS retired_labels(bot TEXT,owner TEXT,marked TEXT,
                       previous TEXT,PRIMARY KEY(bot,owner,marked))""")
            db.execute("INSERT OR REPLACE INTO retired_labels VALUES(?,?,?,?)",
                       (*self.key,entry["marked"],entry["previous"]))
            db.execute("DELETE FROM private_label WHERE bot=? AND owner=? AND phase='restoring'", self.key)

    def late_restore(self):
        if not self.path.is_file():
            return
        with closing(sqlite3.connect(self.path.as_uri()+"?mode=ro",uri=True,timeout=1)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='retired_labels'").fetchone():
                return
            marks=dict(db.execute("SELECT marked,previous FROM retired_labels WHERE bot=? AND owner=?",self.key))
        if not marks:
            return
        observed = self.remote_friend()[0]
        if observed not in marks:
            return
        from call import single_listener
        with single_listener():
            if self.state() or self.ui._call_windows() or self.ui.d.call_windows(self.ui.peer_binding):
                return
            self.set_if_current(observed,marks[observed])

    def expire(self):
        entry = self.state()
        if not entry:
            self.late_restore()
            return
        if entry["phase"] == "active":
            return
        before = entry["phase"]
        if before in ("preparing","trial","proven") and 0 < entry["expires"]-time.time() <= 900:
            return
        # The listener only does a read of the exact friend and, if still
        # ours, restores the journaled text. It never opens any QQ window.
        from call import single_listener
        with single_listener():
            if self.ui._call_windows() or self.ui.d.call_windows(self.ui.peer_binding):
                return
            row = self.state()
            if row and row["phase"] in ("preparing","trial","proven") and not 0 < row["expires"]-time.time() <= 900:
                self.update(row["phase"], "pending_revert" if row["phase"] == "preparing" else "restoring")
                row = self.state()
            if not row or row["phase"] not in ("pending_revert","restoring"):
                return
            self.friend.verify_account()
            if self.remote_friend()[0] != row["marked"]:
                return
            if row["phase"] == "pending_revert":
                self.update("pending_revert","restoring")
            self.set_if_current(row["marked"],row["previous"])


def main():
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=["start","verify","status","keep","restore"])
    action = p.parse_args().action
    import call
    import call_service
    from qq_ui import UIA_COM_ERRORS
    directory = Path(os.environ["LOCALAPPDATA"]) / "LIFE-QQ/native-call"
    try:
        with closing(sqlite3.connect((directory/"incoming-service.sqlite3").as_uri()+"?mode=ro",uri=True)) as db:
            binding = db.execute("SELECT binding FROM service WHERE id=1").fetchone()[0]
        ui = call_service.restore_windows(directory,binding)
        labels = CallLabel(ui,directory)
        if action != "status":
            with call.single_listener():
                require(not ui._call_windows() and not ui.d.call_windows(ui.peer_binding), "请在两端通话完全结束后设置。")
                getattr(labels, action)()
        row = labels.state()
        phase = row["phase"] if row else "off"
        if row and phase in ("trial","preparing","proven") and not 0 < row["expires"]-time.time() <= 900:
            phase = "expired"
        print("private_label="+phase)
        return 0
    except (UiUnavailable, NoteUnavailable, KeyError, ValueError, OSError, sqlite3.Error) + UIA_COM_ERRORS:
        print("配对标识尚未完成，请检查状态后核实或恢复。",file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
