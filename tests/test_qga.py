"""Offline tests for the stdlib QGA client and agent-mode transfers."""
import base64
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import re
import socket
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import vmkit


DEFAULT_COMMANDS = [
    {'name': 'guest-sync-delimited', 'enabled': True, 'success-response': True},
    {'name': 'guest-ping', 'enabled': True, 'success-response': True},
    {'name': 'guest-info', 'enabled': True, 'success-response': True},
    {'name': 'guest-exec', 'enabled': True, 'success-response': True},
    {'name': 'guest-exec-status', 'enabled': True, 'success-response': True},
]


class FakeQga:
    """Small Unix-socket QGA server with configurable responses."""

    def __init__(self, path, *, commands=None, exec_handler=None, sync_prefix=b'',
                 split_sync=False, ping_error=None, info_override=None, exec_error=None):
        self.path = path
        self.commands = DEFAULT_COMMANDS if commands is None else commands
        self.exec_handler = exec_handler
        self.sync_prefix = sync_prefix
        self.split_sync = split_sync
        self.ping_error = ping_error
        self.info_override = info_override
        self.exec_error = exec_error
        self.requests = []
        self.pids = {}
        self.lock = threading.Lock()
        self.next_pid = 100
        self.running = True
        self.connections = []
        self.threads = []
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(path)
        self.listener.listen(8)
        self.listener.settimeout(0.05)
        self.accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self.accept_thread.start()

    def _accept_loop(self):
        while self.running:
            try:
                conn, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.connections.append(conn)
            thread = threading.Thread(target=self._serve, args=(conn,), daemon=True)
            self.threads.append(thread)
            thread.start()

    def _serve(self, conn):
        conn.settimeout(1)
        buf = bytearray()
        try:
            while self.running:
                try:
                    chunk = conn.recv(65536)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                while b'\n' in buf:
                    newline = buf.index(b'\n')
                    line = bytes(buf[:newline])
                    del buf[:newline + 1]
                    line = line.lstrip(b'\xff').strip()
                    if not line:
                        continue
                    try:
                        request = json.loads(line.decode())
                    except ValueError:
                        continue
                    self.requests.append(request)
                    self._handle(conn, request)
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _send(self, conn, obj):
        conn.sendall(json.dumps(obj, separators=(',', ':')).encode() + b'\n')

    def _handle(self, conn, request):
        name = request.get('execute')
        args = request.get('arguments') or {}
        if name == 'guest-sync-delimited':
            sync_id = args.get('id')
            payload = self.sync_prefix + b'\xff' + json.dumps({'return': sync_id}).encode() + b'\n'
            if self.split_sync:
                for i in range(0, len(payload), 2):
                    conn.sendall(payload[i:i + 2])
                    time.sleep(0.001)
            else:
                conn.sendall(payload)
        elif name == 'guest-ping':
            if self.ping_error:
                self._send(conn, {'error': {'class': 'GenericError', 'desc': self.ping_error}})
            else:
                self._send(conn, {'return': {}})
        elif name == 'guest-info':
            self._send(conn, {'return': {'version': 'fake',
                                         'supported_commands': self.info_override
                                         if self.info_override is not None else self.commands}})
        elif name == 'guest-exec':
            if self.exec_error:
                self._send(conn, {'error': {'class': 'GenericError', 'desc': self.exec_error}})
                return
            with self.lock:
                pid = self.next_pid
                self.next_pid += 1
                self.pids[pid] = {'exited': False}
            self._send(conn, {'return': {'pid': pid}})
            if self.exec_handler is not None:
                thread = threading.Thread(target=self._run_exec, args=(pid, request), daemon=True)
                self.threads.append(thread)
                thread.start()
        elif name == 'guest-exec-status':
            pid = args.get('pid')
            with self.lock:
                status = dict(self.pids.get(pid, {'exited': False}))
            self._send(conn, {'return': status})
        else:
            self._send(conn, {'error': {'class': 'CommandNotFound', 'desc': name}})

    def _run_exec(self, pid, request):
        try:
            self.exec_handler(self, pid, request)
        except BaseException as error:
            self.finish(pid, exitcode=1, out_data=str(error).encode(), err_data=b'')

    def finish(self, pid, *, exitcode=None, signal=None, out_data=b'', err_data=b''):
        status = {'exited': True}
        if exitcode is not None:
            status['exitcode'] = exitcode
        if signal is not None:
            status['signal'] = signal
        if out_data:
            status['out-data'] = base64.b64encode(out_data).decode()
        if err_data:
            status['err-data'] = base64.b64encode(err_data).decode()
        with self.lock:
            self.pids[pid] = status

    def stop(self):
        self.running = False
        try:
            self.listener.close()
        except OSError:
            pass
        for conn in self.connections:
            try:
                conn.close()
            except OSError:
                pass
        self.accept_thread.join(timeout=2)
        for thread in self.threads:
            thread.join(timeout=2)


