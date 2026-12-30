"""Replay of 30/12/2026, when a phone and this script both wrote the day's note.

10:28:33  the phone creates the daily note from its template, and a recording's file
10:29:40  the phone saves the note with typed text; the computer can't download it
10:30:10  the script runs on the computer, which has no daily note yet
10:30:14  sync reaches the phone again, and the newest version of each file wins

The script used to create the daily note at 10:30:10, so the typed text was lost.
"""

import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import index_to_daily as m  # noqa: E402

TEMPLATE = "---\nprocessed: false\nprocessed_date: \n---\n![[Voice notes/Ring/Ring 2026-12-30]]\n"
TYPED = TEMPLATE + "\nTyped on the phone.\n"
NOTE = "Daily notes/2026-12-30.md"
RING = "Voice notes/Ring/Ring 2026-12-30.md"
SAID = '---\ncreated: "{0}"\nmodified: "{0}"\n---\n\n# Said to the ring.\n\n#index\n'


def at(clock):
    return datetime.fromisoformat(f"2026-12-30T{clock}").timestamp()


def write(root, name, text, clock):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    os.utime(path, (at(clock), at(clock)))


def sync(a, b):
    """Two-way sync in which the newest version of each file wins, and the other is dropped."""
    for source, target in ((a, b), (b, a)):
        for path in [p for p in source.rglob("*") if p.is_file()]:
            other = target / path.relative_to(source)
            if not other.exists() or other.stat().st_mtime < path.stat().st_mtime:
                other.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, other)


class SyncConflict(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.phone, self.computer = self.root / "phone", self.root / "computer"
        (self.computer / "Daily notes").mkdir(parents=True)
        no_alerts = {"PEBBLE_ALERT_TELEGRAM_TOKEN": "", "PEBBLE_ALERT_TELEGRAM_CHAT": ""}
        self.enterContext(mock.patch.dict(os.environ, no_alerts))
        created = datetime.fromtimestamp(at("10:28:32"), timezone.utc)
        self.said = SAID.format(created.strftime("%Y-%m-%dT%H:%M:%S.000Z"))

    def run_script(self, clock):
        """Run on the computer, giving what it writes the time of the run."""
        before = {p: p.stat().st_mtime_ns for p in self.computer.rglob("*.md")}
        m.process(self.computer, self.root / "state", now=at(clock))
        for path in self.computer.rglob("*.md"):
            if path.parent.name != ".trash" and before.get(path) != path.stat().st_mtime_ns:
                os.utime(path, (at(clock), at(clock)))

    def assert_nothing_lost(self):
        for device in (self.phone, self.computer):
            with self.subTest(device=device.name):
                self.assertEqual((device / NOTE).read_text(), TYPED)
                self.assertIn("Said to the ring.", (device / RING).read_text())

    def test_typed_text_and_recording_both_survive(self):
        write(self.phone, NOTE, TYPED, "10:29:40")
        write(self.phone, "Voice notes/said.md", self.said, "10:28:32")
        # The recording's file gets through, the note doesn't.
        write(self.computer, "Voice notes/said.md", self.said, "10:28:32")
        self.run_script("10:30:10")
        sync(self.phone, self.computer)
        self.assert_nothing_lost()

    def test_phone_saving_an_old_copy_later_loses_nothing(self):
        write(self.phone, NOTE, TEMPLATE, "10:28:33")
        write(self.computer, "Voice notes/said.md", self.said, "10:28:32")
        self.run_script("10:30:10")
        write(self.phone, NOTE, TYPED, "10:31:00")  # without having seen the recording
        sync(self.phone, self.computer)
        self.assert_nothing_lost()

    def test_phone_replacing_the_ring_file_is_undone(self):
        """Tapping the embed before the file has synced makes Obsidian create it, empty."""
        write(self.phone, NOTE, TYPED, "10:29:40")
        write(self.computer, "Voice notes/said.md", self.said, "10:28:32")
        self.run_script("10:30:10")
        write(self.phone, RING, "", "10:30:30")
        sync(self.phone, self.computer)
        self.assertEqual((self.computer / RING).read_text(), "")
        self.run_script("10:31:10")
        sync(self.phone, self.computer)
        self.assert_nothing_lost()


if __name__ == "__main__":
    unittest.main()
