"""Exercise both control and data streams without starting a VM."""
import base64
import io
import os
from pathlib import Path
import re
import shlex
import socket
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import vmkit


def make_tar(entries, format=tarfile.GNU_FORMAT):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w', format=format) as tar:
        for entry in entries:
            name, kind = entry[0], entry[1]
            info = tarfile.TarInfo(name)
            if kind == 'file':
                data = entry[2]
                info.size = len(data)
                info.mode = 0o644
                info.mtime = 1000000
                tar.addfile(info, io.BytesIO(data))
            else:
                info.type = {'dir': tarfile.DIRTYPE, 'symlink': tarfile.SYMTYPE,
                             'hardlink': tarfile.LNKTYPE, 'fifo': tarfile.FIFOTYPE}[kind]
                if kind in ('symlink', 'hardlink'):
                    info.linkname = entry[2]
                info.mode = 0o750
                info.mtime = 1000000
                tar.addfile(info)
    return buf.getvalue()


class TransferTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dest = self.root / 'result'
        self.server = socket.socket(socket.AF_UNIX)
        self.addCleanup(self.server.close)
        self.server.bind(str(self.root / 'transfer.sock'))
        self.server.listen(1)
        self.server.settimeout(5)
        self.con = vmkit.Console('unused')
        self.con.s, self.peer = socket.socketpair()
        self.addCleanup(self.con.close)
        self.addCleanup(self.peer.close)
        machine = Mock(_lab=None, _run_signals=None)
        machine.proc.poll.return_value = None
        self.machine = machine
        self.guest = vmkit.Guest(machine, self.con, str(self.root))
        self.handler = None
        self.commands = []
        self.threads = []
        self.con.sendline = self.respond
        self.addCleanup(self.join_threads)

    def join_threads(self):
        for thread in self.threads:
            thread.join(timeout=5)

    def respond(self, command):
        self.commands.append(command)
        token = re.search(r' ([a-f0-9]{32}) \$\?$', command)[1]
        port, _ = self.server.accept()
        port.settimeout(5)

        def run():
            try:
                self.handler(token, port)
            except OSError:
                pass
            finally:
                port.close()

        thread = threading.Thread(target=run, daemon=True)
        self.threads.append(thread)
        thread.start()

    def script(self, command):
        encoded = re.search(r'printf %s (\S+) \| base64 -d', command).group(1)
        return base64.b64decode(encoded).decode()

    def send_ready(self, token):
        self.peer.sendall(f'{token}:ready\r\n'.encode())

    def send_end(self, token, rc=0):
        self.peer.sendall(f'{token}:end:{rc}\r\n'.encode())

    def recv_all(self, port):
        chunks = []
        while chunk := port.recv(65536):
            chunks.append(chunk)
        return b''.join(chunks)

    def test_upload_file_preserves_metadata(self):
        src = self.root / 'source'
        payload = b'hello\x00world' * 100
        src.write_bytes(payload)
        src.chmod(0o751)
        os.utime(src, (123456789, 123456789))
        captured = {}

        def handler(token, port):
            self.send_ready(token)
            captured['tar'] = self.recv_all(port)
            self.send_end(token)

        self.handler = handler
        remote = "/tmp/a' b"
        self.guest.put(src, remote, timeout=2)
        self.assertFalse(self.guest.failed or self.guest.upload_failed or self.guest.collect_failed)

        with tarfile.open(fileobj=io.BytesIO(captured['tar']), mode='r:') as tar:
            members = tar.getmembers()
            self.assertEqual([m.name for m in members], ["a' b"])
            member = members[0]
            self.assertTrue(member.isfile())
            self.assertEqual(member.size, len(payload))
            self.assertEqual(member.mode & 0o777, 0o751)
            self.assertEqual(int(member.mtime), 123456789)
            self.assertEqual((member.uid, member.gid), (os.getuid(), os.getgid()))
            self.assertEqual(tar.extractfile(member).read(), payload)

        script = self.script(self.commands[0])
        self.assertIn(shlex.quote(remote), script)
        self.assertIn('mkdir -p', script)
        self.assertIn('tar -xf - -C', script)

    def test_upload_directory_and_symlink_roundtrip(self):
        tree = self.root / 'tree'
        (tree / 'sub').mkdir(parents=True)
        (tree / 'file').write_bytes(b'payload')
        (tree / 'file').chmod(0o751)
        os.utime(tree / 'file', (111111111, 111111111))
        (tree / 'sub' / 'nested').write_bytes(b'nested')
        (tree / 'link').symlink_to('file')
        captured = {}

        def upload(token, port):
            self.send_ready(token)
            captured['tar'] = self.recv_all(port)
            self.send_end(token)

        self.handler = upload
        self.guest.put(tree, '/tmp/tree', timeout=2)
        self.assertFalse(self.guest.failed or self.guest.upload_failed)
        with tarfile.open(fileobj=io.BytesIO(captured['tar']), mode='r:') as tar:
            names = {m.name for m in tar.getmembers()}
        self.assertIn('tree', names)
        self.assertIn('tree/file', names)
        self.assertIn('tree/sub/nested', names)
        self.assertIn('tree/link', names)

        def download(token, port):
            self.send_ready(token)
            port.sendall(captured['tar'])
            port.shutdown(socket.SHUT_WR)
            self.send_end(token)

        self.handler = download
        restored = self.root / 'restored'
        restored.mkdir()
        (restored / 'file').write_bytes(b'old')
        self.guest.get('/tmp/tree', restored, timeout=2)
        self.assertFalse(self.guest.failed or self.guest.collect_failed)
        self.assertEqual((restored / 'file').read_bytes(), b'payload')
        self.assertEqual((restored / 'file').stat().st_mode & 0o777, 0o751)
        self.assertEqual(int((restored / 'file').stat().st_mtime), 111111111)
        self.assertEqual((restored / 'sub' / 'nested').read_bytes(), b'nested')
        self.assertTrue((restored / 'link').is_symlink())
        self.assertEqual(os.readlink(restored / 'link'), 'file')
        self.assertTrue((restored / 'file').is_file())
        self.assertFalse(restored.is_symlink())
        script = self.script(self.commands[-1])
        self.assertIn(shlex.quote('/tmp/tree'), script)
        self.assertIn('tar cf - -C', script)

    def test_download_file_overwrites_target(self):
        archive = make_tar([
            ('remote', 'file', b'new-content'),
        ])
        # Give the archived file richer metadata than the defaults.
        with tarfile.open(fileobj=io.BytesIO(archive), mode='r:') as tar:
            member = tar.getmembers()[0]
        self.assertEqual(member.mode & 0o777, 0o644)
        self.dest.write_bytes(b'old-content')
        self.dest.chmod(0o600)

        def handler(token, port):
            self.send_ready(token)
            port.sendall(archive)
            port.shutdown(socket.SHUT_WR)
            self.send_end(token)

        self.handler = handler
        self.guest.get('/tmp/remote', self.dest, timeout=2)
        self.assertEqual(self.dest.read_bytes(), b'new-content')
        self.assertEqual(self.dest.stat().st_mode & 0o777, 0o644)
        self.assertEqual(int(self.dest.stat().st_mtime), 1000000)
        self.assertFalse(list(self.root.glob('*.part')))

    def test_download_directory_and_symlink(self):
        archive = make_tar([
            ('top', 'dir'),
            ('top/a', 'file', b'alpha'),
            ('top/sub', 'dir'),
            ('top/sub/b', 'file', b'beta'),
            ('top/link', 'symlink', 'a'),
        ])

        def handler(token, port):
            self.send_ready(token)
            port.sendall(archive)
            port.shutdown(socket.SHUT_WR)
            self.send_end(token)

        self.handler = handler
        self.guest.get('/tmp/top', self.dest, timeout=2)
        self.assertTrue(self.dest.is_dir())
        self.assertEqual((self.dest / 'a').read_bytes(), b'alpha')
        self.assertEqual((self.dest / 'sub' / 'b').read_bytes(), b'beta')
        self.assertTrue((self.dest / 'link').is_symlink())
        self.assertEqual(os.readlink(self.dest / 'link'), 'a')
        self.assertEqual(self.dest.stat().st_mode & 0o777, 0o750)
        self.assertEqual(int(self.dest.stat().st_mtime), 1000000)
        self.assertEqual(list(self.root.glob('.vmkit-*')), [])

    def test_top_level_symlink_upload(self):
        target = self.root / 'target'
        target.write_bytes(b'data')
        link = self.root / 'link'
        link.symlink_to(target)
        captured = {}

        def handler(token, port):
            self.send_ready(token)
            captured['tar'] = self.recv_all(port)
            self.send_end(token)

        self.handler = handler
        self.guest.put(link, '/tmp/link', timeout=2)
        with tarfile.open(fileobj=io.BytesIO(captured['tar']), mode='r:') as tar:
            members = tar.getmembers()
        self.assertEqual([m.name for m in members], ['link'])
        self.assertTrue(members[0].issym())
        self.assertEqual(members[0].linkname, str(target))

    def test_guest_tar_failure_propagates(self):
        src = self.root / 'source'
        src.write_bytes(b'x')

        def upload_fail(token, port):
            self.send_ready(token)
            self.recv_all(port)
            self.send_end(token, 2)

        self.handler = upload_fail
        with self.assertRaisesRegex(RuntimeError, r'rc=2'):
            self.guest.put(src, '/tmp/x', timeout=2)
        self.assertTrue(self.guest.failed and self.guest.upload_failed)
        self.assertFalse(self.guest.collect_failed)

        guest = vmkit.Guest(self.machine, self.con, str(self.root))

        def download_fail(token, port):
            self.send_ready(token)
            self.send_end(token, 1)
            time.sleep(0.05)
            port.close()

        self.handler = download_fail
        with self.assertRaisesRegex(RuntimeError, r'rc=1'):
            guest.get('/tmp/x', self.root / 'out', timeout=2)
        self.assertTrue(guest.failed and guest.collect_failed)
        self.assertFalse(guest.upload_failed)

    def test_missing_driver(self):
        def handler(token, port):
            self.send_end(token, 42)

        self.handler = handler
        with self.assertRaisesRegex(RuntimeError, 'CONFIG_VIRTIO_CONSOLE'):
            self.guest.get('/tmp/x', self.dest, timeout=2)
        self.assertFalse(self.dest.exists())
        self.assertTrue(self.guest.collect_failed)

    def test_watchdog_timeout_code(self):
        def handler(token, port):
            self.send_end(token, 137)

        self.handler = handler
        with self.assertRaisesRegex(vmkit.Timeout, 'watchdog'):
            self.guest.get('/tmp/x', self.dest, timeout=2)
        self.assertTrue(self.guest.collect_failed)

    def test_timeout_interrupts_writer(self):
        def handler(token, port):
            self.send_ready(token)
            time.sleep(0.3)
            port.close()

        self.handler = handler
        with self.assertRaises(vmkit.Timeout):
            self.guest.get('/tmp/x', self.dest, timeout=0.1)
        self.peer.settimeout(1)
        self.assertEqual(self.peer.recv(1), b'\x03')
        self.assertFalse(self.dest.exists())

    def test_timeout_before_ready(self):
        src = self.root / 'src'
        src.write_bytes(b'x')

        def handler(token, port):
            time.sleep(0.3)
            port.close()

        self.handler = handler
        with self.assertRaises(vmkit.Timeout):
            self.guest.put(src, '/tmp/x', timeout=0.1)
        self.peer.settimeout(1)
        self.assertEqual(self.peer.recv(1), b'\x03')
        self.assertTrue(self.guest.upload_failed)

    def test_unsafe_archive_paths_rejected(self):
        evil = 'vmkit-evil-' + next(tempfile._get_candidate_names())
        for name in (f'../{evil}', f'/tmp/{evil}', f'top/../../{evil}', 'top/../evil'):
            with self.subTest(name=name):
                archive = make_tar([(name, 'file', b'bad')])
                guest = vmkit.Guest(self.machine, self.con, str(self.root))

                def handler(token, port, archive=archive):
                    self.send_ready(token)
                    port.sendall(archive)
                    port.shutdown(socket.SHUT_WR)

                self.handler = handler
                dst = self.root / 'out'
                with self.assertRaises(ValueError):
                    guest.get('/tmp/top', dst, timeout=2)
                self.assertFalse(dst.exists())
                self.assertFalse(Path(f'/tmp/{evil}').exists())
                self.assertFalse((self.root.parent / evil).exists())
                self.assertFalse(list(self.root.glob('.vmkit-*')))
                self.assertTrue(guest.collect_failed)

    def test_unsafe_archive_link_targets_rejected(self):
        escape = 'vmkit-link-' + next(tempfile._get_candidate_names())
        cases = [
            ('symlink', 'top/link', f'../../{escape}'),
            ('symlink', 'top/link', f'/tmp/{escape}'),
            ('symlink', 'top/link', '../escape'),
            ('symlink', 'top/sub/link', '../../escape'),
            ('hardlink', 'top/hard', f'../../{escape}'),
            ('hardlink', 'top/hard', f'/tmp/{escape}'),
        ]
        for i, (kind, name, target) in enumerate(cases):
            with self.subTest(kind=kind, name=name, target=target):
                archive = make_tar([(name, kind, target)])
                guest = vmkit.Guest(self.machine, self.con, str(self.root))

                def handler(token, port, archive=archive):
                    self.send_ready(token)
                    port.sendall(archive)
                    port.shutdown(socket.SHUT_WR)

                self.handler = handler
                dst = self.root / f'out-link-{i}'
                with self.assertRaises(ValueError):
                    guest.get('/tmp/top', dst, timeout=2)
                self.assertFalse(dst.exists())
                self.assertFalse(Path(f'/tmp/{escape}').exists())
                self.assertFalse((self.root.parent / escape).exists())
                self.assertFalse((self.root / 'escape').exists())
                self.assertFalse(list(self.root.glob('.vmkit-*')))

    def test_unsupported_archive_member_type_rejected(self):
        archive = make_tar([('top/fifo', 'fifo')])

        def handler(token, port):
            self.send_ready(token)
            port.sendall(archive)
            port.shutdown(socket.SHUT_WR)

        self.handler = handler
        dst = self.root / 'out'
        with self.assertRaisesRegex(ValueError, 'unsupported archive member type'):
            self.guest.get('/tmp/top', dst, timeout=2)
        self.assertFalse(dst.exists())
        self.assertFalse(list(self.root.glob('.vmkit-*')))

    def test_hardlink_inside_target_allowed(self):
        archive = make_tar([
            ('top', 'dir'),
            ('top/file', 'file', b'data'),
            ('top/hard', 'hardlink', 'top/file'),
        ])

        def handler(token, port):
            self.send_ready(token)
            port.sendall(archive)
            port.shutdown(socket.SHUT_WR)
            self.send_end(token)

        self.handler = handler
        self.guest.get('/tmp/top', self.dest, timeout=2)
        self.assertEqual((self.dest / 'file').read_bytes(), b'data')
        self.assertEqual((self.dest / 'hard').read_bytes(), b'data')
        self.assertTrue(os.path.samefile(self.dest / 'file', self.dest / 'hard'))

    def test_top_level_symlink_download_allowed(self):
        archive = make_tar([('top-link', 'symlink', 'file')])

        def handler(token, port):
            self.send_ready(token)
            port.sendall(archive)
            port.shutdown(socket.SHUT_WR)
            self.send_end(token)

        self.handler = handler
        local = self.root / 'local-link'
        self.guest.get('/tmp/top-link', local, timeout=2)
        self.assertTrue(local.is_symlink())
        self.assertEqual(os.readlink(local), 'file')

    def test_local_target_symlink_rejected(self):
        victim = self.root / 'victim'
        victim.write_bytes(b'keep')
        dest = self.root / 'dest-link'
        dest.symlink_to(victim)
        with self.assertRaisesRegex(ValueError, 'symlink'):
            self.guest.get('/tmp/x', dest, timeout=2)
        self.assertEqual(victim.read_bytes(), b'keep')
        self.assertTrue(dest.is_symlink())
        self.assertTrue(self.guest.collect_failed)

    def test_local_target_parent_symlink_rejected(self):
        real = self.root / 'real'
        real.mkdir()
        alias = self.root / 'alias'
        alias.symlink_to(real)
        with self.assertRaises((OSError, ValueError)):
            self.guest.get('/tmp/x', alias / 'out', timeout=2)
        self.assertFalse((real / 'out').exists())
        self.assertTrue(self.guest.collect_failed)

    def test_existing_directory_symlink_not_followed(self):
        archive = make_tar([
            ('top', 'dir'),
            ('top/sub', 'dir'),
            ('top/sub/file', 'file', b'safe'),
        ])

        def handler(token, port):
            self.send_ready(token)
            port.sendall(archive)
            port.shutdown(socket.SHUT_WR)
            self.send_end(token)

        self.handler = handler
        outside = self.root / 'outside'
        outside.mkdir()
        local = self.root / 'merge'
        local.mkdir()
        (local / 'sub').symlink_to(outside)
        self.guest.get('/tmp/top', local, timeout=2)
        self.assertFalse((local / 'sub').is_symlink())
        self.assertTrue((local / 'sub').is_dir())
        self.assertEqual((local / 'sub' / 'file').read_bytes(), b'safe')
        self.assertFalse((outside / 'file').exists())

    def test_invalid_tar_stream_rejected(self):
        def handler(token, port):
            self.send_ready(token)
            port.sendall(b'not a tar archive')
            port.shutdown(socket.SHUT_WR)
            self.send_end(token)

        self.handler = handler
        with self.assertRaisesRegex(RuntimeError, 'invalid guest tar stream'):
            self.guest.get('/tmp/x', self.dest, timeout=2)
        self.assertTrue(self.guest.collect_failed)

    def test_ready_marker_has_no_size_or_digest_fields(self):
        src = self.root / 'source'
        src.write_bytes(b'x')
        captured = {}

        def handler(token, port):
            self.send_ready(token)
            captured['tar'] = self.recv_all(port)
            self.send_end(token)

        self.handler = handler
        self.guest.put(src, '/tmp/x', timeout=2)
        for command in self.commands:
            self.assertNotRegex(self.script(command), r'sha256|head -c|268435456|512')
        with tarfile.open(fileobj=io.BytesIO(captured['tar']), mode='r:') as tar:
            self.assertEqual(tar.getnames(), ['x'])


if __name__ == '__main__':
    unittest.main()
