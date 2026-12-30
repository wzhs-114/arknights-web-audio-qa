"""Opt-in end-to-end test of the real monitor and its default polling rates."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from audio_link import WindowsBackend, Level, GAMES, RUNTIME, SingleInstance, discover
from qa.control import Trial, select, recover
from qa.evidence import new_run, save


def wait_for(predicate, timeout):
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        if predicate():
            return round(time.monotonic() - start, 4)
        time.sleep(.025)
    raise TimeoutError("No matching readback within timeout")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-audio-changes", action="store_true", required=True)
    parser.add_argument("--game", choices=GAMES, default="endfield")
    parser.add_argument("--cap", type=int, choices=(5, 10, 15), default=5)
    args = parser.parse_args(argv)
    backend = WindowsBackend(profile=args.game)
    source, target = select(discover(backend), args.game, "auto")
    pair = {"game": source.describe(), "web": target.describe()}
    before_source, before_target = source.read(), target.read()
    folder = new_run(RUNTIME / "runs", args.game + "-live")
    save(folder / "pair.json", pair)
    driver = Trial(folder, "auto", args.game, None, args.cap)
    driver.original = before_source
    result = {"profile": args.game, "before_source": vars(before_source),
              "before_target": vars(before_target), "checks": [], "passed": False}
    path = folder / "live-acceptance.json"
    save(path, result)
    output_path = folder / "live-monitor-output.log"
    child = None
    try:
        with output_path.open("x", encoding="utf8") as output:
            child = subprocess.Popen(
                [sys.executable, "-B", "-X", "utf8", str(ROOT / "audio_link.py"), "--game", args.game,
                 "--duration", "24", "--test-pair", str(folder / "pair.json")],
                cwd=ROOT, stdout=output, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW)

            def ready():
                if child.poll() is not None:
                    raise RuntimeError("Monitor stopped before startup")
                return "DISCOVER" in output_path.read_text(encoding="utf8") and target.read().close(before_source)

            result["startup_s"] = wait_for(ready, 15)
            expected = before_source
            for desired in driver.levels:
                live = select(discover(backend), args.game, "auto")
                if (child.poll() is not None or any(s.describe() != pair[s.role] for s in live)
                        or not all(s.read().close(expected) for s in live)):
                    raise RuntimeError("Pair or volume changed independently")
                driver.write_source(source, desired)
                latency = wait_for(lambda: target.read().close(desired), 3)
                ok = source.read().close(desired) and target.read().close(desired)
                result["checks"].append({"name": f"{desired.volume:.0%} mute={desired.muted}",
                                         "expected": vars(desired), "actual": vars(target.read()),
                                         "latency_s": latency, "passed": ok})
                save(path, result)
                if not ok:
                    raise AssertionError("Readback mismatch")
                expected = desired
                time.sleep(.3)
            result["exit_code"] = child.wait(timeout=30)
            restored = target.read().close(before_target)
            result["checks"].append({"name": "monitor_restore_before_cleanup", "passed": restored})
            result["passed"] = restored and not child.returncode
    except Exception as exc:
        result["error"] = str(exc)
    finally:
        if child and child.poll() is None:
            child.terminate()
            child.wait(timeout=10)
        try:
            with SingleInstance():
                sessions = discover(backend)
                result["cleanup"] = recover(folder, sessions)
                active = select(sessions, args.game, "auto")
                result["verified_cleanup"] = (
                    all(s.describe() == pair[s.role] for s in active)
                    and active[0].read().close(before_source) and active[1].read().close(before_target))
                result["passed"] &= result["verified_cleanup"]
        except Exception as exc:
            result.update(passed=False, cleanup_error=str(exc))
        save(path, result)
        print("PASS" if result["passed"] else "REVIEW", path)
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
