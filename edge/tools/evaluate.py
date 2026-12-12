#!/usr/bin/env python3
"""How good is the system on this video?  Compares its events with what a human saw.

  truth.csv:   time_s,table,state          e.g.  95,T01,occupied    (write one line each time a table really changes)
                                                  1710,T01,vacated    time_s can also be mm:ss
  events.csv:  from analyze.py --events-out

  python edge/tools/evaluate.py --events lunch.events.csv --truth truth.csv [--tolerance 90]
A system event counts as correct if it has the same state and arrives from 10 s before to `tolerance` s after the real change
(the system always lags: it waits for the confirm timers on purpose).
"""
import argparse
import csv
import json
import statistics
import sys


def parse_t(v: str) -> float:
    if ":" in v:
        m, s = v.split(":")
        return int(m) * 60 + float(s)
    return float(v)


def read_truth(path):
    with open(path, newline="") as f:
        return [(parse_t(r["time_s"]), r["table"].strip(), r["state"].strip().lower()) for r in csv.DictReader(f)]


def read_events(path):
    with open(path, newline="") as f:
        return [(float(r["time_s"]), r["table"], r["event"]) for r in csv.DictReader(f) if r["event"] in ("occupied", "vacated")]


def evaluate(events, truth, tolerance=90.0, early=10.0):
    per, delays = {}, []
    tables = sorted({t for _, t, _ in truth} | {t for _, t, _ in events})
    tp = fn = fp = 0
    for tb in tables:
        tr = sorted(x for x in truth if x[1] == tb)
        ev = sorted(x for x in events if x[1] == tb)
        used, t_tp, t_fn, t_delays = set(), 0, 0, []
        for tt, _, st in tr:
            hit = next((i for i, (et, _, es) in enumerate(ev) if i not in used and es == st and tt - early <= et <= tt + tolerance), None)
            if hit is None:
                t_fn += 1
            else:
                used.add(hit); t_tp += 1; t_delays.append(ev[hit][0] - tt)
        t_fp = len(ev) - len(used)
        per[tb] = {"correct": t_tp, "missed": t_fn, "false": t_fp,
                   "median_delay_s": round(statistics.median(t_delays), 1) if t_delays else None}
        tp += t_tp; fn += t_fn; fp += t_fp; delays += t_delays
    prec = tp / (tp + fp) if tp + fp else 1.0
    rec = tp / (tp + fn) if tp + fn else 1.0
    return {"tables": per, "correct": tp, "missed": fn, "false": fp, "precision": round(prec, 3), "recall": round(rec, 3),
            "f1": round(2 * prec * rec / (prec + rec), 3) if prec + rec else 0.0,
            "median_delay_s": round(statistics.median(delays), 1) if delays else None,
            "max_delay_s": round(max(delays), 1) if delays else None}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--events", required=True); ap.add_argument("--truth", required=True)
    ap.add_argument("--tolerance", type=float, default=90); ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    r = evaluate(read_events(a.events), read_truth(a.truth), a.tolerance)
    if a.json:
        print(json.dumps(r, indent=1)); return
    print(f"{'table':<10}{'correct':>8}{'missed':>8}{'false':>7}{'median delay':>14}")
    for tb, d in r["tables"].items():
        print(f"{tb:<10}{d['correct']:>8}{d['missed']:>8}{d['false']:>7}{str(d['median_delay_s']) + ' s':>14}")
    print(f"\nTotal: {r['correct']} correct, {r['missed']} missed, {r['false']} false  |  precision {r['precision']:.0%}  recall {r['recall']:.0%}  "
          f"median delay {r['median_delay_s']} s (max {r['max_delay_s']} s)")
    print("Missed = a real change the system never reported.  False = a change that did not really happen (e.g. waiter standing).")


if __name__ == "__main__":
    main()
