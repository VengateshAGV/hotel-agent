import time
import threading
import traceback

from config import (
    EVENT_POLL_INTERVAL, SCHEDULER_INTERVAL, BOOKINGS_REFRESH_INTERVAL,
    UNASSIGNED_WAIT_MINUTES, WAIT_FOR_DAY,
)
from api_client import ApiClient
from state import HotelState
from assignment import choose_room, _is_eligible, floor_of
from comments import parse_comment
from cleaning import tick_cleaning, enqueue_cleaning
from repairs import tick_repairs
from messaging import handle_message, drain_pending_messages
from notice import handle_notice

state = HotelState()
api = ApiClient()


def _norm_room(r):
    try:
        return int(str(r).strip())
    except Exception:
        return None


def _as_int(v):
    if v is None:
        return 0
    try:
        return int(str(v).lstrip("E"))
    except ValueError:
        return 0


# ---------- refresh ----------

def refresh_rooms():
    rooms = api.rooms()
    if not rooms:
        return
    items = rooms if isinstance(rooms, list) else rooms.get("rooms", [])
    with state.lock:
        for r in items:
            rid = _norm_room(r.get("room"))
            if rid is None:
                continue
            state.rooms[rid] = {
                "room": rid,
                "floor": r.get("floor"),
                "type": r.get("type"),
                "occupied_by": r.get("occupied_by"),
                "clean": bool(r.get("clean")),
                "cleaner_inside": bool(r.get("cleaner_inside")),
            }


def refresh_bookings():
    data = api.bookings()
    if not data:
        return
    items = data if isinstance(data, list) else data.get("bookings", [])
    with state.lock:
        for b in items:
            bid = b.get("booking_id")
            if not bid:
                continue
            existing = state.bookings.get(bid, {})
            if existing.get("_synthetic"):
                # real data replaces synthetic wholesale
                merged = {**b}
                if merged.get("room") and not merged.get("_synthetic"):
                    tmp_prefs = parse_comment(merged.get("comment", ""))
                    tmp_room = _norm_room(merged["room"])
                    tmp_rinfo = state.rooms.get(tmp_room) if tmp_room else None
                    if tmp_rinfo is not None:
                        hard_bad = False
                        f = floor_of(tmp_room)
                        if merged.get("step_free") and f != 1:
                            hard_bad = True
                        if tmp_prefs.get("min_floor") and f < tmp_prefs["min_floor"]:
                            hard_bad = True
                        if tmp_prefs.get("max_floor") and f > tmp_prefs["max_floor"]:
                            hard_bad = True
                        if tmp_prefs.get("min_type"):
                            from assignment import ROOM_TYPE_RANK, room_type_for_number
                            needed = ROOM_TYPE_RANK.get(tmp_prefs["min_type"], 1)
                            actual = ROOM_TYPE_RANK.get(room_type_for_number(tmp_room), 1)
                            if actual < needed:
                                hard_bad = True
                        if hard_bad:
                            probe = {**merged, "room": None}
                            replacement = choose_room(state, merged)
                            if replacement is not None:
                                print(f"[REFRESH] {bid} synthetic room {tmp_room} "
                                      f"violates real data — will reassign to {replacement}")
                                merged.pop("room", None)
                                state.reserved_rooms.pop(bid, None)
                                if bid in state.checked_in_bookings:
                                    state.checked_in_bookings.discard(bid)
                                    if tmp_room in state.rooms:
                                        state.rooms[tmp_room]["occupied_by"] = None
                                state.unassigned_arrivals.setdefault(bid, state.now_min())
                                state.retry_after[bid] = time.monotonic() + 2.0
                            else:
                                print(f"[REFRESH] {bid} has {tmp_room} with violation "
                                      f"but no replacement — leaving in place")
            
            else:
                merged = {**b}
                for k in ("status", "room", "room_type", "step_free", "comment"):
                    if existing.get(k) is not None:
                        merged[k] = existing[k]
            state.bookings[bid] = merged

            status = str(merged.get("status", "")).lower()
            if status in ("cancelled", "checked_out"):
                state.reserved_rooms.pop(bid, None)
            elif merged.get("room") is not None:
                state.reserved_rooms[bid] = _norm_room(merged["room"])


# ---------- assignment ----------

