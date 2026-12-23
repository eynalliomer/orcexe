"""CLI startup removes working-directory search entries from POSIX PATH."""

from contextlib import redirect_stdout
import io
import os
import posixpath
import unittest
from unittest import mock

from orcexe import cli


class CliPathTests(unittest.TestCase):
    def invoke_main(self, expected_path):
        parser_init = cli.argparse.ArgumentParser.__init__

        def initialize_parser(parser, *args, **kwargs):
            # PATH must already be safe before even argument parsing starts.
            self.assertEqual(os.environ.get("PATH"), expected_path)
            parser_init(parser, *args, **kwargs)

        with mock.patch.object(cli.argparse.ArgumentParser, "__init__", initialize_parser), \
                redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as raised:
            cli.main(["--help"])
        self.assertEqual(raised.exception.code, 0)
        self.assertEqual(os.environ.get("PATH"), expected_path)

    def invoke_posix_main(self, expected_path):
        # Exercise POSIX behavior on every host without skipping security checks.
        with mock.patch.object(os, "name", "posix"), \
                mock.patch.object(os, "path", posixpath), \
                mock.patch.object(os, "pathsep", ":"):
            self.invoke_main(expected_path)

    def test_leading_empty_entry_is_removed(self):
        with mock.patch.dict(os.environ, {"PATH": ":/usr/bin"}):
            self.invoke_posix_main("/usr/bin")

    def test_relative_and_empty_entries_are_removed_preserving_order(self):
        entries = [".", "/usr/local/bin", "bin", "", "/usr/bin", "../tools",
                   "/usr/local/bin", "~/bin", ""]
        with mock.patch.dict(os.environ, {"PATH": ":".join(entries)}):
            self.invoke_posix_main("/usr/local/bin:/usr/bin:/usr/local/bin")

    def test_all_invalid_entries_fall_back_to_defpath(self):
        for path in ("", ":", ".:bin:../tools", ":.:bin:"):
            with self.subTest(path=path), mock.patch.dict(os.environ, {"PATH": path}):
                self.invoke_posix_main(os.defpath)

    def test_missing_path_stays_unset(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("PATH", None)
            self.invoke_main(None)
            self.assertNotIn("PATH", os.environ)

    def test_windows_path_is_unchanged(self):
        for path in ("", ";.;relative;C:\\Windows\\System32", ":/usr/bin"):
            with self.subTest(path=path), mock.patch.dict(os.environ, {"PATH": path}), \
                    mock.patch.object(os, "name", "nt"):
                self.invoke_main(path)
