#!/usr/bin/env python3
"""Turn the 'this was wrong' frames collected from real restaurants into a training dataset.

  python scripts/export_training.py --out dataset [--prelabel yolov8n.pt] [--data-dir data]

Creates   dataset/images/*.jpg   dataset/meta.csv (what the system said vs the truth)   dataset/classes.txt   dataset/data.yaml
With --prelabel the current model drafts YOLO label files (labels/*.txt) so a person only has to FIX boxes in a labelling tool
(CVAT, Label Studio, Roboflow) and add the classes the standard model lacks (plate, glass...).  Then:  python scripts/train.py dataset
"""
import argparse
import csv
import json
import shutil
from pathlib import Path

CLASSES = ["person", "plate", "bowl", "cup", "glass", "bottle", "fork", "knife", "spoon"]
COCO_TO_OURS = {"person": 0, "bowl": 2, "cup": 3, "wine glass": 4, "bottle": 5, "fork": 6, "knife": 7, "spoon": 8}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-dir", default="data"); ap.add_argument("--out", default="dataset"); ap.add_argument("--prelabel")
    a = ap.parse_args()
    src = Path(a.data_dir) / "corrections"
    out = Path(a.out)
    (out / "images").mkdir(parents=True, exist_ok=True)
    rows = []
    for meta_file in sorted(src.glob("*/*.json")):
        meta = json.loads(meta_file.read_text())
        jpg = meta_file.with_suffix(".jpg")
        if not jpg.exists():
            continue
        name = f"loc{meta['location_id']}_corr{meta['correction_id']}.jpg"
        shutil.copy(jpg, out / "images" / name)
        rows.append({"image": name, "location_id": meta["location_id"], "table_id": meta["table_id"],
                     "system_state": meta["system_state"], "true_state": meta["true_state"], "dish_count_seen": meta["dish_count"], "ts": meta["ts"]})
    with open(out / "meta.csv", "w", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=["image", "location_id", "table_id", "system_state", "true_state", "dish_count_seen", "ts"])
        wr.writeheader(); wr.writerows(rows)
    (out / "classes.txt").write_text("\n".join(CLASSES) + "\n")
    (out / "data.yaml").write_text("path: .\ntrain: images\nval: images\nnames:\n" + "".join(f"  {i}: {n}\n" for i, n in enumerate(CLASSES)))
    labelled = 0
    if a.prelabel and rows:
        from ultralytics import YOLO
        model = YOLO(a.prelabel)
        (out / "labels").mkdir(exist_ok=True)
        for r in rows:
            res = model.predict(str(out / "images" / r["image"]), conf=0.25, verbose=False)[0]
            lines = []
            for (x, y, w, h), c in zip(res.boxes.xywhn.tolist(), res.boxes.cls.int().tolist()):
                ours = COCO_TO_OURS.get(res.names[c])
                if ours is not None:
                    lines.append(f"{ours} {x:.5f} {y:.5f} {w:.5f} {h:.5f}")
            (out / "labels" / (Path(r["image"]).stem + ".txt")).write_text("\n".join(lines) + ("\n" if lines else ""))
            labelled += 1
    print(f"{len(rows)} frames exported to {out}/ ({labelled} pre-labelled). Plates are NOT in the standard model: draw them by hand.")
    if not rows:
        print("Nothing yet: frames appear when staff press 'This was wrong' in the app and the camera box is running.")


if __name__ == "__main__":
    main()
