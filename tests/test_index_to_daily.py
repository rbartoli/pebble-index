import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import index_to_daily as m  # noqa: E402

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

    def test_capture_date_prefers_created_then_filename(self):
        self.assertEqual(m.capture_date("2026-09-04 0101.md", "created: 2026-09-03T23:59"), "2026-09-03")
        self.assertEqual(m.capture_date("2026-09-04 0101.md", ""), "2026-09-04")

    def test_appended_formats(self):
        self.assertEqual(m.appended("a\n", "b"), "a\n\nb\n")
        self.assertEqual(m.appended("a", "b"), "a\n\nb\n")
        self.assertEqual(m.appended("a\n\n\n", "b"), "a\n\nb\n")
        self.assertEqual(m.appended(None, "b"), m.DAILY_STUB + "\nb\n")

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
                self.assertEqual(m.plugin_note(text), ("2026-12-02", expected))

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


class Process(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self.tmp.name)
        (self.vault / "Voice notes").mkdir()
        (self.vault / "Daily notes").mkdir()
        self.state = m.State(self.vault / "state.json")
        self.old = time.time() - 3600

    def tearDown(self):
        self.tmp.cleanup()

    def capture(self, name, text=CAPTURE, age=None):
        p = self.vault / "Voice notes" / name
        p.write_text(text)
        t = self.old if age is None else time.time() - age
        os.utime(p, (t, t))
        return p

    def daily(self, day, text, age=3600):
        p = self.vault / "Daily notes" / f"{day}.md"
        p.write_text(text)
        t = time.time() - age
        os.utime(p, (t, t))
        return p

    def test_append_and_trash(self):
        self.capture("2026-09-03 1059.md")
        d = self.daily("2026-09-03", "---\nprocessed: false\n---\nfirst\n")
        n = m.process(self.vault, self.state)
        self.assertEqual(n, 1)
        self.assertEqual(d.read_text(), "---\nprocessed: false\n---\nfirst\n\nBuy milk.\n")
        self.assertFalse((self.vault / "Voice notes" / "2026-09-03 1059.md").exists())
        self.assertTrue((self.vault / ".trash" / "2026-09-03 1059.md").exists())
        self.assertEqual(json.loads((self.vault / "state.json").read_text()), [])

    def test_creates_missing_daily_with_stub(self):
        self.capture("2026-09-03 1059.md")
        m.process(self.vault, self.state)
        self.assertEqual((self.vault / "Daily notes" / "2026-09-03.md").read_text(), m.DAILY_STUB + "\nBuy milk.\n")

    def test_ignores_non_captures_and_unsettled(self):
        self.capture("7 Aug at 21-11.md", "hello")
        self.capture("2026-09-03 1200.md", "---\ncreated: x\n---\nno tag")
        self.capture("2026-09-03 1201.md", age=10)
        self.assertEqual(m.process(self.vault, self.state), 0)
        self.assertEqual(len(list((self.vault / "Voice notes").iterdir())), 3)

    def test_plugin_note_append_and_trash(self):
        self.capture("any name.md", plugin("# Buy milk.\n\n#index\n"))
        d = self.daily("2026-12-02", "first\n")
        self.assertEqual(m.process(self.vault, self.state), 1)
        self.assertEqual(d.read_text(), "first\n\nBuy milk.\n")
        self.assertEqual(list((self.vault / "Voice notes").iterdir()), [])
        self.assertTrue((self.vault / ".trash" / "any name.md").exists())

    def test_plugin_note_with_old_style_filename(self):
        self.capture("2026-12-02 0727.md", plugin("# Buy milk.\n\n#index\n"))
        m.process(self.vault, self.state)
        self.assertEqual((self.vault / "Daily notes" / "2026-12-02.md").read_text(), m.DAILY_STUB + "\nBuy milk.\n")

    def test_plugin_note_goes_to_the_local_day(self):
        self.capture("summer.md", plugin("# Summer\n\n#index\n", "2026-07-14T23:30:00.000Z"))
        self.capture("winter.md", plugin("# Winter\n\n#index\n", "2026-12-01T23:30:00.000Z"))
        m.process(self.vault, self.state)
        self.assertEqual(
            sorted(p.name for p in (self.vault / "Daily notes").iterdir()), ["2026-07-15.md", "2026-12-01.md"]
        )

    def test_unreadable_note_does_not_stop_the_run(self):
        (self.vault / "Voice notes" / "a.md").write_bytes(b"caf\xe9")
        self.capture("b.md", plugin("# Buy milk.\n\n#index\n"))
        self.assertEqual(m.process(self.vault, self.state), 1)
        self.assertTrue((self.vault / "Voice notes" / "a.md").exists())

    def test_waits_while_daily_is_being_edited(self):
        self.capture("2026-09-03 1059.md")
        self.daily("2026-09-03", "x\n", age=5)
        self.assertEqual(m.process(self.vault, self.state), 0)
        self.assertTrue((self.vault / "Voice notes" / "2026-09-03 1059.md").exists())

    def test_same_minute_duplicates_in_order(self):
        self.capture("2026-09-03 2042.md", CAPTURE.replace("Buy milk.", "Mont Jack"))
        self.capture("2026-09-03 2042 (2).md", CAPTURE.replace("Buy milk.", "Munch Jack"))
        m.process(self.vault, self.state)
        self.assertEqual(
            (self.vault / "Daily notes" / "2026-09-03.md").read_text(),
            m.DAILY_STUB + "\nMunch Jack\n\nMont Jack\n",
        )

    def test_already_appended_is_only_trashed(self):
        self.capture("2026-09-03 1059.md")
        self.state.done.add("2026-09-03 1059.md@2026-09-03")
        m.process(self.vault, self.state)
        self.assertFalse((self.vault / "Daily notes" / "2026-09-03.md").exists())
        self.assertTrue((self.vault / ".trash" / "2026-09-03 1059.md").exists())

    def test_dry_run_changes_nothing(self):
        self.capture("2026-09-03 1059.md")
        m.process(self.vault, self.state, dry_run=True)
        self.assertTrue((self.vault / "Voice notes" / "2026-09-03 1059.md").exists())
        self.assertFalse((self.vault / "Daily notes" / "2026-09-03.md").exists())

    def test_trash_collision_suffix(self):
        (self.vault / ".trash").mkdir()
        (self.vault / ".trash" / "2026-09-03 1059.md").write_text("old")
        self.capture("2026-09-03 1059.md")
        m.process(self.vault, self.state)
        self.assertTrue((self.vault / ".trash" / "2026-09-03 1059 (trash 2).md").exists())


class Main(unittest.TestCase):
    def test_vault_is_required(self):
        env = {k: v for k, v in os.environ.items() if k != "VAULT"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(m.main(["--state", "/nonexistent/state.json"]), 2)


if __name__ == "__main__":
    unittest.main()