def try_assign(booking_id, reason="created"):
    with state.lock:
        b = state.bookings.get(booking_id)
    if not b:
        refresh_bookings()
        with state.lock:
            b = state.bookings.get(booking_id)
        if not b:
            data = api.bookings()
            if data:
                items = data if isinstance(data, list) else data.get("bookings", [])
                for item in items:
                    if item.get("booking_id") == booking_id:
                        with state.lock:
                            state.bookings[booking_id] = item
                        b = item
                        break
        if not b:
            synth = {
                "booking_id": booking_id,
                "room_type": "family",
                "step_free": None,
                "children": 0,
                "comment": "",
                "status": "expected",
                "room": None,
                "_synthetic": True,
            }
            with state.lock:
                state.bookings[booking_id] = synth
            b = synth
            print(f"[ASSIGN] {booking_id} synthesized fallback booking")

    if b.get("room"):
        # Do NOT strip a checked-in guest's room — "do not move guests without a good reason"
        with state.lock:
            already_checked_in = booking_id in state.checked_in_bookings
        if already_checked_in:
            return
        room = _norm_room(b["room"])
        rinfo = state.rooms.get(room) if room is not None else None
        prefs = parse_comment(b.get("comment", ""))
        if rinfo is not None and _is_eligible(state, rinfo, b, prefs):
            return
        # Only strip if the room is truly invalid for a HARD reason
        # (comment violation, wrong floor for step_free). Dirty/occupied
        # transiently is not a good reason.
        if rinfo is not None:
            hard_invalid = False
            f = floor_of(room)
            if b.get("step_free") and f != 1:
                hard_invalid = True
            if prefs.get("min_floor") and f < prefs["min_floor"]:
                hard_invalid = True
            if prefs.get("max_floor") and f > prefs["max_floor"]:
                hard_invalid = True
            if prefs.get("min_type"):
                from assignment import ROOM_TYPE_RANK, room_type_for_number
                needed = ROOM_TYPE_RANK.get(prefs["min_type"], 1)
                actual = ROOM_TYPE_RANK.get(room_type_for_number(room), 1)
                if actual < needed:
                    hard_invalid = True
            if not hard_invalid:
                return
        print(f"[ASSIGN] {booking_id} room {room} now invalid "
              f"(comment={b.get('comment','')[:40]!r}, step_free={b.get('step_free')}) — reassigning")
        with state.lock:
            b.pop("room", None)
            state.reserved_rooms.pop(booking_id, None)

    room = choose_room(state, b)
    if room is None:
        print(f"[ASSIGN] no eligible room for {booking_id}; will retry in 2s")
        with state.lock:
            state.unassigned_arrivals.setdefault(booking_id, state.now_min())
            state.retry_after[booking_id] = time.monotonic() + 2.0
        return

    print(f"[ASSIGN] {booking_id} -> {room} ({reason})")
    resp = api.assign(booking_id, room)
    if resp is None:
        print(f"[ASSIGN] assign failed for {booking_id}; will retry in 2s")
        with state.lock:
            state.unassigned_arrivals.setdefault(booking_id, state.now_min())
            state.retry_after[booking_id] = time.monotonic() + 2.0
        return
    with state.lock:
        b["room"] = room
        state.reserved_rooms[booking_id] = room
        if room in state.rooms:
            state.rooms[room]["occupied_by"] = booking_id
        state.unassigned_arrivals.pop(booking_id, None)
        state.retry_after.pop(booking_id, None)


def reassign_if_invalid(booking_id, reason):
    with state.lock:
        b = state.bookings.get(booking_id)
        if not b:
            return
        current = b.get("room")
        if not current:
            try_assign(booking_id, reason)
            return
        current = _norm_room(current)
        rinfo = state.rooms.get(current)
        if rinfo is None:
            try_assign(booking_id, reason + "-unknown-room")
            return
        prefs = parse_comment(b.get("comment", ""))
        if _is_eligible(state, rinfo, b, prefs):
            return

        saved_room = b.pop("room", None)
        state.reserved_rooms.pop(booking_id, None)
        replacement = choose_room(state, b)
        if replacement is None:
            b["room"] = saved_room
            state.reserved_rooms[booking_id] = saved_room
            print(f"[REASSIGN] {booking_id} in {saved_room} invalid but no replacement — keeping")
            return

    resp = api.assign(booking_id, replacement)
    with state.lock:
        if resp is None:
            b["room"] = saved_room
            state.reserved_rooms[booking_id] = saved_room
            print(f"[REASSIGN] {booking_id} assign {saved_room}->{replacement} failed — rollback")
            return
        b["room"] = replacement
        state.reserved_rooms[booking_id] = replacement
        if replacement in state.rooms:
            state.rooms[replacement]["occupied_by"] = booking_id
        if saved_room in state.rooms and state.rooms[saved_room]["occupied_by"] == booking_id:
            state.rooms[saved_room]["occupied_by"] = None
            state.rooms[saved_room]["clean"] = False
        enqueue_cleaning(state, saved_room)
        print(f"[REASSIGN] {booking_id}: {saved_room} -> {replacement}")


