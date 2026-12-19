"""Downloads this week's economic calendar and writes web/data/calendar.json for the app.

Source: the free JSON feed from Fair Economy, the company behind Forex Factory
(https://nfs.faireconomy.media/ff_calendar_thisweek.json). It is UNOFFICIAL: it has no documentation or guarantee,
it only holds the current week, and it has no "actual" result field. Keep polling gentle (once an hour is plenty).

Uses `curl` so it works with the system certificates on a Mac and on GitHub's Linux runners alike.
If anything goes wrong the existing file is left untouched and the script exits with an error.

    python3 scripts/fetch_calendar.py [output-path]
    python3 scripts/fetch_calendar.py --record-failure <path> <status>

`generated_at` is the time of the last SUCCESSFUL download and is only ever written by a successful download.
The second form is used by the hourly workflow when a download fails and the previous copy is kept: it leaves
`generated_at` and the events untouched and records that the latest attempt failed (`last_attempt_ok: false`,
`last_status`), so the page can say so instead of presenting an old file as fresh.

SAFE OUTPUT: this script never prints, and never writes into the public file, raw exception or curl text (such text can
contain URLs or environment details). Failures are reduced to one of the fixed statuses in STATUSES.
"""

import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
DEFAULT_OUT = Path(__file__).resolve().parent.parent / "web" / "data" / "calendar.json"
IMPACTS = {"High", "Medium", "Low"}

# The only failure descriptions that may appear in the public file, the workflow log or this script's output.
STATUSES = ("download_failed", "feed_empty", "feed_unusable", "no_usable_events", "write_failed", "unexpected")


class FeedError(Exception):
    """A calendar problem reduced to a fixed status. The message is the status itself and never carries other text."""

    def __init__(self, status: str):
        super().__init__(status)
        self.status = status if status in STATUSES else "unexpected"


def safe_status(value) -> str:
    return value if isinstance(value, str) and value in STATUSES else "unexpected"


def write_json_atomic(path: Path, payload: dict) -> None:
    """Writes the whole file or nothing: a temp file in the same folder, then an atomic replace. If anything fails the old file
    is left exactly as it was and the temp file is removed. May raise OSError (the callers turn that into a fixed status)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(payload, f, indent=1)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def fetch() -> list:
    proc = subprocess.run(
        ["curl", "-sS", "--fail", "--max-time", "30", "--retry", "2", "-A", "discipline-desk/1.0 (personal journal)", URL],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise FeedError("download_failed")  # curl's own message is deliberately dropped
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        raise FeedError("feed_unusable") from None
    if not isinstance(data, list):
        raise FeedError("feed_unusable")
    if not data:
        raise FeedError("feed_empty")
    return data


def normalise(raw: list) -> list:
    """Keeps what the app needs. Times become UTC ISO strings (the feed gives a clock time with an offset)."""
    events = []
    for e in raw:
        try:
            when = datetime.fromisoformat(e["date"]).astimezone(timezone.utc)
            impact = e.get("impact")
            if impact not in IMPACTS:
                continue  # holidays and other non-market rows
            events.append({
                "currency": e["country"],
                "title": e["title"],
                "time": when.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "impact": impact,
                "forecast": e.get("forecast") or "",
                "previous": e.get("previous") or "",
            })
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
    events.sort(key=lambda x: (x["time"], x["currency"]))
    if not events:
        raise FeedError("no_usable_events")
    return events


def record_failure(path: Path, status) -> int:
    """Marks the existing calendar file as 'latest refresh attempt failed'. Never touches generated_at or events,
    and only a fixed status is ever written. Exit codes: 0 recorded, 2 the existing file is not a usable calendar,
    3 it is usable but could not be rewritten (it is then left exactly as it was)."""
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict) or not isinstance(data.get("events"), list) or not data.get("generated_at"):
            raise ValueError("not a calendar file")
    except (OSError, ValueError):
        print("Not recording the failure: the existing file is not a usable calendar", file=sys.stderr)
        return 2
    data["last_attempt_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    data["last_attempt_ok"] = False
    data["last_status"] = safe_status(status)
    data.pop("last_error", None)  # an older version of this script wrote free text here: never keep it
    try:
        write_json_atomic(path, data)
    except Exception:  # noqa: BLE001 - OSError text can contain paths; report a fixed message only
        print("Not recording the failure: write_failed (the existing file was left as it was)", file=sys.stderr)
        return 3
    print(f"Recorded a failed refresh attempt (status {data['last_status']}); generated_at stays {data['generated_at']}")
    return 0


def main() -> int:
    if len(sys.argv) >= 2 and sys.argv[1] == "--record-failure":
        if len(sys.argv) != 4:
            print("usage: fetch_calendar.py --record-failure <path> <status>", file=sys.stderr)
            return 2
        return record_failure(Path(sys.argv[2]), sys.argv[3])
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_OUT
    try:
        events = normalise(fetch())
    except FeedError as err:
        print(f"Calendar not updated: {err.status}", file=sys.stderr)
        return 1
    except Exception:  # noqa: BLE001 - any other failure is reported as a fixed status, never as its own text
        print("Calendar not updated: unexpected", file=sys.stderr)
        return 1
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {
        "generated_at": stamp,
        "last_attempt_at": stamp,
        "last_attempt_ok": True,
        "source": "Fair Economy / Forex Factory free feed (unofficial)",
        "events": events,
    }
    try:
        write_json_atomic(out, payload)
    except Exception:  # noqa: BLE001 - the old file is untouched; never print OSError text (it can contain paths)
        print("Calendar not updated: write_failed", file=sys.stderr)
        return 1
    high = sum(1 for e in events if e["impact"] == "High")
    print(f"Wrote {len(events)} events ({high} high impact) to {out}")
    return 0


def run() -> int:
    """Entry point: nothing escapes as a raw traceback (which could show paths, URLs or environment details)."""
    try:
        return main()
    except Exception:  # noqa: BLE001
        print("Calendar not updated: unexpected", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(run())
