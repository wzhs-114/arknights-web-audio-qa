"""One capture loop shared by the offline simulator and real QA runs."""
from contextlib import nullcontext
import math
from queue import Empty
import time

from audio_link import RUNTIME, Session, SingleInstance, WindowsBackend, discover
from .control import Trial, WRITE_MODES, recover, select
from .evidence import Evidence, new_run, save
from .video import Recording, sound_check
from .windows import Scanner, Portal, com_apartment, shortcuts, foreground


class FakeVolume:
    """An in-memory meter. No device, OBS, process query or volume API."""
    def __init__(self, role):
        self.role = role
        self.level = .05 if role == "game" else .8
        self.muted = False
        self.t = 0

    def GetMasterVolume(self):
        return self.level

    def GetMute(self):
        return self.muted

    def SetMasterVolume(self, value, _):
        self.level = value

    def SetMute(self, value, _):
        self.muted = bool(value)

    def GetPeakValue(self):
        present = (self.t % 6 < 2) == (self.role == "game")
        return (.4 + .3 * math.sin(self.t*8)) if present else 0.


def fake_sessions(game):
    rows = []
    for pid, role in [(11, "game"), (13, "web")]:
        volume = FakeVolume(role)
        rows.append(Session(role, "demo", "离线模拟", pid, pid, (11, 11), role,
                            True, volume, game, volume))
    return rows


def cfg_preflight(settings):
    return settings["case"] in {"AK-00", "EF-00"}


def run(settings, commands, update, root=None):
    demo, mode = settings["demo"], settings["mode"]
    if not demo and mode in WRITE_MODES and not settings.get("keys"):
        raise ValueError("实机干预需要全局快捷键")
    folder = new_run(root or RUNTIME / ("demo" if demo else "runs"), settings["case"])
    log = Evidence(folder, settings)
    update("folder", folder)
    video = Recording(log.origin) if settings["obs"] and not demo else None
    trial = None
    state, restoration = "saved", []
    try:
        with (nullcontext() if demo else com_apartment()), (
                nullcontext() if demo or mode == "watch" else SingleInstance()), (
                shortcuts() if settings.get("keys", False) and not demo else nullcontext(lambda: None)) as poll, (
                nullcontext() if demo else Scanner(settings["game"])) as scanner:
            if mode in WRITE_MODES:
                trial = Trial(folder, mode, settings["game"], log.event, settings["cap"])
            rows = fake_sessions(settings["game"]) if demo else []
            try:
                record_loop(settings, commands, update, log, trial, scanner, poll, rows, video)
            finally:
                if trial and trial.source:
                    try:
                        live = rows if demo else discover(WindowsBackend(profile=settings["game"]))
                        restoration = recover(folder, live)
                        if any(x["result"] != "restored" for x in restoration):
                            log.warn("未完整恢复，请核对当前会话和本轮恢复清单")
                        log.event("恢复", "退出核对 " + str([x["result"] for x in restoration]))
                    except Exception as exc:
                        log.warn("恢复失败，请核对本轮记录 " + str(exc))
                        state = "interrupted"
                if trial and not trial.source:
                    log.warn("尚未启动对照")
                if trial and mode == "auto" and trial.stage < len(trial.levels):
                    log.warn("自动序列未完成")
                if trial and mode != "auto" and trial.stage < 2:
                    log.warn("静音与恢复阶段未完整标记")
    except Exception as exc:
        state = "interrupted"
        log.warn(f"{type(exc).__name__} · {exc}")
    finally:
        if video:
            update("status", "正在收尾并检查录像…")
            try:
                video.end()
                if video.data.get("path") and cfg_preflight(settings):
                    video.data["preflight"] = sound_check(video.data, log.waves)
                    if any(not r.get("signal") for r in video.data["preflight"].values()):
                        log.warn("预检未能在两路独占片段中都检测到音轨信号，请回放核对")
            except Exception as exc:
                log.warn(f"请检查 OBS 状态及原片 · {exc}")
        meta = video.data if video else {"requested": False}
        result = log.finish(state, trial.checks if trial else [], restoration, meta)
    return folder, result


