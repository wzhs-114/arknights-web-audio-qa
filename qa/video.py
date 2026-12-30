"""OBS v5 synchronization using the existing DualSense recording workflow."""
import json
from pathlib import Path
import shutil
import statistics
import subprocess
import time

from .obs_control import ObsError, local_obs


def probe(path, last_ms):
    """Wait for the output index, then verify both track types and duration."""
    if not shutil.which("ffprobe"):
        raise ObsError("需要 ffprobe 才能验证视频和音轨")
    deadline = time.monotonic() + 6
    previous = None
    file = Path(path)
    while True:
        try:
            size = file.stat().st_size
            if size and size == previous:
                data = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                                       "stream=index,codec_type,codec_name:format=duration",
                                       "-of", "json", str(file)], capture_output=True, timeout=10,
                                      creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                if not data.returncode:
                    info = json.loads(data.stdout)
                    duration = float(info.get("format", {}).get("duration", 0))
                    if duration > 0 and duration >= last_ms / 1000 - .25:
                        break
            previous = size
        except (OSError, ValueError):
            pass
        if time.monotonic() >= deadline:
            raise ObsError("输出文件、索引或时长异常，请保留原片复核")
        time.sleep(.25)
    kinds = {s["codec_type"] for s in info["streams"]}
    if not {"video", "audio"} <= kinds:
        raise ObsError("录像缺少视频或音轨")
    return {"size": size, "duration_s": duration, "streams": info["streams"],
            "audio_content": "待回放核实游戏与网页两路收音"}


def align(samples):
    offsets = [s["mid_us"] - 1000*s["obs_ms"] for s in samples if s["obs_ms"] > 0]
    if not offsets:
        raise ObsError("没有有效 OBS 时间锚点")
    return {"video_zero_us": round(statistics.median(offsets)),
            "spread_us": max(offsets) - min(offsets),
            "max_rtt_us": max(s["rtt_us"] for s in samples)}


class Recording:
    def __init__(self, origin, provider=local_obs):
        self.origin = origin
        self.provider = provider
        self.data = {"requested": True, "clock": []}
        self.obs = None
        self.next_sample = 0

    def start(self):
        if not shutil.which("ffprobe"):
            raise ObsError("未找到 ffprobe，先检查环境")
        self.context = self.provider()
        self.obs = self.context.__enter__()
        self.data.update(self.obs.inspect())
        self.obs.start()
        deadline = time.monotonic() + 8
        while True:
            item = self.obs.sample(self.origin)
            if item and item["obs_ms"]:
                self.data["clock"].append(item)
                return
            if time.monotonic() >= deadline:
                raise ObsError("OBS 计时未启动")
            time.sleep(.08)

    def poll(self, t):
        if t >= self.next_sample:
            self.next_sample = t + 1
            mark = self.obs.sample(self.origin)
            if mark:
                self.data["clock"].append(mark)

    def end(self):
        if self.obs is None:
            return
        try:
            if self.obs.owned and not self.obs.lost:
                self.data["path"] = self.obs.finish()
            elif self.obs.start_requested:
                raise ObsError("OBS 录制归属不明，请查看 OBS，未接管其他录制")
            else:
                return
        finally:
            self.context.__exit__(None, None, None)
        self.data.update(align(self.data["clock"]))
        self.data.update(probe(self.data["path"], self.obs.last_ms))
        if self.obs.changed or max(self.data["spread_us"], self.data["max_rtt_us"]) > 100000:
            raise ObsError("场景、分卷、暂停或时间偏差需复核")


def sound_check(recording, waves):
    """Check for any recorded signal near an exclusive meter peak. Never assert attribution."""
    import re
    from .evidence import THRESHOLD
    if not shutil.which("ffmpeg"):
        raise ObsError("预检需要 ffmpeg 检查音轨")
    results = {}
    zero = recording["video_zero_us"] / 1e6
    for role, other in [("game", "web"), ("web", "game")]:
        hits = [(v, bucket) for (key, bucket), v in waves.items()
                if key == role and v > THRESHOLD and 0 <= waves.get((other, bucket), -1) <= THRESHOLD
                and zero <= bucket / 10 < zero + recording["duration_s"]]
        if not hits:
            results[role] = {"reason": "没有两路均可读且仅此路超阈的时间窗"}
            continue
        v, bucket = max(hits)
        pos = max(0., bucket / 10 - zero - .15)
        data = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-ss", f"{pos:.6f}",
                               "-i", str(recording["path"]), "-t", "0.4",
                               "-map", "0:a:0", "-af", "volumedetect", "-f", "null", "-"],
                              capture_output=True, timeout=15,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        found = re.search(rb"max_volume:\s*(-?[\d.]+) dB", data.stderr)
        if data.returncode or not found:
            raise ObsError("预检未能核对首音轨")
        db = float(found[1])
        results[role] = dict(video_start_s=round(pos, 4), meter=v, dbfs=db,
                             signal=db > -90, note="仅确认邻近有信号，需本人回放核实声源")
    return results
