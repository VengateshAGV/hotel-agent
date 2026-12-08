from config import REPAIR_SLOT_TIMEOUT_MIN


def enqueue_repair(state, room, booking_id=None):
    room = int(room)
    with state.lock:
        if state.repair_busy and state.repair_busy["room"] == room:
            return
        if any(q["room"] == room for q in state.repair_queue):
            return
        state.repair_queue.append({
            "room": room,
            "reported_since_min": state.now_min(),
            "booking_id": booking_id,
        })


def _expire_stuck_repair(state):
    if not state.repair_busy:
        return
    now = state.now_min()
    if now - state.repair_busy["started_min"] > REPAIR_SLOT_TIMEOUT_MIN:
        print(f"[REPAIR] slot timed out on room {state.repair_busy['room']}, freeing")
        state.repair_busy = None


def tick_repairs(state, api):
    with state.lock:
        _expire_stuck_repair(state)
        if state.repair_busy:
            return
        if not state.repair_queue:
            return
        state.repair_queue.sort(key=lambda q: q["reported_since_min"])
        job = state.repair_queue[0]

    resp = api.repair(job["room"])
    with state.lock:
        state.repair_queue = [q for q in state.repair_queue if q["room"] != job["room"]]
        state.repair_busy = {"room": job["room"], "started_min": state.now_min()}
    if resp is None:
        print(f"[REPAIR] room {job['room']} failed (network/5xx) — slot freed, requeued")
        with state.lock:
            state.repair_busy = None
            state.repair_queue.append(job)
            state.repair_queue.sort(key=lambda q: q["reported_since_min"])
    elif isinstance(resp, dict) and resp.get("_conflict"):
        print(f"[REPAIR] room {job['room']} already dispatched (409) — tracked")
    else:
        print(f"[REPAIR] room {job['room']} dispatched")