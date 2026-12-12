#!/usr/bin/env python3
"""Fake restaurant: acts like the edge box + a POS, so you can run the whole product with no camera.

    python scripts/simulate.py --api http://localhost:8000 --key <edge key> [--speed 20]

--speed N: time compression. 1 = real minutes, 20 = a 45-minute meal takes ~2 minutes.
About 1 party in 4 is never "served" in time so you can watch the waiter alert fire.
"""
import argparse
import random
import time

import httpx


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="http://localhost:8000")
    ap.add_argument("--key", required=True)
    ap.add_argument("--speed", type=float, default=20)
    ap.add_argument("--busy", type=float, default=0.6, help="0..1, how fast parties arrive")
    ap.add_argument("--dishes", action="store_true",
                    help="act like the dish-detecting camera: send item counts instead of 'served'/'cleaned' taps "
                         "(turn on 'Automatic served/cleaned' in Settings first)")
    ap.add_argument("--forget-serve", type=float, default=0.25, help="chance a party is not marked served")
    a = ap.parse_args()
    http = httpx.Client(base_url=a.api.rstrip("/"), headers={"X-Edge-Key": a.key}, timeout=10)
    S = a.speed
    plan: dict[int, dict] = {}   # table_id -> {"served_at":t|None, "leave_at":t, "clean_at":t|None}
    queue = 0
    print("simulating... Ctrl+C to stop")
    while True:
        now = time.time()
        cfg = http.get("/edge/config").json()
        tables = [z for z in cfg["zones"] if z["kind"] == "table"]
        events = []
        for t in tables:
            p = plan.get(t["id"])
            if t["state"] == "free":
                plan.pop(t["id"], None)
                if queue > 0 or random.random() < 0.04 * a.busy * S ** 0.5:
                    queue = max(0, queue - 1)
                    meal = random.uniform(25, 60) * 60 / S
                    plan[t["id"]] = {"served_at": None if random.random() < a.forget_serve else now + random.uniform(1.5, 4) * 60 / S,
                                     "leave_at": now + meal, "clean_at": None}
                    events.append({"table_id": t["id"], "type": "occupancy", "occupied": True})
                    if a.dishes:  # a table setting of 2 glasses, as many restaurants have
                        events.append({"table_id": t["id"], "type": "dishes", "count": 2})
            elif p:
                if t["state"] == "seated" and p["served_at"] and now >= p["served_at"]:
                    events.append({"table_id": t["id"], "type": "dishes", "count": random.randint(5, 9)} if a.dishes
                                  else {"table_id": t["id"], "type": "served"})
                elif t["state"] in ("seated", "served") and now >= p["leave_at"]:
                    events.append({"table_id": t["id"], "type": "occupancy", "occupied": False})
                    p["clean_at"] = now + random.uniform(1, 6) * 60 / S
                elif t["state"] == "dirty" and p["clean_at"] and now >= p["clean_at"]:
                    events.append({"table_id": t["id"], "type": "dishes", "count": 2} if a.dishes
                                  else {"table_id": t["id"], "type": "cleaned"})
                    if a.dishes:
                        p["clean_at"] = None
            else:  # server shows it occupied but we have no plan (sim restarted) -> let it run its course
                plan[t["id"]] = {"served_at": None, "leave_at": now + random.uniform(5, 20) * 60 / S, "clean_at": None}
        if all(t["state"] != "free" for t in tables) and random.random() < 0.3:
            queue = min(8, queue + 1)
        elif queue and random.random() < 0.05:
            queue -= 1
        if events or random.random() < 0.2:
            r = http.post("/edge/events", json={"events": events, "queue_count": queue})
            r.raise_for_status()
            for e in events:
                print(time.strftime("%H:%M:%S"), e)
        time.sleep(1.0)


if __name__ == "__main__":
    main()
