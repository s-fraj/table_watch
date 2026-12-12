"""The only AI in the system: find people (and dishes) in a frame, keep a stable id per person (ByteTrack)."""
from zones import Item, Person

# Names (from the model's own label list) that count as "something served / left on the table".
# The standard COCO model knows cup, bowl, bottle, wine glass, fork, knife, spoon - but NOT plates.
# A model fine-tuned on your own photos can add "plate", "dish", "glass"... and they are picked up here by name.
DISH_NAMES = {"bottle", "wine glass", "cup", "bowl", "fork", "knife", "spoon", "plate", "dish", "glass", "mug", "food"}


class NullDetector:
    """No-AI fallback so the rest of the pipeline can run (always sees nobody and nothing)."""

    def detect(self, frame) -> tuple[list[Person], list[Item]]:
        return [], []


class YoloTracker:
    """YOLO (ultralytics) detection + ByteTrack for people. One instance per camera: tracker state is per stream."""

    def __init__(self, model: str = "yolov8n.pt", conf: float = 0.35, imgsz: int = 640, device: str | None = None,
                 dishes: bool = True, dish_conf: float = 0.25):
        try:
            from ultralytics import YOLO
        except ImportError as e:
            raise SystemExit("Detector needs ultralytics:  pip install ultralytics   (it pulls in PyTorch)") from e
        self.model = YOLO(model)
        self.conf, self.imgsz, self.device, self.dish_conf = conf, imgsz, device, dish_conf
        names = self.model.names if isinstance(self.model.names, dict) else dict(enumerate(self.model.names))
        self.person_ids = [i for i, n in names.items() if n == "person"] or [0]
        self.dish_ids = [i for i, n in names.items() if n in DISH_NAMES] if dishes else []
        self.names = names

    def detect(self, frame) -> tuple[list[Person], list[Item]]:
        h, w = frame.shape[:2]
        # Low threshold for the whole pass, then filter per class: small dishes need a lower confidence than people.
        res = self.model.track(frame, persist=True, classes=self.person_ids + self.dish_ids,
                               conf=min(self.conf, self.dish_conf), imgsz=self.imgsz,
                               tracker="bytetrack.yaml", device=self.device, verbose=False)[0]
        boxes = res.boxes
        people: list[Person] = []
        items: list[Item] = []
        if boxes is None or len(boxes) == 0:
            return people, items
        ids = boxes.id.int().tolist() if boxes.id is not None else [None] * len(boxes)
        for (x1, y1, x2, y2), cls, conf, tid in zip(boxes.xyxy.tolist(), boxes.cls.int().tolist(),
                                                     boxes.conf.tolist(), ids):
            cx, cy = ((x1 + x2) / 2) / w, ((y1 + y2) / 2) / h
            if cls in self.person_ids:
                if tid is not None and conf >= self.conf:  # unconfirmed tracks have no id yet
                    people.append(Person(track_id=int(tid), cx=cx, cy=cy))
            elif conf >= self.dish_conf:
                items.append(Item(label=self.names[cls], cx=cx, cy=cy))
        return people, items