def decode_agent_script(script):
    match = re.search(r'printf %s ([A-Za-z0-9+/=]+) \| base64 -d', script)
    if not match:
        raise AssertionError(f'cannot find base64 script: {script}')
    inner = base64.b64decode(match.group(1)).decode()
    tag = re.search(r'\btag=([0-9a-f]+)', inner).group(1)
    return inner, tag


def make_tar(name, data):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w', format=tarfile.GNU_FORMAT) as tar:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        info.mode = 0o644
        info.mtime = 1000000
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def recv_all(conn):
    chunks = []
    while True:
        try:
            chunk = conn.recv(65536)
        except socket.timeout:
            continue
        if not chunk:
            break
        chunks.append(chunk)
    return b''.join(chunks)


class QgaClientTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = str(self.root / 'qga.sock')
        self.servers = []

    def serve(self, **kwargs):
        server = FakeQga(self.path, **kwargs)
        self.servers.append(server)
        self.addCleanup(server.stop)
        return server

    def test_probe_success_and_handshake(self):
        server = self.serve(sync_prefix=b'{"return": 1}\n{"error": {"class": "GenericError", "desc": "stale"}}\n',
                            split_sync=True)
        self.assertTrue(vmkit._qga_probe(self.path, timeout=2))
        names = [r.get('execute') for r in server.requests]
        self.assertEqual(names, ['guest-sync-delimited', 'guest-ping', 'guest-info'])
        sync_ids = [r['arguments']['id'] for r in server.requests if r.get('execute') == 'guest-sync-delimited']
        self.assertTrue(all(type(i) is int and 0 <= i < 2 ** 63 for i in sync_ids))

    def test_probe_unsupported_guest_exec(self):
        for commands in (
            [c for c in DEFAULT_COMMANDS if c['name'] == 'guest-exec-status'],
            [dict(c, enabled=False) if c['name'] == 'guest-exec' else c for c in DEFAULT_COMMANDS],
            [c for c in DEFAULT_COMMANDS if c['name'] == 'guest-exec'],
        ):
            self.path = str(self.root / f'qga-{id(commands)}.sock')
            self.serve(commands=commands)
            self.assertFalse(vmkit._qga_probe(self.path, timeout=1))

    def test_probe_errors_and_disconnect(self):
        self.serve(ping_error='boom')
        self.assertFalse(vmkit._qga_probe(self.path, timeout=1))
        self.path = str(self.root / 'qga2.sock')
        server = self.serve(info_override='bad')
        self.assertFalse(vmkit._qga_probe(self.path, timeout=1))
        self.path = str(self.root / 'qga3.sock')
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(self.path)
        listener.listen(1)

        def close_client():
            conn, _ = listener.accept()
            conn.close()

        thread = threading.Thread(target=close_client, daemon=True)
        thread.start()
        self.assertFalse(vmkit._qga_probe(self.path, timeout=1))
        thread.join(2)

    def test_probe_timeout(self):
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(self.path)
        listener.listen(1)
        self.addCleanup(lambda: os.path.exists(self.path) and os.unlink(self.path))
        start = time.monotonic()
        self.assertFalse(vmkit._qga_probe(self.path, timeout=0.1))
        self.assertLess(time.monotonic() - start, 0.6)
        # Accept so the listening socket is closed cleanly.
        listener.settimeout(0.1)
        try:
            conn, _ = listener.accept()
            conn.close()
        except OSError:
            pass

    def test_client_call_error_and_exec(self):
        status = {'exited': True, 'exitcode': 7, 'out-data': base64.b64encode(b'out').decode()}
        server = self.serve()
        with vmkit._QgaClient(self.path) as client:
            client.connect(1)
            client.handshake(1)
            pid = client.exec_start('echo hi', timeout=1)
            self.assertIsInstance(pid, int)
            server.finish(pid, exitcode=7, out_data=b'out')
            result = client.exec_status(pid, timeout=1)
            self.assertEqual(result, status)
        with self.assertRaises(vmkit._QgaCommandError):
            with vmkit._QgaClient(self.path) as client:
                client.connect(1)
                client.handshake(1)
                client.call('no-such', timeout=1)
        self.assertFalse(vmkit._qga_probe(str(self.root / 'missing.sock'), timeout=0.1))


class AgentTransferTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.transfer_server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(self.transfer_server.close)
        self.transfer_server.bind(str(self.root / 'transfer.sock'))
        self.transfer_server.listen(4)
        self.transfer_server.settimeout(5)
        self.qga_path = str(self.root / 'qga.sock')
        self.qga = None
        self.console = Mock()
        self.console.sendline.side_effect = AssertionError('serial console touched')
        self.console.send.side_effect = AssertionError('serial console touched')
        self.console.connect.side_effect = AssertionError('serial console touched')
        self.machine = Mock(_lab=None, _run_signals=None)
        self.machine.name = 'testvm'
        self.machine.proc.poll.return_value = None

    def stop_qga(self):
        if self.qga is not None:
            self.qga.stop()
            self.qga = None

    def addCleanupQga(self, server):
        self.qga = server
        self.addCleanup(self.stop_qga)
        return server

    def guest(self):
        return vmkit.Guest(self.machine, self.console, str(self.root))

    def test_upload_via_agent_preserves_tar_and_never_touches_serial(self):
        src = self.root / 'source'
        payload = bytes(range(256)) * 50
        src.write_bytes(payload)
        src.chmod(0o751)
        captured = {}

        def handler(qga, pid, request):
            captured['outer'] = request['arguments']['arg'][1]
            inner, tag = decode_agent_script(captured['outer'])
            captured['inner'] = inner
            conn, _ = self.transfer_server.accept()
            conn.settimeout(5)
            conn.sendall(f'{tag}:ready\n'.encode())
            captured['tar'] = recv_all(conn)
            conn.close()
            qga.finish(pid, exitcode=0)

        self.addCleanupQga(FakeQga(self.qga_path, exec_handler=handler))
        guest = self.guest()
        guest.put(src, "/tmp/a' b", timeout=3)
        with tarfile.open(fileobj=io.BytesIO(captured['tar']), mode='r:') as tar:
            members = tar.getmembers()
            self.assertEqual([m.name for m in members], ["a' b"])
            self.assertEqual(tar.extractfile(members[0]).read(), payload)
        self.assertIn('exec 3<>"$port"', captured['inner'])
        self.assertIn('printf "%s:ready\\n" "$tag" >&3', captured['inner'])
        self.assertIn('tar -xf - -C "$dir" <&3', captured['inner'])
        self.assertIn('timeout -s KILL 3 sh -c "$v"', captured['outer'])
        self.assertTrue(guest._agent_supported)
        self.assertFalse(guest.failed or guest.upload_failed)
        self.console.sendline.assert_not_called()
        self.console.send.assert_not_called()

    def test_download_via_agent_preserves_ready_leftover(self):
        archive = make_tar('remote', b'hello-agent')
        captured = {}

        def handler(qga, pid, request):
            inner, tag = decode_agent_script(request['arguments']['arg'][1])
            captured['inner'] = inner
            conn, _ = self.transfer_server.accept()
            # Send ready and tar data in one chunk to exercise leftover preservation.
            conn.sendall(f'{tag}:ready\n'.encode() + archive)
            conn.close()
            qga.finish(pid, exitcode=0)

        self.addCleanupQga(FakeQga(self.qga_path, exec_handler=handler))
        dest = self.root / 'result'
        guest = self.guest()
        guest.get('/tmp/remote', dest, timeout=3)
        self.assertEqual(dest.read_bytes(), b'hello-agent')
        self.assertIn('exec tar cf - -C "$dir" "$name" >&3', captured['inner'])
        self.assertTrue(guest._agent_supported)
        self.assertFalse(guest.failed or guest.collect_failed)
        self.console.sendline.assert_not_called()

    def test_download_ready_when_process_exits_immediately(self):
        archive = make_tar('remote', b'fast')

        def handler(qga, pid, request):
            _, tag = decode_agent_script(request['arguments']['arg'][1])
            conn, _ = self.transfer_server.accept()
            conn.sendall(f'{tag}:ready\n'.encode() + archive)
            conn.close()
            qga.finish(pid, exitcode=0)

        self.addCleanupQga(FakeQga(self.qga_path, exec_handler=handler))
        dest = self.root / 'fast-result'
        self.guest().get('/tmp/remote', dest, timeout=3)
        self.assertEqual(dest.read_bytes(), b'fast')

    def test_agent_exit_code_mapping(self):
        src = self.root / 'src'
        src.write_bytes(b'data')
        cases = [
            ({'exitcode': 42}, RuntimeError, 'CONFIG_VIRTIO_CONSOLE'),
            ({'exitcode': 137}, vmkit.Timeout, 'watchdog'),
            ({'signal': 9}, vmkit.Timeout, 'watchdog'),
            ({'exitcode': 2, 'err_data': b'tar failed'}, RuntimeError, r'rc=2.*tar failed'),
        ]
        for index, (status, error_type, pattern) in enumerate(cases):
            with self.subTest(status=status):
                self.stop_qga()
                if os.path.exists(self.qga_path):
                    os.unlink(self.qga_path)
                # A fresh data listener per case.
                old_transfer = self.transfer_server
                old_transfer.close()
                self.transfer_server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self.addCleanup(self.transfer_server.close)
                if os.path.exists(self.root / 'transfer.sock'):
                    os.unlink(self.root / 'transfer.sock')
                self.transfer_server.bind(str(self.root / 'transfer.sock'))
                self.transfer_server.listen(4)
                self.transfer_server.settimeout(4)

                def handler(qga, pid, request, status=status):
                    qga.finish(pid, **status)

                self.addCleanupQga(FakeQga(self.qga_path, exec_handler=handler))
                guest = self.guest()
                with self.assertRaisesRegex(error_type, pattern):
                    guest.put(src, f'/tmp/out-{index}', timeout=2)

    def test_agent_timeout_honors_deadline(self):
        src = self.root / 'src'
        src.write_bytes(b'data')

        held = []

        def handler(qga, pid, request):
            conn, _ = self.transfer_server.accept()
            held.append(conn)
            # Hold the data port open and never finish the process.

        self.addCleanupQga(FakeQga(self.qga_path, exec_handler=handler))
        start = time.monotonic()
        try:
            with self.assertRaises(vmkit.Timeout):
                self.guest().put(src, '/tmp/slow', timeout=0.25)
        finally:
            for conn in held:
                conn.close()
        self.assertLess(time.monotonic() - start, 1.5)

    def test_probe_cache_falls_back_to_serial(self):
        # No qga server exists: first transfer probes once, then serial path.
        self.console = vmkit.Console('unused')
        self.console.s, peer = socket.socketpair()
        self.addCleanup(self.console.close)
        self.addCleanup(peer.close)
        self.console.sendline = self.respond_serial
        self.handler = None
        self.commands = []
        guest = self.guest()
        src = self.root / 'src'
        src.write_bytes(b'payload')
        self.handler = lambda token, port: (peer.sendall(f'{token}:ready\r\n'.encode()), recv_all(port),
                                            peer.sendall(f'{token}:end:0\r\n'.encode()))
        probes = []
        original = vmkit._qga_probe
        with patch.object(vmkit, '_qga_probe', side_effect=lambda path, timeout: (
                probes.append(path), original(path, timeout))[1]):
            guest.put(src, '/tmp/serial', timeout=2)
            guest.put(src, '/tmp/serial2', timeout=2)
        self.assertFalse(guest._agent_supported)
        self.assertEqual(len(probes), 1)
        self.assertEqual(len(self.commands), 2)
        self.assertIn('mkdir -p', vmkit.base64.b64decode(
            re.search(r'printf %s (\S+) \| base64 -d', self.commands[0]).group(1)).decode())

    def respond_serial(self, command):
        self.commands.append(command)
        token = re.search(r' ([a-f0-9]{32}) \$\?$', command)[1]
        port, _ = self.transfer_server.accept()
        port.settimeout(5)

        def run():
            try:
                self.handler(token, port)
            except OSError:
                pass
            finally:
                port.close()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()


class CliFallbackSelectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.name = 'dev'
        self.instance = vmkit._Instance(self.name, self.root)
        self.logs = self.root / 'dev-abc12345'
        self.logs.mkdir()
        self.logs_id = stat_identity(self.logs, vmkit.stat.S_IFDIR)
        # Instance socket identity is checked by Guest._transfer.
        self.instance_listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(self.instance_listener.close)
        self.instance_listener.bind(str(self.root / 'dev.sock'))
        self.instance_listener.listen(1)
        self.sock_identity = stat_identity(self.root / 'dev.sock', vmkit.stat.S_IFSOCK)
        self.transfer_listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(self.transfer_listener.close)
        self.transfer_listener.bind(str(self.logs / 'transfer.sock'))
        self.transfer_listener.listen(4)
        self.transfer_listener.settimeout(5)
        self.transfer_identity = stat_identity(self.logs / 'transfer.sock', vmkit.stat.S_IFSOCK)
        self.qga_path = self.logs / 'qga.sock'
        self.qga = None

    def stop_qga(self):
        if self.qga is not None:
            self.qga.stop()
            self.qga = None
        if self.qga_path.exists():
            self.qga_path.unlink()

    def start_qga(self, **kwargs):
        self.qga = FakeQga(str(self.qga_path), **kwargs)
        self.addCleanup(self.stop_qga)
        return self.qga

    def write_state(self, *, include_qga=True):
        info = {
            'name': self.name,
            'directory': str(self.root),
            'image': 'alpine',
            'pid': None,
            'uuid': str(vmkit.uuid.uuid4()),
            'logs': str(self.logs),
            'logs_id': self.logs_id,
            'socket': self.sock_identity,
            'disk': [0, 0],
            'transfer': self.transfer_identity,
            'ready': True,
            'starting': False,
            'phase': 'running',
            'rebootable': True,
        }
        if include_qga and self.qga_path.exists():
            info['qga'] = stat_identity(self.qga_path, vmkit.stat.S_IFSOCK)
        (self.root / 'dev.vmkit.json').write_text(json.dumps(info))
        return info

    def cli(self, *args):
        with patch.object(sys, 'argv', ['vmkit.py', *args]), \
                patch.object(sys, 'stdout', new_callable=io.StringIO) as out, \
                patch.object(sys, 'stderr', new_callable=io.StringIO) as err:
            rc = vmkit._cli()
        return rc, out.getvalue(), err.getvalue()

    def test_cli_cp_uses_qga_without_attaching_serial_console(self):
        captured = {}

        def handler(qga, pid, request):
            inner, tag = decode_agent_script(request['arguments']['arg'][1])
            conn, _ = self.transfer_listener.accept()
            conn.sendall(f'{tag}:ready\n'.encode())
            captured['tar'] = recv_all(conn)
            conn.close()
            qga.finish(pid, exitcode=0)

        self.start_qga(exec_handler=handler)
        self.write_state()
        src = self.root / 'src'
        src.write_bytes(b'hello')
        with patch.object(vmkit, 'Console') as console, patch.object(vmkit, 'login_alpine') as login:
            rc, out, err = self.cli('cp', str(src), 'dev:/tmp/dst', '--dir', str(self.root))
            self.assertEqual(rc, 0, err)
            self.assertEqual(out, '')
            console.assert_not_called()
            login.assert_not_called()
        with tarfile.open(fileobj=io.BytesIO(captured['tar']), mode='r:') as tar:
            self.assertEqual(tar.extractfile('dst').read(), b'hello')

    def test_cli_cp_falls_back_to_serial_when_agent_unavailable(self):
        # Socket exists and is verified, but the agent does not support guest-exec.
        self.start_qga(commands=[{'name': 'guest-ping', 'enabled': True}])
        self.write_state()
        src = self.root / 'src'
        src.write_bytes(b'hello')
        guest = Mock()

        @contextmanager
        def attached(sock, **kwargs):
            attached.sock = sock
            attached.kwargs = kwargs
            yield guest

        with patch.object(vmkit, '_attached_guest', side_effect=attached):
            rc, out, err = self.cli('cp', str(src), 'dev:/tmp/dst', '--dir', str(self.root))
        self.assertEqual(rc, 0, err)
        self.assertEqual(attached.sock, str(self.root / 'dev.sock'))
        self.assertTrue(attached.kwargs['blocking'])
        guest.put.assert_called_once_with(str(src), '/tmp/dst')

    def test_cli_cp_old_metadata_without_qga_uses_serial(self):
        self.write_state(include_qga=False)
        src = self.root / 'src'
        src.write_bytes(b'hello')
        with patch.object(vmkit, 'Console') as console, \
                patch.object(vmkit, 'login_alpine') as login, \
                patch.object(vmkit, 'Guest') as guest:
            rc, out, err = self.cli('cp', str(src), 'dev:/tmp/dst', '--dir', str(self.root))
            self.assertEqual(rc, 0, err)
            console.assert_called_once_with(str(self.root / 'dev.sock'))
            login.assert_called_once()
            guest.return_value.put.assert_called_once_with(str(src), '/tmp/dst')

    def test_cli_cp_rejects_replaced_qga_socket(self):
        self.start_qga()
        self.write_state()
        fake = self.qga_path
        original = fake.rename(self.logs / 'old-qga.sock')
        replacement = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(replacement.close)
        replacement.bind(str(self.qga_path))
        replacement.listen(1)
        src = self.root / 'src'
        src.write_bytes(b'hello')
        with patch.object(vmkit, 'Console') as console:
            rc, out, err = self.cli('cp', str(src), 'dev:/tmp/dst', '--dir', str(self.root))
        self.assertEqual(rc, 125)
        self.assertIn('qga socket ownership changed', err)
        console.assert_not_called()


def stat_identity(path, kind):
    st = os.lstat(path)
    if vmkit.stat.S_IFMT(st.st_mode) != kind:
        raise AssertionError(f'unexpected type: {path}')
    return [st.st_dev, st.st_ino]


if __name__ == '__main__':
    unittest.main()
