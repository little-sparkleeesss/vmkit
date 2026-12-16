"""Mocked persistent serial lifecycle. No VM, sockets, signals or procfs reads."""
import io
import json
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import vmkit


class InstanceTests(unittest.TestCase):
    def mock(self, name, **kwargs):
        p = patch(name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir='.')
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name).absolute()
        self.sock = self.directory / 'dev.sock'
        self.disk = self.directory / 'dev.qcow2'
        self.state = self.directory / 'dev.vmkit.json'
        self.mock('sys.stdout', new=io.StringIO())
        self.mock('sys.stderr', new=io.StringIO())
        self.mock('vmkit.load_image', return_value=dict(transport='serial', disk='base.raw',
                                                       format='raw', memory=512, cpus=2))
        self.overlay = self.mock('vmkit.create_overlay')
        self.login = self.mock('vmkit._build_login')
        self.stop = self.mock('vmkit._stop_group_pid')
        self.proc = Mock(pid=1234)
        self.proc.poll.return_value = None
        self.spawn = self.mock('vmkit.subprocess.Popen', side_effect=self.start)
        identity = vmkit.VMGroup._identity
        self.mock('vmkit.VMGroup._identity', side_effect=lambda p, kind:
                  identity(p, stat.S_IFREG if kind == stat.S_IFSOCK else kind))

    def start(self, *args, **kwargs):
        self.sock.touch()
        return self.proc

    def cli(self, action, name='dev'):
        args = ['up', 'alpine', '--name', name] if action == 'up' else ['down', name]
        with patch.object(sys, 'argv', ['vmkit.py', *args, '--dir', str(self.directory)]):
            return vmkit._cli()

    def assert_clean(self):
        for path in (self.sock, self.disk, self.state):
            self.assertFalse(path.exists())

    def test_roundtrip(self):
        self.assertEqual(self.cli('up'), 0)
        self.login.assert_called_once()
        record = json.loads(self.state.read_text())
        self.assertTrue(record['ready'])
        cmd = self.spawn.call_args.args[0]
        self.assertEqual(cmd[cmd.index('-uuid') + 1], record['uuid'])
        self.assertEqual(cmd[cmd.index('-nic') + 1], 'none')
        self.assertEqual(self.cli('up'), 125)
        self.spawn.assert_called_once()
        self.assertEqual(self.cli('down'), 0)
        self.assertEqual(self.cli('down'), 0)
        self.stop.assert_called_once_with(1234, record['uuid'], 'dev')
        self.assert_clean()
        self.assertTrue((Path(record['logs']) / 'serial.log').exists())

    def test_rollback(self):
        self.login.side_effect = vmkit.Timeout('boot')
        self.assertEqual(self.cli('up'), 124)
        self.proc.terminate.assert_called_once()
        self.proc.wait.assert_called_once()
        self.assert_clean()
        self.assertTrue(list(self.directory.glob('dev-*/qemu.log')))
        self.overlay.side_effect = OSError('full')
        self.assertEqual(self.cli('up'), 125)
        self.assert_clean()

    def test_conflicts(self):
        for path in (self.state, self.disk, self.sock):
            path.write_text('keep')
            self.assertEqual(self.cli('up'), 125)
            self.assertEqual(self.cli('down'), 125)
            self.assertEqual(path.read_text(), 'keep')
            path.unlink()
        with vmkit._directory_lock(self.directory):
            self.assertEqual(self.cli('up'), 125)
        with self.assertRaises(SystemExit):
            self.cli('up', '../dev')
        self.spawn.assert_not_called()
        self.stop.assert_not_called()

    def test_retry(self):
        self.assertEqual(self.cli('up'), 0)
        self.stop.side_effect = RuntimeError('stale PID')
        self.assertEqual(self.cli('down'), 125)
        self.assertTrue(self.disk.exists())
        self.stop.side_effect = None
        self.disk.rename(self.directory / 'old')
        self.disk.write_text('foreign')
        self.assertEqual(self.cli('down'), 125)
        self.assertEqual(self.disk.read_text(), 'foreign')
        self.assertIsNone(json.loads(self.state.read_text())['pid'])
        self.disk.unlink()
        self.assertEqual(self.cli('down'), 0)
        self.assertEqual(self.stop.call_count, 2)
        self.assert_clean()


if __name__ == '__main__':
    unittest.main()