# ---------- events ----------

def handle_event(ev):
    eid = ev.get("event_id")
    with state.lock:
        if eid in state.processed_event_ids:
            return
        state.processed_event_ids.add(eid)
    print(f"[EVENT] {ev.get('type')} data={ev.get('data')}")
    etype = ev.get("type")
    data = ev.get("data", {}) or {}
    if ev.get("hotel_time"):
        state.set_hotel_time(ev["hotel_time"])

    if etype == "booking.created":
        bid = data.get("booking_id") or (data.get("booking") or {}).get("booking_id")
        with state.lock:
            if bid in state.cancelled_bookings:
                print(f"[EVENT] booking.created {bid} ignored — already cancelled")
                return
            if bid in state.bookings and state.bookings[bid].get("room"):
                return
        payload_booking = data.get("booking") or (data if data.get("room_type") else None)
        if payload_booking and bid:
            with state.lock:
                state.bookings[bid] = {**state.bookings.get(bid, {}), **payload_booking}
                state.bookings[bid]["booking_id"] = bid
        try_assign(bid, "booking.created")

    elif etype == "booking.changed":
        bid = data.get("booking_id")
        if not bid:
            return
        with state.lock:
            b = state.bookings.get(bid)
            if b and data.get("changes"):
                b.update(data["changes"])
        with state.lock:
            known = bid in state.bookings
        if not known:
            refresh_bookings()
        reassign_if_invalid(bid, "booking.changed")

    elif etype == "booking.cancelled":
        bid = data.get("booking_id")
        with state.lock:
            state.cancelled_bookings.add(bid)
            b = state.bookings.get(bid) or {}
            room = _norm_room(b.get("room")) if b.get("room") else None
            was_in_room = bid in state.checked_in_bookings
            if b:
                b["status"] = "cancelled"
                b.pop("room", None)
            state.reserved_rooms.pop(bid, None)
            state.checked_in_bookings.discard(bid)
            if was_in_room and room is not None and room in state.rooms:
                state.rooms[room]["occupied_by"] = None
                state.rooms[room]["clean"] = False
        if was_in_room and room is not None:
            enqueue_cleaning(state, room)

    elif etype == "guest.arrived":
        bid = data.get("booking_id")
        with state.lock:
            if bid in state.arrived_bookings:
                print(f"[ARRIVED] {bid} already processed — skipping replay")
                return
            state.arrived_bookings.add(bid)

        refresh_rooms()
        with state.lock:
            b = state.bookings.get(bid)
            is_synth = bool(b and b.get("_synthetic"))
        if is_synth:
            # try a fresh bookings fetch — the hourly report may have caught up
            refresh_bookings()
            with state.lock:
                b = state.bookings.get(bid)
        with state.lock:
            assigned = _norm_room(b.get("room")) if b and b.get("room") else None
            rinfo = state.rooms.get(assigned) if assigned is not None else None
            occupied_by_other = (rinfo is not None) and (rinfo["occupied_by"] not in (None, bid))
            bad = (rinfo is None) or occupied_by_other
            if bad and b:
                b.pop("room", None)
                state.reserved_rooms.pop(bid, None)
        if bad:
            try_assign(bid, "guest.arrived-reassign")
        else:
            with state.lock:
                state.unassigned_arrivals.pop(bid, None)
                state.checked_in_bookings.add(bid)
                if assigned in state.rooms:
                    state.rooms[assigned]["occupied_by"] = bid
        with state.lock:
            b = state.bookings.get(bid)
            if b and not b.get("room"):
                state.unassigned_arrivals[bid] = state.now_min()

    elif etype == "guest.checked_out":
        bid = data.get("booking_id")
        with state.lock:
            b = state.bookings.get(bid) or {}
            room = _norm_room(data.get("room")) if data.get("room") else _norm_room(b.get("room"))
            if b:
                b["status"] = "checked_out"
                b.pop("room", None)
            state.reserved_rooms.pop(bid, None)
            state.checked_in_bookings.discard(bid)
            if room is not None and room in state.rooms:
                state.rooms[room]["occupied_by"] = None
                state.rooms[room]["clean"] = False
        if room is not None:
            enqueue_cleaning(state, room)

    elif etype == "message.received":
        mid = data.get("message_id")
        with state.lock:
            if mid in state.replied_message_ids or mid in state.pending_msgs:
                return
        msg = {
            "message_id": mid,
            "booking_id": data.get("booking_id"),
            "text": data.get("text", ""),
            "received_min": state.now_min(),
        }
        with state.lock:
            state.pending_msgs[mid] = msg
        handle_message(state, api, msg)

    elif etype == "cleaning.finished":
        room = _norm_room(data.get("room"))
        with state.lock:
            if room in state.rooms:
                state.rooms[room]["clean"] = True
            for slot, info in list(state.cleaners_busy.items()):
                if info["room"] == room:
                    del state.cleaners_busy[slot]

    elif etype == "repair.finished":
        room = _norm_room(data.get("room"))
        with state.lock:
            if state.repair_busy and state.repair_busy["room"] == room:
                state.repair_busy = None

    elif etype == "notice":
        handle_notice(state, api, ev)