def record_loop(cfg, commands, update, log, trial, scanner, poll, rows, video):
    demo = cfg["demo"]
    portal = Portal() if not demo and cfg["game"] == "arknights" else None
    deadline = time.monotonic() + 60
    groups = {}
    scanned = 0
    stale = False
    stable = None
    started = None
    next_display = next_sample = 0
    last_info = None
    auto_end = None
    info = "等待游戏前台稳定 3 秒" if not demo else "模拟 · 数据不属于实测"
    while True:
        now = time.monotonic()
        if demo:
            scanned = now
            groups = {11: (11, 11, "game"), 13: (11, 11, "web")}
            fg = 11
            for s in rows:
                s.control.t = log.now()
            if not log.processes:
                log.inventory([{"role": "demo"}], [])
        else:
            snap = scanner.latest()
            if snap:
                scanned, rows, groups, processes, errors = snap
                stale = bool(errors)
                log.inventory(processes, errors)
                if portal:
                    try:
                        for marker in portal.poll(groups):
                            log.event("入口", marker)
                    except OSError:
                        log.warn("入口日志暂不可读取")
                        portal = None
            if now - scanned > 2:
                if rows:
                    log.warn("扫描结果已过期，暂停使用旧会话")
                rows, groups = [], {}
                stale = True
            fg = foreground()
        role = groups.get(fg, (0, 0, "other"))[2]
        in_game = role != "other"
        key = poll()
        if not key:
            try:
                key = commands.get_nowait()
            except Empty:
                pass
        if key == "stop":
            if started is None:
                log.warn("开录前取消")
            return
        if started is None:
            if now > deadline:
                raise TimeoutError("60 秒内未确认游戏前台，未开录")
            if in_game:
                stable = stable or now
            else:
                stable = None
            if not demo and (not stable or now - stable < 3):
                if info != last_info:
                    update("status", info)
                    last_info = info
                time.sleep(.05)
                continue
            if video:
                update("status", "正在连接 OBS 并确认录制计时…")
                video.start()
                save(log.folder / "recording.json", video.data)
            started = time.monotonic()
            log.event("阶段", "开始采样")
            if cfg.get("keys", False) and not demo:
                info = "先记录基准，F6 开始干预" if trial else "采样中 · F6 标记，F9 收尾"
            else:
                info = "采样中 · 可用面板标记，结束时点击「停止并恢复」"
            if not demo:
                while True:
                    pending = poll()
                    if pending is None:
                        break
                    if pending == "stop":
                        return
                continue  # refresh after waiting on OBS before any writes
        t = log.now()
        if now - started >= cfg["seconds"] or (auto_end is not None and t >= auto_end):
            log.event("阶段", "到时收尾")
            return
        if video:
            video.poll(t)
        if key in ("heard", "silent"):
            log.event("有声" if key == "heard" else "无声", "本人标记" if not demo else "模拟标记")
        if key == "next" and not trial:
            log.event("标记", "阶段分界")
        if trial:
            timed = trial.next_time is not None and t >= trial.next_time
            if trial.stage and trial.mode == "auto" and auto_end is None and not in_game:
                raise RuntimeError("自动验收期间失焦，已中止")
            manual = key == "next" and (not trial.stage or trial.mode != "auto" and trial.stage == 1)
            if manual or timed:
                if not demo and (stale or time.monotonic() - scanned > 2):
                    raise RuntimeError("扫描无效或已过期，取消干预")
                if not demo:
                    rows = discover(WindowsBackend(profile=cfg["game"], metering=True))
                source, target = select(rows, cfg["game"], trial.mode)
                if groups.get(foreground() if not demo else fg, ())[:2] != source.group:
                    raise RuntimeError("干预前未能确认操作对象在前台")
                step = trial.advance(rows, t)
                if step == "auto":
                    info = f"自动核对 {trial.stage}/{len(trial.levels)}"
                    if trial.stage == len(trial.levels):
                        trial.next_time = None
                        auto_end = t + 2
                else:
                    restore, stop = ("点击「阶段」", "点击「停止并恢复」") if demo else ("F6", "F9")
                    info = f"已静音 · {restore}恢复" if step == "muted" else f"已恢复 · 复核听感后 {stop}收尾"
        if info != last_info:
            update("status", info)
            last_info = info
        values = []
        for s in rows:
            try:
                values.append((s, s.read(), float(s.meter.GetPeakValue()) if s.meter else None))
            except Exception as exc:
                log.warn(f"会话 {s.pid} 读取失败 · {type(exc).__name__}")
        log.sample(log.now(), values, role)
        if now >= next_display:
            next_display = now + .12
            update("data", (now-started, role, log.frames,
                            [(s.role, s.pid, level, peak) for s, level, peak in values], stale or len(values) < len(rows)))
        next_sample = max(next_sample + .025, now)
        time.sleep(max(0., next_sample - time.monotonic()))
