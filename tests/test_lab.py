"""Mock QEMU, serial and overlay operations for lab lifecycle tests."""
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import vmkit


class LabTests(unittest.TestCase):
    def mock(self, target, **kw):
        ctx = patch(target, **kw)
        self.addCleanup(ctx.stop)
        return ctx.start()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir='.')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).absolute()
        self.mock('vmkit.tempfile.tempdir', new=str(self.root))
        self.mock('sys.stderr', new=io.StringIO())
        self.mock('vmkit.load_image', return_value=dict(transport='serial', disk='base', format='raw',
                                                      memory=256, cpus=1))
        self.mock('vmkit.create_overlay', side_effect=lambda base, path, **kw: Path(path).touch())
        self.procs = [Mock() for _ in range(5)]
        for proc in self.procs:
            proc.poll.return_value = None
        self.popen = self.mock('vmkit.subprocess.Popen', side_effect=self.procs)
        self.login = self.mock('vmkit._build_login')
        self.ends = [Mock() for _ in range(8)]
        for i, end in enumerate(self.ends):
            end.fileno.return_value = 10 + i
        self.pairs = self.mock('vmkit.socket.socketpair', side_effect=list(zip(self.ends[::2], self.ends[1::2])))

    def test_network(self):
        with vmkit.lab() as lab:
            a = lab.add('a', image='alpine', networks=['lan'])
            b = lab.add('b', image='alpine', networks=['lan', 'other'])
            c = lab.add('c', image='alpine', networks=['lan'])
            with self.assertRaises(RuntimeError):
                a.run('true')
            lab.start()
            calls = self.popen.call_args_list
            self.assertEqual([c.kwargs['pass_fds'] for c in calls], [(10, 12, 14, 16), (11,), (13, 15), (17,)])
            for end in self.ends:
                self.assertTrue(end.close.called)
            hub = calls[0].args[0]
            self.assertEqual([a for a in hub if a.startswith('hubport,')],
                             [f'hubport,id=h{i},hubid={lan},netdev=n{i}' for i, lan in enumerate((0, 0, 1, 0))])
            self.assertEqual(len(set(a.macs + b.macs + c.macs)), 4)
            cmd = calls[2].args[0]
            self.assertLess(cmd.index('socket,id=n1,fd=13'), cmd.index('socket,id=n2,fd=15'))
            self.assertNotIn('-nic', cmd)
            self.assertEqual(b.networks, ('lan', 'other'))
            with patch.object(vmkit.Guest, 'run', return_value=42) as run:
                self.assertEqual(c.run('true', check=True), 42)
                run.assert_called_once_with('true', check=True)
            with self.assertRaises(RuntimeError):
                lab.start()
        with self.assertRaises(RuntimeError):
            a.run('false')
        for proc in self.procs[:4]:
            proc.wait.assert_called_once()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_no_network(self):
        with vmkit.lab() as lab:
            lab.add('solo', image='alpine')
            with self.assertRaises(ValueError):
                lab.add('solo', image='alpine')
            lab.start()
            self.pairs.assert_not_called()
            self.popen.assert_called_once()
            cmd = self.popen.call_args.args[0]
            self.assertEqual(cmd[cmd.index('-nic') + 1], 'none')

    def test_rollback(self):
        self.login.side_effect = [None, vmkit.Timeout('boot')]
        with self.assertRaises(vmkit.Timeout), vmkit.lab() as lab:
            for n in ('a', 'b', 'c'):
                lab.add(n, image='alpine', networks=['lan'])
            lab.start()
        for proc in self.procs[:3]:
            proc.wait.assert_called_once()
        for end in self.ends[:6]:
            self.assertTrue(end.close.called)
        self.assertFalse(list(self.root.rglob('*.qcow2')))
        self.assertTrue(list(self.root.glob('vmkit-hub-*.log')))

    def test_first_node_dies_while_second_boots(self):
        def login(machine, con):
            if machine.name == 'b':
                self.procs[0].poll.return_value = 9
        self.login.side_effect = login
        with self.assertRaisesRegex(RuntimeError, 'a: lab completion'), vmkit.lab() as lab:
            for name in ('a', 'b'):
                lab.add(name, image='alpine')
            lab.start()
        self.procs[1].wait.assert_called_once()
        self.assertEqual(len(list(self.root.glob('*/qemu.log'))), 2)

    def test_hub_failure(self):
        with self.assertRaisesRegex(RuntimeError, 'lab network'), vmkit.lab() as lab:
            node = lab.add('a', image='alpine', networks=['lan'])
            lab.start()
            self.procs[0].poll.return_value = 1
            node.run('true')
        self.procs[1].wait.assert_called_once()


if __name__ == '__main__':
    unittest.main()
