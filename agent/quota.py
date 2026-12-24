"""Local, git-ignored counter of Gemini requests made per Pacific-time day (Gemini's daily quota resets at midnight
Pacific; that is an ASSUMPTION taken from the docs read in step 0, not something this code can verify).

The runner's default daily budget is DAILY_LIMIT = 400 requests per day. `reserve()` is called BEFORE every request is
sent, so a request that fails or times out still counts. When the count has reached the limit, `reserve()` raises
QuotaExhausted and the run stops (partial results are saved by the runner).

The counter only knows about requests made through this code. Step 0 ran before it existed; its 26 requests were
entered by hand (see `init_today`).  File: data/gemini_requests.json   Show it: python -m agent.quota
"""
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from agent.base import QuotaExhausted

DAILY_LIMIT = 400
PACIFIC = ZoneInfo("America/Los_Angeles")
DEFAULT_PATH = Path(__file__).resolve().parent.parent / "data" / "gemini_requests.json"
class DailyCounter:
    def __init__(self, path: str | Path = DEFAULT_PATH, limit: int = DAILY_LIMIT, now=None):
        self.path, self.limit = Path(path), limit
        self._now = now or (lambda: datetime.now(PACIFIC))  # injectable for tests

    def _today(self) -> str:
        return self._now().date().isoformat()

    def count_today(self) -> int:
        try:
            d = json.loads(self.path.read_text())
        except (FileNotFoundError, ValueError):
            return 0
        return d.get("count", 0) if d.get("pacific_day") == self._today() else 0

    def _write(self, count: int, note: str = "") -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        old = {}
        try:
            old = json.loads(self.path.read_text())
        except (FileNotFoundError, ValueError):
            pass
        notes = old.get("notes", []) if old.get("pacific_day") == self._today() else []
        if note:
            notes.append(note)
        self.path.write_text(json.dumps({"pacific_day": self._today(), "count": count, "limit": self.limit,
                                         "updated": self._now().isoformat(timespec="seconds"), "notes": notes}, indent=2))

    def remaining(self) -> int:
        return max(0, self.limit - self.count_today())

    def reserve(self) -> int:
        """Count one request about to be sent. Raises QuotaExhausted instead if the daily budget is used up."""
        n = self.count_today()
        if n >= self.limit:
            raise QuotaExhausted(f"project daily budget reached ({n} of {self.limit} requests on Pacific day "
                                 f"{self._today()}); stopped")
        self._write(n + 1)
        return n + 1

    def init_today(self, count: int, note: str) -> None:
        """Enter requests made before the counter existed."""
        self._write(count, note)


if __name__ == "__main__":
    argv = sys.argv[1:]
    c = DailyCounter()
    if len(argv) == 3 and argv[0] == "--init-today":
        c.init_today(int(argv[1]), argv[2])
    print(f"Pacific day {c._today()}: {c.count_today()} of {c.limit} requests used, {c.remaining()} left")
