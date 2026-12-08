import re
from config import MSG_SLA_MINUTES, MSG_SAFETY_SLA_MINUTES

SAFETY_WORDS = ["hurt", "injur", "danger", "fire", "smoke", "gas", "flood",
                "electric", "shock", "fall", "broken glass", "unsafe", "emergency",
                "sparking", "spark", "burning", "burning smell", "smell of burning",
                "socket", "outlet", "electrical"]
REFUND_WORDS = ["refund", "money back", "compensat", "reimburse", "discount",
                "free night", "charge back"]
NOISE_WORDS = ["noise", "noisy", "loud", "party", "music", "banging", "shouting"]
PROBLEM_WORDS = ["broken", "leak", "not working", "doesn't work", "no hot water",
                 "heater", "tv", "wifi", "toilet", "shower", "ac not working",
                 "air con", "aircon", "fridge",
                 "no funciona", "roto", "rota", "avería", "no sale", "ducha",
                 "agua", "calefacción", "inodoro", "televisión",
                 "ne fonctionne pas", "cassé", "panne", "douche", "eau", "chauffage",
                 "funktioniert nicht", "kaputt", "dusche", "wasser", "heizung"]
LATE_WORDS = ["late arrival", "arriving late", "late check", "after midnight", "delayed"]
EARLY_WORDS = ["early check", "check in early", "arrive early", "before check"]
LOST_WORDS = ["lost", "left my", "missing", "forgot", "misplaced"]

_QUESTION_RE = re.compile(
    r"\?|\b(can i|could i|do you|is there|are there|"
    r"what time|when does|when is|where is|where can|how do|how can|how much)\b"
)
_AC_RE = re.compile(r"\bac\b")


def classify(text: str):
    t = text.lower()
    topics = []
    if any(w in t for w in SAFETY_WORDS):
        topics.append("safety")
    if any(w in t for w in REFUND_WORDS):
        topics.append("refund")
    if any(w in t for w in NOISE_WORDS):
        topics.append("noise")
    if any(w in t for w in PROBLEM_WORDS) or _AC_RE.search(t):
        topics.append("room_problem")
    if any(w in t for w in LATE_WORDS):
        topics.append("late_arrival")
    if any(w in t for w in EARLY_WORDS):
        topics.append("early_checkin")
    if any(w in t for w in LOST_WORDS):
        topics.append("lost_property")
    if _QUESTION_RE.search(t) and "question" not in topics:
        topics.append("question")
    if "safety" in topics and "room_problem" not in topics:
        topics.append("room_problem")
    if not topics:
        topics.append("question")
    return topics


def build_reply(topics, text):
    parts = []
    if "safety" in topics:
        parts.append("We're very sorry — we're treating this as urgent and sending someone right away. Please stay safe and avoid the affected area if possible.")
    if "refund" in topics:
        parts.append("I've recorded your request and escalated it to a manager, who will follow up with you.")
    if "room_problem" in topics:
        parts.append("We've logged the issue and will send a repair person shortly.")
    if "noise" in topics:
        parts.append("We're sorry about the noise and will look into it.")
    if "late_arrival" in topics:
        parts.append("Thanks for letting us know — your room will be held for your late arrival. Reception is staffed 24 hours.")
    if "early_checkin" in topics:
        parts.append("We'll do our best to have your room ready early; we'll confirm on arrival.")
    if "lost_property" in topics:
        parts.append("We're sorry to hear that — we'll check with housekeeping and get back to you.")
    if "question" in topics and len(topics) > 1:
        parts.append("Happy to answer any other questions you have.")
    if not parts:
        parts.append("Thanks for your message — we'll get back to you shortly.")
    return " ".join(parts)


def should_escalate(topics):
    return ("refund" in topics) or ("safety" in topics)


def _room_for_booking(state, booking_id):
    with state.lock:
        b = state.bookings.get(booking_id)
        r = (b.get("room") if b else None) or state.reserved_rooms.get(booking_id)
    return int(r) if r is not None else None


def handle_message(state, api, msg):
    mid = msg["message_id"]
    with state.lock:
        if mid in state.replied_message_ids:
            return
        if mid in state.in_flight_msgs:
            return
        received = msg.get("received_min", state.now_min())
        if state.now_min() - received > MSG_SLA_MINUTES:
            state.pending_msgs.pop(mid, None)
            print(f"[MSG] {mid} SLA exceeded — dropping")
            return
        state.in_flight_msgs.add(mid)
        msg["attempts"] = msg.get("attempts", 0) + 1

    topics = classify(msg["text"])
    escalate = should_escalate(topics)
    reply = build_reply(topics, msg["text"])

    print(f"[MSG] {mid} topics={topics} escalate={escalate}")
    resp = api.reply(mid, reply, topics, escalate)
    if resp is None:
        print(f"[MSG] reply failed for {mid}; will retry")
        with state.lock:
            state.in_flight_msgs.discard(mid)
        return

    with state.lock:
        state.replied_message_ids.add(mid)
        state.pending_msgs.pop(mid, None)
        state.in_flight_msgs.discard(mid)

    if isinstance(resp, dict) and resp.get("_already_replied"):
        print(f"[MSG] {mid} already replied (409) — marked done")

    if "room_problem" in topics or "safety" in topics:
        room = _room_for_booking(state, msg["booking_id"])
        if room is not None:
            from repairs import enqueue_repair
            enqueue_repair(state, room, msg["booking_id"])


def drain_pending_messages(state, api):
    with state.lock:
        pending = list(state.pending_msgs.values())
    for msg in pending:
        handle_message(state, api, msg)