# ---------- loops ----------

def event_loop():
    print("[LOOP] event loop started")
    while True:
        try:
            st = api.status()
            if st and st.get("hotel_time"):
                state.set_hotel_time(st["hotel_time"])
            if st and (st.get("finished") or st.get("status") == "finished"):
                print("[LOOP] day finished")
                return

            while True:
                resp = api.events(after=state.after_cursor)
                if not resp:
                    break
                if isinstance(resp, dict) and resp.get("_gone"):
                    print(f"[EVENTS] 410 Gone at cursor={state.after_cursor} — resetting to 0")
                    state.after_cursor = 0
                    break
                events = resp if isinstance(resp, list) else resp.get("events", [])
                if not events:
                    break

                next_val = resp.get("next") if isinstance(resp, dict) else None
                ids = [e.get("event_id") for e in events[:3]]
                print(f"[EVENTS_RAW] cursor={state.after_cursor} len={len(events)} next={next_val} ids={ids}")

                for ev in events:
                    handle_event(ev)

                max_id = max((_as_int(e.get("event_id")) for e in events), default=0)
                next_int = _as_int(next_val) if next_val is not None else 0

                all_seen = all(_as_int(e.get("event_id")) <= state.after_cursor
                               for e in events)

                if all_seen:
                    new_cursor = max(state.after_cursor + 1, next_int)
                else:
                    new_cursor = max(state.after_cursor, max_id, next_int)

                if new_cursor <= state.after_cursor:
                    state._no_progress += 1
                    if state._no_progress >= 3:
                        state.after_cursor += 1
                        print(f"[EVENTS] stuck — forcing cursor to {state.after_cursor}")
                        state._no_progress = 0
                    time.sleep(0.5)
                    continue

                state._no_progress = 0
                state.after_cursor = new_cursor
                if len(events) < 50:
                    break

        except Exception:
            traceback.print_exc()
        time.sleep(EVENT_POLL_INTERVAL)


