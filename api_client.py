import time
import threading
import requests
from config import BASE_URL, API_KEY, MIN_REQUEST_INTERVAL


class RateLimiter:
    def __init__(self, min_interval):
        self.min_interval = min_interval
        self._last = 0.0
        self._lock = threading.Lock()

    def wait(self):
        with self._lock:
            now = time.monotonic()
            delta = now - self._last
            if delta < self.min_interval:
                time.sleep(self.min_interval - delta)
            self._last = time.monotonic()


class ApiClient:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {API_KEY}",
            "Content-Type": "application/json",
        })
        self.limiter = RateLimiter(MIN_REQUEST_INTERVAL)

    def _req(self, method, path, json_body=None, retries=3, conflict_ok=False):
        self.limiter.wait()
        url = f"{BASE_URL}{path}"
        for attempt in range(retries):
            try:
                r = self.session.request(method, url, json=json_body, timeout=15)
                if r.status_code == 409 and conflict_ok:
                    return {"_conflict": True}
                if r.status_code == 410:
                    return {"_gone": True}
                if r.status_code >= 500:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                r.raise_for_status()
                return r.json()
            except requests.RequestException as e:
                if attempt == retries - 1:
                    print(f"[API ERROR] {method} {path}: {e}")
                    return None
                time.sleep(0.5 * (attempt + 1))
        return None

    def status(self):
        return self._req("GET", "/status")

    def rooms(self):
        return self._req("GET", "/rooms")

    def bookings(self):
        return self._req("GET", "/bookings")

    def events(self, after=0):
        return self._req("GET", f"/events?after={after}")

    def assign(self, booking_id, room):
        return self._req("POST", "/assign",
                         {"booking_id": booking_id, "room": room},
                         retries=2)

    def clean(self, room):
        return self._req("POST", "/clean", {"room": room}, conflict_ok=True)

    def repair(self, room):
        return self._req("POST", "/repair", {"room": room}, conflict_ok=True)

    def reply(self, message_id, text, topics, escalate, retries=3):
        self.limiter.wait()
        url = f"{BASE_URL}/reply"
        payload = {
            "message_id": message_id,
            "text": text,
            "topics": topics,
            "escalate": escalate,
        }
        for attempt in range(retries):
            try:
                r = self.session.post(url, json=payload, timeout=15)
                if r.status_code == 409:
                    return {"_already_replied": True}
                if r.status_code == 410:
                    return {"_gone": True}
                if r.status_code >= 500:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                r.raise_for_status()
                return r.json()
            except requests.RequestException as e:
                if attempt == retries - 1:
                    print(f"[API ERROR] POST /reply: {e}")
                    return None
                time.sleep(0.5 * (attempt + 1))
        return None