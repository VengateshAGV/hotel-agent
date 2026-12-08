from config import NUM_CLEANERS, CLEAN_SLOT_TIMEOUT_MIN


def enqueue_cleaning(state, room):
    room = int(room)
    with state.lock:
        if not any(q["room"] == room for q in state.clean_queue):
            state.clean_queue.append({"room": room, "dirty_since_min": state.now_min()})


def enqueue_cleaning_priority(state, room):
    room = int(room)
    with state.lock:
        state.clean_queue = [q for q in state.clean_queue if q["room"] != room]
        state.clean_queue.insert(0, {
            "room": room,
            "dirty_since_min": state.now_min(),
            "priority": True,
        })


def _expire_stuck_cleaners(state):
    now = state.now_min()
    with state.lock:
        for slot, info in list(state.cleaners_busy.items()):
            if now - info["started_min"] > CLEAN_SLOT_TIMEOUT_MIN:
                print(f"[CLEAN] slot {slot} timed out on room {info['room']}, freeing")
                del state.cleaners_busy[slot]


def tick_cleaning(state, api):
    _expire_stuck_cleaners(state)

    with state.lock:
        tracked = set(q["room"] for q in state.clean_queue) | \
                  set(info["room"] for info in state.cleaners_busy.values())
        for rid, r in state.rooms.items():
            if r["clean"] or r["occupied_by"] or r.get("cleaner_inside"):
                continue
            if rid in tracked:
                continue
            state.clean_queue.append({"room": rid, "dirty_since_min": state.now_min()})
            print(f"[CLEAN] boot-scan queued orphan dirty room {rid}")

    with state.lock:
        for slot, info in list(state.cleaners_busy.items()):
            rinfo = state.rooms.get(info["room"])
            if rinfo and rinfo["clean"]:
                del state.cleaners_busy[slot]

        state.clean_queue.sort(key=lambda q: (not q.get("priority"), q["dirty_since_min"]))

        if len(state.cleaners_busy) >= NUM_CLEANERS:
            return
        if not state.clean_queue:
            return

        job = state.clean_queue[0]
        rinfo = state.rooms.get(job["room"])
        if not rinfo:
            state.clean_queue.pop(0)
            return
        if rinfo["occupied_by"]:
            return
        if rinfo["clean"]:
            state.clean_queue.pop(0)
            return

        slot = next((s for s in range(NUM_CLEANERS) if s not in state.cleaners_busy), None)
        if slot is None:
            return

    resp = api.clean(job["room"])
    with state.lock:
        state.clean_queue = [q for q in state.clean_queue if q["room"] != job["room"]]
        state.cleaners_busy[slot] = {"room": job["room"], "started_min": state.now_min()}
    if resp is None:
        print(f"[CLEAN] room {job['room']} failed (network/5xx) — slot {slot} freed")
        with state.lock:
            del state.cleaners_busy[slot]
            state.clean_queue.append(job)
            state.clean_queue.sort(key=lambda q: (not q.get("priority"), q["dirty_since_min"]))
    elif isinstance(resp, dict) and resp.get("_conflict"):
        print(f"[CLEAN] room {job['room']} already dispatched (409) — slot {slot} tracked")
    else:
        print(f"[CLEAN] room {job['room']} dispatched to slot {slot}")