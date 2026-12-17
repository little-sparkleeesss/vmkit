"""Exercise both control and data streams without starting a VM."""
import hashlib
from pathlib import Path
import re
import socket
import sys
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import vmkit


class TransferTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dest = self.root / 'result'
        server = socket.socket(socket.AF_UNIX)
        self.addCleanup(server.close)
        server.bind(str(self.root / 'transfer.sock'))
        server.listen(1)
        server.settimeout(1)
        con = vmkit.Console('unused')
        con.s, self.peer = socket.socketpair()
        self.addCleanup(con.close)
        self.addCleanup(self.peer.close)
        machine = Mock(_lab=None, _run_signals=None)
        machine.proc.poll.return_value = None
        self.guest = vmkit.Guest(machine, con, str(self.root))

        def respond(command):
            token = re.search(r' ([a-f0-9]{32}) \$\?$', command)[1]
            port, _ = server.accept()
            self.addCleanup(port.close)
            self.peer.sendall(self.reply.format(token).encode())
            if self.payload:
                port.sendall(self.payload)

        con.sendline = respond
        self.payload = b''

    def test_early_end_and_digest(self):
        self.payload = bytes(range(256))
        self.reply = '{0}:ready:256:' + hashlib.sha256(self.payload).hexdigest() + '\r\n{0}:end:0\r\n'
        self.guest.get('/tmp/x', self.dest, timeout=2)
        self.assertEqual(self.dest.read_bytes(), self.payload)

    def test_invalid_downloads_do_not_publish(self):
        for header, error in [('1:' + '0' * 64, 'SHA-256'), ('268435457:' + '0' * 64, '256 MiB')]:
            with self.subTest(header=header):
                self.reply = '{0}:ready:' + header + '\n{0}:end:0\n'
                self.payload = b'x'
                with self.assertRaisesRegex((ValueError, RuntimeError), error):
                    self.guest.get('/tmp/x', self.dest, timeout=2)
                self.assertEqual(list(self.root.glob('*.part')), [])
                self.assertFalse(self.dest.exists())

    def test_missing_driver(self):
        self.reply = '{0}:end:42\n'
        with self.assertRaisesRegex(RuntimeError, 'CONFIG_VIRTIO_CONSOLE'):
            self.guest.get('/tmp/x', self.dest, timeout=2)
        self.assertFalse(self.dest.exists())

    def test_timeout_interrupts_writer(self):
        self.reply = '{0}:ready:1:' + '0' * 64 + '\n'
        with self.assertRaises(vmkit.Timeout):
            self.guest.get('/tmp/x', self.dest, timeout=0.1)
        self.peer.settimeout(1)
        self.assertEqual(self.peer.recv(1), b'\x03')
        self.assertFalse(self.dest.exists())


if __name__ == '__main__':
    unittest.main()
