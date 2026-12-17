"""Local stdlib tests for Console EOF handling and non-blocking AF_UNIX connect.

No VM, QEMU or network access is required; only socketpair/Unix sockets.
"""
import errno
import os
from pathlib import Path
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import vmkit


class ConsoleIOTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "serial.sock")

    def pair(self):
        con = vmkit.Console("unused")
        con.s, peer = socket.socketpair()
        self.addCleanup(con.close)
        self.addCleanup(peer.close)
        return con, peer

    def listening(self):
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(server.close)
        server.bind(self.path)
        self.addCleanup(lambda: os.path.exists(self.path) and os.unlink(self.path))
        server.listen(0)
        return server

    def fill_backlog(self, server):
        fillers = []
        for _ in range(64):
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.setblocking(False)
            try:
                s.connect(self.path)
            except BlockingIOError:
                s.close()
                break
            fillers.append(s)
        else:
            self.fail("could not fill AF_UNIX listen backlog")
        for s in fillers:
            self.addCleanup(s.close)
        return fillers

    # ---- #5: serial EOF is distinct from an idle timeout ----

    def test_read_until_consumes_last_data_before_eof(self):
        con, peer = self.pair()
        peer.sendall(b"ready\r\n")
        peer.shutdown(socket.SHUT_WR)
        self.assertEqual(con.read_until(rb"ready\r\n", timeout=1), b"ready\r\n")
        self.assertTrue(con._eof)
        self.assertEqual(con.buf, b"")

    def test_read_until_eof_after_partial_data_reports_disconnect(self):
        con, peer = self.pair()
        peer.sendall(b"partial-data")
        peer.shutdown(socket.SHUT_WR)
        calls = []
        original = con._drain

        def counting_drain(timeout, **kw):
            calls.append(timeout)
            return original(timeout, **kw)

        start = time.monotonic()
        with patch.object(con, "_drain", side_effect=counting_drain):
            with self.assertRaises(ConnectionError) as raised:
                con.read_until(rb"never-arrives", timeout=5)
        self.assertLess(time.monotonic() - start, 0.5)
        self.assertLessEqual(len(calls), 1)
        self.assertIn(b"partial-data", bytes(con.buf))
        self.assertIn("closed", str(raised.exception))

    def test_console_run_consumes_marker_before_eof(self):
        con, peer = self.pair()

        def reply(line):
            marker = re.search(r"\b[0-9a-f]{32}\b", line)[0]
            peer.sendall(f"echo {line}\r\n{marker}:begin\r\nresult-line\r\n{marker}:end:7\r\n".encode())
            peer.shutdown(socket.SHUT_WR)

        con.sendline = reply
        result = con.run("false", timeout=1)
        self.assertEqual((result.stdout, result.returncode), ("result-line\n", 7))
        self.assertTrue(con._eof)

    def test_console_run_eof_without_marker_reports_disconnect(self):
        con, peer = self.pair()

        def reply(line):
            peer.sendall(b"echo ...\r\npartial")
            peer.shutdown(socket.SHUT_WR)

        con.sendline = reply
        start = time.monotonic()
        with self.assertRaises(ConnectionError) as raised:
            con.run("sleep 100", timeout=5)
        self.assertLess(time.monotonic() - start, 0.5)
        self.assertIn("closed", str(raised.exception))

    def test_drain_eof_remains_compatible_with_transfer_loop(self):
        con, peer = self.pair()
        peer.sendall(b"chunk")
        peer.shutdown(socket.SHUT_WR)
        self.assertEqual(con._drain(1, first_chunk=True), b"chunk")
        self.assertEqual(con.buf, b"chunk")
        self.assertEqual(con._drain(1, first_chunk=True), b"")
        self.assertTrue(con._eof)
        self.assertEqual(con._drain(1, first_chunk=True), b"")

    # ---- #9: non-blocking AF_UNIX connect with deadline and cancellation ----

    def test_connect_success_is_nonblocking(self):
        server = self.listening()
        con = vmkit.Console(self.path)
        self.addCleanup(con.close)
        con.connect(timeout=1)
        self.assertFalse(con.s.getblocking())
        self.assertFalse(con._eof)
        conn, _ = server.accept()
        self.addCleanup(conn.close)
        conn.sendall(b"hello")
        self.assertEqual(con._drain(1, first_chunk=True), b"hello")

    def test_connect_missing_socket_preserves_file_not_found(self):
        con = vmkit.Console(self.path)
        self.addCleanup(con.close)
        start = time.monotonic()
        with self.assertRaises(FileNotFoundError):
            con.connect(timeout=0.05)
        self.assertLess(time.monotonic() - start, 0.5)

    def test_connect_refused_preserves_connection_refused(self):
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(server.close)
        server.bind(self.path)
        self.addCleanup(lambda: os.path.exists(self.path) and os.unlink(self.path))
        con = vmkit.Console(self.path)
        self.addCleanup(con.close)
        start = time.monotonic()
        with self.assertRaises(ConnectionRefusedError):
            con.connect(timeout=0.05)
        self.assertLess(time.monotonic() - start, 0.5)

    def test_connect_full_backlog_honors_deadline(self):
        server = self.listening()
        self.fill_backlog(server)
        con = vmkit.Console(self.path)
        self.addCleanup(con.close)
        start = time.monotonic()
        with self.assertRaises(vmkit.Timeout):
            con.connect(timeout=0.05)
        self.assertLess(time.monotonic() - start, 0.5)

    def test_connect_full_backlog_retries_until_success(self):
        server = self.listening()
        self.fill_backlog(server)

        def accept_queued():
            time.sleep(0.1)
            conn, _ = server.accept()
            conn.close()

        worker = threading.Thread(target=accept_queued, daemon=True)
        worker.start()
        con = vmkit.Console(self.path)
        self.addCleanup(con.close)
        con.connect(timeout=2)
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertFalse(con.s.getblocking())

    def test_connect_cancellation_during_wait(self):
        server = self.listening()
        self.fill_backlog(server)
        con = vmkit.Console(self.path)
        self.addCleanup(con.close)

        class Cancelled(Exception):
            pass

        calls = []

        def cancel():
            calls.append(1)
            if len(calls) >= 2:
                raise Cancelled("stop")

        con._startup_check = cancel
        start = time.monotonic()
        with self.assertRaises(Cancelled):
            con.connect(timeout=5)
        self.assertLess(time.monotonic() - start, 0.5)
        self.assertEqual(len(calls), 2)

    def test_connect_cancellation_before_socket_creation(self):
        class Cancelled(Exception):
            pass

        con = vmkit.Console(self.path)
        con._startup_check = lambda: (_ for _ in ()).throw(Cancelled("stop"))
        with patch("vmkit.socket.socket") as sock:
            with self.assertRaises(Cancelled):
                con.connect(timeout=1)
            sock.assert_not_called()

    def test_connect_retries_old_errors_then_succeeds(self):
        first, second = Mock(), Mock()
        first.connect.side_effect = FileNotFoundError()
        con = vmkit.Console(self.path)
        self.addCleanup(con.close)
        with patch('vmkit.socket.socket', side_effect=[first, second]), patch('vmkit.time.sleep'):
            con.connect(timeout=1)
        first.close.assert_called_once()
        self.assertIs(con.s, second)
        second.setblocking.assert_called_once_with(False)

    def test_connect_non_retryable_error_closes_socket_immediately(self):
        with patch('vmkit.socket.socket') as sock, patch('vmkit.time.sleep') as sleep:
            sock.return_value.connect.side_effect = PermissionError()
            with self.assertRaises(PermissionError):
                vmkit.Console(self.path).connect(timeout=5)
            sock.return_value.close.assert_called_once()
            sleep.assert_not_called()

    def test_pending_connect_checks_socket_error(self):
        with patch('vmkit.socket.socket') as sock, patch('vmkit.select.select') as select:
            s = sock.return_value
            s.connect.side_effect = BlockingIOError(errno.EINPROGRESS, 'pending')
            select.return_value = ([], [s], [])
            s.getsockopt.return_value = errno.EACCES
            with self.assertRaises(PermissionError):
                vmkit.Console(self.path).connect(timeout=1)
            s.close.assert_called_once()

    # ---- command preparation, timeout cleanup and input validation ----

    def test_console_run_timeout_clears_buffer_and_keeps_tail_diagnostic(self):
        con, peer = self.pair()

        def flood(line):
            peer.sendall(b"echo ...\r\n" + b"x" * 70000)

        con.sendline = flood
        with self.assertRaises(vmkit.Timeout) as raised:
            con.run("sleep 100", timeout=0.05)
        self.assertEqual(con.buf, b"")
        self.assertIn("tail=", str(raised.exception))
        self.assertIn("xxxx", str(raised.exception))

    def test_read_until_timeout_still_preserves_buffer(self):
        con, peer = self.pair()
        peer.sendall(b"partial")
        with self.assertRaises(vmkit.Timeout):
            con.read_until(rb"never-arrives", timeout=0.05)
        self.assertEqual(bytes(con.buf), b"partial")

    def test_console_run_serial_line_limit_boundary(self):
        line, _, _ = vmkit._prepare_serial_command("a" * 2942, 1)
        self.assertLess(len(line), 4096)
        for command in ("a" * 2943, ["a" * 2943]):
            with self.subTest(command=type(command)), self.assertRaisesRegex(ValueError, "serial line limit"):
                vmkit._prepare_serial_command(command, 1)
        con, _ = self.pair()
        sent = []
        con.sendline = sent.append
        with self.assertRaisesRegex(ValueError, "serial line limit"):
            con.run("a" * 2943, timeout=1)
        self.assertEqual(sent, [])

    def test_shell_command_input_validation(self):
        con, _ = self.pair()
        sent = []
        con.sendline = sent.append
        for command in ({"echo": "hello"}, {"echo"}, b"id", set(), [], (), [1], ("true", None), ""):
            with self.subTest(command=command), self.assertRaises(ValueError):
                con.run(command, timeout=1)
        for timeout in (None, True, 0, -1, float("nan"), float("inf"), "1"):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                con.run("true", timeout=timeout)
        self.assertEqual(sent, [])
        self.assertEqual(vmkit._shell_command(["printf", "a b", "", "$x"], 1),
                         "printf 'a b' '' '$x'")


if __name__ == "__main__":
    unittest.main()
