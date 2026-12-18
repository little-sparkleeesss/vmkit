"""Offline tests for host locks, holder metadata, and waiting feedback."""
from contextlib import contextmanager
import fcntl
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import vmkit


class FakeTTY:
    def __init__(self, fail=False):
        self.chunks = []
        self.fail = fail

    def write(self, text):
        if self.fail:
            raise BrokenPipeError()
        self.chunks.append(text)
        return len(text)

    def flush(self):
        if self.fail:
            raise OSError('closed')

    def isatty(self):
        return True

    def getvalue(self):
        return ''.join(self.chunks)


class ProgressTests(unittest.TestCase):
    def progress(self, mode, stream, *, delay=0):
        out = io.StringIO()
        with patch.dict(os.environ, {'VMKIT_PROGRESS': mode}), \
                patch.object(vmkit, '_PROGRESS_DELAY', delay), \
                patch.object(sys, 'stderr', stream), \
                patch.object(sys, 'stdout', out):
            notice = vmkit._ProgressNotice()
            notice.waiting('waiting for dev: serial console busy (pid 1234, exec)')
            notice.close()
        return out.getvalue()

    def test_auto_non_tty_is_silent(self):
        stream = io.StringIO()
        self.assertEqual(self.progress('auto', stream), '')
        self.assertEqual(stream.getvalue(), '')

    def test_never_is_silent_even_on_tty(self):
        stream = FakeTTY()
        self.assertEqual(self.progress('never', stream), '')
        self.assertEqual(stream.getvalue(), '')

    def test_always_emits_to_non_tty_without_stdout(self):
        stream = io.StringIO()
        self.assertEqual(self.progress('always', stream), '')
        text = stream.getvalue()
        self.assertIn('waiting for dev: serial console busy (pid 1234, exec), 0s...\n', text)
        self.assertNotIn('\r', text)

    def test_auto_tty_redraws_and_clears(self):
        stream = FakeTTY()
        self.assertEqual(self.progress('auto', stream), '')
        text = stream.getvalue()
        self.assertTrue(text.startswith('\rwaiting for dev: serial console busy'), text)
        self.assertTrue(text.endswith('\r\x1b[K'), text)

    def test_delay_threshold_suppresses_immediate_notice(self):
        stream = FakeTTY()
        with patch.dict(os.environ, {'VMKIT_PROGRESS': 'auto'}), \
                patch.object(sys, 'stderr', stream), patch.object(sys, 'stdout', io.StringIO()):
            notice = vmkit._ProgressNotice()
            notice.waiting('waiting for dev: busy')
            self.assertEqual(stream.getvalue(), '')
            notice.close()

    def test_broken_pipe_is_tolerated(self):
        for mode in ('always', 'auto'):
            with self.subTest(mode=mode):
                stream = FakeTTY(fail=True)
                out = io.StringIO()
                with patch.dict(os.environ, {'VMKIT_PROGRESS': mode}), \
                        patch.object(vmkit, '_PROGRESS_DELAY', 0), \
                        patch.object(sys, 'stderr', stream), patch.object(sys, 'stdout', out):
                    notice = vmkit._ProgressNotice()
                    notice.waiting('waiting for dev: busy')
                    notice.close()
                self.assertEqual(out.getvalue(), '')


class LockTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sock = self.root / 'dev.sock'
        self.serial_lock_path = self.root / 'dev.sock.lock'
        self.qga_lock_path = self.root / 'qga.lock'
        self.oldcwd = os.getcwd()
        self.addCleanup(os.chdir, self.oldcwd)
        os.chdir(self.root)

    @contextmanager
    def hold(self, path, op, instance='dev'):
        fd = vmkit._open_lock_file(str(path))
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        vmkit._write_lock_holder(fd, op, instance)
        try:
            yield fd
        finally:
            vmkit._clear_lock_holder(fd)
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_holder_metadata_and_busy_diagnostic(self):
        with self.hold(self.serial_lock_path, 'exec'):
            data = json.loads(self.serial_lock_path.read_text())
            self.assertEqual(data['pid'], os.getpid())
            self.assertEqual(data['op'], 'exec')
            self.assertIsInstance(data['time'], float)
            with self.assertRaises(vmkit._LockBusy) as raised:
                with vmkit._serial_lock(str(self.sock), instance='dev', op='exec',
                                        blocking=False, hint=vmkit._QGA_BUSY_HINT):
                    pass
            message = str(raised.exception)
            self.assertIn(f'pid {os.getpid()}', message)
            self.assertIn('exec', message)
            self.assertIn('serial console busy', message)
            self.assertIn('qemu-guest-agent', message)
            self.assertIn('install', message)
            self.assertIn('enable', message)
        self.assertEqual(self.serial_lock_path.read_text(), '')

    def test_lock_file_rejects_symlinks_and_hardlinks(self):
        victim = self.root / 'victim'
        victim.write_text('keep')
        link = self.root / 'link.lock'
        link.symlink_to(victim)
        with self.assertRaises(OSError):
            vmkit._open_lock_file(str(link))
        hard = self.root / 'hard.lock'
        os.link(victim, hard)
        with self.assertRaisesRegex(RuntimeError, 'unsafe lock file'):
            vmkit._open_lock_file(str(hard))
        self.assertEqual(victim.read_text(), 'keep')

    def test_lock_wait_tolerates_broken_stderr(self):
        stream = FakeTTY(fail=True)
        fd = vmkit._open_lock_file(str(self.qga_lock_path))
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        vmkit._write_lock_holder(fd, 'cp', 'dev')
        released = threading.Event()

        def release_holder():
            time.sleep(0.15)
            vmkit._clear_lock_holder(fd)
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
            released.set()

        thread = threading.Thread(target=release_holder, daemon=True)
        thread.start()
        acquired = False
        out = io.StringIO()
        with patch.dict(os.environ, {'VMKIT_PROGRESS': 'always'}), \
                patch.object(vmkit, '_PROGRESS_DELAY', 0), \
                patch.object(sys, 'stderr', stream), patch.object(sys, 'stdout', out):
            wfd = vmkit._open_lock_file(str(self.qga_lock_path))
            with vmkit._qga_lock_fd(wfd, instance='dev', op='cp', blocking=True, timeout=2):
                acquired = True
        thread.join(2)
        self.assertTrue(released.is_set())
        self.assertTrue(acquired)
        self.assertEqual(out.getvalue(), '')

    def test_exec_cli_fails_fast_with_holder_and_hint(self):
        with self.hold(self.serial_lock_path, 'cp'), \
                patch.object(vmkit, 'Console') as console, \
                patch.object(vmkit, 'login_alpine') as login, \
                patch.object(sys, 'stderr', io.StringIO()) as err, \
                patch.object(sys, 'stdout', io.StringIO()) as out:
            with patch.object(sys, 'argv', ['vmkit.py', 'exec', 'dev', '--dir', str(self.root),
                                            '--', 'true']):
                start = time.monotonic()
                rc = vmkit._cli()
            elapsed = time.monotonic() - start
        self.assertEqual(rc, 125)
        self.assertLess(elapsed, 0.5)
        message = err.getvalue()
        self.assertIn('serial console busy', message)
        self.assertIn(f'pid {os.getpid()}', message)
        self.assertIn('cp', message)
        self.assertIn('qemu-guest-agent', message)
        self.assertEqual(out.getvalue(), '')
        console.assert_not_called()
        login.assert_not_called()

    def test_reboot_fails_fast_when_serial_busy(self):
        instance = vmkit._Instance('dev', self.root)
        state = self.root / 'dev.vmkit.json'
        state.write_text(json.dumps({
            'name': 'dev', 'directory': str(self.root), 'image': 'alpine', 'pid': 123,
            'uuid': str(vmkit.uuid.uuid4()), 'rebootable': True,
        }))
        with self.hold(self.serial_lock_path, 'exec'), \
                patch.object(vmkit._Instance, 'status', return_value={'status': 'running'}), \
                patch.object(vmkit, 'Console') as console:
            with self.assertRaisesRegex(RuntimeError, r'serial console busy.*qemu-guest-agent'):
                instance.reboot(10)
        console.assert_not_called()

    def test_cp_serial_fallback_waits_with_progress(self):
        os.mkdir('logs')
        src = self.root / 'src'
        src.write_bytes(b'x')
        release = threading.Event()
        holder = {}
        ready = threading.Event()

        def hold_for_a_moment():
            fd = vmkit._open_lock_file(str(self.root / 'logs' / 'vm1.sock.lock'))
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            vmkit._write_lock_holder(fd, 'exec', 'vm1')
            holder['fd'] = fd
            ready.set()
            release.wait(5)
            vmkit._clear_lock_holder(fd)
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

        thread = threading.Thread(target=hold_for_a_moment, daemon=True)
        thread.start()
        self.assertTrue(ready.wait(2))
        try:
            with patch.dict(os.environ, {'VMKIT_PROGRESS': 'always'}), \
                    patch.object(vmkit, '_PROGRESS_DELAY', 0), \
                    patch.object(vmkit, '_TRANSFER_TIMEOUT', 2), \
                    patch.object(vmkit, 'Console') as console, \
                    patch.object(vmkit, 'login_alpine'), \
                    patch.object(vmkit, 'Guest') as guest, \
                    patch.object(sys, 'stdout', io.StringIO()) as out, \
                    patch.object(sys, 'stderr', io.StringIO()) as err:
                console.return_value.close = Mock()
                guest.return_value.put = Mock()

                def release_later():
                    time.sleep(0.2)
                    release.set()

                threading.Thread(target=release_later, daemon=True).start()
                with patch.object(sys, 'argv', ['vmkit.py', 'cp', str(src), 'vm1:/tmp/x']):
                    rc = vmkit._cli()
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue(), '')
            text = err.getvalue()
            self.assertIn('waiting for vm1: serial console busy', text)
            self.assertIn(f'pid {os.getpid()}', text)
            self.assertIn('exec', text)
            self.assertNotIn('\r', text)
            console.assert_called_once_with('logs/vm1.sock')
            guest.return_value.put.assert_called_once_with(str(src), '/tmp/x')
        finally:
            release.set()
            thread.join(2)

    def test_cp_serial_fallback_lock_timeout(self):
        os.mkdir('logs')
        src = self.root / 'src'
        src.write_bytes(b'x')
        with self.hold(self.root / 'logs' / 'vm1.sock.lock', 'exec', 'vm1'), \
                patch.dict(os.environ, {'VMKIT_PROGRESS': 'always'}), \
                patch.object(vmkit, '_PROGRESS_DELAY', 0), \
                patch.object(vmkit, '_TRANSFER_TIMEOUT', 0.15), \
                patch.object(vmkit, 'Console') as console, \
                patch.object(sys, 'stdout', io.StringIO()) as out, \
                patch.object(sys, 'stderr', io.StringIO()) as err:
            with patch.object(sys, 'argv', ['vmkit.py', 'cp', str(src), 'vm1:/tmp/x']):
                rc = vmkit._cli()
        self.assertEqual(rc, 124)
        self.assertIn('waiting for vm1: serial console busy', err.getvalue())
        self.assertIn('timed out', err.getvalue())
        self.assertEqual(out.getvalue(), '')
        console.assert_not_called()

    def test_qga_lock_serializes_and_records_holder(self):
        result = {}
        errors = []

        def waiter():
            try:
                fd = vmkit._open_lock_file(str(self.qga_lock_path))
                with vmkit._qga_lock_fd(fd, instance='dev', op='cp', blocking=True,
                                        timeout=2):
                    result['holder'] = json.loads(self.qga_lock_path.read_text())
                    result['time'] = time.monotonic()
            except BaseException as error:
                errors.append(error)

        with self.hold(self.qga_lock_path, 'cp'), \
                patch.dict(os.environ, {'VMKIT_PROGRESS': 'always'}), \
                patch.object(vmkit, '_PROGRESS_DELAY', 0), \
                patch.object(sys, 'stderr', io.StringIO()) as err, \
                patch.object(sys, 'stdout', io.StringIO()) as out:
            thread = threading.Thread(target=waiter)
            thread.start()
            time.sleep(0.2)
            self.assertIn('waiting for dev: another transfer in progress', err.getvalue())
            self.assertIn(f'pid {os.getpid()}', err.getvalue())
            self.assertIn('cp', err.getvalue())
            result['released'] = time.monotonic()
            # holder context exits here
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertGreaterEqual(result['time'], result['released'])
        self.assertEqual(result['holder']['op'], 'cp')
        self.assertEqual(result['holder']['pid'], os.getpid())
        self.assertEqual(out.getvalue(), '')

    def test_qga_lock_timeout_and_cancellation(self):
        with self.hold(self.qga_lock_path, 'cp'):
            fd = vmkit._open_lock_file(str(self.qga_lock_path))
            with self.assertRaisesRegex(vmkit.Timeout, r'another transfer in progress.*timed out'):
                with vmkit._qga_lock_fd(fd, instance='dev', op='cp', blocking=True, timeout=0.1):
                    pass
            # The failed acquisition closed fd; open another for cancellation.
            fd = vmkit._open_lock_file(str(self.qga_lock_path))
            calls = []

            class Cancelled(Exception):
                pass

            def check():
                calls.append(1)
                if len(calls) >= 2:
                    raise Cancelled('stop')

            with self.assertRaises(Cancelled):
                with vmkit._qga_lock_fd(fd, instance='dev', op='cp', blocking=True,
                                        timeout=5, check=check):
                    pass

    def test_blocked_qga_transfer_waits_for_lock_with_feedback(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from test_qga import FakeQga, decode_agent_script, recv_all
        data_server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(data_server.close)
        data_server.bind(str(self.root / 'transfer.sock'))
        data_server.listen(2)
        data_server.settimeout(5)
        qga_path = self.root / 'qga.sock'
        captured = {}

        def handler(qga, pid, request):
            _, tag = decode_agent_script(request['arguments']['arg'][1])
            conn, _ = data_server.accept()
            conn.sendall(f'{tag}:ready\n'.encode())
            captured['tar'] = recv_all(conn)
            conn.close()
            qga.finish(pid, exitcode=0)

        qga = FakeQga(str(qga_path), exec_handler=handler)
        self.addCleanup(qga.stop)
        src = self.root / 'src'
        src.write_bytes(b'payload')
        machine = Mock(_lab=None, _run_signals=None)
        machine.name = 'dev'
        machine.proc.poll.return_value = None
        guest = vmkit.Guest(machine, Mock(), str(self.root))
        errors = []

        def transfer():
            try:
                guest.put(src, '/tmp/x', timeout=3)
            except BaseException as error:
                errors.append(error)

        with self.hold(self.qga_lock_path, 'cp'), \
                patch.dict(os.environ, {'VMKIT_PROGRESS': 'always'}), \
                patch.object(vmkit, '_PROGRESS_DELAY', 0), \
                patch.object(sys, 'stderr', io.StringIO()) as err, \
                patch.object(sys, 'stdout', io.StringIO()) as out:
            thread = threading.Thread(target=transfer)
            thread.start()
            time.sleep(0.25)
            self.assertIn('waiting for dev: another transfer in progress', err.getvalue())
            self.assertIn(f'pid {os.getpid()}', err.getvalue())
            self.assertIn('cp', err.getvalue())
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertIn(b'payload', captured['tar'])
        self.assertEqual(out.getvalue(), '')
        self.assertEqual(guest._agent_supported, True)

    def test_cancellation_during_blocking_wait_clears_tty_line(self):
        stream = FakeTTY()
        calls = []

        class Cancelled(Exception):
            pass

        def check():
            calls.append(1)
            if len(calls) >= 2:
                raise Cancelled('stop')

        fd = vmkit._open_lock_file(str(self.qga_lock_path))
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        vmkit._write_lock_holder(fd, 'cp', 'dev')
        try:
            out = io.StringIO()
            with patch.dict(os.environ, {'VMKIT_PROGRESS': 'auto'}), \
                    patch.object(vmkit, '_PROGRESS_DELAY', 0), \
                    patch.object(sys, 'stderr', stream), patch.object(sys, 'stdout', out):
                wfd = vmkit._open_lock_file(str(self.qga_lock_path))
                with self.assertRaises(Cancelled):
                    with vmkit._qga_lock_fd(wfd, instance='dev', op='cp', blocking=True,
                                            timeout=5, check=check):
                        pass
            self.assertIn('\rwaiting for dev:', stream.getvalue())
            self.assertTrue(stream.getvalue().endswith('\r\x1b[K'))
            self.assertEqual(out.getvalue(), '')
        finally:
            vmkit._clear_lock_holder(fd)
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


if __name__ == '__main__':
    unittest.main()
