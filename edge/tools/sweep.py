#!/usr/bin/env python3
"""Find the best timing/filter settings for YOUR restaurant from one recorded day, with no AI re-run.

  python edge/tools/analyze.py day.mp4 --zones zones.json --save-detections day.det.jsonl     (once, slow)
  python edge/tools/sweep.py --detections day.det.jsonl --zones zones.json --truth truth.csv   (seconds)

Prints the best combinations (highest F1, then lowest delay). Put the winners in the app: Settings -> Detection tuning.
"""
import argparse
import itertools
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from analyze import frames_from_cache, load_zones, run_analysis  # noqa: E402
from evaluate import evaluate, read_truth  # noqa: E402


def sweep(zones, det_path, truth, seats=(20, 40, 60, 90), leaves=(15, 30, 60), windows=(5, 10, 20), moves=(0.03, 0.06, 0.10), tol=120):
    out = []
    for seat, leave, win, mv in itertools.product(seats, leaves, windows, moves):
        ev = [(e["time_s"], e["table"], e["event"]) for e in run_analysis(
            zones, frames_from_cache(det_path), seat_s=seat, leave_s=leave, still_window=win, still_move=mv)
            if e["event"] in ("occupied", "vacated")]
        r = evaluate(ev, truth, tol)
        out.append(({"seat_confirm_s": seat, "leave_confirm_s": leave, "still_window_s": win, "still_max_move": mv}, r))
    out.sort(key=lambda x: (-x[1]["f1"], x[1]["median_delay_s"] if x[1]["median_delay_s"] is not None else 1e9))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--detections", required=True); ap.add_argument("--zones", required=True); ap.add_argument("--truth", required=True)
    ap.add_argument("--tolerance", type=float, default=120); ap.add_argument("--top", type=int, default=8)
    a = ap.parse_args()
    res = sweep(load_zones(a.zones, None, None, None), a.detections, read_truth(a.truth), tol=a.tolerance)
    print(f"{'seat_s':>7}{'leave_s':>8}{'still_s':>8}{'move':>6} | {'F1':>5}{'prec':>6}{'rec':>6}{'delay':>7}")
    for p, r in res[:a.top]:
        print(f"{p['seat_confirm_s']:>7}{p['leave_confirm_s']:>8}{p['still_window_s']:>8}{p['still_max_move']:>6} | "
              f"{r['f1']:>5.2f}{r['precision']:>6.2f}{r['recall']:>6.2f}{str(r['median_delay_s']):>7}")
    print(f"\n{len(res)} combinations tried.")


if __name__ == "__main__":
    main()
