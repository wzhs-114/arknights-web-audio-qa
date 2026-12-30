"""Guarded, opt-in interventions. Never run under the normal volume mirror."""
from dataclasses import asdict
import json
import time

from audio_link import Journal, Level, Linker, choose_source
from .evidence import save

WRITE_MODES = {"main", "web", "auto"}


def select(sessions, game, mode):
    mains = [s for s in sessions if s.profile == game and s.role == "game"]
    webs = [s for s in sessions if s.profile == game and s.role == "web"]
    if len(mains) != 1:
        raise RuntimeError("需要唯一的游戏主会话")
    if mode == "main":
        return mains[0], None
    if (len(webs) != 1 or choose_source(webs[0], sessions) is not mains[0]
            or webs[0].device != mains[0].device):
        raise RuntimeError("需要唯一的同设备网页会话，请先打开网页并触发声音")
    return mains[0], webs[0]


def same(session, record):
    return all(session.describe()[field] == record[field]
               for field in ("profile", "role", "group", "pid", "created", "key", "device"))


def recover_source(folder, sessions):
    path = folder / "test-source.json"
    if not path.exists():
        return []
    record = json.loads(path.read_text(encoding="utf8"))
    if record.get("restored"):
        return []
    matching = [s for s in sessions if s.role == "game" and same(s, record)]
    result = {"role": "game", "result": "session_gone_or_identity_changed"}
    if len(matching) == 1:
        s = matching[0]
        before, now = Level(**record["before"]), s.read()
        if not now.close(before):
            if not any(now.close(Level(**record[k])) for k in ("last", "intended")):
                return [{"role": "game", "result": "skipped_external_change"}]
            s.write(before)
        if s.read().close(before):
            result["result"] = "restored"
            save(path, dict(record, restored=True))
        else:
            result["result"] = "error"
    return [result]


def recover(folder, sessions):
    results = []
    for role in ("web", "game"):
        try:
            if role == "game":
                results.extend(recover_source(folder, sessions))
            else:
                results.extend(Linker(Journal(folder / "test-web.json")).restore(sessions))
        except Exception as exc:
            results.append({"role": role, "result": "error", "detail": str(exc)})
    return results


class Trial:
    """Manual A → mute → restore, or the production linker with a test source."""
    def __init__(self, folder, mode, game, event, cap=5):
        if mode not in WRITE_MODES or cap not in (5, 10, 15):
            raise ValueError("无效干预参数")
        self.folder, self.mode, self.game, self.event = folder, mode, game, event
        self.mirror = Linker(Journal(folder / "test-web.json"))
        self.levels = [Level(0, False)]
        for n in range(5, cap + 1, 5):
            self.levels.extend([Level(n/100, False), Level(n/100, True)])
        self.levels.append(Level(cap/100, False))
        self.checks = []
        self.source = self.target = None
        self.expected = {}
        self.next_time = None
        self.original = None
        self.stage = 0

    def write_source(self, source, desired):
        before = source.read()
        stamp = {**source.describe(), "before": asdict(self.original), "last": asdict(before),
                 "intended": asdict(desired)}
        path = self.folder / "test-source.json"
        save(path, stamp)
        try:
            source.write(desired)
        finally:
            actual = source.read()
            save(path, dict(stamp, last=asdict(actual)))
        if not actual.close(desired):
            raise RuntimeError("主会话写入回读不符")

    def advance(self, sessions, t):
        source, target = select(sessions, self.game, self.mode)
        if self.stage == 0:
            self.source = source.describe()
            self.target = target.describe() if target else None
            self.original = source.read()
            if self.mode != "auto" and (target or source).read().muted:
                raise RuntimeError("目标已静音，先确认基准状态")
        elif not same(source, self.source) or (target and not same(target, self.target)):
            raise RuntimeError("目标会话已变化，停止写入")
        for s in (source, target):
            if s and s.key in self.expected and not s.read().close(self.expected[s.key]):
                raise RuntimeError("发现外部调整，停止干预并保留手动设置")
        if self.mode != "auto" and self.stage == 1:
            outcome = recover(self.folder, sessions)
            self.event("恢复", json.dumps(outcome, ensure_ascii=False))
            self.checks.append({"operation": "restore", "results": outcome,
                                "passed": bool(outcome) and all(x["result"] == "restored" for x in outcome)})
            if not self.checks[-1]["passed"]:
                raise RuntimeError("原状态未能完整恢复")
            self.stage += 1
            return "restored"
        start = time.perf_counter()
        if self.mode == "auto":
            desired = self.levels[self.stage]
            self.write_source(source, desired)
            self.mirror.tick([source, target])
        else:
            desired = Level((target or source).read().volume, True)
            if target:
                self.mirror.sync(target, desired)
            else:
                self.write_source(source, desired)
        actual = (target or source).read()
        source_expected = self.original if self.mode == "web" else desired
        ok = actual.close(desired) and source.read().close(source_expected)
        self.expected[source.key] = source_expected
        if target:
            self.expected[target.key] = desired
        item = dict(operation=self.mode, at_s=t, expected=asdict(desired), actual=asdict(actual),
                    passed=ok, drive_readback_ms=round(1000*(time.perf_counter()-start), 2))
        self.checks.append(item)
        save(self.folder / "checks.json", self.checks)
        self.event("干预", f"{self.mode} · {desired.volume*100:.0f}% · 静音 {desired.muted}")
        if not ok:
            raise RuntimeError("测试回读不一致")
        self.stage += 1
        if self.mode == "auto":
            self.next_time = t + 2
            return "auto"
        return "muted"
