#!/usr/bin/env python3
"""Show Pebble Index 01 ring recordings in the matching Obsidian daily note.

The Pebble app writes one file per recording into `Voice notes/`, in one of two formats:

  - its Obsidian plugin: any filename, `created:` and `modified:` in UTC, the
    transcript's first line as a `# ` heading and `#index` at the very end
  - its older built-in integration: `YYYY-MM-DD HHmm.md` with `created:` in local
    time and `tags: [index]` frontmatter

This script (run every minute by a systemd user timer, on a computer the vault is
synced to) gathers each day's recordings in `Voice notes/Ring/Ring YYYY-MM-DD.md`,
which the daily note embeds. It never writes to the daily note: you edit that on other
devices, and when two devices change one file, sync keeps one version and drops the other.
Once something has copied recordings into the note and counted them in its frontmatter
(`ring_recordings: 3`), they leave the day's file, and an empty one goes to the trash.

  1. pick up settled capture files tagged `index`
  2. add each transcript to the day's list, kept outside the vault (see ring_state.py)
  3. take from the webhook (pebble_hook.py) any recording whose file is still missing
     after 10 minutes, and send a Telegram alert
  4. write the day's file from its list, also when something else changed or removed it
  5. move the captures into the vault's `.trash/` (Obsidian local trash, recoverable)

Stdlib only. It can stop at any point: the next run carries on without duplicates.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

from ring_state import Days, Deliveries, atomic_write, state_dir

CAPTURE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}) (\d{2})(\d{2})( \(\d+\))?\.md$")
CREATED_RE = re.compile(r"^created:\s*(\d{4}-\d{2}-\d{2}T\d{2}:\d{2})", re.M)
TAGS_RE = re.compile(r"^tags:\s*\[\s*index\b", re.M)
# The whole note as the plugin writes it (newNoteContent in coredevices/pebble-apps,
# obsidian/src/plugin/index.js). Strict on purpose: whatever matches is moved to .trash.
PLUGIN_RE = re.compile(
    r'---\ncreated: "(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z)"\nmodified: "\1"\n'
    r'(?:location: "geo:[^"\n]+"\n(?:location_label: "[^\n]+"\n)?)?'
    r"---\n\n# ([^\n]+)\n\n(?:(.+) )?#index\n*\Z",
    re.S,
)
RING_HEADER = "%%Written by pebble-index, from recording {}. Anything changed here is moved to .trash.%%\n"
IN_NOTE_RE = re.compile(r"^ring_recordings:\s*(\d+)\s*$", re.M)

SETTLE_SECONDS = 90  # capture file must be this old (sync may still be writing it)
GRACE_SECONDS = 600  # how long a capture file may trail its webhook delivery
CLOCK_SLACK = 300  # how far the phone's clock may be off
LATE_DAYS = 7  # how late a recording can arrive and still be matched with its webhook copy
KEEP_DAYS = 60  # how long a day's file is put back after something changes it


def log(msg: str) -> None:
    print(msg, flush=True)


def split_frontmatter(text: str) -> tuple[str, str]:
    """Return (frontmatter, body). Frontmatter is '' when absent."""
    if not text.startswith("---\n"):
        return "", text
    end = text.find("\n---", 4)
    if end == -1:
        return "", text
    fm = text[4:end]
    body = text[end + 4 :]
    if body.startswith("\n"):
        body = body[1:]
    return fm, body


def capture_time(name: str, frontmatter: str) -> datetime:
    if m := CREATED_RE.search(frontmatter):
        return datetime.fromisoformat(m.group(1))
    day, hours, minutes = CAPTURE_RE.match(name).group(1, 2, 3)
    return datetime.fromisoformat(f"{day}T{hours}:{minutes}")


def plugin_note(text: str) -> tuple[datetime, str] | None:
    """Return (creation time, transcript) of a note written by the plugin, else None."""
    m = PLUGIN_RE.match(text)
    if not m:
        return None
    created, first, rest = m.groups()
    return datetime.fromisoformat(created), f"{first}\n\n{rest}" if rest else first


def is_capture(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    if plugin_note(text):
        return True
    fm, _ = split_frontmatter(text[:400])
    return bool(CAPTURE_RE.match(path.name) and TAGS_RE.search(fm))


def read_capture(path: Path) -> tuple[float, str]:
    """Return (creation time, transcript) of a capture file."""
    text = path.read_text(encoding="utf-8")
    if note := plugin_note(text):
        when, transcript = note
    else:
        fm, body = split_frontmatter(text)
        when, transcript = capture_time(path.name, fm), body.strip()
    return when.timestamp(), transcript


def trash_target(trash: Path, name: str) -> Path:
    target = trash / name
    stem, suffix = Path(name).stem, Path(name).suffix
    n = 2
    while target.exists():
        target = trash / f"{stem} (trash {n}){suffix}"
        n += 1
    return target


def day_of(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).date().isoformat()


def same_text(a: str, b: str) -> bool:
    """Equal but for case, punctuation and spacing. No looser: a near match can be another recording."""
    words_a, words_b = (re.findall(r"\w+", text.casefold()) for text in (a, b))
    return words_a == words_b if words_a or words_b else a.strip() == b.strip()


def is_pair(created: float, text: str, delivery: dict) -> bool:
    """Whether a capture file and a webhook delivery are the same recording."""
    earliest, latest = delivery["recorded"] - CLOCK_SLACK, delivery["received"] + GRACE_SECONDS
    return earliest <= created <= latest and same_text(text, delivery["text"])


def made_at(created: float, delivery: dict) -> float:
    """When a recording with both a capture file and a webhook delivery was made.

    `created` is when the app wrote the file, which can be hours later. The webhook has the ring's
    own time, unless its clock was wrong.
    """
    recorded = delivery["recorded"]
    return recorded if created - recorded < LATE_DAYS * 86400 else created


def add_capture(
    days: Days, waiting: list[tuple[str, dict]], name: str, created: float, text: str
) -> tuple[str, str]:
    """Add a capture file's recording, unless it's there already. Return (day, what was done)."""
    key = f"{name}@{created}@{hashlib.sha256(text.encode()).hexdigest()[:16]}"
    used = set()
    # A recording the webhook knows is listed under the day it was made, which can be earlier.
    for day in days.since(day_of(created - LATE_DAYS * 86400)):
        entries = days.load(day)
        for entry in entries:
            used.add(entry.get("delivery", {}).get("key"))
            if entry.get("capture") == key:
                return day, "already added"
            if not entry.get("capture") and is_pair(created, text, entry["delivery"]):
                entry["capture"] = key
                days.save(day, entries)
                return day, "already added from the webhook"
    entry = {"time": created, "text": text, "capture": key}
    for delivery_key, delivery in waiting:
        if delivery_key not in used and is_pair(created, text, delivery):
            entry |= {"time": made_at(created, delivery), "delivery": {"key": delivery_key}}
            break
    day = day_of(entry["time"])
    days.save(day, [*days.load(day), entry])
    return day, "added"


def settle_delivery(days: Days, key: str, delivery: dict, now: float) -> tuple[str, str] | None:
    """Pair a webhook delivery with its capture, or use its text once the capture is overdue.

    Return (day, what was done), or None to keep waiting.
    """
    for day in days.since(day_of(delivery["recorded"] - CLOCK_SLACK)):
        entries = days.load(day)
        for entry in entries:
            if entry.get("delivery", {}).get("key") == key:
                return day, "matches its file" if entry.get("capture") else "already settled"
        for entry in entries:
            if "delivery" not in entry and is_pair(entry["time"], entry["text"], delivery):
                made = made_at(entry["time"], delivery)
                if day_of(made) == day:  # whoever read this day's list must not miss a move
                    entry["time"] = made
                entry["delivery"] = {"key": key}
                days.save(day, entries)
                return day, "matches its file"
    if now - delivery["received"] < GRACE_SECONDS:
        return None
    day = day_of(delivery["recorded"])
    entry = {
        "time": delivery["recorded"],
        "text": delivery["text"],
        "delivery": {"key": key, **delivery},
        "alert": True,
    }
    days.save(day, [*days.load(day), entry])
    return day, "no file arrived, added its text"


def render(entries: list[dict], start: int = 0) -> str:
    """The day's file, without the first `start` recordings."""
    parts = [f"\n**{datetime.fromtimestamp(e['time']):%H:%M}** {e['text']}\n" for e in entries[start:]]
    return RING_HEADER.format(start + 1) + "".join(parts)


