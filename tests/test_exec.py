"""CLI exec regression tests without a VM, socket or SSH connection."""
import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import vmkit


class ExecTests(unittest.TestCase):
    def cli(self, *args):
        with patch.object(sys, "argv", ["vmkit.py", "exec", *args]), \
                patch.object(sys, "stdout", new_callable=io.StringIO) as out:
            return vmkit._cli(), out.getvalue()

    @patch.object(vmkit, "Console")
    @patch.object(vmkit, "login_alpine")
    @patch.object(vmkit, "Guest")
    def test_named_exec(self, guest, login, console):
        run = guest.return_value.run
        run.return_value.stdout = "  result"
        run.return_value.returncode = 37
        for options, directory, timeout in [((), "logs", 30), (("--time", "7"), "logs", 7),
                                            (("--dir", "tmp", "--timeout", "9"), "tmp", 9)]:
            with self.subTest(options=options):
                console.reset_mock()
                args = ["printf", "a b", "--", "--check", ""]
                self.assertEqual(self.cli("vm1", *options, "--", *args), (37, "  result"))
                console.assert_called_once_with(f"{directory}/vm1.sock")
                login.assert_called_with(console.return_value, 60)
                guest.assert_called_with(None, console.return_value, directory)
                run.assert_called_with(args, timeout=timeout)
                console.return_value.close.assert_called_once_with()

    @patch.object(vmkit, "Console")
    @patch.object(vmkit, "login_alpine")
    def test_named_errors(self, login, console):
        with patch.object(sys, "stderr", io.StringIO()):
            for args in [("../vm", "--", "true"), ("vm", "--"), ("vm", "--timeout", "nan", "--", "true")]:
                with self.assertRaises(SystemExit) as exc:
                    self.cli(*args)
                self.assertEqual(exc.exception.code, 2)
            console.assert_not_called()
            for error, rc in [(vmkit.Timeout("boot"), 124), (OSError("socket"), 125)]:
                console.reset_mock()
                login.side_effect = error
                self.assertEqual(self.cli("vm", "--", "true"), (rc, ""))
                console.return_value.close.assert_called_once_with()

    @patch.object(vmkit, "SshConsole")
    def test_ssh_dispatch(self, ssh):
        ssh.return_value.run.return_value = ("output", 7)
        self.assertEqual(self.cli("--ssh", "host", "status"), (0, "output\n[rc=7]\n"))
        ssh.assert_called_once_with("host", port=22, user="root", keyfile=None,
                                    strict_host_checking=True)
        ssh.return_value.run.assert_called_once_with("status")

    @patch.object(vmkit, "SshConsole")
    def test_ssh_check(self, ssh):
        for rc in (0, 7, 255):
            with self.subTest(rc=rc):
                ssh.return_value.run.return_value = ("output", rc)
                result = self.cli("--ssh", "--check", "--port", "2222", "--user", "tester",
                                  "--key", "key", "--insecure", "host", "uname -r")
                self.assertEqual(result, (rc, f"output\n[rc={rc}]\n"))
                ssh.assert_called_with("host", port=2222, user="tester", keyfile="key",
                                       strict_host_checking=False)
                ssh.return_value.run.assert_called_with("uname -r")

    @patch.object(vmkit, "Console")
    @patch.object(vmkit, "login_alpine")
    @patch.object(vmkit, "run_cmd", return_value=("failed", 42))
    def test_serial(self, run, login, console):
        for args, rc in [(("sock", "false"), 0), (("--check", "sock", "false"), 42),
                         (("sock", "false", "--check"), 42)]:
            with self.subTest(args=args):
                console.reset_mock()
                self.assertEqual(self.cli(*args), (rc, "failed\n[rc=42]\n"))
                console.return_value.close.assert_called_once_with()
                run.assert_called_with(console.return_value, "false", timeout=30)

    @patch.object(vmkit, "Console")
    @patch.object(vmkit, "login_alpine", side_effect=vmkit.Timeout("boot"))
    def test_serial_timeout(self, login, console):
        for args in [(), ("--check",)]:
            console.reset_mock()
            with patch.object(sys, 'stderr', io.StringIO()):
                self.assertEqual(self.cli(*args, 'sock', 'true'), (124, ''))
            console.return_value.close.assert_called_once_with()


    @patch.object(vmkit, '_exec_serial', return_value=('ok', 0))
    def test_dispatch(self, serial):
        for args in [('cmd', '--'), ('--dir',), ('--timeout',)]:
            self.assertEqual(self.cli('a.sock', *args)[0], 0)
            serial.assert_called_with('a.sock', args[0])
        self.assertEqual(self.cli('-s.sock', 'true')[0], 0)
        serial.assert_called_with('-s.sock', 'true')
        serial.reset_mock()
        with patch.object(sys, 'stderr', io.StringIO()):
            for option in ('--tiemout', '--dri', '--check'):
                with self.assertRaises(SystemExit) as exc:
                    self.cli('dev', option, '--', 'true')
                self.assertEqual(exc.exception.code, 2)
            for arg, rc in [('--help', 0), ('-h', 0), ('--dir=tmp', 2), ('--timeout=3', 2)]:
                with self.assertRaises(SystemExit) as exc:
                    self.cli('dev', arg)
                self.assertEqual(exc.exception.code, rc)
        serial.assert_not_called()

    @patch.object(vmkit, 'SshConsole')
    def test_ssh_errors(self, ssh):
        with patch.object(sys, 'stderr', io.StringIO()):
            for error, rc in [(OSError('ssh'), 125), (vmkit.Timeout('ssh'), 124)]:
                ssh.return_value.run.side_effect = error
                self.assertEqual(self.cli('--ssh', 'host', 'true'), (rc, ''))


if __name__ == "__main__":
    unittest.main()
