import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import index_to_daily as m  # noqa: E402
from ring_state import Deliveries  # noqa: E402

CAPTURE = "---\ncreated: 2026-09-03T10:59\ntags: [index]\n---\n\nBuy milk.\n"


def setUpModule():
    """Plugin notes go to the local day, so fix the time zone."""
    unittest.addModuleCleanup(time.tzset)  # runs last, once TZ is restored
    unittest.enterModuleContext(mock.patch.dict(os.environ, {"TZ": "Europe/London"}))
    time.tzset()


def plugin(body, created="2026-12-02T07:27:57.426Z", extra=""):
    """A note as the plugin's newNoteContent writes it; `body` is what follows the frontmatter."""
    return f'---\ncreated: "{created}"\nmodified: "{created}"\n{extra}---\n\n{body}'


class Helpers(unittest.TestCase):
    def test_split_frontmatter(self):
        fm, body = m.split_frontmatter(CAPTURE)
        self.assertIn("tags: [index]", fm)
        self.assertEqual(body, "\nBuy milk.\n")
        self.assertEqual(m.split_frontmatter("plain"), ("", "plain"))

    def test_capture_time_prefers_created_then_filename(self):
        for frontmatter, expected in [("created: 2026-09-03T23:59", "2026-09-03T23:59"), ("", "2026-09-04T01:01")]:
            with self.subTest(frontmatter=frontmatter):
                self.assertEqual(
                    m.capture_time("2026-09-04 0101 (2).md", frontmatter), datetime.fromisoformat(expected)
                )

    def test_same_text(self):
        self.assertTrue(m.same_text("Buy milk, eggs.", "buy  milk\n\neggs"))
        self.assertFalse(m.same_text("Call Anna at 5", "Call Anna at 6"))
        self.assertFalse(m.same_text("?", "!"))

    def test_plugin_note_text(self):
        location = 'location: "geo:51.5,-0.12"\nlocation_label: "A \\"quoted\\" \\\\ place"\n'
        for text, expected in [
            (plugin("# Buy milk.\n\n#index\n"), "Buy milk."),
            (plugin("# One\n\ntwo\n\n  - three #index\n", extra=location), "One\n\ntwo\n\n  - three"),
            (plugin("# One\n\ntwo #index\n", extra='location: "geo:1e-7,0"\n'), "One\n\ntwo"),
            # "#" and "#index" that were said stay
            (plugin("# # The project is #index\n\n#index\n"), "# The project is #index"),
            (plugin("# Said tags\n\n#index and #index #index\n"), "Said tags\n\n#index and #index"),
        ]:
            with self.subTest(expected=expected):
                when = datetime(2026, 12, 2, 7, 27, 57, 426000, timezone.utc)
                self.assertEqual(m.plugin_note(text), (when, expected))

    def test_plugin_note_rejects_everything_else(self):
        good = plugin("# Buy milk.\n\n#index\n")
        for text in [
            plugin("# Buy milk.\n"),  # the plugin's default: no tag
            plugin("# Buy milk.\n\n#indexing\n"),
            plugin("# Buy milk.\n\nand eggs#index\n"),
            plugin("# Buy milk.\n\n#index\n\nwritten later\n"),
            plugin("Buy milk.\n\n#index\n"),
            good.replace("modified: \"2026", "modified: \"2027"),  # edited since
            good.replace("---\n\n#", "aliases: []\n---\n\n#"),
            good.replace('"', ""),
            "# Buy milk.\n\n#index\n",
            CAPTURE,
        ]:
            with self.subTest(text=text):
                self.assertIsNone(m.plugin_note(text))


def at(text):
    """Seconds since the epoch of a local time."""
    return datetime.fromisoformat(text).timestamp()


NOW = at("2026-12-30T10:45")
NO_ALERTS = {"PEBBLE_ALERT_TELEGRAM_TOKEN": "", "PEBBLE_ALERT_TELEGRAM_CHAT": ""}
ALERTS = {"PEBBLE_ALERT_TELEGRAM_TOKEN": "t0ken", "PEBBLE_ALERT_TELEGRAM_CHAT": "42"}


class VaultCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.vault = Path(tmp.name) / "vault"
        self.state = Path(tmp.name) / "state"
        (self.vault / "Voice notes").mkdir(parents=True)
        (self.vault / "Daily notes").mkdir()
        self.enterContext(mock.patch.dict(os.environ, NO_ALERTS))

    def capture(self, name, text=CAPTURE, age=3600, now=NOW):
        path = self.vault / "Voice notes" / name
        path.write_text(text)
        os.utime(path, (now - age, now - age))
        return path

    def deliver(self, delivery_id, text, recorded="2026-12-30T10:28", received="2026-12-30T10:29"):
        return Deliveries(self.state).add(delivery_id, at(recorded), text, now=at(received))

    def run_at(self, time="2026-12-30T10:45", **kwargs):
        return m.process(self.vault, self.state, now=at(time), **kwargs)

    def ring_path(self, day):
        return self.vault / "Voice notes" / "Ring" / f"Ring {day}.md"

    def ring(self, day="2026-12-30", start=1):
        """The day's file without its header."""
        header, _, text = self.ring_path(day).read_text().partition("\n")
        self.assertEqual(header + "\n", m.RING_HEADER.format(start))
        return text

    def trash(self):
        folder = self.vault / ".trash"
        return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


class Captures(VaultCase):
    def test_goes_to_the_days_file_and_the_trash(self):
        self.capture("2026-09-03 1059.md")
        self.assertEqual(self.run_at(), 1)
        self.assertEqual(self.ring("2026-09-03"), "\n**10:59** Buy milk.\n")
        self.assertEqual(self.trash(), ["2026-09-03 1059.md"])
        self.assertEqual([p.name for p in (self.vault / "Voice notes").iterdir()], ["Ring"])

    def test_never_touches_the_daily_note(self):
        note = self.vault / "Daily notes" / "2026-12-02.md"
        note.write_text("typed\n")
        self.capture("a.md", plugin("# Buy milk.\n\n#index\n"))
        self.capture("b.md", plugin("# Tomorrow\n\n#index\n", "2026-12-03T07:00:00.000Z"))
        self.run_at()
        self.assertEqual(note.read_text(), "typed\n")
        self.assertEqual(list((self.vault / "Daily notes").iterdir()), [note])

    def test_ignores_non_captures_and_unsettled(self):
        self.capture("7 Aug at 21-11.md", "hello")
        self.capture("2026-09-03 1200.md", "---\ncreated: x\n---\nno tag")
        self.capture("2026-09-03 1201.md", age=10)
        self.assertEqual(self.run_at(), 0)
        self.assertEqual(len(list((self.vault / "Voice notes").iterdir())), 3)

    def test_plugin_note_goes_to_the_local_day_and_time(self):
        self.capture("summer.md", plugin("# Summer\n\n#index\n", "2026-07-14T23:30:00.000Z"))
        self.capture("winter.md", plugin("# Winter\n\n#index\n", "2026-12-01T23:30:00.000Z"))
        self.run_at()
        self.assertEqual(self.ring("2026-07-15"), "\n**00:30** Summer\n")
        self.assertEqual(self.ring("2026-12-01"), "\n**23:30** Winter\n")

    def test_unreadable_note_does_not_stop_the_run(self):
        (self.vault / "Voice notes" / "a.md").write_bytes(b"caf\xe9")
        self.capture("b.md", plugin("# Buy milk.\n\n#index\n"))
        self.assertEqual(self.run_at(), 1)
        self.assertTrue((self.vault / "Voice notes" / "a.md").exists())

    def test_later_recordings_are_added_at_the_end(self):
        self.capture("b.md", plugin("# Second\n\n#index\n", "2026-12-30T10:05:00.000Z"))
        self.run_at()
        self.capture("a.md", plugin("# First, synced late\n\n#index\n", "2026-12-30T10:00:00.000Z"))
        self.run_at()
        self.assertEqual(self.ring(), "\n**10:05** Second\n\n**10:00** First, synced late\n")
        self.assertEqual(self.trash(), ["a.md", "b.md"])  # its own earlier version isn't kept

    def test_same_name_again_is_a_new_recording(self):
        for text in ("Mont Jack", "Munch Jack"):
            self.capture("2026-09-03 2042.md", CAPTURE.replace("Buy milk.", text))
            self.run_at()
        self.assertEqual(self.ring("2026-09-03"), "\n**10:59** Mont Jack\n\n**10:59** Munch Jack\n")
        self.assertEqual(self.trash(), ["2026-09-03 2042 (trash 2).md", "2026-09-03 2042.md"])

    def test_empty_capture_is_only_trashed(self):
        self.capture("2026-09-03 1059.md", CAPTURE.replace("Buy milk.", ""))
        self.run_at()
        self.assertFalse(self.ring_path("2026-09-03").exists())
        self.assertEqual(self.trash(), ["2026-09-03 1059.md"])

    def test_stopping_before_the_vault_is_written_loses_and_repeats_nothing(self):
        path = self.capture("2026-09-03 1059.md")
        with mock.patch.object(m, "write_day", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.run_at()
        self.assertTrue(path.exists())
        self.run_at()
        self.assertEqual(self.ring("2026-09-03"), "\n**10:59** Buy milk.\n")
        self.assertFalse(path.exists())

    def test_dry_run_changes_nothing(self):
        path = self.capture("2026-09-03 1059.md")
        self.deliver("d1", "Lost")
        self.assertEqual(self.run_at(dry_run=True), 1)
        self.assertTrue(path.exists())
        self.assertFalse((self.vault / "Voice notes" / "Ring").exists())
        self.assertFalse((self.state / "days").exists())


class Restore(VaultCase):
    def setUp(self):
        super().setUp()
        self.capture("a.md", plugin("# Buy milk.\n\n#index\n", "2026-12-30T10:00:00.000Z"))
        self.run_at()
        self.path = self.ring_path("2026-12-30")

    def test_emptied_or_deleted_file_comes_back(self):
        for damage in (lambda: self.path.write_text(""), self.path.unlink):
            damage()
            self.run_at()
            self.assertEqual(self.ring(), "\n**10:00** Buy milk.\n")
        self.assertEqual(self.trash(), ["a.md"])

    def test_edited_version_is_kept_in_the_trash(self):
        self.path.write_text("my own words")
        self.run_at()
        self.assertEqual(self.ring(), "\n**10:00** Buy milk.\n")
        self.assertEqual((self.vault / ".trash" / "Ring 2026-12-30.md").read_text(), "my own words")

    def test_unchanged_file_is_not_written_again(self):
        with mock.patch.object(m, "atomic_write") as write:
            self.run_at()
        write.assert_not_called()

    def test_old_days_are_left_alone(self):
        self.path.unlink()
        self.run_at("2027-03-08T10:45")
        self.assertFalse(self.path.exists())


class InTheNote(VaultCase):
    """Something copied recordings into the daily note and counted them there."""

    def say(self, text, clock):
        self.capture(f"{text}.md", plugin(f"# {text}\n\n#index\n", f"2026-12-30T{clock}:00.000Z"))
        self.run_at()

    def note(self, count=None, day="2026-12-30"):
        line = "" if count is None else f"ring_recordings: {count}\n"
        (self.vault / "Daily notes" / f"{day}.md").write_text(f"---\nprocessed: true\n{line}---\ntyped\n")
        self.run_at()

    def setUp(self):
        super().setUp()
        self.say("One", "10:00")
        self.say("Two", "10:05")

    def test_file_goes_when_the_note_has_them_all(self):
        self.note(2)
        self.assertFalse(self.ring_path("2026-12-30").exists())
        self.assertIn("Ring 2026-12-30.md", self.trash())
        before = self.trash()
        self.run_at()
        self.assertFalse(self.ring_path("2026-12-30").exists())
        self.assertEqual(self.trash(), before)

    def test_a_late_recording_is_listed_alone_with_its_number(self):
        self.note(2)
        self.say("Late", "09:00")
        self.assertEqual(self.ring(start=3), "\n**09:00** Late\n")
        self.note(3)
        self.assertFalse(self.ring_path("2026-12-30").exists())

    def test_more_late_recordings_join_the_same_file(self):
        self.note(2)
        before = self.trash()
        self.say("Late", "09:00")
        self.say("Later", "08:00")
        self.assertEqual(self.ring(start=3), "\n**09:00** Late\n\n**08:00** Later\n")
        self.assertEqual(self.trash(), sorted([*before, "Late.md", "Later.md"]))

    def test_some_in_the_note_leave_the_rest(self):
        self.note(1)
        self.assertEqual(self.ring(start=2), "\n**10:05** Two\n")
        self.assertEqual(self.trash(), ["One.md", "Two.md"])

    def test_they_come_back_if_the_note_loses_them(self):
        self.note(2)
        self.note()
        self.assertEqual(self.ring(), "\n**10:00** One\n\n**10:05** Two\n")

    def test_they_come_back_weeks_later_too(self):
        self.note(2)
        (self.vault / "Daily notes" / "2026-12-30.md").write_text("an older version\n")
        self.run_at("2027-01-20T10:00")
        self.assertEqual(self.ring(), "\n**10:00** One\n\n**10:05** Two\n")

    def test_a_day_is_finished_months_later(self):
        (self.vault / "Daily notes" / "2026-12-30.md").write_text("---\nring_recordings: 2\n---\n")
        self.run_at("2027-04-20T10:00")
        self.assertFalse(self.ring_path("2026-12-30").exists())

    def test_the_words_in_the_body_are_not_the_count(self):
        (self.vault / "Daily notes" / "2026-12-30.md").write_text("---\na: 1\n---\nring_recordings: 2\n")
        self.run_at()
        self.assertEqual(self.ring(), "\n**10:00** One\n\n**10:05** Two\n")

    def test_the_first_header_format_is_recognised(self):
        path = self.ring_path("2026-12-30")
        old = "%%Written by pebble-index. Anything changed here is moved to .trash.%%\n"
        path.write_text(old + self.ring())
        self.run_at()
        self.assertEqual(self.ring(), "\n**10:00** One\n\n**10:05** Two\n")
        self.assertEqual(self.trash(), ["One.md", "Two.md"])


class WebhookCase(VaultCase):
    NOTE = plugin("# Buy milk.\n\n#index\n", "2026-12-30T10:28:32.510Z")

    def setUp(self):
        super().setUp()
        self.sent = []
        self.enterContext(mock.patch.object(m, "send_telegram", side_effect=self.send))
        self.telegram_up = True

    def send(self, text):
        if self.telegram_up:
            self.sent.append(text)
        return self.telegram_up

    def waiting(self):
        return len(Deliveries(self.state).waiting())


class Webhook(WebhookCase):
    def test_both_routes_make_one_recording_and_no_alert(self):
        for first in ("file", "webhook"):
            with self.subTest(first=first):
                self.setUp()
                for route in ("file", "webhook") if first == "file" else ("webhook", "file"):
                    if route == "file":
                        self.capture("a.md", self.NOTE)
                    else:
                        self.deliver("d1", "buy milk")
                    self.run_at("2026-12-30T10:32")
                self.run_at("2026-12-30T11:00")
                self.assertEqual(self.ring(), "\n**10:28** Buy milk.\n")
                self.assertEqual((self.sent, self.waiting()), ([], 0))

    def test_missing_file_is_replaced_by_the_webhook_with_one_alert(self):
        self.deliver("d1", "Buy milk.")
        self.run_at("2026-12-30T10:38")
        self.assertFalse(self.ring_path("2026-12-30").exists())
        for _ in range(2):
            self.run_at("2026-12-30T10:39")
        self.assertEqual(self.ring(), "\n**10:28** Buy milk.\n")
        self.assertEqual(len(self.sent), 1)
        self.assertIn("30/12/2026 10:28: Buy milk.", self.sent[0])
        self.assertEqual(self.waiting(), 0)

    def test_file_arriving_after_that_adds_nothing(self):
        self.deliver("d1", "Buy milk.")
        self.run_at()
        self.capture("a.md", self.NOTE)
        self.run_at("2026-12-30T18:00")
        self.assertEqual(self.ring(), "\n**10:28** Buy milk.\n")
        self.assertEqual(self.trash(), ["a.md"])

    def test_one_file_answers_for_one_delivery(self):
        self.capture("a.md", self.NOTE)
        self.deliver("d1", "Buy milk.")
        self.deliver("d2", "Buy milk.", recorded="2026-12-30T10:29", received="2026-12-30T10:30")
        self.run_at()
        self.assertEqual(self.ring(), "\n**10:28** Buy milk.\n\n**10:29** Buy milk.\n")
        self.assertEqual(len(self.sent), 1)

    def test_yesterdays_same_words_are_another_recording(self):
        self.capture("a.md", plugin("# Good morning.\n\n#index\n", "2026-12-29T08:00:00.000Z"))
        self.deliver("d1", "Good morning.", recorded="2026-12-30T08:00", received="2026-12-30T08:01")
        self.run_at()
        self.assertEqual(self.ring(), "\n**08:00** Good morning.\n")
        self.assertEqual(len(self.sent), 1)

    def test_lost_yesterday_does_not_swallow_the_same_words_today(self):
        self.deliver("d1", "Good morning.", recorded="2026-12-29T08:00", received="2026-12-29T08:01")
        self.run_at("2026-12-29T09:00")
        self.capture("a.md", plugin("# Good morning.\n\n#index\n", "2026-12-30T08:00:00.000Z"))
        self.run_at()
        self.assertEqual(self.ring(), "\n**08:00** Good morning.\n")

    def test_question_answered_in_the_app_is_kept(self):
        """30/12/2026: three recordings, and the app answered the first itself, so it saved no note."""
        self.deliver("d1", "How tall is Ben Nevis?", recorded="2026-12-30T09:10", received="2026-12-30T09:11")
        self.deliver("d2", "Buy milk.")
        self.capture("a.md", self.NOTE)
        self.deliver("d3", "Call Anna.", recorded="2026-12-30T10:35", received="2026-12-30T10:35")
        self.capture("b.md", plugin("# Call Anna.\n\n#index\n", "2026-12-30T10:35:20.000Z"))
        for _ in range(2):
            self.run_at("2026-12-30T10:50")
        self.assertEqual(
            sorted(self.ring().strip().split("\n\n")),
            ["**09:10** How tall is Ben Nevis?", "**10:28** Buy milk.", "**10:35** Call Anna."],
        )
        self.assertEqual((len(self.sent), self.waiting()), (1, 0))
        self.assertIn("30/12/2026 09:10: How tall is Ben Nevis?", self.sent[0])
        self.assertNotIn("Buy milk.", self.sent[0])

    def test_alert_is_retried_until_it_is_sent(self):
        self.telegram_up = False
        self.deliver("d1", "Buy milk.")
        self.run_at()
        self.assertEqual(self.ring(), "\n**10:28** Buy milk.\n")
        self.telegram_up = True
        self.run_at()
        self.run_at()
        self.assertEqual((len(self.sent), self.waiting()), (1, 0))

    def test_recording_delivered_weeks_late_is_still_written_and_alerted(self):
        self.deliver("d1", "Buy milk.", recorded="2026-12-01T10:00", received="2026-12-30T10:00")
        self.run_at()
        self.assertEqual(self.ring("2026-12-01"), "\n**10:00** Buy milk.\n")
        self.assertEqual(len(self.sent), 1)

    def test_a_retried_delivery_is_stored_once(self):
        self.assertTrue(self.deliver("d1", "Buy milk."))
        self.assertFalse(self.deliver("d1", "Buy milk."))
        self.run_at()
        self.assertFalse(self.deliver("d1", "Buy milk."))
        self.assertEqual(self.waiting(), 0)


class LateArrival(WebhookCase):
    """The app wrote the note at 10:28, long after the recording was made."""

    def late(self, recorded, file_first=False):
        if file_first:
            self.capture("a.md", self.NOTE)
            self.run_at("2026-12-30T10:31")
        self.deliver("d1", "Buy milk.", recorded=recorded, received="2026-12-30T10:28")
        if not file_first:
            self.capture("a.md", self.NOTE)
        for _ in range(2):
            self.run_at("2026-12-30T11:00")
        self.assertEqual((self.sent, self.waiting(), self.trash()), ([], 0, ["a.md"]))

    def test_shows_when_it_was_made(self):
        self.late("2026-12-30T08:00")
        self.assertEqual(self.ring(), "\n**08:00** Buy milk.\n")

    def test_goes_to_the_day_it_was_made(self):
        self.late("2026-12-29T23:50")
        self.assertEqual(self.ring("2026-12-29"), "\n**23:50** Buy milk.\n")
        self.assertFalse(self.ring_path("2026-12-30").exists())

    def test_time_is_corrected_when_the_webhook_comes_second(self):
        self.late("2026-12-30T08:00", file_first=True)
        self.assertEqual(self.ring(), "\n**08:00** Buy milk.\n")

    def test_never_moves_to_another_day_once_listed(self):
        self.late("2026-12-29T23:50", file_first=True)
        self.assertEqual(self.ring(), "\n**10:28** Buy milk.\n")
        self.assertFalse(self.ring_path("2026-12-29").exists())

    def test_a_ring_with_a_wrong_clock_is_not_believed(self):
        for file_first in (False, True):
            with self.subTest(file_first=file_first):
                self.setUp()
                self.late("1970-01-02T00:00", file_first)
                self.assertEqual(self.ring(), "\n**10:28** Buy milk.\n")

    def test_stopping_half_way_does_not_repeat_it(self):
        self.deliver("d1", "Buy milk.", recorded="2026-12-24T08:00", received="2026-12-30T10:28")
        self.capture("a.md", self.NOTE)
        with mock.patch.object(m, "write_day", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.run_at()
        self.run_at("2026-12-30T11:00")
        self.assertEqual(self.ring("2026-12-24"), "\n**08:00** Buy milk.\n")
        self.assertFalse(self.ring_path("2026-12-30").exists())
        self.assertEqual((self.sent, self.waiting()), ([], 0))

    def test_one_delivery_dates_one_file(self):
        self.telegram_up = False  # keeps d1 waiting after its text was used
        self.deliver("d1", "Buy milk.", recorded="2026-12-30T08:00", received="2026-12-30T10:20")
        self.run_at("2026-12-30T10:31")
        self.capture("a.md", self.NOTE)
        self.run_at("2026-12-30T10:32")
        self.capture("b.md", self.NOTE.replace("10:28", "10:29"))
        self.run_at("2026-12-30T10:33")
        self.assertEqual(self.ring(), "\n**08:00** Buy milk.\n\n**10:29** Buy milk.\n")


class Telegram(unittest.TestCase):
    def test_sends_to_the_chat(self):
        with mock.patch.dict(os.environ, ALERTS), mock.patch("urllib.request.urlopen") as urlopen:
            self.assertTrue(m.send_telegram("hello"))
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.telegram.org/bott0ken/sendMessage")
        self.assertEqual(json.loads(request.data), {"chat_id": "42", "text": "hello"})

    def test_failure_is_retried_and_does_not_log_the_token(self):
        error = urllib.error.URLError("no route to https://api.telegram.org/bott0ken")
        with mock.patch.dict(os.environ, ALERTS), mock.patch("urllib.request.urlopen", side_effect=error):
            with mock.patch.object(m, "log") as log:
                self.assertFalse(m.send_telegram("hello"))
        self.assertNotIn("t0ken", str(log.call_args_list))

    def test_without_settings_there_is_nothing_to_retry(self):
        with mock.patch.dict(os.environ, NO_ALERTS), mock.patch("urllib.request.urlopen") as urlopen:
            self.assertTrue(m.send_telegram("hello"))
        urlopen.assert_not_called()


class Main(unittest.TestCase):
    def test_vault_is_required(self):
        env = {k: v for k, v in os.environ.items() if k != "VAULT"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(m.main([]), 2)


if __name__ == "__main__":
    unittest.main()
