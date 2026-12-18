"""Mock CLI routing for cp and run --cp without touching a VM or socket."""
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import vmkit


class CopyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(self.tmp.cleanup)
        self.oldcwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, self.oldcwd)
        os.mkdir("logs")
        os.makedirs("runs/logs")
        self.console = self.mock("Console")
        self.login = self.mock("login_alpine")
        self.guest = self.mock("Guest").return_value
        self.run_cli = self.mock("_run_cli")
        self.run_cli.return_value = 0

    def mock(self, name):
        ctx = patch.object(vmkit, name)
        self.addCleanup(ctx.stop)
        return ctx.start()

    def cli(self, *args):
        with patch.object(sys, "argv", ["vmkit.py", *args]), patch.object(sys, "stderr", io.StringIO()):
            return vmkit._cli()

    def assert_session(self, directory):
        self.console.assert_called_once_with(os.path.join(directory, "vm1.sock"))
        con = self.console.return_value
        con.connect.assert_called_once()
        self.login.assert_called_once()
        self.assertIs(self.login.call_args.args[0], con)
        con.close.assert_called_once_with()

    def test_upload(self):
        self.assertEqual(self.cli("cp", "my file", "vm1:/tmp/my file"), 0)
        self.assert_session("logs")
        self.guest.put.assert_called_once_with("my file", "/tmp/my file")
        self.guest.get.assert_not_called()

    def test_download(self):
        self.assertEqual(self.cli("cp", "--dir", "runs/logs", "vm1:/tmp/result", "out"), 0)
        self.assert_session("runs/logs")
        self.guest.get.assert_called_once_with("/tmp/result", "out")
        self.guest.put.assert_not_called()

    def test_local_trailing_slash_allowed(self):
        self.assertEqual(self.cli("cp", "some dir/", "vm1:/tmp/dir"), 0)
        self.guest.put.assert_called_once_with("some dir/", "/tmp/dir")
        self.guest.reset_mock()
        self.assertEqual(self.cli("cp", "vm1:/tmp/dir", "out/"), 0)
        self.guest.get.assert_called_once_with("/tmp/dir", "out/")

    def test_close_on_error(self):
        self.guest.put.side_effect = RuntimeError("transfer failed")
        self.assertNotEqual(self.cli("cp", "local", "vm1:/tmp/x"), 0)
        self.assert_session("logs")

    def test_run_pairs(self):
        self.assertEqual(self.cli("run", "alpine", "--cp", "local", "alpine:/x",
                                  "--cp", "alpine:/y", "out", "--", "true"), 0)
        self.run_cli.assert_called_once_with("alpine", ["true"], 30, [("local", "/x")],
                                             [("/y", "out")], False)
        self.console.assert_not_called()

    def test_invalid_pairs(self):
        for src, dst in [("local", "out"), ("alpine:/x", "other:/y"),
                         ("local", "alpine:relative"), ("alpine:relative", "out"),
                         ("local", "alpine:/tmp/"), ("alpine:/tmp/", "out"),
                         ("local", "../vm1:/x"), ("../vm1:/x", "out")]:
            for args in [("cp", src, dst), ("run", "alpine", "--cp", src, dst, "--", "true")]:
                with self.subTest(args=args):
                    with self.assertRaises(SystemExit) as exc:
                        self.cli(*args)
                    self.assertEqual(exc.exception.code, 2)
        self.console.assert_not_called()
        self.run_cli.assert_not_called()

    def test_run_mismatched_name(self):
        for src, dst in [("local", "other:/x"), ("other:/y", "out")]:
            with self.subTest(src=src, dst=dst):
                with self.assertRaises(SystemExit) as exc:
                    self.cli("run", "alpine", "--cp", src, dst, "--", "true")
                self.assertEqual(exc.exception.code, 2)
        self.run_cli.assert_not_called()


if __name__ == "__main__":
    unittest.main()
