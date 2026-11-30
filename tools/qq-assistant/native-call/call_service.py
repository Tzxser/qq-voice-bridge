"""Opt-in, read-only missed-call observation for the paired desktop QQ clients."""
import argparse
import asyncio
import errno
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from pathlib import Path


LABEL = {
    "off": "已暂停",
    "starting": "正在启动",
    "stopped": "已启用，后台未运行。选 5 可重新启动",
    "waiting_qq": "等候原来配对的电脑 QQ。若重新登录过，请选 5 重新核实账号",
    "waiting_chat": "原生来电守候中。要启用未接回拨，请在肥鱼端打开主号私聊并滚到最新",
    "warming": "原生来电守候中。正在为未接回拨核对聊天时间，最多一分钟",
    "listening": "已就绪，正在等候主号的 QQ 来电和新的未接记录",
    "calling": "正在处理主号的回拨",
    "ringing": "已向主号发起 QQ 语音回拨，可在主号接听",
    "connected": "主号已接听，正在进行 QQ 语音通话",
    "incoming_answering": "已收到主号的原生语音来电，正在核对接听",
    "incoming_answered": "肥鱼已接听主号的来电，正在建立语音连接",
    "incoming_connected": "主号拨给肥鱼的 QQ 语音电话已接通",
    "fault": "后台准备失败。请检查通话组件后选 5 重试",
}
RESULT = {
    "mic_unready": "肥鱼 QQ 的专用麦克风未能稳定启用。请在 QQ 通话中选择 CABLE Output，再说一句即可重试",
    "mic_recovered": "肥鱼 QQ 的专用麦克风已恢复，新的回复已播放",
    "ended": "回拨流程已结束",
    "no_answer": "主号未接听，这次语音回拨已结束",
    "incoming_ended": "主号拨入的原通话已接通并结束",
    "incoming_unconfirmed": "未能确认主号拨入的原通话已建立连接",
    "ring_unverified": "收到原生通话邀请，QQ 窗口未能核实是配对主号",
    "ring_no_cable": "主号来电，但未能核实肥鱼使用专用麦克风",
    "unconfirmed": "这次未能核实回拨或保持连接",
    "busy": "QQ 仍显示通话中，本次回拨已跳过",
    "unconfirmed_time": "收到一条未接记录，QQ 显示的时间不足以确认是本轮新来电",
    "windows_busy": "QQ 通话窗口仍在，已暂停这次回拨",
    "control_redraw": "QQ 正在刷新通话或聊天控件，已重新核对",
    "chat_scrolled": "原私聊未停在最新位置，已重新核对",
    "tail_changed": "聊天末尾的原生记录不连续，已重新核对",
    "chat_changed": "原来的好友私聊或消息列表已切换，已重新核对",
    "offline": "肥鱼的 QQ 消息通道暂时无法核实",
    "view_unconfirmed": "本轮无法确认原 QQ 窗口或控件，已重新核对",
}


def observation_failure(exc):
    from friend_note import NoteUnavailable
    from qq_ui import UIA_COM_ERRORS, UIA_E_ELEMENTNOTAVAILABLE
    if isinstance(exc, UIA_COM_ERRORS) and exc.hresult == UIA_E_ELEMENTNOTAVAILABLE:
        return "control_redraw"
    if isinstance(exc, NoteUnavailable):
        return "offline"
    # Match only known messages from our own verification code. Never store
    # arbitrary exceptions, UI text, numeric accounts, or chat messages.
    return {
        "两端有通话正在进行。": "windows_busy",
        "请保持两个私聊均停在最新消息处。": "chat_scrolled",
        "无法确认 QQ 消息列表位于最新位置。": "chat_scrolled",
        "QQ 聊天末尾已经变化，请重新等候。": "tail_changed",
        "QQ 聊天记录缺少连续的末端标记。": "tail_changed",
        "无法确认 QQ 聊天末尾的消息。": "tail_changed",
        "QQ 重新显示了已见过的历史消息。": "tail_changed",
        "QQ 当前私聊或选中的联系人已变化。": "chat_changed",
        "QQ 已离开原来的消息列表。": "chat_changed",
        "QQ 已离开原来的私聊。": "chat_changed",
        "QQ 连接尚未就绪。": "offline",
    }.get(str(exc), "view_unconfirmed")


