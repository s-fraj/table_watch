#!/usr/bin/env python3
"""Fine-tune YOLO on your labelled dataset (needs a GPU for reasonable speed; Google Colab works).

  python scripts/train.py dataset [--base yolov8n.pt] [--epochs 60]
Result: runs/detect/train*/weights/best.pt  ->  copy it to the camera box and add  --model /path/best.pt  to TW_EXTRA_ARGS
(/etc/tablewatch/edge.env), then restart:  sudo systemctl restart tablewatch-edge
Aim for at least 300 labelled images from several restaurants/lighting conditions, and keep ~15% aside to check accuracy.
"""
import argparse

ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("dataset"); ap.add_argument("--base", default="yolov8n.pt"); ap.add_argument("--epochs", type=int, default=60)
ap.add_argument("--imgsz", type=int, default=640)
a = ap.parse_args()
from ultralytics import YOLO  # noqa: E402
YOLO(a.base).train(data=f"{a.dataset}/data.yaml", epochs=a.epochs, imgsz=a.imgsz)
