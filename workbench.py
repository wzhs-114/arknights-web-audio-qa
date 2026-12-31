"""Double-click AudioQA.cmd. UI thread never owns a COM session."""
import os
from pathlib import Path
import queue
import sys
import threading
import tkinter as tk
from tkinter import ttk, messagebox

from audio_link import RUNTIME
from qa.catalog import GAMES, MODES, CASES, HINTS
from qa.control import WRITE_MODES
from qa.runner import run

BG, PANEL, FIELD, INK, DIM = "#111820", "#1b252f", "#263441", "#eef3f5", "#adbecb"
GOLD, BLUE, GREEN = "#f5c65b", "#71d2ef", "#94dbb2"

ACTIONS = ((6, "阶段", "next"), (7, "有声", "heard"), (8, "无声", "silent"), (9, "停止并恢复", "stop"))


def label(parent, text, size=10, color=INK, bold=False, **kw):
    return tk.Label(parent, text=text, font=("Microsoft YaHei UI", size, "bold" if bold else "normal"),
                    bg=parent["bg"], fg=color, anchor="w", **kw)


def button(parent, name, cmd, primary=False):
    return tk.Button(parent, text=name, command=cmd, cursor="hand2", bg=GOLD if primary else FIELD,
                     fg=BG if primary else INK, disabledforeground="#758391", relief="flat", borderwidth=0,
                     activebackground=GREEN, activeforeground=BG, padx=14, pady=8,
                     font=("Microsoft YaHei UI", 10, "bold"))


class Meter:
    def __init__(self, parent, name, color):
        self.card = card = tk.Frame(parent, bg=PANEL, padx=18, pady=13)
        self.title = label(card, name, 10, color, True)
        self.title.pack(fill="x")
        self.value = label(card, "等待会话", 16, INK, True)
        self.value.pack(fill="x", pady=(3, 7))
        self.bar = tk.Canvas(card, height=6, bg=FIELD, bd=0, highlightthickness=0)
        self.bar.pack(fill="x")
        self.last_read = None
        self.fill = self.bar.create_rectangle(0, 0, 0, 6, fill=color, outline="")
        self.detail = label(card, "峰值  —", 9, DIM)
        self.detail.pack(fill="x", pady=(5, 0))

    def update(self, rows, stale=False):
        if stale and not rows and self.last_read is not None:
            self.detail.configure(text="暂时无法读取 · 保留上次结果")
            return
        if len(rows) != 1:
            self.last_read = None
            self.value.configure(text="等待会话" if not rows else f"{len(rows)} 个候选")
            self.detail.configure(text="峰值  —" if not rows else "各路读数见本轮记录")
            self.bar.coords(self.fill, 0, 0, 0, 6)
            return
        _, pid, level, peak = rows[0]
        self.value.configure(text=f"{level.volume:.0%}    {'已静音' if level.muted else '未静音'}")
        if peak is None and self.last_read and self.last_read[0] == pid:
            self.detail.configure(text=f"PID  {pid}      峰值暂缺 · 上次 {self.last_read[1]:.5f}")
            return
        self.last_read = (pid, peak) if peak is not None else None
        self.detail.configure(text=f"PID  {pid}      峰值  " + ("缺测" if peak is None else f"{peak:.5f}"))
        self.bar.coords(self.fill, 0, 0, self.bar.winfo_width()*min(1, peak or 0), 6)