def words_only(text: str) -> str:
    """A day's file without its header and times."""
    return re.sub(r"^\*\*\d\d:\d\d\*\* ", "", re.sub(r"\A%%Written by .*%%\n", "", text), flags=re.M)


def count_in_note(vault: Path, day: str) -> int:
    """How many of the day's recordings its daily note says it holds."""
    try:
        frontmatter, _ = split_frontmatter((vault / "Daily notes" / f"{day}.md").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return 0
    return int(m.group(1)) if (m := IN_NOTE_RE.search(frontmatter)) else 0


def write_day(vault: Path, day: str, entries: list[dict]) -> None:
    """Make the day's file match its list. A version something else wrote goes to .trash."""
    path = vault / "Voice notes" / "Ring" / f"Ring {day}.md"
    start = count_in_note(vault, day)
    wanted = render(entries, start) if entries[start:] else ""
    current = path.read_bytes().decode("utf-8", "replace") if path.exists() else ""
    if current == wanted:
        return
    # Its own earlier version has other recordings of the day, or a time the webhook has corrected since.
    ends = range(len(entries) + 1)
    own = {words_only(render(entries[:end], first)) for end in ends for first in range(end + 1)}
    if current.strip() and words_only(current) not in own:
        log(f"restore {path.name}: something else changed it, that version is in .trash")
        move_to_trash(vault, path)
    if not wanted:
        if path.exists():
            log(f"{day}: its recordings are in the daily note, {path.name} is in .trash")
            move_to_trash(vault, path)
        return
    path.parent.mkdir(exist_ok=True)
    atomic_write(path, wanted)


def move_to_trash(vault: Path, path: Path) -> None:
    trash = vault / ".trash"
    trash.mkdir(exist_ok=True)
    os.replace(path, trash_target(trash, path.name))


def send_telegram(text: str) -> bool:
    """Send a message. True when there is nothing to retry: it was sent, or alerts aren't set up."""
    token, chat = (os.environ.get(f"PEBBLE_ALERT_TELEGRAM_{name}") for name in ("TOKEN", "CHAT"))
    if not token or not chat:
        log("alert not sent: PEBBLE_ALERT_TELEGRAM_TOKEN and PEBBLE_ALERT_TELEGRAM_CHAT aren't both set")
        return True
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=json.dumps({"chat_id": chat, "text": text}).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=15):
            return True
    except OSError as e:  # includes URLError and timeouts
        log(f"alert failed ({type(e).__name__}), trying again next run")
        return False


