import os, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "edge"))
import cv2, numpy as np, pytest
from zones import (OccupancyTracker, Person, QueueCounter, StationaryFilter, people_in_zone, point_in_polygon)
import edge as E

SQ = [[0.2, 0.2], [0.6, 0.2], [0.6, 0.6], [0.2, 0.6]]


def test_point_in_polygon():
    assert point_in_polygon(0.4, 0.4, SQ) and not point_in_polygon(0.7, 0.4, SQ)
    L = [[0, 0], [1, 0], [1, .3], [.3, .3], [.3, 1], [0, 1]]   # concave L shape
    assert point_in_polygon(.1, .8, L) and not point_in_polygon(.6, .6, L)


def test_occupancy_debounce():
    o = OccupancyTracker(seat_confirm_s=60, leave_confirm_s=30)
    assert o.update(1, True, 0) is None and o.update(1, True, 59) is None
    assert o.update(1, True, 60) is True                 # confirmed after 60s
    assert o.update(1, True, 100) is None                # no repeat events
    assert o.update(1, False, 110) is None and o.update(1, True, 120) is None   # flicker resets timer
    assert o.update(1, False, 130) is None and o.update(1, False, 160) is False  # vacated after 30s empty


def test_occupancy_starts_from_server_state():
    o = OccupancyTracker(60, 30); o.init_zone(1, True)
    assert o.update(1, True, 0) is None   # edge restart on an occupied table: no false event


def test_stationary_filter_ignores_walkers_not_sitters():
    f = StationaryFilter(window_s=10, max_move=0.06)
    sitting = set()
    for t in range(0, 13):
        sitting = f.update([Person(1, 0.40, 0.40), Person(2, 0.30 + 0.03 * t, 0.4)], t)
    assert sitting == {1}


def test_queue_counter_median():
    q = QueueCounter(window_s=10); out = []
    for t, n in enumerate([3, 3, 3, 0, 3, 3, 3, 3, 3, 3, 3, 3]):  # one missed detection at t=3
        r = q.update(n, t)
        if r is not None: out.append(r)
    assert out == [3]


def make_worker(events):
    cam = {"id": 1, "url": "x", "name": "c"}
    w = E.CameraWorker(cam, lambda: None, events.append, fps=3, seat_s=20, leave_s=10)
    w.set_zones([{"id": 10, "kind": "table", "name": "T01", "polygon": SQ, "state": "free"},
                 {"id": 11, "kind": "queue", "name": "Door", "polygon": [[.7, .7], [1, .7], [1, 1], [.7, 1]], "state": "free"}], 20, 10)
    return w


def test_worker_end_to_end_with_fake_people():
    ev = []; w = make_worker(ev)
    sitter = Person(1, 0.4, 0.4); waiter = Person(2, 0.5, 0.3)
    t = 0.0
    while t < 40:                    # two sit at T01 and stay; 3 stand in queue
        w.process([sitter, Person(5, .8, .8), Person(6, .85, .85), Person(7, .9, .9)], t); t += 0.33
    occ = [e for e in ev if e.get("type") == "occupancy"]
    assert occ == [{"table_id": 10, "type": "occupancy", "occupied": True}]
    assert {"queue_count": 3} in ev
    while t < 70:                    # sitter leaves
        w.process([], t); t += 0.33
    assert {"table_id": 10, "type": "occupancy", "occupied": False} in ev


def test_worker_ignores_person_just_passing_through_zone():
    ev = []; w = make_worker(ev); t = 0.0
    for i in range(120):
        w.process([Person(1, 0.1 + i * 0.01, 0.4)], t); t += 0.33   # walks across the whole frame
    assert not [e for e in ev if e.get("type") == "occupancy"]


def test_grab_jpeg_from_video_file_and_bad_source(tmp_path):
    f = str(tmp_path / "v.avi")
    vw = cv2.VideoWriter(f, cv2.VideoWriter_fourcc(*"MJPG"), 5, (320, 240))
    for i in range(10):
        vw.write(np.full((240, 320, 3), i * 20, np.uint8))
    vw.release()
    assert E.grab_jpeg(f)[:2] == b"\xff\xd8"
    with pytest.raises(RuntimeError, match="Ring"):
        E.grab_jpeg("rtsp://127.0.0.1:1/none", retries=1)
