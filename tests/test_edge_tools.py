import csv, json, os, shutil, subprocess, sys, tarfile, io
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "edge")); sys.path.insert(0, str(ROOT / "edge" / "tools"))

import cv2, numpy as np, pytest
from fastapi.testclient import TestClient

import analyze, evaluate, sweep, updater
from zones import Item, Person
from app import edge_package
from app.db import Base, engine
from app.main import app

SQ = [[0.3, 0.3], [0.7, 0.3], [0.7, 0.7], [0.3, 0.7]]
ZONES = [{"id": 1, "name": "T01", "kind": "table", "polygon": SQ}]


class ClockDetector:
    """Fake AI: reads the time stamped into the frame brightness. Guest sits 10-70 s; a waiter walks past 75-90 s."""
    def detect(self, frame):
        t = round(float(frame.mean()) / 2)
        if 10 <= t < 70:
            return [Person(1, 0.5, 0.5)], [Item("cup", 0.5, 0.5)]
        if 75 <= t < 90:
            return [Person(2, 0.1 + (t - 75) * 0.05, 0.5)], []
        return [], []


@pytest.fixture(scope="module")
def video(tmp_path_factory):
    p = str(tmp_path_factory.mktemp("v") / "day.avi")
    vw = cv2.VideoWriter(p, cv2.VideoWriter_fourcc(*"MJPG"), 5, (64, 48))
    for i in range(100 * 5):
        vw.write(np.full((48, 64, 3), min(255, int(i / 5 * 2)), np.uint8))
    vw.release()
    return p


def test_analyze_video_finds_sit_and_leave_and_ignores_the_passing_waiter(video, tmp_path):
    cache = str(tmp_path / "det.jsonl")
    frames = analyze.frames_from_video(video, ClockDetector, fps=3, cache_path=cache)
    ev = analyze.run_analysis(ZONES, frames, seat_s=20, leave_s=10, still_window=6)
    occ = [(e["time_s"], e["event"]) for e in ev if e["event"] in ("occupied", "vacated")]
    assert [o[1] for o in occ] == ["occupied", "vacated"]                  # the waiter (75-90 s) caused nothing
    assert 33 <= occ[0][0] <= 38 and 78 <= occ[1][0] <= 84                 # 10 s + ~5 s sitting-still check + 20 s confirm; 70 s + 10 s confirm
    assert any(e["event"] == "dishes" and e["value"] == 1 for e in ev)
    # replaying the saved detections gives the identical answer without any AI
    again = analyze.run_analysis(ZONES, analyze.frames_from_cache(cache), seat_s=20, leave_s=10, still_window=6)
    assert again == ev
    # tighter timing -> earlier events (this is what tuning means)
    fast = analyze.run_analysis(ZONES, analyze.frames_from_cache(cache), seat_s=8, leave_s=5, still_window=6)
    assert [e["time_s"] for e in fast if e["event"] == "occupied"][0] < occ[0][0]


def test_evaluate_counts_correct_missed_and_false_events():
    truth = [(10, "T01", "occupied"), (70, "T01", "vacated"), (100, "T02", "occupied"), (200, "T02", "vacated")]
    events = [(31, "T01", "occupied"), (81, "T01", "vacated"), (400, "T01", "occupied"),   # last one never happened
              (125, "T02", "occupied")]                                                      # T02 leaving was missed
    r = evaluate.evaluate(events, truth, tolerance=60)
    assert (r["correct"], r["missed"], r["false"]) == (3, 1, 1)
    assert r["tables"]["T01"] == {"correct": 2, "missed": 0, "false": 1, "median_delay_s": 16.0}
    assert r["precision"] == 0.75 and r["recall"] == 0.75 and r["median_delay_s"] == 21.0
    assert evaluate.parse_t("01:30") == 90.0


def test_cli_end_to_end_analyze_then_evaluate_then_sweep(video, tmp_path):
    zf = tmp_path / "zones.json"; zf.write_text(json.dumps({"zones": ZONES}))
    tf = tmp_path / "truth.csv"; tf.write_text("time_s,table,state\n10,T01,occupied\n01:10,T01,vacated\n")
    cache = tmp_path / "d.jsonl"
    frames = analyze.frames_from_video(video, ClockDetector, 3, str(cache))
    ev = analyze.run_analysis(ZONES, frames, seat_s=20, leave_s=10, still_window=6)
    ef = tmp_path / "e.csv"
    with open(ef, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["time_s", "table", "event", "value"]); w.writeheader(); w.writerows(ev)
    out = subprocess.run([sys.executable, str(ROOT / "edge/tools/evaluate.py"), "--events", str(ef), "--truth", str(tf), "--json"],
                         capture_output=True, text=True, check=True).stdout
    assert json.loads(out)["recall"] == 1.0 and json.loads(out)["false"] == 0
    res = sweep.sweep(ZONES, str(cache), evaluate.read_truth(str(tf)), seats=(10, 20, 40), leaves=(5, 10), windows=(6,), moves=(0.06,), tol=60)
    assert len(res) == 6 and res[0][1]["f1"] == 1.0                          # a perfect setting exists and sorts first
    cli = subprocess.run([sys.executable, str(ROOT / "edge/tools/sweep.py"), "--detections", str(cache), "--zones", str(zf), "--truth", str(tf), "--top", "3"],
                         capture_output=True, text=True, check=True).stdout
    assert "combinations tried" in cli


