"""Opt in with VMKIT_TEST_IMAGE=alpine python3 tests/test_kvm.py -v."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@unittest.skipUnless(os.environ.get("VMKIT_TEST_IMAGE") == "alpine",
                     "set VMKIT_TEST_IMAGE=alpine to enable real KVM tests")
class KVMTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        descriptor = ROOT / "images/alpine/image.json"
        image = json.loads(descriptor.read_text(encoding="utf-8"))
        cls.base = descriptor.parent / image["disk"]
        cls.before = sha256(cls.base)

    @classmethod
    def tearDownClass(cls):
        if sha256(cls.base) != cls.before:
            raise AssertionError("base image changed during KVM tests")

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="vk-", dir="/tmp"))
        self.addCleanup(self.cleanup_run)

    def cleanup_run(self):
        # Do not delete a potentially live overlay if vmkit could not stop QEMU.
        if list(self.root.rglob("*.qcow2")) or list(self.root.rglob("*.sock")):
            self.fail(f"VM resources remain; inspect {self.root}")
        shutil.rmtree(self.root)

    def load_vmkit(self):
        sys.path.insert(0, str(ROOT))
        try:
            import vmkit
        finally:
            sys.path.pop(0)
        return vmkit

    def assert_no_network(self, guest):
        self.assertEqual(guest.run("echo /sys/class/net/*", check=True).stdout.split(), ["/sys/class/net/lo"])

    def assert_roundtrip(self, guest, src, remote, dst, *, expected_mode=None):
        guest.put(src, remote)
        guest.get(remote, dst)
        self.assertEqual(dst.stat().st_size, src.stat().st_size)
        self.assertEqual(sha256(dst), sha256(src))
        self.assertEqual(dst.stat().st_mode & 0o777, src.stat().st_mode & 0o777)
        if expected_mode is not None:
            quoted = shlex.quote(remote)
            result = guest.run(f'stat -c %a {quoted}; sha256sum < {quoted}', check=True)
            mode, digest = result.stdout.splitlines()
            self.assertEqual(mode.strip(), expected_mode)
            self.assertEqual(digest.split()[0], sha256(src))

    def test_interrupted_up(self):
        vmkit = self.load_vmkit()
        script = '''import os, sys, vmkit
save = vmkit._save_state
def interrupt(path, data):
    if data.get('pid') and sys.argv[2] == 'before':
        os._exit(41)
    save(path, data)
vmkit._save_state = interrupt
vmkit._build_login = lambda *args: os._exit(42)
vmkit._Instance('dev', sys.argv[1]).up('alpine')
'''
        for point, rc in [('before', 41), ('after', 42)]:
            directory = self.root / ('logs,' + point)
            instance = vmkit._Instance('dev', directory)
            try:
                result = subprocess.run([sys.executable, '-c', script, str(directory), point],
                                        cwd=ROOT, timeout=60)
                self.assertEqual(result.returncode, rc)
                info = instance.read()
                self.assertEqual(info['pid'] is None, point == 'before')
            finally:
                instance.down()
            if info['pid'] is not None:
                with vmkit._verified_pid(info['pid'], info['uuid'], 'dev') as fd:
                    self.assertIsNone(fd)
            self.assertFalse(Path(instance.state).exists())
            self.assertFalse(Path(instance.disk).exists())
            self.assertFalse(list(directory.rglob('*.sock')))

    def test_named_instance(self):
        def cli(action, *args):
            args = list(args)
            split = args.index('--') if '--' in args else len(args)
            args[split:split] = ['--dir', str(self.root)]
            return subprocess.run([sys.executable, 'vmkit.py', action, *args],
                                  cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  check=True).stdout

        try:
            cli('up', 'alpine', '--name', 'dev')
            rows = json.loads(cli('ps', '--json'))
            self.assertEqual([(r['name'], r['status']) for r in rows], [('dev', 'running')])
            details = json.loads(cli('inspect', 'dev', '--json'))
            self.assertEqual({k: details[k] for k in rows[0]}, rows[0])
            self.assertTrue(Path(details['socket']).is_socket())
            self.assertTrue(Path(details['disk']).is_file())
            sockets = list(self.root.rglob('*.sock'))
            self.assertGreaterEqual(len(sockets), 2, sockets)
            self.assertIn(Path(details['socket']).resolve(), [path.resolve() for path in sockets])
            for path in details['logs'].values():
                self.assertTrue(Path(path).is_file())
            self.assertEqual(cli('exec', 'dev', '--', 'sh', '-c', 'echo /sys/class/net/*').strip(), b'/sys/class/net/lo')
            result = subprocess.run([sys.executable, 'vmkit.py', 'exec', '--socket', details['socket'],
                                     '--', 'sh', '-c', 'printf "%s" "$1"; exit 47', 'sh', 'a b;$x'],
                                    cwd=ROOT, capture_output=True, timeout=45)
            self.assertEqual((result.stdout, result.returncode), (b'a b;$x', 47), result.stderr)
            full = cli('logs', 'dev')
            self.assertTrue(full)
            # Unix tail counts LF only. Serial redrawing can contain bare CR.
            expected = b''.join(io.BytesIO(full).readlines()[-3:])
            self.assertEqual(cli('logs', 'dev', '--tail', '3'), expected)
            self.assertEqual(cli('logs', 'dev', '--tail', '0'), b'')
            cli('logs', 'dev', '--qemu')
            boot = '/proc/sys/kernel/random/boot_id'
            before = cli('exec', 'dev', '--', 'cat', boot).strip()
            self.assertTrue(before)
            disk = Path(details['disk']).stat()
            before_file = self.root / 'vmkit-before'
            before_file.write_bytes(b'before reboot\x00\xff')
            before_download = self.root / 'vmkit-before-before'
            cli('cp', str(before_file), 'dev:/root/vmkit-before')
            cli('cp', 'dev:/root/vmkit-before', str(before_download))
            self.assertEqual(before_download.read_bytes(), before_file.read_bytes())
            cli('exec', 'dev', '--', 'sh', '-c', 'printf ok > /root/vmkit-reboot')
            cli('reboot', 'dev', '--timeout', '60')
            after = json.loads(cli('inspect', 'dev', '--json'))
            self.assertEqual(after['status'], 'running')
            self.assertEqual(after['pid'], details['pid'])
            self.assertTrue(os.path.samestat(disk, Path(after['disk']).stat()))
            self.assertNotEqual(before, cli('exec', 'dev', '--', 'cat', boot).strip())
            self.assertEqual(cli('exec', 'dev', '--', 'cat', '/root/vmkit-reboot'), b'ok')
            after_before = self.root / 'vmkit-before-after'
            cli('cp', 'dev:/root/vmkit-before', str(after_before))
            self.assertEqual(after_before.read_bytes(), before_file.read_bytes())
            after_file = self.root / 'vmkit-after'
            after_file.write_bytes(os.urandom(65537))
            after_file.chmod(0o751)
            cli('cp', str(after_file), 'dev:/root/vmkit-after')
            after_download = self.root / 'vmkit-after-download'
            cli('cp', 'dev:/root/vmkit-after', str(after_download))
            self.assertEqual(after_download.read_bytes(), after_file.read_bytes())
            self.assertEqual(cli('exec', 'dev', '--', 'stat', '-c', '%a', '/root/vmkit-after').strip(), b'751')
        finally:
            cli('down', 'dev')
        self.assertEqual(json.loads(cli('ps', '--json')), [])
        self.assertFalse(list(self.root.rglob('*.sock')))
        self.assertFalse(list(self.root.rglob('*.qcow2')))

    def cli(self, tmpdir, *args, cancel=None):
        tmpdir.mkdir()
        cmd = [sys.executable, "vmkit.py", "run", "alpine", "--json", *args]
        env = dict(os.environ, TMPDIR=str(tmpdir))
        with subprocess.Popen(cmd, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
            try:
                if cancel:
                    import time
                    deadline = time.monotonic() + 180
                    while proc.poll() is None and time.monotonic() < deadline:
                        if any(b'guest-ready' in f.read_bytes() for f in tmpdir.glob('*/serial.log')):
                            proc.send_signal(cancel)
                            break
                        time.sleep(0.1)
                out, err = proc.communicate(timeout=20 if cancel else 300)
            except subprocess.TimeoutExpired:
                # Give the CLI's own finally blocks a chance to reap its QEMU.
                proc.send_signal(signal.SIGINT)
                proc.communicate()
                self.fail("vmkit CLI exceeded the 300s watchdog")
        try:
            report = json.loads(out)
        except json.JSONDecodeError:
            self.fail(f"invalid JSON, exit={proc.returncode}, stderr={err[-500:]}")
        self.assertEqual(report["cleanup"], "completed", report)
        self.assertFalse(list(tmpdir.rglob("*.qcow2")))
        self.assertFalse(list(tmpdir.rglob("*.sock")))
        if report["ok"]:
            self.assertEqual(report["logs"], {})
            self.assertEqual(list(tmpdir.iterdir()), [])
        else:
            self.assertEqual(set(report["logs"]), {"serial", "qemu"}, report)
            for key, value in report["logs"].items():
                path = Path(value)
                self.assertEqual(path.parent.parent, tmpdir)
                self.assertTrue(path.is_file())
                self.assertEqual(path.name, key + ".log")
            self.assertGreater(Path(report["logs"]["serial"]).stat().st_size, 0)
        return proc.returncode, report

    def test_group_devices(self):
        vmkit = self.load_vmkit()
        if vmkit.load_image('alpine')['format'] != 'raw':
            self.skipTest('VMGroup requires a raw image')
        group = vmkit.VMGroup(self.base, self.root / 'disks', self.root / 'logs')
        mac = '52:54:00:00:00:0a'
        try:
            group.launch({'offline': {'nics': []}, 'wired': {'nics': [
                {'netdev': 'user,id=n0,restrict=on', 'mac': mac}]}})
            # Attach both before waiting for either boot prompt. Do not wake SYSLINUX.
            consoles = {name: vmkit.Console(vm.serial_sock) for name, vm in group.vms.items()}
            try:
                for console in consoles.values():
                    console.connect()
                for console in consoles.values():
                    vmkit.login_alpine(console, boot_timeout=45, wake=False)
                result = consoles['offline'].run('echo /sys/class/net/*', check=True)
                self.assertEqual(result.stdout.strip(), '/sys/class/net/lo')
                result = consoles['wired'].run(['cat', '/sys/class/net/eth0/address'], check=True)
                self.assertEqual(result.stdout.strip(), mac)
            finally:
                for console in consoles.values():
                    console.close()
        finally:
            group.stop()
        self.assertFalse(list(self.root.rglob('*.raw')))

    def test_lab_isolation(self):
        vmkit = self.load_vmkit()

        def address(node, index, ip):
            dev = f'eth{index}'
            mac = node.run(['cat', f'/sys/class/net/{dev}/address'], check=True).stdout.strip()
            self.assertEqual(mac, node.macs[index])
            node.run(f'ip link set {dev} up && ip addr add {ip}/24 dev {dev}', check=True)

        def ping(node, ip, expected=0):
            # Capture expected unreachable results without marking the VM failed.
            result = node.run(f'ping -c 1 -W 1 {ip}; echo $?', timeout=10, check=True)
            self.assertEqual(result.stdout.splitlines()[-1], str(expected), result.stdout)

        with vmkit.lab() as first, vmkit.lab() as second:
            client = first.add('client', image='alpine', networks=['lan'])
            peer = first.add('peer', image='alpine', networks=['lan'])
            router = first.add('router', image='alpine', networks=['lan', 'wan'])
            server = first.add('server', image='alpine', networks=['wan'])
            other = second.add('client', image='alpine', networks=['lan'])
            remote = second.add('peer', image='alpine', networks=['lan'])
            first.start()
            second.start()
            address(client, 0, '192.0.2.1')
            address(peer, 0, '192.0.2.2')
            address(router, 0, '192.0.2.3')
            address(router, 1, '198.51.100.1')
            address(server, 0, '198.51.100.2')
            server.run('ip addr add 192.0.2.4/24 dev eth0', check=True)
            address(other, 0, '192.0.2.1')
            address(remote, 0, '192.0.2.5')
            ping(client, '192.0.2.2')
            ping(peer, '192.0.2.3')
            ping(router, '192.0.2.1')
            ping(router, '198.51.100.2')
            ping(other, '192.0.2.5')
            ping(client, '192.0.2.4', 1)
            ping(client, '192.0.2.5', 1)
            ping(other, '192.0.2.2', 1)

    @unittest.skipUnless(os.environ.get('VMKIT_TEST_VIRTIOFS') == '1', 'opt in to rootless VirtioFS')
    def test_virtiofs(self):
        vmkit = self.load_vmkit()
        inputs, tools = self.root / 'inputs', self.root / 'tools'
        inputs.mkdir()
        tools.mkdir()
        src = inputs / 'data'
        src.write_text('old')
        src.chmod(0o600)
        app = tools / 'app'
        app.write_text('#!/bin/sh\ncat /mnt/in/data\n')
        app.chmod(0o700)
        with vmkit.vm('alpine', mounts=[(inputs, '/mnt/in'), (tools, '/mnt/bin')]) as guest:
            helpers = [h.proc for h, _, _ in guest.machine._shares]
            self.assertEqual(guest.run('/mnt/bin/app', check=True).stdout, 'old')
            guest.run('set -e; cp /mnt/in/data /tmp/copy; echo local >/tmp/copy; '
                      'if touch /mnt/in/new || echo bad >/mnt/in/data; then exit 1; fi', check=True)
            self.assertFalse((inputs / 'new').exists())
            self.assertEqual(src.read_text(), 'old')
            updated = inputs / 'updated'
            updated.write_text('new')
            updated.replace(src)
            self.assertEqual(guest.run('/mnt/bin/app', check=True).stdout, 'new')
        self.assertTrue(all(proc.poll() is not None for proc in helpers))

    @unittest.skipUnless(os.environ.get('VMKIT_TEST_VIRTIOFS') == '1', 'opt in to rootless VirtioFS')
    def test_persistent_shares(self):
        shared = self.root / 'source'
        shared.mkdir()
        (shared / 'data').write_text('first')
        logs = self.root / 'logs'

        def cli(action, *args):
            cmd = [sys.executable, 'vmkit.py', action, *args]
            pos = cmd.index('--') if '--' in cmd else len(cmd)
            cmd[pos:pos] = ['--dir', str(logs)]
            return subprocess.run(cmd, cwd=ROOT, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, check=True).stdout

        try:
            cli('up', 'alpine', '--name', 'dev', '-v', f'{shared}:/work:ro')
            self.assertEqual(cli('exec', 'dev', '--', 'cat', '/work/data'), b'first')
            (shared / 'new').write_text('second')
            (shared / 'new').replace(shared / 'data')
            self.assertEqual(cli('exec', 'dev', '--', 'cat', '/work/data'), b'second')
            cli('reboot', 'dev', '--timeout', '60')
            cli('cp', 'dev:/work/data', str(self.root / 'copy'))
            self.assertEqual((self.root / 'copy').read_bytes(), b'second')
        finally:
            cli('down', 'dev')
        self.assertFalse(list(logs.rglob('*.pid')))
        self.assertFalse(list(logs.rglob('*.sock')))

        vmkit = self.load_vmkit()
        with vmkit.lab() as lab:
            node = lab.add('client', image='alpine', networks=['lan'], mounts=[(shared, '/work')])
            lab.start()
            node.get('/work/data', self.root / 'lab-copy', timeout=10)
            self.assertEqual((self.root / 'lab-copy').read_bytes(), b'second')

    def test_repeated_uploads(self):
        src = self.root / 'binary'
        src.write_bytes(os.urandom(65537))
        src.chmod(0o751)
        empty = self.root / 'empty'
        empty.touch()
        dest = "/tmp/a' b"
        rc, report = self.cli(self.root / 'transfer',
                              '--cp', str(empty), 'alpine:' + dest,
                              '--cp', str(src), 'alpine:' + dest,
                              '--cp', str(empty), 'alpine:/tmp/empty',
                              '--', 'sh', '-ec', 'test ! -e /dev/vdb; '
                              'test -f /tmp/empty && test ! -s /tmp/empty || exit 1; '
                              'stat -c %a "$1"; sha256sum <"$1"', 'sh', dest)
        self.assertEqual(rc, 0, report)
        self.assertEqual(report['stdout'].split(), ['751', sha256(src), '-'])

    def test_large_bidirectional_transfer(self):
        vmkit = self.load_vmkit()
        src = self.root / 'large'
        dst = self.root / 'large.out'
        payload = os.urandom(8 * 1024 * 1024 + 1)
        src.write_bytes(payload)
        src.chmod(0o751)
        with vmkit.vm('alpine') as guest:
            sockets = list(Path(guest.console.sock_path).parent.rglob('*.sock'))
            self.assertGreaterEqual(len(sockets), 2, sockets)
            self.assert_no_network(guest)
            self.assert_roundtrip(guest, src, "/tmp/a' b", dst, expected_mode='751')
        self.assertEqual(dst.read_bytes(), payload)

    def test_consecutive_transfers(self):
        vmkit = self.load_vmkit()
        payloads = [b'', b'hello\x00world', os.urandom(65537), b'']
        with vmkit.vm('alpine') as guest:
            for i, data in enumerate(payloads):
                src = self.root / f'in-{i}'
                src.write_bytes(data)
                guest.put(src, f'/tmp/seq-{i}')
            for i, data in enumerate(payloads):
                dst = self.root / f'out-{i}'
                guest.get(f'/tmp/seq-{i}', dst)
                self.assertEqual(dst.read_bytes(), data)
            for i, data in enumerate((b'first', b'', b'third')):
                src = self.root / f'reuse-{i}'
                src.write_bytes(data)
                guest.put(src, '/tmp/reused')
                dst = self.root / f'reused-out-{i}'
                guest.get('/tmp/reused', dst)
                self.assertEqual(dst.read_bytes(), data)

    def test_transfer_failure_preserves_logs(self):
        src = self.root / 'binary'
        src.write_bytes(os.urandom(65537))
        rc, report = self.cli(self.root / 'upload-failure',
                              '--cp', str(src), 'alpine:/dev/null/data',
                              '--', 'printf', 'unexpected')
        self.assertEqual((rc, report['phase'], report['returncode']), (125, 'upload', None))
        self.assertEqual((report['error']['code'], report['stdout'], report['collected']),
                         ('infrastructure', '', []))
        rc, report = self.cli(self.root / 'collect-failure',
                              '--cp', 'alpine:/missing/file', str(self.root / 'collect-out'),
                              '--', 'true')
        self.assertEqual((rc, report['phase'], report['returncode']), (125, 'collect', 0))
        self.assertEqual((report['error']['code'], report['stdout'], report['collected']),
                         ('infrastructure', '', []))
        self.assertFalse((self.root / 'collect-out').exists())

    def test_parallel_binary_roundtrips(self):
        def roundtrip(status):
            src = self.root / f"input-{status}"
            dst = self.root / f"output-{status}"
            payload = bytes([status]) + bytes(range(256))
            src.write_bytes(payload)
            rc, report = self.cli(self.root / f"run-{status}",
                                  "--cp", str(src), "alpine:/tmp/input",
                                  "--cp", "alpine:/tmp/output", str(dst),
                                  "--", "sh", "-c", f"cp /tmp/input /tmp/output && printf ok; exit {status}")
            self.assertEqual(rc, status, report)
            self.assertEqual(report["returncode"], status)
            self.assertEqual(report["ok"], status == 0)
            self.assertEqual(report["phase"], "completed")
            self.assertIsNone(report["error"])
            self.assertEqual(report["stdout"], "ok")
            self.assertEqual(report["collected"], [str(dst)])
            self.assertEqual(dst.read_bytes(), payload)

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(roundtrip, (0, 37)))

    def test_cancellation(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(sig=sig):
                rc, report = self.cli(self.root / sig.name, '--', 'sh', '-c',
                                      'echo guest-ready; sleep 25', cancel=sig)
                self.assertEqual(rc, 128 + sig, report)
                self.assertEqual(report['phase'], 'command')
                self.assertEqual(report['error']['code'], 'cancelled')
                self.assertIsNone(report['returncode'])

    def test_command_timeout(self):
        rc, report = self.cli(self.root / "timeout", "--timeout", "1", "--", "sleep", "10")
        self.assertEqual(rc, 124, report)
        self.assertFalse(report["ok"])
        self.assertIsNone(report["returncode"])
        self.assertEqual(report["phase"], "command")
        self.assertEqual(report["error"]["code"], "timeout")


if __name__ == "__main__":
    unittest.main()
