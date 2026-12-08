import threading


class HotelState:
    def __init__(self):
        self.lock = threading.RLock()
        self.rooms = {}
        self.bookings = {}
        self.reserved_rooms = {}
        self.checked_in_bookings = set()
        self.clean_queue = []
        self.repair_queue = []
        self.pending_msgs = {}
        self.replied_message_ids = set()
        self.cleaners_busy = {}
        self.repair_busy = None
        self.unassigned_arrivals = {}
        self.after_cursor = 0
        self.last_hotel_min = 0
        self.arrived_bookings = set()
        self.retry_after = {}
        self.processed_event_ids = set()
        self.cancelled_bookings = set()
        self.blocked_rooms = {}
        self.processed_notice_texts = set()
        self._no_progress = 0
        self.in_flight_msgs = set()

    def set_hotel_time(self, hotel_time_str):
        hh, mm = self._parse_hhmm(hotel_time_str)
        with self.lock:
            self.last_hotel_min = hh * 60 + mm

    def now_min(self):
        with self.lock:
            return self.last_hotel_min

    def reserve(self, booking_id, room):
        with self.lock:
            self.reserved_rooms[booking_id] = int(room)

    def release(self, booking_id):
        with self.lock:
            self.reserved_rooms.pop(booking_id, None)

    def room_reserved_by_other(self, booking_id, room):
        with self.lock:
            for bid, r in self.reserved_rooms.items():
                if bid != booking_id and r == int(room):
                    return True
            return False

    @staticmethod
    def _parse_hhmm(s):
        if not s:
            return (6, 0)
        if "T" in s:
            s = s.split("T")[1]
        s = s.strip()[:5]
        try:
            hh, mm = s.split(":")
            return int(hh), int(mm)
        except Exception:
            return (6, 0)