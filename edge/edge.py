#!/usr/bin/env python3
"""TableWatch edge box: runs on a small PC inside the restaurant.

Reads camera streams (RTSP / phone IP-camera app / video file / webcam), detects people, maps them to the
table zones drawn in the app, and sends the cloud *text events only* - no video ever leaves the building.

    python edge/edge.py --api http://SERVER:8000 --key <edge key shown to the owner>
"""
import argparse
import json
import logging
import os
import sys
import threading
import time

import cv2
import httpx

import onvif
import updater
from zones import (OccupancyTracker, QueueCounter, StationaryFilter,
                   items_in_zone, people_in_zone)

log = logging.getLogger("edge")

UNSUPPORTED_HINT = ("Could not read a video frame. Check the address, user/password and that the camera is on the "
                    "same network. Consumer cloud cameras (Ring, Nest, many cheap Wi-Fi cams) don't expose RTSP "
                    "and can't be used.")


def open_capture(url: str) -> cv2.VideoCapture:
    src = int(url) if url.isdigit() else url  # "0" -> first webcam
    return cv2.VideoCapture(src)


def grab_jpeg(url: str, retries: int = 3) -> bytes:
    cap = open_capture(url)
    try:
        for _ in range(retries):
            ok, frame = cap.read()
            if ok and frame is not None:
                ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
                if ok:
                    return buf.tobytes()
            time.sleep(0.5)
    finally:
        cap.release()
    raise RuntimeError(UNSUPPORTED_HINT)


class CameraWorker(threading.Thread):
    def __init__(self, cam: dict, make_detector, sink, fps: float, seat_s: int, leave_s: int):
        super().__init__(daemon=True, name=f"cam-{cam['id']}")
        self.cam, self.sink, self.fps = cam, sink, fps
        self.detector = make_detector()
        self.zones: list[dict] = []
        self.stop_flag = threading.Event()
        self.occ = OccupancyTracker(seat_s, leave_s)
        self.still = StationaryFilter()
        self.queue = QueueCounter()
        self.dishes: dict[int, QueueCounter] = {}   # per table: smoothed number of dishes on it
        self.dish_last: dict[int, int] = {}
        self.latest = None   # (frame, people, items, time) - used to capture training frames on 'this was wrong'
        self.lock = threading.Lock()

    def set_zones(self, zones: list[dict], seat_s: int, leave_s: int) -> None:
        with self.lock:
            self.zones = zones
            self.occ.seat_confirm_s, self.occ.leave_confirm_s = seat_s, leave_s
            for z in zones:
                if z["kind"] == "table":
                    self.occ.init_zone(z["id"], z["state"] in ("seated", "served"))

    def resync(self) -> None:
        """Re-send the current stable state of every table (idempotent on the server; heals lost events)."""
        with self.lock:
            for zid, st in self.occ.stable.items():
                self.sink({"table_id": zid, "type": "occupancy", "occupied": st, "resync": True})
            for zid, n in self.dish_last.items():
                self.sink({"table_id": zid, "type": "dishes", "count": n})

    def set_tuning(self, t: dict) -> None:
        """Live-adjustable detection settings from the app (no code change or restart needed)."""
        with self.lock:
            self.still.window_s, self.still.max_move = float(t["still_window_s"]), float(t["still_max_move"])
        d = self.detector
        if hasattr(d, "conf"):
            d.conf, d.dish_conf = float(t["det_conf"]), float(t["dish_conf"])

    def snapshot_for_training(self):
        """(jpeg bytes, detections json) of the most recent analysed frame, or None."""
        lat = self.latest
        if not lat:
            return None
        frame, people, items, _ = lat
        ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 92])
        if not ok:
            return None
        det = {"people": [[p.track_id, round(p.cx, 4), round(p.cy, 4)] for p in people],
               "items": [[i.label, round(i.cx, 4), round(i.cy, 4)] for i in items]}
        return buf.tobytes(), det

    def process(self, people, now: float, items=None) -> None:
        """One frame of logic. Split out so it can be tested without a camera."""
        items = items or []
        sitting = self.still.update(people, now)
        with self.lock:
            for z in self.zones:
                if not z["polygon"]:
                    continue
                inside = people_in_zone(people, z["polygon"])
                if z["kind"] == "table":
                    present = any(p.track_id in sitting for p in inside)
                    change = self.occ.update(z["id"], present, now)
                    if change is not None:
                        log.info("%s -> %s", z["name"], "OCCUPIED" if change else "vacated")
                        self.sink({"table_id": z["id"], "type": "occupancy", "occupied": change})
                    # dishes on the table (median over ~10 s so one missed detection doesn't matter)
                    counter = self.dishes.setdefault(z["id"], QueueCounter(window_s=10.0))
                    n = counter.update(len(items_in_zone(items, z["polygon"])), now)
                    if n is not None:
                        self.dish_last[z["id"]] = n
                        log.info("%s dishes on table: %d", z["name"], n)
                        self.sink({"table_id": z["id"], "type": "dishes", "count": n})
                else:
                    n = self.queue.update(len(inside), now)
                    if n is not None:
                        self.sink({"queue_count": n})

    def run(self) -> None:
        period = 1.0 / self.fps
        fails = 0
        while not self.stop_flag.is_set():
            cap = open_capture(self.cam["url"])
            if not cap.isOpened():
                fails += 1
                self.sink({"camera_status": (self.cam["id"], "failed", UNSUPPORTED_HINT)})
                self.stop_flag.wait(min(30, 2 ** fails))
                continue
            if fails:
                self.sink({"camera_status": (self.cam["id"], "ok", "")})
            fails = 0
            last = 0.0
            while not self.stop_flag.is_set():
                ok, frame = cap.read()
                if not ok:  # file ended or stream dropped: reopen (loops video files)
                    break
                now = time.time()
                if now - last < period:  # drop frames: 2-5 fps is plenty
                    continue
                last = now
                try:
                    people, items = self.detector.detect(frame)
                    self.latest = (frame, people, items, now)
                    self.process(people, now, items)
                except Exception:
                    log.exception("frame failed")
            cap.release()
            self.stop_flag.wait(1)


