#!/usr/bin/env python3
"""Run the table logic over a RECORDED video (much faster than real time) - the tool for tuning on real footage.

  # 1. run the AI once, keep what it saw, write the table events, and make a video you can watch:
  python edge/tools/analyze.py lunch.mp4 --zones zones.json --save-detections lunch.det.jsonl \
         --events-out lunch.events.csv --annotate lunch_annotated.mp4
  # 2. change the timing/filters and replay instantly, with no AI re-run:
  python edge/tools/analyze.py --load-detections lunch.det.jsonl --zones zones.json --seat-confirm 30 --still-window 6

zones.json:  {"zones": [{"id": 1, "name": "T01", "kind": "table", "polygon": [[x,y],...]}]}   (x,y = 0..1 of the frame)
or fetch the zones you drew in the app:  --api http://SERVER --key EDGEKEY --camera-id 3
"""
import argparse
import csv
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from edge import CameraWorker  # noqa: E402
from zones import Item, Person  # noqa: E402


def load_zones(path: str | None, api: str | None, key: str | None, camera_id: int | None) -> list[dict]:
    if path:
        z = json.loads(Path(path).read_text())
        z = z["zones"] if isinstance(z, dict) else z
    else:
        import httpx
        cfg = httpx.get(api.rstrip("/") + "/edge/config", headers={"X-Edge-Key": key}, timeout=15).json()
        z = [x for x in cfg["zones"] if camera_id is None or x["camera_id"] == camera_id]
    for i, x in enumerate(z):
        x.setdefault("id", i + 1); x.setdefault("kind", "table"); x.setdefault("state", "free"); x.setdefault("name", f"T{i + 1:02d}")
    return z


def run_analysis(zones, frames, *, seat_s=60, leave_s=30, still_window=10.0, still_move=0.06, dish_window=10.0):
    """frames: iterable of (t_seconds, people[Person], items[Item]).  Returns the events the edge box WOULD have sent."""
    events, clock = [], [0.0]
    zones = [{"kind": "table", "state": "free", **z} for z in zones]   # tolerate minimal zone dicts
    names = {z["id"]: z["name"] for z in zones}

    def sink(e):
        if "queue_count" in e:
            events.append({"time_s": round(clock[0], 1), "table": "(queue)", "event": "queue", "value": e["queue_count"]})
        elif e.get("type") == "occupancy" and not e.get("resync"):
            events.append({"time_s": round(clock[0], 1), "table": names[e["table_id"]], "event": "occupied" if e["occupied"] else "vacated", "value": int(e["occupied"])})
        elif e.get("type") == "dishes":
            events.append({"time_s": round(clock[0], 1), "table": names[e["table_id"]], "event": "dishes", "value": e["count"]})

    w = CameraWorker({"id": 0, "url": "", "name": "analysis"}, lambda: None, sink, fps=3, seat_s=seat_s, leave_s=leave_s)
    w.still.window_s, w.still.max_move = float(still_window), float(still_move)
    w.set_zones(zones, seat_s, leave_s)
    for z in w.dishes.values():
        z.window_s = dish_window
    for t, people, items in frames:
        clock[0] = t
        w.process(people, t, items)
    return events


def frames_from_cache(path: str):
    for line in open(path):
        d = json.loads(line)
        yield d["t"], [Person(*p) for p in d["people"]], [Item(*i) for i in d["items"]]


