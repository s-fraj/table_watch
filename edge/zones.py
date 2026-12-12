"""Pure zone logic for the edge box (no AI, no OpenCV) - fully unit-testable.

Turns "who is where, right now" (from the vision model) into stable events:
  * a table is OCCUPIED only after someone has stayed seated in its polygon for `seat_confirm_s`
  * it is VACATED only after the polygon has been empty for `leave_confirm_s`
Short walk-bys, a waiter leaning over the table, or a flickering detection don't flip the state.
"""
from collections import defaultdict, deque
from dataclasses import dataclass
from statistics import median


@dataclass
class Person:
    track_id: int
    cx: float  # bbox centre, normalised 0..1
    cy: float


@dataclass
class Item:
    """A non-person object seen on a table: cup, bowl, plate, fork... (normalised centre)."""
    label: str
    cx: float
    cy: float


def point_in_polygon(x: float, y: float, poly: list[list[float]]) -> bool:
    inside = False
    n = len(poly)
    j = n - 1
    for i in range(n):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi:
            inside = not inside
        j = i
    return inside


class StationaryFilter:
    """A person counts as 'sitting' only if their track barely moved for `window_s`.

    Filters out waiters and passers-by crossing a zone. People first seen < window_s ago are
    not yet considered stationary (the seat-confirm timer is longer than this anyway).
    """

    def __init__(self, window_s: float = 10.0, max_move: float = 0.06):
        self.window_s, self.max_move = window_s, max_move
        self.hist: dict[int, deque] = defaultdict(deque)

    def update(self, people: list[Person], now: float) -> set[int]:
        seen = set()
        for p in people:
            h = self.hist[p.track_id]
            h.append((now, p.cx, p.cy))
            while h and now - h[0][0] > self.window_s * 2:
                h.popleft()
            seen.add(p.track_id)
        for tid in list(self.hist):  # forget tracks that vanished
            if tid not in seen and self.hist[tid] and now - self.hist[tid][-1][0] > self.window_s:
                del self.hist[tid]
        out = set()
        for p in people:
            win = [(x, y) for t, x, y in self.hist[p.track_id] if now - t <= self.window_s]
            span = now - self.hist[p.track_id][0][0]
            if span >= self.window_s * 0.8 and win:
                xs, ys = [w[0] for w in win], [w[1] for w in win]
                if max(max(xs) - min(xs), max(ys) - min(ys)) <= self.max_move:
                    out.add(p.track_id)
        return out


class OccupancyTracker:
    """Debounced occupied/vacated state per zone."""

    def __init__(self, seat_confirm_s: float, leave_confirm_s: float):
        self.seat_confirm_s, self.leave_confirm_s = seat_confirm_s, leave_confirm_s
        self.stable: dict[int, bool] = {}
        self.since: dict[int, float | None] = {}

    def init_zone(self, zone_id: int, occupied: bool) -> None:
        self.stable.setdefault(zone_id, occupied)  # start from what the server believes
        self.since.setdefault(zone_id, None)

    def update(self, zone_id: int, present: bool, now: float) -> bool | None:
        """Returns the new stable state if it just changed, else None."""
        self.init_zone(zone_id, False)
        if present == self.stable[zone_id]:
            self.since[zone_id] = None
            return None
        if self.since[zone_id] is None:
            self.since[zone_id] = now
        need = self.seat_confirm_s if present else self.leave_confirm_s
        if now - self.since[zone_id] >= need:
            self.stable[zone_id] = present
            self.since[zone_id] = None
            return present
        return None


class QueueCounter:
    """Median of recent counts so one missed detection doesn't make the number jump.
    Used for the door queue and for the number of dishes on each table."""

    def __init__(self, window_s: float = 10.0):
        self.window_s = window_s
        self.samples: deque = deque()
        self.last: int | None = None

    def update(self, count: int, now: float) -> int | None:
        self.samples.append((now, count))
        while self.samples and now - self.samples[0][0] > self.window_s:
            self.samples.popleft()
        if now - self.samples[0][0] < self.window_s * 0.8:
            return None
        val = int(round(median(c for _, c in self.samples)))
        if val != self.last:
            self.last = val
            return val
        return None


def people_in_zone(people: list[Person], poly: list[list[float]]) -> list[Person]:
    return [p for p in people if point_in_polygon(p.cx, p.cy, poly)]


def items_in_zone(items: list[Item], poly: list[list[float]]) -> list[Item]:
    return [i for i in items if point_in_polygon(i.cx, i.cy, poly)]