class Edge:
    def __init__(self, api: str, key: str, make_detector, fps: float, auto_update: bool = True):
        self.auto_update, self.started = auto_update, time.time()
        self.http = httpx.Client(base_url=api.rstrip("/"), headers={"X-Edge-Key": key}, timeout=15)
        self.make_detector, self.fps = make_detector, fps
        self.workers: dict[int, CameraWorker] = {}
        self.urls: dict[int, str] = {}
        self.buf: list[dict] = []
        self.queue_count: int | None = None
        self.statuses: list[tuple] = []
        self.corr_done: set[int] = set()
        self.jobs_started: set[int] = set()
        self.lock = threading.Lock()

    def sink(self, item: dict) -> None:
        with self.lock:
            if "camera_status" in item:
                self.statuses.append(item["camera_status"])
            elif "queue_count" in item:
                self.queue_count = item["queue_count"]
            else:
                self.buf.append(item)
                self.buf[:] = self.buf[-500:]

    def flush(self) -> None:
        with self.lock:
            events, q, sts = self.buf, self.queue_count, self.statuses
            self.buf, self.queue_count, self.statuses = [], None, []
        try:
            if events or q is not None:
                self.http.post("/edge/events", json={"events": events, "queue_count": q}).raise_for_status()
            for cid, status, msg in sts:
                self.http.post("/edge/camera-status", json={"camera_id": cid, "status": status, "msg": msg})
        except httpx.HTTPError as e:
            log.warning("cloud unreachable, will retry (%s)", e)
            with self.lock:  # keep events, they're small
                self.buf = events + self.buf
                if q is not None and self.queue_count is None:
                    self.queue_count = q

    def sync(self) -> None:
        cfg = self.http.get("/edge/config").json()
        ids = set()
        for cam in cfg["cameras"]:
            ids.add(cam["id"])
            zones = [z for z in cfg["zones"] if z["camera_id"] == cam["id"]]
            w = self.workers.get(cam["id"])
            if w and self.urls[cam["id"]] != cam["url"]:
                w.stop_flag.set()
                w = None
            if not w or not w.is_alive():
                w = CameraWorker(cam, self.make_detector, self.sink, self.fps,
                                 cfg["seat_confirm_s"], cfg["leave_confirm_s"])
                self.workers[cam["id"]], self.urls[cam["id"]] = w, cam["url"]
                w.set_zones(zones, cfg["seat_confirm_s"], cfg["leave_confirm_s"])
                w.start()
            else:
                w.set_zones(zones, cfg["seat_confirm_s"], cfg["leave_confirm_s"])
            if cam["snapshot_requested"]:
                self.send_snapshot(cam)
        for cid in set(self.workers) - ids:
            self.workers.pop(cid).stop_flag.set()
        for w in self.workers.values():
            if cfg.get("tuning"):
                w.set_tuning(cfg["tuning"])
        for job in cfg.get("discovery_jobs", []):
            threading.Thread(target=self.run_discovery, args=(job,), daemon=True).start()
        for corr in cfg.get("pending_corrections", []):
            self.send_correction_frame(corr, {c["id"]: c for c in cfg["cameras"]}.get(corr["camera_id"]))

    def run_discovery(self, job: dict) -> None:
        """Runs in its own thread (a network scan takes seconds). Result goes back through the cloud mailbox."""
        if job["id"] in self.jobs_started:
            return
        self.jobs_started.add(job["id"])
        try:
            if job["kind"] == "scan":
                result = {"devices": onvif.ws_discover()}
            else:
                p = job["params"]
                guessed, streams = False, []
                try:
                    if p.get("xaddr"):
                        streams = onvif.get_stream_uris(p["xaddr"], p["username"], p["password"])
                except PermissionError:
                    raise
                except Exception as e:
                    log.info("ONVIF failed for %s: %s", p["ip"], e)
                if not streams:   # not an ONVIF camera (or ONVIF is switched off): try well-known RTSP paths
                    streams, guessed = onvif.probe_common_paths(p["ip"], p["username"], p["password"]), True
                if not streams:
                    raise RuntimeError("Could not find a video stream. Check the user name and password, and that RTSP/ONVIF "
                                       "is enabled in the camera's settings.")
                result = {"streams": streams, "guessed": guessed}
            body = {"status": "done", "result": result}
        except Exception as e:
            body = {"status": "failed", "result": {"error": str(e)[:300]}}
        try:
            self.http.post(f"/edge/discovery/{job['id']}", json=body).raise_for_status()
        except httpx.HTTPError as e:
            log.warning("could not report discovery result: %s", e)

    def send_correction_frame(self, corr: dict, cam: dict | None) -> None:
        """A person said 'this was wrong': upload the frame (+ what the AI saw) so the model can be retrained."""
        if corr["id"] in self.corr_done or cam is None:
            return
        try:
            w = self.workers.get(corr["camera_id"])
            snap = w.snapshot_for_training() if w else None
            jpg, det = snap if snap else (grab_jpeg(cam["url"]), None)
            self.http.post(f"/edge/corrections/{corr['id']}/frame", content=jpg,
                           headers={"Content-Type": "image/jpeg", "X-Detections": json.dumps(det)}).raise_for_status()
            self.corr_done.add(corr["id"])
        except Exception as e:
            log.warning("correction frame %s failed: %s", corr["id"], e)

    def send_snapshot(self, cam: dict) -> None:
        try:
            jpg = grab_jpeg(cam["url"])
            self.http.post(f"/edge/cameras/{cam['id']}/snapshot", content=jpg,
                           headers={"Content-Type": "image/jpeg"}).raise_for_status()
            self.sink({"camera_status": (cam["id"], "ok", "")})
        except Exception as e:
            self.sink({"camera_status": (cam["id"], "failed", str(e)[:200])})
            log.warning("snapshot failed for %s: %s", cam["name"], e)

    def run(self) -> None:
        last_sync = last_resync = last_update = 0.0
        healthy = False
        while True:
            now = time.time()
            if self.auto_update and now - last_update >= 600:       # every 10 minutes
                last_update = now
                try:
                    if updater.check_and_update(self.http):
                        log.info("new edge software installed - restarting to use it")
                        self.flush()
                        os._exit(0)                                   # systemd (Restart=always) starts the new version
                except Exception as e:
                    log.warning("update check failed: %s", e)
            if not healthy and now - self.started > 120 and self.workers:
                healthy = True
                updater.mark_healthy()                                # new release survived 2 minutes -> keep it
            if now - last_sync >= 5:
                try:
                    self.sync()
                except httpx.HTTPError as e:
                    log.warning("config fetch failed: %s", e)
                last_sync = now
            if now - last_resync >= 60:
                for w in self.workers.values():
                    w.resync()
                last_resync = now
            self.flush()
            time.sleep(1)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--api", required="--version" not in sys.argv, help="cloud API base URL, e.g. http://192.168.1.10:8000")
    ap.add_argument("--key", required="--version" not in sys.argv, help="edge key for this location (owner sees it in Settings)")
    ap.add_argument("--detector", choices=["yolo", "none"], default="yolo")
    ap.add_argument("--model", default="yolov8n.pt", help="YOLO weights (yolov8n = fastest, yolov8s/m = more accurate)")
    ap.add_argument("--fps", type=float, default=3.0, help="frames per second to analyse per camera")
    ap.add_argument("--device", default=None, help="e.g. cpu, 0 (first GPU)")
    ap.add_argument("--no-dishes", action="store_true", help="only track people (skip dish counting)")
    ap.add_argument("--no-auto-update", action="store_true", help="never download new edge software from the server")
    ap.add_argument("--version", action="store_true", help="print the software version and exit")
    a = ap.parse_args()
    if a.version:
        print(updater.compute_version(updater.HERE))
        return
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if a.detector == "yolo":
        from detector import YoloTracker
        make = lambda: YoloTracker(a.model, device=a.device, dishes=not a.no_dishes)
    else:
        from detector import NullDetector
        make = NullDetector
    Edge(a.api, a.key, make, a.fps, auto_update=not a.no_auto_update).run()


if __name__ == "__main__":
    main()