class App:
    def __init__(self, root):
        self.root = root
        root.title("音频调查台   /   Arknights Audio Link")
        root.configure(bg=BG)
        root.option_add("*Font", ("Microsoft YaHei UI", 10))
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("TCombobox", padding=6, borderwidth=0, arrowcolor=INK,
                        lightcolor=FIELD, darkcolor=FIELD, bordercolor="#425462")
        style.map("TCombobox", fieldbackground=[("disabled", "#202d38"), ("readonly", FIELD)], background=[("disabled", "#202d38"), ("readonly", FIELD)],
                  foreground=[("disabled", DIM), ("readonly", INK)], selectforeground=[("disabled", DIM), ("readonly", INK)],
                  selectbackground=[("disabled", "#202d38"), ("readonly", FIELD)])
        root.option_add("*TCombobox*Listbox.background", FIELD)
        root.option_add("*TCombobox*Listbox.foreground", INK)
        root.option_add("*TCombobox*Listbox.selectBackground", "#355871")
        self.bus, self.busy, self.closing = queue.Queue(), False, False
        self.folder = None
        self.controls = []
        wrap = tk.Frame(root, bg=BG, padx=24, pady=17)
        wrap.pack(fill="both", expand=True)
        row = tk.Frame(wrap, bg=BG)
        row.pack(fill="x")
        label(row, "音频调查台", 20, INK, True).pack(side="left")
        label(row, "   /   AUDIO QA", 10, GOLD, True).pack(side="left", pady=(8, 0))
        self.badge = label(row, "只读调查", 10, GREEN, True)
        self.badge.pack(side="right")
        grid = tk.Frame(wrap, bg=PANEL, padx=14, pady=9)
        grid.pack(fill="x", pady=(12, 10))
        for i, w in enumerate([1, 2, 1]):
            grid.columnconfigure(i, weight=w)

        def field(text, r, c, vals, width):
            label(grid, text, 9, DIM).grid(row=r, column=c, sticky="w", padx=5, pady=(3, 3))
            box = ttk.Combobox(grid, state="readonly", values=vals, width=width)
            box.current(0)
            box.grid(row=r+1, column=c, sticky="ew", padx=5, pady=(0, 5))
            box.bind("<<ComboboxSelected>>", self.changed)
            self.controls.append((box, "readonly"))
            return box

        self.game = field("游戏", 0, 0, list(GAMES.values()), 14)
        self.case = field("本轮用例", 0, 1, CASES["arknights"], 30)
        self.mode = field("工作模式", 0, 2, list(MODES.values()), 18)
        self.duration = field("最长时长（秒）", 2, 0, [120, 30, 60, 300, 600, 1800], 14)
        self.slider = field("游戏内音量 · 按实际设置填写", 2, 1,
                            ["待确认", "正常", "0", "关闭音乐", "低档", "中档", "过程变化，见录像"], 26)
        self.cap = field("自动档位上限", 2, 2, ["5%", "10%", "15%"], 18)
        row = tk.Frame(grid, bg=PANEL)
        row.grid(row=4, column=0, columnspan=3, sticky="ew", pady=(5, 1))
        self.demo, self.obs, self.keys = tk.BooleanVar(), tk.BooleanVar(), tk.BooleanVar()
        for title, flag in [("OBS 联录", self.obs), ("全局快捷键", self.keys), ("离线模拟", self.demo)]:
            chk = tk.Checkbutton(row, text=title, variable=flag, command=self.changed, bg=PANEL,
                                 fg=INK, selectcolor=BG, activeforeground=GOLD, activebackground=PANEL,
                                 highlightthickness=0, bd=0, padx=5)
            chk.pack(side="left", padx=(0, 13))
            self.controls.append((chk, "normal"))
        self.note = label(row, "等待前台后开录", 9, DIM)
        self.note.pack(side="right", padx=5)
        row = tk.Frame(wrap, bg=BG)
        row.pack(fill="x")
        self.meters = {}
        for i, (key, name, color) in enumerate([("game", "01   游戏主会话", BLUE),
                                                 ("web", "02   网页音频服务", GOLD)]):
            row.columnconfigure(i, weight=1, uniform="meter")
            meter = self.meters[key] = Meter(row, name, color)
            meter.card.grid(row=0, column=i, sticky="ew", padx=(0, 5) if i == 0 else (5, 0))
        self.hint = label(wrap, "", 10, GOLD)
        self.hint.pack(fill="x", pady=(11, 3))
        self.status = label(wrap, "就绪 · 先做一段短录，回放核实主页与网页声音。", 10, INK,
                            wraplength=760, justify="left", height=2)
        self.status.pack(fill="x")
        self.progress = label(wrap, "00:00     ·     尚未采样", 9, DIM)
        self.progress.pack(fill="x", pady=(4, 10))
        row = tk.Frame(wrap, bg=BG)
        row.pack(fill="x")
        self.start_btn = button(row, "开始本轮", self.start, True)
        self.start_btn.pack(side="left", padx=(0, 7))
        self.actions = []
        for key, title, cmd in ACTIONS:
            b = button(row, title, lambda c=cmd: self.commands.put(c))
            b.configure(width=12 if key == 9 else 7)
            self.actions.append(b)
            b.pack(side="left", padx=(0, 7))
            b.configure(state="disabled")
        self.open_btn = button(row, "查看记录", self.open_folder)
        self.open_btn.pack(side="right")
        label(wrap, "启用快捷键后需同时按 Ctrl + Alt    /    改音量需游戏前台    /    峰值不代表实际听感",
              9, DIM).pack(fill="x", pady=(10, 0))
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(80, self.pump)
        self.changed()

    def changed(self, event=None):
        if event and event.widget is self.game:
            self.case.configure(values=CASES[self.profile()])
            self.case.current(0)
        if not self.busy and (self.demo.get(), self.game.get(), self.case.get(), self.mode.get()) != getattr(self, "selection", None):
            self.selection = (self.demo.get(), self.game.get(), self.case.get(), self.mode.get())
            for meter in self.meters.values():
                meter.update([])
            self.progress.configure(text="00:00     ·     尚未采样")
            self.status.configure(text="就绪 · 先做一段短录，回放核实主页与网页声音。")
        mode = self.operation()
        simulated = self.demo.get()
        keys_enabled = self.keys.get() and not simulated
        for action, (key, caption, _) in zip(self.actions, ACTIONS):
            action.configure(text=f"F{key}  {caption}" if keys_enabled else caption)
        hint = HINTS[mode]
        if not keys_enabled:
            if simulated:
                hint = "离线模拟 · 用下方按钮标记听感或切换阶段，停止时结束模拟。"
            elif mode in WRITE_MODES:
                hint = "本模式会更改音量，请勾选「全局快捷键」并核对操作对象。"
            else:
                hint = "未启用快捷键 · 可连续录制，听感可在结束后补充。点击「停止并恢复」收尾。"
        self.hint.configure(text=hint)
        self.note.configure(text="不连接音频设备、OBS 或快捷键" if simulated else "游戏前台稳定 3 秒后启动")
        self.badge.configure(text="离线模拟" if simulated else
                             ("将改变应用音量" if mode in WRITE_MODES else "只读会话"),
                             fg=GOLD if simulated or mode in WRITE_MODES else GREEN)
        self.cap.configure(state="readonly" if mode == "auto" and not self.busy else "disabled")

    def profile(self):
        return list(GAMES)[self.game.current()]

    def operation(self):
        return list(MODES)[self.mode.current()]

    def start(self):
        if self.busy:
            return
        mode = self.operation()
        cfg = dict(game=self.profile(), case=self.case.get().split()[0], mode=mode,
                   seconds=int(self.duration.get()), cap=int(self.cap.get()[:-1]),
                   demo=self.demo.get(), obs=self.obs.get(), keys=self.keys.get(), slider=self.slider.get())
        if cfg["demo"]:
            cfg.update(obs=False, keys=False)
        elif mode in WRITE_MODES:
            if not cfg["keys"]:
                self.status.configure(text="干预需要全局快捷键，以免返回面板时改变前台状态。")
                return
            if not messagebox.askokcancel("核对测试条件",
                    f"{self.game.get()} · {self.mode.get()}\n{HINTS[mode]}\n"
                    "会保存原值，退出时尝试恢复。不要手动调整 Windows 音量。"
                    "\n仅对本轮有效，按 Ctrl + Alt + F9 停止。", parent=self.root):
                return
        self.commands = queue.Queue()
        self.busy = True
        self.start_btn.configure(state="disabled")
        for c, _ in self.controls:
            c.configure(state="disabled")
        for b in self.actions:
            b.configure(state="normal")
        for meter in self.meters.values():
            meter.update([])
        self.status.configure(text="准备本轮…")
        self.progress.configure(text="00:00     ·     准备中")

        def worker():
            try:
                f, result = run(cfg, self.commands, lambda k, v: self.bus.put((k, v)))
                self.bus.put(("end", result))
            except Exception as e:
                self.bus.put(("end", {"state": "interrupted", "warnings": [str(e)]}))

        threading.Thread(target=worker, daemon=False).start()

    def pump(self):
        while not self.bus.empty():
            k, value = self.bus.get_nowait()
            if k == "folder":
                self.folder = value
            elif k == "status":
                self.status.configure(text=value)
            elif k == "data":
                seconds, focus, count, rows, stale = value
                name = {"game": "游戏", "platform": "网页窗口", "web": "网页服务", "other": "其他窗口"}[focus]
                self.progress.configure(text=f"{int(seconds)//60:02}:{int(seconds)%60:02}     ·     前台 {name}     ·     {count:,} 次采样")
                for role, meter in self.meters.items():
                    meter.update([row for row in rows if row[0] == role], stale=stale)
            elif k == "end":
                self.busy = False
                self.start_btn.configure(state="normal")
                for c, state in self.controls:
                    c.configure(state=state)
                for b in self.actions:
                    b.configure(state="disabled")
                self.changed()
                title = {"saved": "已保存，待核对", "review": "需复核", "interrupted": "已中断"}[value["state"]]
                self.status.configure(text=title + " · " + (" / ".join(value["warnings"])[:90] or "打开记录，检查听感与设置"))
                if self.closing:
                    self.root.destroy()
                    return
        self.root.after(80, self.pump)

    def open_folder(self):
        path = self.folder or RUNTIME
        if path.exists():
            os.startfile(str(path))

    def close(self):
        if self.busy:
            self.closing = True
            self.status.configure(text="收尾中，正在检查恢复结果…")
            self.commands.put("stop")
        else:
            self.root.destroy()


if __name__ == "__main__":
    window = tk.Tk()
    app = App(window)
    window.mainloop()
