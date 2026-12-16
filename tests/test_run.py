"""Disposable VM tests using mocked QEMU, overlay creation and serial I/O."""
import base64
import io
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import vmkit


class RunTests(unittest.TestCase):
    def mock(self, name, **kwargs):
        ctx = patch(name, **kwargs)
        self.addCleanup(ctx.stop)
        return ctx.start()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).absolute()
        self.mock("vmkit.tempfile.tempdir", new=str(self.root))
        self.spec = dict(disk="base.raw", format="raw", transport="serial", cpus=2, memory=512)
        self.mock("vmkit.load_image", return_value=self.spec)
        self.overlay = self.mock("vmkit.create_overlay", side_effect=lambda base, path, **kw: Path(path).touch())
        self.proc = Mock()
        self.proc.poll.return_value = None
        self.popen = self.mock("vmkit.subprocess.Popen", return_value=self.proc)
        self.login = self.mock("vmkit._build_login")
        self.send = self.mock("vmkit.Console.sendline")
        self.read = self.mock("vmkit.Console.read_until", side_effect=self.reply)
        self.rc = 0
        self.out = self.mock("sys.stdout", new=io.StringIO())
        self.err = self.mock("sys.stderr", new=io.StringIO())

    def reply(self, end, timeout):
        line = self.send.call_args.args[0]
        token = end.split(b":")[0]
        return (b"SHELL> " + line.encode() + b"\r\n" + token + b":begin\r\n  out\r\ntext"
                + token + b":end:" + str(self.rc).encode() + b"\r\n")

    def cli(self, *args):
        with patch.object(sys, "argv", ["vmkit.py", "run", "demo", "--timeout", "7", "--", *args]):
            return vmkit._cli()

    def test_success(self):
        args = ["printf", "%s", "' \" $", "", "a\nb", "--help"]
        self.assertEqual(self.cli(*args), 0)
        self.assertEqual(self.out.getvalue(), "  out\ntext")
        self.assertEqual(self.err.getvalue(), "")
        self.assertEqual(self.read.call_args.kwargs["timeout"], 7)
        line = self.send.call_args.args[0]
        encoded = re.search(r"printf %s (\S+)", line).group(1)
        self.assertEqual(base64.b64decode(encoded).decode(), shlex.join(args) + ".")
        cmd = self.popen.call_args.args[0]
        self.assertEqual(cmd[cmd.index("-nic") + 1], "none")
        self.assertNotIn("-daemonize", cmd)
        self.proc.wait.assert_called_once()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_nonzero(self):
        self.rc = 127
        self.assertEqual(self.cli("false"), 127)
        self.assertEqual(self.out.getvalue(), "  out\ntext")
        self.assertIn("command failed", self.err.getvalue())
        self.assertLogsOnly()

    def assertLogsOnly(self):
        directory, = self.root.iterdir()
        self.assertEqual({f.name for f in directory.iterdir()}, {"qemu.log", "serial.log"})
        self.assertIn(str(directory), self.err.getvalue())

    def test_timeout(self):
        self.read.side_effect = vmkit.Timeout("test timeout")
        self.assertEqual(self.cli("sleep", "100"), 124)
        self.proc.terminate.assert_called_once()
        self.assertLogsOnly()

    def test_early_exit(self):
        self.login.side_effect = RuntimeError("QEMU exited early")
        self.assertEqual(self.cli("true"), 125)
        self.assertIn("login failed", self.err.getvalue())
        self.proc.wait.assert_called_once()
        self.assertLogsOnly()

    def test_failed_cleanup_keeps_disk(self):
        self.proc.wait.side_effect = subprocess.TimeoutExpired("qemu", 5)
        self.assertEqual(self.cli("true"), 125)
        self.proc.kill.assert_called_once()
        self.assertTrue(list(self.root.glob("*/disk.qcow2")))
        self.assertIn("cleanup", self.err.getvalue())

    def test_ssh_refused(self):
        self.spec["transport"] = "ssh"
        self.assertEqual(self.cli("true"), 125)
        self.popen.assert_not_called()
        self.overlay.assert_not_called()

    def test_python_check(self):
        self.rc = 41
        with self.assertRaises(subprocess.CalledProcessError) as raised:
            with vmkit.vm("demo") as guest:
                guest.run("exit 41", check=True)
        self.assertEqual(raised.exception.returncode, 41)
        self.assertLogsOnly()


class FramingTests(unittest.TestCase):
    def test_split_exit_code(self):
        con = vmkit.Console("unused")
        machine = Mock()
        machine.proc.poll.return_value = None
        guest = vmkit.Guest(machine, con, "unused")
        chunks = iter([b"echo\nt:begin\r\nline\r\nt:end:1", b"27\r", b"\nSHELL> "])
        with patch.object(con, "sendline"), patch.object(vmkit.uuid, "uuid4", return_value=Mock(hex="t")), \
                patch.object(con, "_drain", side_effect=lambda _: con.buf.extend(next(chunks))):
            result = guest.run("exit 127")
        self.assertEqual((result.stdout, result.returncode), ("line\n", 127))
        self.assertEqual(con.buf, b"SHELL> ")


if __name__ == "__main__":
    unittest.main()
