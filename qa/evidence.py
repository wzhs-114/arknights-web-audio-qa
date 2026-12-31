"""One immutable-name run per attempt. Only numeric meter data, never PCM."""
import csv
from datetime import datetime
import json
from pathlib import Path
import platform
import time
import uuid

THRESHOLD = 1e-5


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def new_run(root, case):
    # case is selected from the catalog. Never use a free-form label as a path.
    suffix = uuid.uuid4().hex[:10]
    folder = Path(root) / f"{datetime.now():%Y%m%d-%H%M%S-%f}-{case}-{suffix}"
    folder.mkdir(parents=True, exist_ok=False)
    return folder


class Evidence:
    def __init__(self, folder, settings):
        self.folder = folder
        self.origin = time.perf_counter_ns()
        self.streams = []
        self.ids, self.latest, self.summary = {}, {}, {}
        self.processes, self.focus, self.flags = [], None, set()
        self.last_flush = self.last_sample = None
        self.max_gap = self.frames = 0
        self.waves = {}
        self.actions = []
        self.pauses = []
        self.config = dict(settings, started=datetime.now().astimezone().isoformat(),
                           system=platform.platform(), threshold=THRESHOLD)
        save(folder / "environment.json", self.config)
        save(folder / "result.json", {"state": "interrupted", "note": "尚未正常收尾，勿判通过"})
        self.events = self.file("events", "t_s,type,detail")
        self.peaks = self.file("peaks", "t_s,id,peak")
        self.sessions = self.file("sessions", "t_s,id,role,pid,active,volume,muted,present")

    def now(self):
        return round((time.perf_counter_ns() - self.origin) / 1e9, 6)

    def file(self, name, columns):
        f = (self.folder / (name + ".csv")).open("x", encoding="utf-8-sig", newline="")
        self.streams.append(f)
        out = csv.writer(f)
        out.writerow(columns.split(","))
        return out

    def event(self, kind, detail="", at=None):
        t = self.now() if at is None else at
        self.events.writerow([t, kind, detail])
        if kind in ("有声", "无声", "标记", "阶段", "前台", "入口", "干预", "恢复"):
            self.actions.append((t, kind, detail))
        self.streams[0].flush()

    def warn(self, reason):
        if reason not in self.flags:
            self.flags.add(reason)
            self.event("需复核", reason)

    def inventory(self, processes, warnings):
        if not self.processes or processes != self.processes[-1]["processes"]:
            self.processes.append({"t_s": self.now(), "processes": processes})
            save(self.folder / "process-tree.json", self.processes)
        for warning in warnings:
            self.warn(warning)

    def sample(self, t, readings, focus):
        if self.last_sample is not None:
            gap = t - self.last_sample
            self.max_gap = max(self.max_gap, gap)
            if gap > .1:
                self.pauses.append((t, round(gap, 4)))
                self.warn("采样有超过 100 ms 的间隔")
        self.last_sample = t
        self.frames += 1
        if focus != self.focus:
            self.focus = focus
            self.event("前台", focus, t)
        seen = set()
        for sess, level, peak in readings:
            identity = (sess.key, sess.created)
            if identity not in self.ids:
                idx = len(self.ids) + 1
                self.ids[identity] = idx
                self.summary[idx] = {**sess.describe(), "n": 0, "signal": 0, "max": None,
                                     "missing": 0, "first": t}
                save(self.folder / "identities.json", self.summary)
            idx = self.ids[identity]
            seen.add(idx)
            state = (sess.role, sess.pid, int(sess.active), level.volume, int(level.muted))
            if self.latest.get(idx) != state:
                self.sessions.writerow([t, idx, *state, 1])
                self.latest[idx] = state
            d = self.summary[idx]
            d["last"] = t
            self.peaks.writerow([t, idx, peak])
            if peak is None:
                d["missing"] += 1
                self.warn(f"会话 {idx} 峰值缺失，未以零替代")
                continue
            d["n"] += 1
            d["max"] = max(d["max"] or 0, peak)
            d["signal"] += int(peak > THRESHOLD)
            point = (sess.role, int(t * 10))
            self.waves[point] = max(peak, self.waves.get(point, 0))
        for idx in self.latest.keys() - seen:
            self.sessions.writerow([t, idx, *self.latest.pop(idx), 0])
        if self.last_flush is None or t - self.last_flush > .5:
            for stream in self.streams:
                stream.flush()
            self.last_flush = t

    def finish(self, state, checks, restoration, recording):
        for f in self.streams:
            f.close()
        if not all(any(d["role"] == role and d["n"] for d in self.summary.values())
                   for role in ("game", "web")):
            self.flags.add("缺少至少一路有效采样")
        if self.flags and state == "saved":
            state = "review"
        result = dict(state=state, frames=self.frames, duration_s=self.last_sample,
                      case=self.config["case"], game=self.config.get("game"),
                      demo=self.config.get("demo", False), mode=self.config.get("mode"),
                      max_gap_s=round(self.max_gap, 6), gaps=self.pauses, sessions=self.summary,
                      checks=checks, recovery=restoration, warnings=sorted(self.flags),
                      hearing="听感以本人确认为准，允许录后补充", finished=datetime.now().astimezone().isoformat())
        save(self.folder / "recording.json", recording)
        save(self.folder / "result.json", result)
        prefix = "离线模拟 · " if self.config.get("demo") else ""
        rows = ["# " + prefix + self.config["case"] + " · " + state, "",
                "游戏内音量条件为本人填报，须结合画面确认。峰值反映信号，听感由本人判断。",
                "图中每列为 100 ms 峰值最大值。空白为缺测，底线为有采样但无明显信号。",
                "", "![两路峰值](timeline.svg)", "", "## 记录", ""]
        for idx, d in self.summary.items():
            rows.append(f"- {idx} · {d['role']} 阈上 {d['signal']}/{d['n']}，缺测 {d['missing']}")
        rows += ["", "## 操作与本人听感", ""]
        rows += [f"- {t:.3f} s　{k}　{v}" for t, k, v in self.actions]
        rows += ["", "## 复核项", ""] + ["- " + x for x in sorted(self.flags)]
        rows += ["- [ ] 用画面核对版本、入口、音量设置及触发次数",
                 "- [ ] 对照回放、本人听感与事件，填写实际结果和判定"]
        (self.folder / "review.md").write_text("\n".join(rows) + "\n", encoding="utf8")
        self.chart(prefix)
        return result

    def chart(self, prefix):
        end = max(self.last_sample or .1, .1)
        width = 960
        scale = max(1., max(self.waves.values(), default=0))
        out = ['<svg xmlns="http://www.w3.org/2000/svg" width="1120" height="398" viewBox="0 0 1120 398">',
               '<rect width="1120" height="398" rx="14" fill="#131c28"/>',
               '<g fill="#e5eaf2" font-family="Segoe UI,Microsoft YaHei" font-size="16">',
               f'<text x="36" y="38">{prefix}{self.config["case"]}    /    100 ms MAX    /    0 – {scale:.3f}</text>']
        for i in range(7):
            x = 112 + i * width / 6
            out += [f'<path stroke="#354256" d="M{x} 62V330"/>',
                    f'<text x="{x}" y="358" text-anchor="middle">{end*i/6:.1f}s</text>']
        for role, y, color in [("game", 182, "#66cddd"), ("web", 326, "#f4c477")]:
            out.append(f'<text x="34" y="{y-60}" fill="{color}">{role.upper()}</text>')
            # Reduce by pixel, preserving peaks and gaps rather than interpolating missing data.
            columns = {}
            step = width / max(end * 10, 1)
            for (name, bucket), value in self.waves.items():
                if name == role:
                    x = int(bucket * step + min(step, width) / 2)
                    columns[x] = max(value, columns.get(x, 0))
            path = "".join(f"M{112+x} {y}v-{max(1, v*116/scale):.2f}" for x,v in columns.items())
            out.append(f'<path stroke="{color}" stroke-width="{max(1,step):.2f}" d="{path}"/>')
        for t, k, _ in self.actions:
            if k in ("有声", "无声", "标记", "干预", "恢复"):
                x = 112 + min(t/end, 1) * width
                out.append(f'<path stroke="#fff" opacity=".7" stroke-dasharray="3,5" d="M{x:.1f} 60V330"/>')
        out.append('<text x="36" y="384">虚线为听感或操作标记 · 详见 events.csv · 同类会话取最大值</text></g></svg>')
        (self.folder / "timeline.svg").write_text("\n".join(out), encoding="utf8")
