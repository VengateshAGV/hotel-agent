import re


def parse_comment(comment: str) -> dict:
    if not comment:
        return {}
    c = comment.lower()
    prefs = {}

    # ---- hard floor constraints ----
    m = re.search(r"floor\s+(\d+)", c)
    if m:
        n = int(m.group(1))
        if "or higher" in c or "or above" in c or "or up" in c:
            prefs["min_floor"] = n
        elif "or lower" in c or "or below" in c:
            prefs["max_floor"] = n
        else:
            prefs["min_floor"] = n
            prefs["max_floor"] = n
    m = re.search(r"(\d+)(?:st|nd|rd|th)\s+floor", c)
    if m:
        n = int(m.group(1))
        prefs.setdefault("min_floor", n)
        prefs.setdefault("max_floor", n)
    if "top floor" in c:
        prefs["min_floor"] = 4
    if "ground floor" in c or "ground-floor" in c:
        prefs["max_floor"] = 1
    if "nothing above the second floor" in c or "no higher than the second" in c:
        prefs["max_floor"] = 2
    if "nothing above the first floor" in c:
        prefs["max_floor"] = 1

    # ---- hard bed-size constraint ----
    if any(w in c for w in ["bigger bed", "bigger room", "larger bed", "larger room",
                             "two people", "2 people", "partner joining",
                             "friend joining", "double bed", "queen", "king",
                             "twin beds", "two beds", "separate beds",
                             "twin room", "two singles"]):
        prefs["min_type"] = "double"
    if any(w in c for w in ["sister joining", "brother joining",
                             "sister is joining", "brother is joining",
                             "sister staying", "brother staying",
                             "sister with me", "brother with me"]):
        prefs["min_type"] = "double"
    if any(w in c for w in ["family room", "extra bed", "third person", "3 people",
                             "three people", "3 of us", "three of us",
                             "family of 3", "family of 4",
                             "two children", "2 children", "two kids", "2 kids",
                             "with kids", "with children"]):
        prefs["min_type"] = "family"

    # ---- soft preferences ----
    if any(w in c for w in ["quiet", "silent", "peaceful",
                             "light sleeper", "sensitive to noise",
                             "working", "need to work", "need quiet"]):
        prefs["quiet"] = True
    if any(w in c for w in ["street noise", "road noise", "traffic"]):
        prefs["quiet"] = True
        prefs.setdefault("min_floor", 3)
    if any(w in c for w in ["high floor", "upper floor", "top floor", "view"]):
        prefs["high_floor"] = True
    if any(w in c for w in ["low floor", "ground", "ground floor"]):
        prefs["low_floor"] = True
    if any(w in c for w in ["away from the elevator", "away from the lift",
                             "not near the elevator", "not near the lift",
                             "far from the elevator", "far from the lift"]):
        prefs["near_elevator"] = False
        prefs["far_from_elevator"] = True
    elif any(w in c for w in ["elevator", "lift", "near exit", "near stairs"]):
        prefs["near_elevator"] = True
    if any(w in c for w in ["wheelchair", "step free", "step-free", "accessible", "mobility"]):
        prefs["step_free"] = True
    if any(w in c for w in ["baby", "crib", "cot", "infant", "toddler",
                             "child", "children", "family"]):
        prefs["family_ok"] = True
    if any(w in c for w in ["baby", "crib", "cot", "infant", "toddler"]):
        if prefs.get("min_type") != "family":
            prefs["min_type"] = "double"
    if any(w in c for w in ["extra bed", "third person", "3 people"]):
        prefs["extra_bed"] = True
    return prefs