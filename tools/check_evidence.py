"""Check the published, anonymous 2026-12-31 window counts without audio devices."""
import csv
from decimal import Decimal
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "docs" / "data"
THRESHOLD = Decimal("0.00001")
EXPECTED = {f"E{i}" for i in range(1, 10)} | {f"A{i}" for i in range(1, 9)}


def read_csv(folder, name):
    with (folder / name).open(encoding="utf-8-sig", newline="") as file:
        return list(csv.DictReader(file))


def validate(folder=DATA):
    windows = read_csv(folder, "windows.csv")
    bins = read_csv(folder, "bins.csv")
    if len(windows) != len(EXPECTED) or {r["id"] for r in windows} != EXPECTED:
        raise ValueError("Missing, duplicate or unexpected window")
    if {r["id"] for r in bins} != EXPECTED:
        raise ValueError("Invalid set of windows in bins.csv")
    summary = []
    for window in windows:
        name = window["id"]
        rows = [row for row in bins if row["id"] == name]
        duration = Decimal(window["to_s"]) - Decimal(window["from_s"])
        if not len(rows) - 1 < duration * 10 <= len(rows):
            raise ValueError(f"{name}: bin count disagrees with duration")
        if [int(row["bin"]) for row in rows] != list(range(len(rows))):
            raise ValueError(f"{name}: discontinuous bin numbers")
        totals = []
        for role in ("game", "web"):
            count = hits = 0
            for row in rows:
                n = int(row[role + "_n"])
                h = int(row[role + "_above"])
                raw = row[role + "_peak"]
                label = f"{name}/{role}/{row['bin']}"
                if not 0 <= h <= n or bool(raw) != (n > 0):
                    raise ValueError(f"{label}: invalid count or missing peak")
                if raw:
                    peak = Decimal(raw)
                    if not peak.is_finite() or peak < 0 or (peak > THRESHOLD) != (h > 0):
                        raise ValueError(f"{label}: peak disagrees with count")
                count += n
                hits += h
            if (count, hits) != (int(window[role + "_n"]), int(window[role + "_above"])):
                raise ValueError(f"{name}/{role}: aggregate mismatch")
            totals.append(f"{role} {hits}/{count}")
        summary.append(f"{name}  " + "  ".join(totals))
    return summary, len(bins)


if __name__ == "__main__":
    results, total = validate()
    print(*results, sep="\n")
    print(f"OK: {len(results)} windows, {total} bins. Counts only, no audio playback.")
