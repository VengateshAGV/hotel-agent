import re
import time
import subprocess

from cleaning import enqueue_cleaning, enqueue_cleaning_priority
from comments import parse_comment
from assignment import choose_room, choose_dirty_room

NOTICE_LOG = "notices.log"

_INSPECT_RE = re.compile(
    r"rooms?\s+([\d\s,and]+?)\s+must be empty and clean at (\d{1,2}):(\d{2})",
    re.I,
)


def _parse_hhmm_min(hhmm: str) -> int:
    h, m = map(int, hhmm.split(":"))
    return h * 60 + m


def handle_notice(state, api, event):
    data = event.get("data", {}) or {}
    text = data.get("text", "")

    with state.lock:
        if text in state.processed_notice_texts:
            print(f"[NOTICE] duplicate — ignoring")
            return
        state.processed_notice_texts.add(text)

    stamp = time.strftime("%H:%M:%S")
    line = f"[{stamp}] NOTICE :: {text}"
    print("\n" + "=" * 70 + "\n" + line + "\n" + "=" * 70 + "\n")
    with open(NOTICE_LOG, "a") as f:
        f.write(line + "\n")
    print("\a")
    try:
        subprocess.Popen(["notify-send", "HOTEL NOTICE", text])
    except Exception:
        pass

    m = _INSPECT_RE.search(text)
    if not m:
        if not _try_alternate_notice(state, api, text):
            print("[NOTICE] could not parse — manual intervention required")
            print(f"[NOTICE] TEXT: {text}")
        return

    target_rooms = [int(x) for x in re.findall(r"\d+", m.group(1))]
    deadline_min = int(m.group(2)) * 60 + int(m.group(3))
    now = state.now_min()

    if deadline_min < now:
        print(f"[NOTICE] deadline {deadline_min//60:02d}:{deadline_min%60:02d} "
              f"already past (now {now//60:02d}:{now%60:02d}) — best-effort in 5 min")
        deadline_min = now + 5
    unblock_min = deadline_min + 60

    print(f"[NOTICE] rooms={target_rooms} deadline={deadline_min} unblock={unblock_min}")

    with state.lock:
        for r in target_rooms:
            state.blocked_rooms[r] = unblock_min

    for r in target_rooms:
        with state.lock:
            occupant_bids = [
                bid for bid, b in state.bookings.items()
                if b.get("room") == r
                and str(b.get("status", "")).lower() not in ("cancelled", "checked_out")
            ]
            rinfo = state.rooms.get(r)
            if rinfo and rinfo.get("occupied_by") and rinfo["occupied_by"] not in occupant_bids:
                occupant_bids.append(rinfo["occupied_by"])

        moved = False
        for bid in occupant_bids:
            with state.lock:
                b = state.bookings.get(bid)
            if not b:
                continue
            new_room = choose_room(state, b)
            if new_room is None:
                prefs = parse_comment(b.get("comment", ""))
                new_room = choose_dirty_room(state, b, prefs)
                if new_room is not None:
                    enqueue_cleaning_priority(state, new_room)
                    print(f"[NOTICE] {bid} -> dirty room {new_room} — priority-clean queued")
            if new_room is None:
                print(f"[NOTICE] truly no room for {bid} — inspection may fail for {r}")
                continue

            resp = api.assign(bid, new_room)
            if resp is None:
                print(f"[NOTICE] assign failed for {bid} -> {new_room}")
                continue

            print(f"[NOTICE] moved {bid}: {r} -> {new_room}")
            with state.lock:
                b["room"] = new_room
                state.reserved_rooms[bid] = new_room
                if new_room in state.rooms:
                    state.rooms[new_room]["occupied_by"] = bid
                if r in state.rooms:
                    state.rooms[r]["occupied_by"] = None
                    state.rooms[r]["clean"] = False
            moved = True

        with state.lock:
            rinfo = state.rooms.get(r)
            still_occupied = bool(rinfo and rinfo.get("occupied_by"))
            needs_clean = rinfo and (not rinfo["clean"]) and not still_occupied
        if moved or not still_occupied:
            if needs_clean:
                enqueue_cleaning_priority(state, r)
                print(f"[NOTICE] priority-cleaning room {r}")
                
def _try_alternate_notice(state, api, text):
    """Handle non-standard notices: single room, floor, vacate-by."""
    import re as _re

    rooms = [int(r) for r in _re.findall(r"\b([1-4]0[1-5])\b", text)]
    if not rooms:
        return False

    deadline_min = None
    m_time = _re.search(r"\b(?:at|by|from|until)\s+(\d{1,2}):(\d{2})\b", text)
    if m_time:
        deadline_min = int(m_time.group(1)) * 60 + int(m_time.group(2))
    else:
        deadline_min = state.now_min() + 30  # 30 hotel-min default

    now = state.now_min()
    if deadline_min < now:
        deadline_min = now + 5
    unblock_min = deadline_min + 60

    print(f"[NOTICE] alt-parser: rooms={rooms} deadline={deadline_min} unblock={unblock_min}")
    with state.lock:
        for r in rooms:
            state.blocked_rooms[r] = unblock_min

    for r in rooms:
        with state.lock:
            occupant = (state.rooms.get(r) or {}).get("occupied_by")
        if occupant:
            with state.lock:
                b = state.bookings.get(occupant)
            if b:
                new_room = choose_room(state, b)
                if new_room:
                    resp = api.assign(occupant, new_room)
                    if resp is not None:
                        print(f"[NOTICE] alt-moved {occupant}: {r} -> {new_room}")
                        with state.lock:
                            b["room"] = new_room
                            state.reserved_rooms[occupant] = new_room
                            if new_room in state.rooms:
                                state.rooms[new_room]["occupied_by"] = occupant
                            if r in state.rooms:
                                state.rooms[r]["occupied_by"] = None
                                state.rooms[r]["clean"] = False
        with state.lock:
            rinfo = state.rooms.get(r)
            needs_clean = rinfo and not rinfo["clean"] and not rinfo.get("occupied_by")
        if needs_clean:
            enqueue_cleaning_priority(state, r)
            print(f"[NOTICE] alt-priority-clean room {r}")
    return True