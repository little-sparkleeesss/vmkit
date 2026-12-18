"""CLI exec regression tests without a VM, socket or SSH connection."""
from contextlib import nullcontext
import io
import os
import subprocess
import sys
import tempfile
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

    def no_lock(self):
        ctx = patch.object(vmkit, "_serial_lock", side_effect=lambda *a, **kw: nullcontext())
        self.addCleanup(ctx.stop)
        ctx.start()

    @patch.object(vmkit, "Console")
    @patch.object(vmkit, "login_alpine")
    @patch.object(vmkit, "Guest")
    def test_named_exec(self, guest, login, console):
        self.no_lock()
        run = guest.return_value.run
        run.return_value.stdout = "  result"
        run.return_value.returncode = 37
        for options, directory, timeout in [((), "logs", 30), (("--timeout", "7"), "logs", 7),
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
        self.no_lock()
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
        run = ssh.return_value.run
        run.return_value = subprocess.CompletedProcess([], 7, 'output', '')
        self.assertEqual(self.cli('--ssh', 'host', '--', 'status'), (7, 'output'))
        ssh.assert_called_once_with('host', port=22, user='root', keyfile=None,
                                    strict_host_checking=True)
        run.assert_called_once_with(['status'], timeout=30)
        for rc in (0, 7, 255):
            run.return_value = subprocess.CompletedProcess([], rc, 'output\n\n', '')
            result = self.cli('--ssh', '--port', '2222', '--user', 'tester', '--timeout', '9',
                              '--key', 'key', '--insecure', 'host', '--', 'printf', 'a b', '', '$x')
            self.assertEqual(result, (rc, 'output\n\n'))
            ssh.assert_called_with('host', port=2222, user='tester', keyfile='key',
                                   strict_host_checking=False)
            run.assert_called_with(['printf', 'a b', '', '$x'], timeout=9)

    def test_ssh_argv(self):
        ssh = vmkit.SshConsole('host')
        with patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
            ssh.run(['printf', 'a b', '', '$x'])
            self.assertEqual(run.call_args.args[0][-1], "printf 'a b' '' '$x'")
            for timeout in (0, -1, float('nan')):
                with self.assertRaises(ValueError):
                    ssh.run('true', timeout=timeout)
            run.assert_called_once()

    def test_ssh_text_and_diagnostics(self):
        cmd = [sys.executable, '-c', 'import os; os.write(1, bytes([255])); '
               'os.write(2, b"ssh error\\n"); raise SystemExit(255)']
        with patch.object(vmkit.SshConsole, '_ssh', return_value=cmd), \
                patch.object(sys, 'stderr', io.StringIO()) as err:
            ssh = vmkit.SshConsole('host')
            result = ssh.run(['true'])
            self.assertEqual((result.args, result.stdout, result.returncode), (['true'], '\ufffd', 255))
            self.assertEqual(result.stderr, 'ssh error\n')
            with self.assertRaises(subprocess.CalledProcessError) as error:
                ssh.run('true', check=True)
            self.assertEqual(error.exception.stderr, 'ssh error\n')
            self.assertEqual(err.getvalue(), '')
            self.assertEqual(self.cli('--ssh', 'host', '--', 'true'), (255, '\ufffd'))
            self.assertEqual(err.getvalue(), 'ssh error\n')

    @patch.object(vmkit, 'SshConsole')
    def test_stdout_encoding_error(self, ssh):
        ssh.return_value.run.return_value = subprocess.CompletedProcess([], 37, '\ufffd', '')
        with patch.object(sys, 'stdout', io.TextIOWrapper(io.BytesIO(), encoding='ascii')), \
                patch.object(sys, 'stderr', io.StringIO()) as err, \
                patch.object(sys, 'argv', ['vmkit', 'exec', '--ssh', 'host', '--', 'true']):
            self.assertEqual(vmkit._cli(), 125)
            self.assertIn('stdout (rc=37)', err.getvalue())

    def test_broken_pipes(self):
        for stream, target, rc in [('stdout', 'ok', 37), ('stderr', 'vm', 124), ('stderr', 'bad', 125)]:
            args = [target, '--', 'true']
            code = """import sys, vmkit
from unittest.mock import patch
with patch.object(vmkit, '_attached_guest') as attach:
    attach.side_effect = {'vm': vmkit.Timeout('boot'), 'bad': OSError('socket')}.get(sys.argv[2])
    result = attach.return_value.__enter__.return_value.run.return_value
    result.stdout, result.returncode = 'ok', 37
    sys.exit(vmkit._cli())
"""
            reader, writer = os.pipe()
            os.close(reader)
            with os.fdopen(writer, 'wb') as pipe:
                result = subprocess.run([sys.executable, '-c', code, 'exec', *args],
                                        cwd=Path(vmkit.__file__).parent, **{stream: pipe})
            self.assertEqual(result.returncode, rc, args)

    @patch.object(vmkit, "Console")
    @patch.object(vmkit, "login_alpine")
    @patch.object(vmkit, 'Guest')
    def test_socket(self, guest, login, console):
        self.no_lock()
        run = guest.return_value.run
        run.return_value = subprocess.CompletedProcess([], 42, 'failed')
        self.assertEqual(self.cli('--socket', './-s.sock', '--', 'false'), (42, 'failed'))
        console.assert_called_once_with('./-s.sock')
        run.assert_called_once_with(['false'], timeout=30)
        console.return_value.close.assert_called_once_with()

    @patch.object(vmkit, "Console")
    @patch.object(vmkit, "login_alpine")
    @patch.object(vmkit, "Guest")
    def test_socket_allows_symlinked_directory(self, guest, login, console):
        self.no_lock()
        guest.return_value.run.return_value = subprocess.CompletedProcess([], 0, 'ok')
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real"
            real.mkdir()
            link = Path(tmp) / "link"
            link.symlink_to(real)
            sock = str(link / "vm.sock")
            self.assertEqual(self.cli('--socket', sock, '--', 'true'), (0, 'ok'))
            console.assert_called_once_with(sock)
        guest.assert_called_once_with(None, console.return_value, str(link))

    @patch.object(vmkit, "Console")
    @patch.object(vmkit, "login_alpine")
    def test_named_exec_rejects_symlinked_directory(self, login, console):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real"
            real.mkdir()
            link = Path(tmp) / "link"
            link.symlink_to(real)
            with patch.object(sys, "stderr", io.StringIO()) as err:
                self.assertEqual(self.cli('vm1', '--dir', str(link), '--', 'true'), (125, ''))
            self.assertIn('symlink', err.getvalue())
            console.assert_not_called()
            login.assert_not_called()

    @patch.object(vmkit, "Console")
    @patch.object(vmkit, "login_alpine")
    def test_overlong_serial_command_rejected_before_connect(self, login, console):
        with patch.object(sys, "stderr", io.StringIO()) as err, self.assertRaises(SystemExit) as exc:
            self.cli('--socket', 'sock', '--', 'a' * 3000)
        self.assertEqual(exc.exception.code, 2)
        self.assertIn('serial line limit', err.getvalue())
        console.assert_not_called()
        login.assert_not_called()

    @patch.object(vmkit, 'Console')
    @patch.object(vmkit, 'SshConsole')
    def test_reject_before_connect(self, ssh, console):
        with patch.object(sys, 'stderr', io.StringIO()):
            for args in [('a.sock', 'true'), ('--ssh', 'host', 'uname -r'),
                         ('--socket', '--ssh', 'host', '--', 'true'),
                         ('--socket', 'sock', '--dir', 'tmp', '--', 'true'),
                         ('dev', '--port', '22', '--', 'true'), ('dev', 'ignored', '--', 'true'),
                         ('dev', '--time', '9', '--', 'true'), ('dev', '--check', '--', 'true')]:
                with self.subTest(args=args), self.assertRaises(SystemExit) as exc:
                    self.cli(*args)
                self.assertEqual(exc.exception.code, 2)
        console.assert_not_called()
        ssh.assert_not_called()

    @patch.object(vmkit, 'SshConsole')
    def test_ssh_errors(self, ssh):
        with patch.object(sys, 'stderr', io.StringIO()):
            for error, rc in [(OSError('ssh'), 125), (vmkit.Timeout('ssh'), 124)]:
                ssh.return_value.run.side_effect = error
                self.assertEqual(self.cli('--ssh', 'host', '--', 'true'), (rc, ''))


class SshConsoleTests(unittest.TestCase):
    def test_run_decodes_utf8_under_ascii_locale(self):
        child = (
            "import os, sys, vmkit\n"
            "cmd = [sys.executable, '-c', 'import sys; sys.stdout.buffer.write(b\"\\\\xc3\\\\xa9\\\\n\")']\n"
            "vmkit.SshConsole._ssh = lambda self, script: cmd\n"
            "out = vmkit.SshConsole('host').run('true').stdout\n"
            "print(out.encode('utf-8').hex())\n"
        )
        env = dict(os.environ, LC_ALL='C', PYTHONUTF8='0', PYTHONCOERCECLOCALE='0',
                   PYTHONPATH=str(Path(vmkit.__file__).parent))
        result = subprocess.run([sys.executable, '-c', child], capture_output=True,
                                text=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'c3a90a')

    def test_timeout_validation(self):
        for bad in (0, -1, float('nan'), float('inf'), float('-inf'), True, '1', None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                vmkit.SshConsole('host', timeout=bad)
        ssh = vmkit.SshConsole('host')
        for timeout in (0, -1, float('nan'), float('inf'), True, '1'):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                ssh.run('true', timeout=timeout)
            for method in (ssh.connect, ssh.wait_drop):
                with self.subTest(method=method.__name__, timeout=timeout), self.assertRaises(ValueError):
                    method(timeout=timeout)

    def test_connect_uses_remaining_budget(self):
        ssh = vmkit.SshConsole('host')
        probes = []

        def fake_run(command, timeout=None, check=False):
            probes.append(timeout)
            raise vmkit.Timeout('probe')

        ssh.run = fake_run
        with patch('vmkit.time.monotonic', side_effect=[0.0, 0.4, 0.4, 1.0]), \
                patch('vmkit.time.sleep') as sleep:
            with self.assertRaises(vmkit.Timeout):
                ssh.connect(timeout=1)
        self.assertEqual(probes, [0.6])
        sleep.assert_called_once_with(0.6)

    def test_wait_drop_probe_timeout_does_not_exhaust_budget(self):
        ssh = vmkit.SshConsole('host')
        probes = []

        def fake_run(command, timeout=None, check=False):
            probes.append(timeout)
            raise vmkit.Timeout('probe')

        ssh.run = fake_run
        with patch('vmkit.time.monotonic', side_effect=[0.0, 0.5, 1.0]), patch('vmkit.time.sleep'):
            with self.assertRaises(vmkit.Timeout):
                ssh.wait_drop(timeout=1)
        self.assertEqual(probes, [0.5])

    def test_wait_drop_probe_timeout_with_budget_left_means_dropped(self):
        ssh = vmkit.SshConsole('host')

        def fake_run(command, timeout=None, check=False):
            raise vmkit.Timeout('probe')

        ssh.run = fake_run
        with patch('vmkit.time.monotonic', side_effect=[0.0, 0.5, 0.6]), patch('vmkit.time.sleep'):
            ssh.wait_drop(timeout=1)

    def test_reboot_verify_raises_called_process_error_with_output(self):
        ssh = vmkit.SshConsole('host')
        calls = []

        def fake_run(command, timeout=None, check=False):
            calls.append((command, timeout, check))
            if command == 'verify':
                result = subprocess.CompletedProcess(['ssh'], 3, 'inactive\n', 'err\n')
                if check:
                    result.check_returncode()
                return result
            return subprocess.CompletedProcess([], 0, '', '')

        with patch.object(ssh, 'wait_drop'), patch.object(ssh, 'connect'), \
                patch.object(ssh, 'run', side_effect=fake_run):
            with self.assertRaises(subprocess.CalledProcessError) as raised:
                ssh.reboot_and_wait(verify='verify', verify_timeout=9)
        error = raised.exception
        self.assertEqual((error.returncode, error.stdout, error.stderr), (3, 'inactive\n', 'err\n'))
        self.assertEqual(calls[-1], ('verify', 9, True))

    def test_cli_ssh_invalid_timeout_exits_2(self):
        for scmd in ('wait', 'wait-drop'):
            for timeout in ('nan', 'inf', '0', '-1'):
                with self.subTest(scmd=scmd, timeout=timeout):
                    with patch.object(sys, 'argv', ['vmkit.py', 'ssh', scmd, '--timeout', timeout]), \
                            patch.object(sys, 'stderr', io.StringIO()), \
                            patch.object(vmkit, 'SshConsole') as console, \
                            self.assertRaises(SystemExit) as exc:
                        vmkit._cli()
                    self.assertEqual(exc.exception.code, 2)
                    console.assert_not_called()


if __name__ == "__main__":
    unittest.main()
