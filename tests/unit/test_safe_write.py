"""Directory traversal flags and safe-write regression proofs."""

import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

SOURCE = Path(__file__).resolve().parents[2] / "plugins" / "orcexe" / "src"
sys.path.insert(0, str(SOURCE))
from orcexe.adapters import base


class DirectoryFlagsTests(unittest.TestCase):
    def test_darwin_uses_available_search_flag(self):
        with mock.patch.object(base.sys, "platform", "darwin"), \
                mock.patch.object(base.os, "O_SEARCH", 0x20000000, create=True):
            self.assertEqual(base._dir_open_flags(),
                             0x20000000 | os.O_DIRECTORY | os.O_NOFOLLOW)

    def test_darwin_uses_fallback_without_search_attribute(self):
        flags = SimpleNamespace(O_RDONLY=os.O_RDONLY, O_DIRECTORY=os.O_DIRECTORY,
                                O_NOFOLLOW=os.O_NOFOLLOW)
        with mock.patch.object(base.sys, "platform", "darwin"), \
                mock.patch.object(base, "os", flags):
            self.assertEqual(base._dir_open_flags(),
                             0x40100000 | os.O_DIRECTORY | os.O_NOFOLLOW)

    def test_other_platforms_keep_readonly_flags(self):
        for platform in ("linux", "freebsd", "win32"):
            for search_available in (True, False):
                flags = SimpleNamespace(O_RDONLY=os.O_RDONLY, O_DIRECTORY=os.O_DIRECTORY,
                                        O_NOFOLLOW=os.O_NOFOLLOW)
                if search_available:
                    flags.O_SEARCH = 0x20000000
                with self.subTest(platform=platform, search_available=search_available), \
                        mock.patch.object(base.sys, "platform", platform), \
                        mock.patch.object(base, "os", flags):
                    self.assertEqual(base._dir_open_flags(),
                                     os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


class SafeWriteTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name).resolve()

    def test_every_directory_open_uses_host_flags_and_parents_are_private(self):
        path = self.directory / "first" / "second" / "output.txt"
        real_open = os.open
        directory_opens = []

        def record_open(name, flags, *args, **kwargs):
            if flags & os.O_DIRECTORY:
                directory_opens.append((name, flags))
            return real_open(name, flags, *args, **kwargs)

        with mock.patch.object(base.os, "open", side_effect=record_open), \
                mock.patch.object(base.os, "mkdir", wraps=os.mkdir) as mkdir:
            base.safe_write_text(path, "written")

        self.assertEqual(directory_opens,
                         [(part, base._dir_open_flags())
                          for part in (path.anchor,) + path.parts[1:-1]])
        self.assertTrue(mkdir.call_args_list)
        for call in mkdir.call_args_list:
            self.assertEqual(call.kwargs["mode"], 0o700)
        for parent in (path.parent.parent, path.parent):
            self.assertEqual(stat.S_IMODE(parent.stat().st_mode), 0o700)
        self.assertEqual(path.read_text(), "written")

    def assert_link_refused(self, suffix):
        target = self.directory / "target"
        target.mkdir()
        link = self.directory / "link"
        link.symlink_to(target, target_is_directory=True)
        old_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        with self.assertRaises(OSError) as old_error:
            fd = os.open(link, old_flags)
            os.close(fd)
        with self.assertRaises(OSError) as error:
            base.safe_write_text(link / suffix, "must not be written")
        self.assertIs(type(error.exception), type(old_error.exception))
        self.assertEqual(list(target.iterdir()), [])

    def test_link_at_ancestor_is_refused(self):
        self.assert_link_refused(Path("child") / "output.txt")

    def test_link_at_final_parent_is_refused(self):
        self.assert_link_refused(Path("output.txt"))

    def test_bytes_and_text_replace_existing_content_and_preserve_modes(self):
        path = self.directory / "output"
        base.safe_write_bytes(path, b"first\x00", mode=0o640)
        self.assertEqual(path.read_bytes(), b"first\x00")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
        base.safe_write_text(path, "İkinci")
        self.assertEqual(path.read_bytes(), "İkinci".encode("utf-8"))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(list(self.directory.iterdir()), [path])

    def test_json_append_and_attempt_reservation(self):
        path = self.directory / "nested" / "output.json"
        value = {"z": "İ", "a": 1}
        base.safe_write_json(path, value)
        self.assertEqual(path.read_text(),
                         json.dumps(value, ensure_ascii=False, indent=2,
                                    sort_keys=True) + "\n")
        events = path.parent / "events.jsonl"
        base.safe_write_bytes(events, b"")
        base.safe_append_jsonl(events, value)
        base.safe_append_jsonl(events, {"next": 2})
        self.assertEqual(events.read_text(),
                         json.dumps(value, ensure_ascii=True, sort_keys=True) + "\n" +
                         '{"next": 2}\n')
        attempt = self.directory / "attempt" / "nested"
        base.reserve_attempt(attempt)
        marker = attempt / ".attempt"
        self.assertEqual(marker.read_bytes(), b"")
        self.assertEqual(stat.S_IMODE(marker.stat().st_mode), 0o600)
        with self.assertRaises(FileExistsError):
            base.reserve_attempt(attempt)


if __name__ == "__main__":
    unittest.main()