def scheduler_loop():
    print("[LOOP] scheduler loop started")
    last_bookings_refresh = 0.0
    last_event_rescan = 0.0
    while True:
        try:
            refresh_rooms()
            tick_cleaning(state, api)
            tick_repairs(state, api)
            drain_pending_messages(state, api)

            with state.lock:
                now_hotel = state.now_min()
                expired = [r for r, u in state.blocked_rooms.items() if now_hotel >= u]
                for r in expired:
                    del state.blocked_rooms[r]
                    print(f"[NOTICE] inspection block lifted for room {r}")

            now_real = time.monotonic()
            if now_real - last_bookings_refresh > BOOKINGS_REFRESH_INTERVAL:
                refresh_bookings()
                last_bookings_refresh = now_real

            # rescan every 5 minutes (was 20s — too noisy)
            if now_real - last_event_rescan > 300.0:
                rescan_cursor = 0
                recovered = 0
                replaced = []
                while True:
                    resp = api.events(after=rescan_cursor)
                    if not resp:
                        break
                    if isinstance(resp, dict) and resp.get("_gone"):
                        break
                    events = resp if isinstance(resp, list) else resp.get("events", [])
                    if not events:
                        break
                    for ev in events:
                        if ev.get("type") == "booking.created":
                            d = ev.get("data", {}) or {}
                            bid = d.get("booking_id") or (d.get("booking") or {}).get("booking_id")
                            payload = d.get("booking") or (d if d.get("room_type") else None)
                            if bid and payload:
                                with state.lock:
                                    existing = state.bookings.get(bid, {})
                                    was_synthetic = bool(existing.get("_synthetic"))
                                    if (bid not in state.bookings
                                            or was_synthetic
                                            or not existing.get("room_type")):
                                        preserved_room = existing.get("room")
                                        state.bookings[bid] = {
                                            **payload,
                                            "booking_id": bid,
                                            "room": preserved_room,
                                        }
                                        if was_synthetic and preserved_room:
                                            replaced.append(bid)
                                        recovered += 1
                    nv = resp.get("next") if isinstance(resp, dict) else None
                    max_eid = max((_as_int(e.get("event_id")) for e in events), default=0)
                    if nv is None and max_eid == 0:
                        break
                    rescan_cursor = max(rescan_cursor + 1, max_eid)
                if recovered:
                    print(f"[RESCAN] recovered {recovered} bookings from event stream")
                if replaced:
                    print(f"[RESCAN] re-checking {len(replaced)} synthetic→real transitions")
                    for bid in replaced:
                        reassign_if_invalid(bid, "rescan-resynth")
                last_event_rescan = now_real

            with state.lock:
                stuck = list(state.unassigned_arrivals.keys())
            for bid in stuck:
                with state.lock:
                    b = state.bookings.get(bid)
                    arrived = state.unassigned_arrivals.get(bid)
                    retry_at = state.retry_after.get(bid, 0.0)
                now = state.now_min()

                if arrived is not None and now - arrived >= UNASSIGNED_WAIT_MINUTES:
                    print(f"[WAIT] {bid} waited {UNASSIGNED_WAIT_MINUTES} hotel-min — guest leaves")
                    with state.lock:
                        state.unassigned_arrivals.pop(bid, None)
                        state.retry_after.pop(bid, None)
                    continue

                if time.monotonic() < retry_at:
                    continue

                if b and not b.get("room"):
                    try_assign(bid, "retry")
                with state.lock:
                    state.retry_after[bid] = time.monotonic() + 2.0

        except Exception:
            traceback.print_exc()
        time.sleep(SCHEDULER_INTERVAL)


if __name__ == "__main__":

    if WAIT_FOR_DAY:
        print("[BOOT] waiting for day to start (run this BEFORE clicking Start)...")
        last_seen = None
        while True:
            st = api.status()
            ht = (st or {}).get("hotel_time")
            if ht and ht != last_seen:
                last_seen = ht
                hh, mm = HotelState._parse_hhmm(ht)
                if 6 * 60 <= hh * 60 + mm <= 8 * 60:
                    print(f"[BOOT] fresh day detected at {ht}")
                    break
                else:
                    print(f"[BOOT] current hotel_time={ht} — waiting for a fresh day")
            time.sleep(1)

    refresh_rooms()
    refresh_bookings()

    print("[BOOT] pre-scanning events...")
    cursor = 0
    scanned = 0
    while True:
        resp = api.events(after=cursor)
        if not resp:
            break
        if isinstance(resp, dict) and resp.get("_gone"):
            break
        events = resp if isinstance(resp, list) else resp.get("events", [])
        if not events:
            break
        for ev in events:
            if ev.get("type") == "booking.created":
                d = ev.get("data", {}) or {}
                bid = d.get("booking_id") or (d.get("booking") or {}).get("booking_id")
                payload = d.get("booking") or (d if d.get("room_type") else None)
                if bid and payload:
                    with state.lock:
                        state.bookings[bid] = {**payload, "booking_id": bid}
                    scanned += 1
        max_eid = max((_as_int(e.get("event_id")) for e in events), default=0)
        next_val = resp.get("next") if isinstance(resp, dict) else None
        new_cursor = max(cursor + 1, max_eid)
        if next_val is not None:
            new_cursor = max(new_cursor, _as_int(next_val))
        if new_cursor <= cursor:
            break
        cursor = new_cursor
    state.after_cursor = cursor
    print(f"[BOOT] pre-scan complete: {scanned} bookings loaded, cursor={cursor}")

    st = api.status()
    if st and st.get("hotel_time"):
        state.set_hotel_time(st["hotel_time"])
    print(f"[BOOT] hotel_time={st.get('hotel_time') if st else '?'} "
          f"rooms={len(state.rooms)} bookings={len(state.bookings)}")

    t1 = threading.Thread(target=event_loop, daemon=True)
    t2 = threading.Thread(target=scheduler_loop, daemon=True)
    t1.start()
    t2.start()
    try:
        while t1.is_alive():
            time.sleep(1)
    except KeyboardInterrupt:
        print("[BOOT] shutting down")