@contextmanager
def lock(path, timeout=0):
    """Yield whether this process holds a Windows lock. Death releases it."""
    import msvcrt
    with path.open("a+b") as f:
        until = time.monotonic() + timeout
        while True:
            try:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if time.monotonic() >= until:
                    yield False
                    return
                time.sleep(.04)
        try:
            yield True
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


@contextmanager
def start_background():
    # Detach without inheriting the terminal's handles. Close only our native
    # process handle after startup; the worker lives independently of the menu.
    import _winapi
    cmd = subprocess.list2cmdline([sys.executable, str(Path(__file__).resolve()), "serve"])
    process, thread, _, _ = _winapi.CreateProcess(sys.executable, cmd, None, None, False,
        subprocess.CREATE_NO_WINDOW, None, None, subprocess.STARTUPINFO())
    _winapi.CloseHandle(thread)
    try:
        yield lambda: _winapi.WaitForSingleObject(process, 0) == _winapi.WAIT_TIMEOUT
    finally:
        _winapi.CloseHandle(process)


class Service:
    def __init__(self, directory):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)
        self.guard = directory / "incoming-service.lock"
        self.control = directory / "incoming-control.lock"
        self.db = sqlite3.connect(directory / "incoming-service.sqlite3", timeout=4)
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS service (
                id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL DEFAULT 0,
                revision INTEGER NOT NULL DEFAULT 0, binding TEXT, state TEXT NOT NULL DEFAULT 'off',
                result TEXT, result_time INTEGER)""")
            self.db.execute("INSERT OR IGNORE INTO service(id) VALUES(1)")

    def close(self):
        self.db.close()

    def settings(self):
        return self.db.execute("SELECT enabled,revision,binding,state FROM service WHERE id=1").fetchone()

    def current(self, revision):
        return self.db.execute("SELECT 1 FROM service WHERE id=1 AND enabled=1 AND revision=?",
                               (revision,)).fetchone() is not None

    def publish(self, revision, state):
        if not self.db.execute("SELECT 1 FROM service WHERE enabled=1 AND revision=? AND state!=?",
                               (revision, state)).fetchone():
            return
        with self.db:
            self.db.execute("UPDATE service SET state=? WHERE enabled=1 AND revision=? AND state!=?",
                            (state, revision, state))

    def record(self, revision, result):
        with self.db:
            self.db.execute("UPDATE service SET result=?,result_time=? WHERE enabled=1 AND revision=?",
                            (result, int(time.time()), revision))

    def running(self):
        with lock(self.guard) as available:
            return not available

    def status(self):
        enabled, _, _, state = self.settings()
        running = self.running()
        result, when = self.db.execute("SELECT result,result_time FROM service WHERE id=1").fetchone()
        return {"enabled": bool(enabled), "running": running,
                "state": state if enabled and running else ("stopped" if enabled else "off"),
                "result": result, "result_time": when}

    def enable(self, revision, binding):
        with self.db:
            changed = self.db.execute("""UPDATE service SET enabled=1, revision=revision+1,
                binding=?, state='starting' WHERE revision=?""", (json.dumps(binding), revision))
            if changed.rowcount != 1:
                raise RuntimeError("核实期间设置已经改变，请查看当前状态。")

    def pause(self):
        with lock(self.control, 5) as held:
            if not held:
                raise RuntimeError("另一项通话设置正在保存，请稍后重试。")
            with self.db:
                self.db.execute("UPDATE service SET revision=revision+1, enabled=0, state='off' WHERE id=1")

    def ensure(self, *, binding=None, revision=None):
        with lock(self.control, 5) as held:
            if not held:
                raise RuntimeError("另一项通话设置正在保存，请稍后重试。")
            if binding is not None:
                self.enable(revision, binding)
            enabled, revision, _, _ = self.settings()
            if not enabled or self.running():
                return
            self.publish(revision, "starting")
            with start_background() as alive:
                until = time.monotonic() + 3
                while time.monotonic() < until and alive():
                    if self.running():
                        return
                    time.sleep(.05)
            raise RuntimeError("后台进程尚未就绪，请查看守候状态。")


def current_pair(directory):
    pair = json.loads((directory / "pair.json").read_text("utf-8-sig"))
    return str(pair["account"]), str(pair["peer"])


def restore_windows(directory, saved):
    """Resume only the exact QQ processes whose IDs were authenticated on explicit setup."""
    from qq_ui import Binding, _Desktop, NativePeerCall, UiUnavailable
    bot, owner = [Binding(**entry) for entry in json.loads(saved)]
    if (current_pair(directory) != (bot.account, owner.account) or bot.account == owner.account
            or bot.pid == owner.pid or bot.hwnd == owner.hwnd):
        raise UiUnavailable("配对已经更改")
    desktop = _Desktop()
    for binding in (bot, owner):
        if desktop.birth(binding.pid) != binding.born:
            raise UiUnavailable("QQ 已经重新登录")
        desktop.check_main(binding)
    return NativePeerCall(desktop, bot, owner.account, owner)


def observe(service, revision, saved):
    import call
    from incoming_ring import RingWatch
    from incoming_watch import ReceiverWatch
    from qq_ui import UiUnavailable, UIA_COM_ERRORS
    import psutil
    from friend_note import NoteUnavailable

    expected = tuple(record["account"] for record in json.loads(saved))
    recoverable = (UiUnavailable, NoteUnavailable, OSError, ValueError, KeyError, TypeError,
                   psutil.Error) + UIA_COM_ERRORS
    def enabled():
        try:
            return service.current(revision) and current_pair(service.directory) == expected
        except (OSError, ValueError, KeyError, TypeError):
            return False

    ui = watch = ring = None
    next_chat_check = 0.
    while service.current(revision):
        state = "waiting_qq"
        try:
            if not enabled():
                raise UiUnavailable("QQ 配对已变化")
            if ui is None:
                ui = restore_windows(service.directory, saved)
            if ring is None:
                ring = RingWatch(ui, is_enabled=enabled)
            incoming = ring.poll()
            notice = ring.take_notice()
            if notice in ("ring_unverified", "ring_no_cable"):
                service.record(revision, notice)
            state = "waiting_chat"
            ticket = incoming
            if incoming is None and time.monotonic() >= next_chat_check:
                try:
                    if watch is None:
                        watch = ReceiverWatch.arm(ui, service.directory, is_enabled=enabled)
                    service.publish(revision, "listening" if watch.ready else "warming")
                    ticket = watch.poll()
                    notice = watch.take_notice()
                    if notice in ("busy", "unconfirmed_time"):
                        service.record(revision, notice)
                except recoverable as exc:
                    if watch is not None:
                        service.record(revision, observation_failure(exc))
                    # Only the private-chat watch needs a new tail. A real
                    # ringing window is independent of the selected chat.
                    watch = None
                    service.publish(revision, state)
                    next_chat_check = time.monotonic() + 1.5
            if ticket is not None and enabled():
                phase = "incoming_answering" if incoming is not None else "calling"
                mic_missing = False
                service.publish(revision, phase)
                try:
                    def microphone(available):
                        nonlocal mic_missing
                        mic_missing = not available
                        try:
                            service.record(revision, "mic_recovered" if available else "mic_unready")
                        except sqlite3.Error:
                            pass

                    def mark(state):
                        nonlocal phase
                        phase = state
                        # Once QQ has rung or connected, status storage
                        # should never interrupt the actual call.
                        try:
                            service.publish(revision, state)
                        except sqlite3.Error:
                            pass
                    if incoming is not None:
                        answer = asyncio.run(call.answer_ring_ticket(
                            ui, incoming, on_answered=lambda: mark("incoming_answered"),
                            on_connected=lambda: mark("incoming_connected"), on_mic_status=microphone))
                        result = "incoming_ended" if answer == 0 and phase == "incoming_connected" else "incoming_unconfirmed"
                    else:
                        answer = asyncio.run(call.answer_missed_ticket(
                            ui, ticket, on_dialed=lambda: mark("ringing"), on_connected=lambda: mark("connected"),
                            on_mic_status=microphone))
                        result = {"ringing": "no_answer", "connected": "ended"}.get(phase, "unconfirmed") if answer == 0 else "unconfirmed"
                    service.record(revision, "mic_unready" if mic_missing else result)
                except (UiUnavailable, call.AudioError, call.CallError, NoteUnavailable, OSError, TimeoutError) as exc:
                    result = "incoming_unconfirmed" if incoming is not None else "unconfirmed"
                    service.record(revision, "busy" if "已经有一个窗口" in str(exc) else result)
                finally:
                    ui = watch = ring = None
                    next_chat_check = 0.
            time.sleep(.4)
        except recoverable as exc:
            # Dropping the old object discards its tail. A fresh arm takes a
            # baseline of the now-visible chat; no intervening card is replayed.
            if watch is not None:
                service.record(revision, observation_failure(exc))
            ui = watch = ring = None
            next_chat_check = 0.
            service.publish(revision, state)
            time.sleep(2)


def serve(service):
    with ExitStack() as guards:
        if not guards.enter_context(lock(service.guard, 1)):
            return
        while True:
            enabled, revision, saved, _ = service.settings()
            if not enabled:
                # Coordinate release with start/resume. If a new start took
                # the control lock first, it expects this worker to continue.
                with lock(service.control, 5) as held:
                    if held and not service.settings()[0]:
                        guards.close()
                        return
                continue
            try:
                observe(service, revision, saved)
            except Exception:
                service.publish(revision, "fault")
                time.sleep(4)


def start(service):
    enabled, revision, saved, state = service.settings()
    if enabled and state in ("listening", "calling", "ringing", "connected", "warming",
                            "incoming_answering", "incoming_answered", "incoming_connected") and service.running():
        return
    with lock(service.directory / "incoming-verify.lock") as held:
        if not held:
            raise RuntimeError("正在核实两个 QQ，请稍等。")
        import call
        import psutil
        from friend_note import NoteUnavailable
        from incoming_watch import ReceiverWatch
        from qq_ui import UIA_COM_ERRORS, UiUnavailable
        # Only the attended setup may open account cards. Do not move a QQ
        # window if another controller is already dialing or in a live call.
        with call.single_listener():
            ui = None
            if saved:
                try:
                    ui = restore_windows(service.directory, saved)
                except (UiUnavailable, OSError, ValueError, TypeError, KeyError, psutil.Error) + UIA_COM_ERRORS:
                    pass  # Expired QQ processes or windows need fresh numeric profile checks.
            try:
                if ui is None:
                    ui = call.read_pair()
            except UIA_COM_ERRORS + (psutil.Error,):
                raise RuntimeError("QQ 窗口在核实时发生了变化，请打开两端 QQ 后重试。") from None
            if ui.peer_binding is None:
                raise RuntimeError("请先在这台电脑配对主号与肥鱼。")
            try:
                ReceiverWatch.arm(ui, service.directory,
                                  is_enabled=lambda: service.settings()[1] == revision, attended=True)
            except (UiUnavailable, NoteUnavailable) + UIA_COM_ERRORS:
                pass
        service.ensure(binding=[asdict(ui.binding), asdict(ui.peer_binding)], revision=revision)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("start", "stop", "status", "resume", "serve"))
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    directory = Path(os.environ["LOCALAPPDATA"]) / "LIFE-QQ/native-call"
    service = Service(directory)
    try:
        if args.action == "serve":
            serve(service)
            return 0
        if args.action == "start":
            start(service)
        elif args.action == "stop":
            service.pause()
        elif args.action == "resume":
            service.ensure()
        info = service.status()
        if args.json:
            print(json.dumps(info))
        else:
            print("主号来电守候 · " + LABEL[info["state"]])
            if info["result"] in RESULT:
                stamp = time.strftime("%m-%d %H:%M", time.localtime(info["result_time"]))
                print(f"上次处理 {stamp} · {RESULT[info['result']]}")
        return 0
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        if isinstance(exc, RuntimeError):
            print(str(exc), file=sys.stderr)
        else:
            print("未能核实或保存电脑 QQ 的守候设置，请检查两个 QQ 后重试。", file=sys.stderr)
        return 1
    finally:
        service.close()


if __name__ == "__main__":
    sys.exit(main())