def frames_from_video(video: str, make_detector, fps: float, cache_path: str | None, annotate_cb=None, max_seconds=None):
    import cv2
    cap = cv2.VideoCapture(video)
    if not cap.isOpened():
        raise SystemExit(f"Cannot open video: {video}")
    vfps = cap.get(cv2.CAP_PROP_FPS) or 25.0
    det = make_detector()
    cache = open(cache_path, "w") if cache_path else None
    last, idx = -1e9, 0
    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            t = idx / vfps
            idx += 1
            if max_seconds and t > max_seconds:
                break
            if t - last < 1.0 / fps:
                continue
            last = t
            people, items = det.detect(frame)
            if cache:
                cache.write(json.dumps({"t": round(t, 3), "people": [[p.track_id, round(p.cx, 4), round(p.cy, 4)] for p in people],
                                        "items": [[i.label, round(i.cx, 4), round(i.cy, 4)] for i in items]}) + "\n")
            if annotate_cb:
                annotate_cb(t, frame, people, items)
            yield t, people, items
    finally:
        cap.release()
        if cache:
            cache.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("video", nargs="?")
    ap.add_argument("--zones"); ap.add_argument("--api"); ap.add_argument("--key"); ap.add_argument("--camera-id", type=int)
    ap.add_argument("--load-detections"); ap.add_argument("--save-detections")
    ap.add_argument("--events-out", default=None); ap.add_argument("--annotate", help="write an annotated .mp4 to check zones visually")
    ap.add_argument("--detector", choices=["yolo", "none"], default="yolo"); ap.add_argument("--model", default="yolov8n.pt")
    ap.add_argument("--device"); ap.add_argument("--fps", type=float, default=3.0); ap.add_argument("--max-seconds", type=float)
    ap.add_argument("--seat-confirm", type=float, default=60); ap.add_argument("--leave-confirm", type=float, default=30)
    ap.add_argument("--still-window", type=float, default=10); ap.add_argument("--still-move", type=float, default=0.06)
    a = ap.parse_args()
    if not a.zones and not a.api:
        ap.error("give --zones zones.json (or --api/--key to fetch them)")
    zones = load_zones(a.zones, a.api, a.key, a.camera_id)

    if a.load_detections:
        frames = frames_from_cache(a.load_detections)
    else:
        if not a.video:
            ap.error("give a video file (or --load-detections)")
        if a.detector == "yolo":
            from detector import YoloTracker
            make = lambda: YoloTracker(a.model, device=a.device)
        else:
            from detector import NullDetector
            make = NullDetector
        cb = None
        if a.annotate:
            import cv2
            vw = {}
            state = {}

            def cb(t, frame, people, items):
                h, w = frame.shape[:2]
                if "w" not in vw:
                    vw["w"] = cv2.VideoWriter(a.annotate, cv2.VideoWriter_fourcc(*"mp4v"), a.fps, (w, h))
                for z in zones:
                    pts = [(int(x * w), int(y * h)) for x, y in z["polygon"]]
                    if pts:
                        cv2.polylines(frame, [__import__("numpy").array(pts)], True, (0, 220, 0) if z["kind"] == "table" else (0, 180, 255), 2)
                        cv2.putText(frame, z["name"], pts[0], cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 2)
                for p in people:
                    cv2.circle(frame, (int(p.cx * w), int(p.cy * h)), 8, (0, 0, 255), -1)
                    cv2.putText(frame, f"#{p.track_id}", (int(p.cx * w) + 10, int(p.cy * h)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 255), 1)
                for i in items:
                    cv2.circle(frame, (int(i.cx * w), int(i.cy * h)), 5, (255, 160, 0), -1)
                cv2.putText(frame, f"t={t:6.1f}s", (10, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2)
                vw["w"].write(frame)
        frames = frames_from_video(a.video, make, a.fps, a.save_detections, cb, a.max_seconds)

    events = run_analysis(zones, frames, seat_s=a.seat_confirm, leave_s=a.leave_confirm,
                          still_window=a.still_window, still_move=a.still_move)
    if a.events_out:
        with open(a.events_out, "w", newline="") as f:
            wr = csv.DictWriter(f, fieldnames=["time_s", "table", "event", "value"])
            wr.writeheader(); wr.writerows(events)
    for e in events:
        m, s = divmod(int(e["time_s"]), 60)
        print(f"{m:02d}:{s:02d}  {e['table']:<10} {e['event']:<9} {e['value']}")
    print(f"\n{len(events)} events. Next: write what REALLY happened to truth.csv (time_s,table,state) and run evaluate.py")


if __name__ == "__main__":
    main()
