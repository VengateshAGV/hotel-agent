from comments import parse_comment

ROOM_TYPE_RANK = {"single": 1, "double": 2, "family": 3}


def _room_int(r):
    try:
        return int(str(r).strip())
    except Exception:
        return None


def room_type_for_number(room) -> str:
    s = str(int(room))
    suffix = s[-1]
    if suffix in ("1", "2"):
        return "single"
    if suffix in ("3", "4"):
        return "double"
    if suffix == "5":
        return "family"
    return "unknown"


def floor_of(room) -> int:
    s = str(int(room))
    return int(s[0]) if s and s[0].isdigit() else 0


def _is_eligible(state, room_info, booking, prefs):
    room = _room_int(room_info["room"])
    if room is None:
        return False
    if room_info["occupied_by"]:
        return False
    if getattr(state, "blocked_rooms", {}).get(room, 0) > state.now_min():
        return False
    if state.room_reserved_by_other(booking["booking_id"], room):
        return False
    if not room_info["clean"]:
        return False

    booked = ROOM_TYPE_RANK.get(booking.get("room_type", "single"), 1)
    actual = ROOM_TYPE_RANK.get(room_type_for_number(room), 1)
    if actual < booked:
        return False

    if prefs.get("min_type"):
        needed = ROOM_TYPE_RANK.get(prefs["min_type"], 1)
        if actual < needed:
            return False

    if booking.get("step_free") or prefs.get("step_free"):
        if floor_of(room) != 1:
            return False

    f = floor_of(room)
    if prefs.get("min_floor") and f < prefs["min_floor"]:
        return False
    if prefs.get("max_floor") and f > prefs["max_floor"]:
        return False

    return True


def _score(room_info, booking, prefs):
    s = 0
    room = _room_int(room_info["room"])
    floor = floor_of(room)
    actual = room_type_for_number(room)
    booked = booking.get("room_type", "single")

    if actual == booked:
        s += 50
    else:
        s += 10

    if booking.get("step_free") or prefs.get("step_free"):
        s += 30
    if prefs.get("quiet"):
        s += floor * 3
    if prefs.get("high_floor"):
        s += floor * 4
    if prefs.get("near_elevator") and str(room)[-1] in ("1", "5"):
        s += 5
    if prefs.get("far_from_elevator") and str(room)[-1] not in ("1", "5"):
        s += 5
    if prefs.get("family_ok") and actual in ("double", "family"):
        s += 8
    if prefs.get("extra_bed") and actual == "family":
        s += 15

    if prefs.get("low_floor"):
        s += 35 if floor == 1 else (15 if floor == 2 else 0)

    if prefs.get("min_floor") and floor == prefs["min_floor"]:
        s += 5
    if prefs.get("max_floor") and floor == prefs["max_floor"]:
        s += 5

    if booking.get("_synthetic"):
        if floor == 1:
            s -= 25
        elif floor == 3:
            s += 10
    

    s -= room * 0.001
    return s


def choose_room(state, booking):
    prefs = parse_comment(booking.get("comment", ""))
    if booking.get("children", 0) > 0:
        prefs["family_ok"] = True
        prefs.setdefault("min_type", "double")
        if booking["children"] >= 2:
            prefs["min_type"] = "family"

    booked = booking.get("room_type", "single")

    if booking.get("_synthetic"):
        ladder = ["double", "family", "single"]
    else:
        ladder = [booked]

    for try_type in ladder:
        probe = {**booking, "room_type": try_type}
        candidates = [r for r in state.rooms.values()
                      if _is_eligible(state, r, probe, prefs)]
        if candidates:
            if try_type != booked:
                print(f"[ASSIGN] {booking['booking_id']} {booked} not available — "
                      f"falling back to {try_type}")
            candidates.sort(key=lambda r: _score(r, probe, prefs), reverse=True)
            return _room_int(candidates[0]["room"])

    if booking.get("step_free") or prefs.get("step_free"):
        relaxed = {**booking, "room_type": "single"}
        candidates = [r for r in state.rooms.values()
                      if _is_eligible(state, r, relaxed, prefs)]
        if candidates:
            print(f"[ASSIGN] {booking['booking_id']} step_free: "
                  f"using smaller floor-1 room")
            candidates.sort(key=lambda r: _score(r, relaxed, prefs), reverse=True)
            return _room_int(candidates[0]["room"])

    return None


def choose_dirty_room(state, booking, prefs=None):
    """Fallback: any suitable room ignoring the `clean` requirement.
    Used by notice eviction when the hotel is full of clean rooms."""
    prefs = prefs or parse_comment(booking.get("comment", ""))
    if booking.get("children", 0) > 0:
        prefs["family_ok"] = True
        prefs.setdefault("min_type", "double")
    for r in state.rooms.values():
        if r["occupied_by"]:
            continue
        if getattr(state, "blocked_rooms", {}).get(_room_int(r["room"]), 0) > state.now_min():
            continue
        if state.room_reserved_by_other(booking["booking_id"], r["room"]):
            continue
        probe = {**r, "clean": True}
        if _is_eligible(state, probe, booking, prefs):
            return _room_int(r["room"])
    return None