"""Foreground classification, hotkeys and off-loop Core Audio enumeration."""
import ctypes as ct
from ctypes import wintypes as wt
from contextlib import contextmanager
from pathlib import Path
from queue import Empty, Queue
import re
import threading
import time

from audio_link import WindowsBackend, discover


@contextmanager
def com_apartment():
    # Each worker uses the MTA. Handles do not cross into Tk's UI thread.
    ole = ct.WinDLL("ole32")
    hr = ole.CoInitializeEx(None, 0)
    if hr not in (0, 1):
        raise OSError(f"COM 初始化失败 {hr}")
    try:
        yield
    finally:
        ole.CoUninitialize()


def foreground():
    u = ct.WinDLL("user32")
    u.GetForegroundWindow.restype = wt.HWND
    u.GetWindowThreadProcessId.argtypes = [wt.HWND, ct.POINTER(wt.DWORD)]
    pid = wt.DWORD()
    u.GetWindowThreadProcessId(u.GetForegroundWindow(), ct.byref(pid))
    return pid.value


@contextmanager
def shortcuts():
    from collections import deque
    u = ct.WinDLL("user32")
    keys = {6: "next", 7: "heard", 8: "silent", 9: "stop"}
    installed = []
    pending = deque()

    def poll():
        msg = wt.MSG()
        while u.PeekMessageW(ct.byref(msg), None, 0x312, 0x312, 1):
            if msg.wParam in keys:
                pending.append(keys[msg.wParam])
        return pending.popleft() if pending else None

    try:
        for key in keys:
            if not u.RegisterHotKey(None, key, 0x4003, 0x6F + key):
                raise RuntimeError(f"Ctrl + Alt + F{key} 注册失败，只读采集可取消全局快捷键，干预请先解决冲突")
            installed.append(key)
        yield poll
    finally:
        for key in installed:
            u.UnregisterHotKey(None, key)


def snapshot(backend, sessions):
    groups = backend.roles.copy()
    for p in backend.processes.values():
        if p.name.lower() == "platformprocess.exe" and p.ppid in groups:
            owner = groups[p.ppid]
            if owner[2] == "game" and p.created >= owner[1] and (
                    Path(p.exe).parent == Path(backend.processes[p.ppid].exe).parent):
                groups[p.pid] = (*owner[:2], "platform")
    processes = [{"pid": p.pid, "ppid": p.ppid, "name": p.name, "created": p.created,
                  "role": groups[p.pid][2]} for p in backend.processes.values() if p.pid in groups]
    return (time.monotonic(), sessions, groups, processes, list(backend.last_errors))


class Scanner:
    def __init__(self, profile):
        self.game = profile
        self.queue = Queue()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def run(self):
        try:
            with com_apartment():
                backend = WindowsBackend(profile=self.game, metering=True)
                while not self.stop.is_set():
                    try:
                        self.queue.put(snapshot(backend, discover(backend)))
                    except OSError as exc:
                        self.queue.put((time.monotonic(), [], {}, [], [str(exc)]))
                    self.stop.wait(.4)
        except Exception as exc:
            self.queue.put(exc)

    def latest(self):
        found = None
        while True:
            try:
                found = self.queue.get_nowait()
                if isinstance(found, Exception):
                    raise found
            except Empty:
                return found

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join(timeout=3)


class Portal:
    """Read only fresh, whitelisted markers. Never retain request text or URLs."""
    def __init__(self, path=None):
        self.path = path or (Path.home() / "AppData/LocalLow/Hypergryph/Arknights/sdklogs/HGWebview.log")
        self.pos = self.path.stat().st_size if self.path.exists() else 0

    def poll(self, groups):
        if not self.path.is_file():
            return []
        if self.path.stat().st_size < self.pos:
            self.pos = 0
        with self.path.open("rb") as f:
            f.seek(self.pos)
            data = f.read(262144)
            end = data.rfind(b"\n")
            if end < 0:
                return []
            self.pos += end + 1
        hits = []
        for line in data[:end].decode("utf8", "replace").splitlines():
            m = re.search(r"^\[([\d:. -]+)\].*?\[process (\d+)\].*OpenWebPortal, target: communication_channel\b", line)
            if m and groups.get(int(m[2]), (None, None, None))[2] == "platform":
                hits.append(m[1] + " · communication_channel")
        return hits
