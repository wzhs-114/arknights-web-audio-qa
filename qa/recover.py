"""Recovery for a single interrupted QA run, independent of normal linker state."""
import argparse
import json
from pathlib import Path

from audio_link import GAMES, RUNTIME, SingleInstance, WindowsBackend, discover, restore_code
from .control import recover
from .evidence import save


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--game", required=True, choices=GAMES)
    parser.add_argument("--confirm-audio-changes", required=True, action="store_true")
    args = parser.parse_args(argv)
    folder = args.folder.resolve(strict=True)
    if folder.parent != (RUNTIME / "runs").resolve():
        parser.error("Select one local .runtime/runs/<run> directory")
    for name in ("test-source.json", "test-web.json"):
        path = folder / name
        if not path.exists():
            continue
        data = json.loads(path.read_text("utf8"))
        rows = [data] if name == "test-source.json" else data["entries"].values()
        if any(r["profile"] != args.game for r in rows):
            parser.error("Profile mismatch")
    with SingleInstance():
        results = recover(folder, discover(WindowsBackend(profile=args.game)))
        save(folder / "recovery-result.json", results)
        print([r["result"] for r in results])
        return restore_code(results)


if __name__ == "__main__":
    raise SystemExit(main())