def test_export_training_collects_correction_frames(tmp_path):
    d = tmp_path / "data" / "corrections" / "3"; d.mkdir(parents=True)
    (d / "7.jpg").write_bytes(b"\xff\xd8\xff\xe0x"); (d / "7.json").write_text(json.dumps({
        "correction_id": 7, "location_id": 3, "table_id": 11, "camera_id": 2, "system_state": "seated", "true_state": "free",
        "dish_count": 4, "ts": "2026-11-23T10:00:00Z"}))
    out = tmp_path / "ds"
    subprocess.run([sys.executable, str(ROOT / "scripts/export_training.py"), "--data-dir", str(tmp_path / "data"), "--out", str(out)], check=True, capture_output=True)
    assert (out / "images" / "loc3_corr7.jpg").exists() and "plate" in (out / "classes.txt").read_text()
    rows = list(csv.DictReader(open(out / "meta.csv")))
    assert rows[0]["system_state"] == "seated" and rows[0]["true_state"] == "free"
    assert "names:" in (out / "data.yaml").read_text()


# ---------------------------------------------------------------- self-update
def test_server_and_box_compute_the_same_version():
    assert edge_package.compute_version() == updater.compute_version(ROOT / "edge")


@pytest.fixture()
def installed(tmp_path, monkeypatch):
    """A box installed with an OLD release, talking to the real server app."""
    Base.metadata.drop_all(engine)
    root = tmp_path / "opt"; old = root / "releases" / "old"; old.mkdir(parents=True)
    for p in (ROOT / "edge").glob("*.py"):
        shutil.copy(p, old / p.name)
    (old / "zones.py").write_text((old / "zones.py").read_text() + "\n# old build\n")
    (root / "current").symlink_to(old)
    monkeypatch.setattr(updater, "HERE", old)
    with TestClient(app) as c:
        r = c.post("/api/auth/register", json={"restaurant": "R", "email": "o@x.com", "password": "password1"}).json()
        loc = c.get("/api/locations", headers={"Authorization": "Bearer " + r["token"]}).json()[0]
        c.headers.update({"X-Edge-Key": loc["edge_key"]})
        yield root, c


def test_update_installs_new_release_then_rolls_back_if_it_keeps_crashing(installed):
    root, c = installed
    assert updater.root_dir() == root
    assert updater.check_and_update(c) is True
    new = (root / "current").resolve()
    assert new.name == edge_package.compute_version() and (root / "previous").resolve().name == "old"
    assert updater.compute_version(new) == new.name and (new / "updater.py").exists()
    assert (root / "update_pending").exists()
    # the restarted box now runs from the new release: nothing more to do
    updater.HERE = new
    assert updater.check_and_update(c) is False
    # crash loop after the update: 3 quick restarts -> automatic rollback to the previous release
    updater.guard(); updater.guard()
    assert (root / "current").resolve() == new
    updater.guard()
    assert (root / "current").resolve().name == "old" and not (root / "update_pending").exists()


def test_healthy_release_clears_the_rollback_marker(installed):
    root, c = installed
    updater.check_and_update(c)
    updater.mark_healthy()
    assert not (root / "update_pending").exists()
    updater.guard()
    assert (root / "current").resolve().name != "old"                    # stays on the new release


def test_bad_downloads_are_refused(installed, monkeypatch):
    root, c = installed
    # 1) checksum mismatch
    real_get = c.get
    def tampered(url, **kw):
        r = real_get(url, **kw)
        if url == "/edge/package":
            r._content = r.content + b"x"
        return r
    monkeypatch.setattr(c, "get", tampered)
    with pytest.raises(RuntimeError, match="checksum"):
        updater.check_and_update(c)
    assert (root / "current").resolve().name == "old"
    # 2) path traversal inside an archive
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("../evil.py"); data = b"print(1)"; info.size = len(data); tf.addfile(info, io.BytesIO(data))
    with pytest.raises(RuntimeError, match="unsafe"):
        updater.apply_package(root, buf.getvalue(), "deadbeef")
    # 3) code that doesn't compile never goes live
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("edge.py"); data = b"def broken(:"; info.size = len(data); tf.addfile(info, io.BytesIO(data))
    with pytest.raises(SyntaxError):
        updater.apply_package(root, buf.getvalue(), "abc123")
    assert (root / "current").resolve().name == "old"


def test_updates_can_be_switched_off_on_the_server(installed, monkeypatch):
    root, c = installed
    monkeypatch.setenv("TW_EDGE_AUTO_UPDATE", "0")
    assert c.get("/edge/version").json()["version"] is None
    assert updater.check_and_update(c) is False
    assert c.get("/edge/package").status_code == 404


def test_development_checkout_is_never_overwritten(monkeypatch):
    monkeypatch.setattr(updater, "HERE", ROOT / "edge")                  # not inside .../releases/
    assert updater.root_dir() is None