def alert_text(entries: list[dict]) -> str:
    lines = [f"{datetime.fromtimestamp(e['time']):%d/%m/%Y %H:%M}: {e['text'][:500]}" for e in entries[:5]]
    if len(entries) > 5:
        lines.append(f"And {len(entries) - 5} more.")
    return "\n\n".join([
        "No note arrived for these ring recordings, so I saved their text in the vault:",
        *lines,
        "Check sync on the phone. If one was a reminder or a question, the app handled it and nothing is wrong.",
    ])


def send_alerts(days: Days, checked: list[str]) -> bool:
    """Alert once about every recording that needed the webhook. False to try again next run."""
    lists = {day: days.load(day) for day in checked}
    due = [entry for entries in lists.values() for entry in entries if entry.get("alert")]
    if not due:
        return True
    if not send_telegram(alert_text(due)):
        return False
    for day, entries in lists.items():
        if any(entry.get("alert") for entry in entries):
            days.save(day, [{k: v for k, v in entry.items() if k != "alert"} for entry in entries])
    return True


def process(vault: Path, state: Path, *, dry_run: bool = False, now: float | None = None) -> int:
    """Do one run. Return the number of capture files handled."""
    now = time.time() if now is None else now
    days, deliveries = Days(state), Deliveries(state)
    waiting = deliveries.waiting()
    captures: list[Path] = []
    settled: list[str] = []
    changed: set[str] = set()

    for path in sorted((vault / "Voice notes").glob("*.md")):
        if not is_capture(path):
            continue
        age = now - path.stat().st_mtime
        if age < SETTLE_SECONDS:
            log(f"wait {path.name}: {age:.0f}s old, letting it settle")
            continue
        created, text = read_capture(path)
        captures.append(path)
        if dry_run:
            log(f"would add {path.name} to {day_of(created)}: {text[:60]!r}")
        elif text:
            day, done = add_capture(days, waiting, path.name, created, text)
            changed.add(day)
            log(f"{day} {path.name}: {done}")
        else:
            log(f"empty {path.name}: no transcript")

    if dry_run:
        return len(captures)

    for key, delivery in waiting:
        if result := settle_delivery(days, key, delivery, now):
            day, done = result
            changed.add(day)
            settled.append(key)
            log(f"{day} webhook {key[:8]}: {done}")

    listed = {path.stem[5:] for path in (vault / "Voice notes" / "Ring").glob("Ring ????-??-??.md")}
    recent = days.since(day_of(now - KEEP_DAYS * 86400))
    checked = sorted(changed.union(recent, listed.intersection(days.since())))
    for day in checked:
        write_day(vault, day, days.load(day))

    # Only now that everything is in the vault can the originals go.
    for path in captures:
        move_to_trash(vault, path)
    if send_alerts(days, checked):
        for key in settled:
            deliveries.finish(key)
    return len(captures)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--vault", default=os.environ.get("VAULT"), help="vault root (default $VAULT)")
    ap.add_argument("--dry-run", action="store_true", help="log the captures it would add, change nothing")
    args = ap.parse_args(argv)

    if not args.vault:
        log("error: set --vault or $VAULT to your vault root")
        return 2
    vault = Path(os.path.expanduser(args.vault))
    if not (vault / "Voice notes").is_dir():
        log(f"error: {vault / 'Voice notes'} not found")
        return 2
    process(vault, state_dir(), dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
