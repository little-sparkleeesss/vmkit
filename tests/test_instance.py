"""Mocked persistent lifecycle with local Unix sockets; no VM or procfs reads."""
import io
import json
import os
from pathlib import Path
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
        # Stand in for QEMU taking over the pre-bound descriptors.
        self.listen = self.mock('vmkit.socket.socket.getsockopt', return_value=1)

    def start(self, *args, **kwargs):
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
        logs = Path(record['logs'])
        self.assertTrue((logs / 'qga.sock').is_socket())
        self.assertEqual(record['qga'], vmkit.VMGroup._identity(str(logs / 'qga.sock'), vmkit.stat.S_IFSOCK))
        cmd = self.spawn.call_args.args[0]
        self.assertEqual(cmd[cmd.index('-uuid') + 1], record['uuid'])
        self.assertEqual(cmd[cmd.index('-nic') + 1], 'none')
        self.assertIn('socket,id=qga,', ' '.join(cmd))
        self.assertIn('virtserialport,chardev=qga,name=org.qemu.guest_agent.0', cmd)
        self.assertEqual(self.cli('up'), 125)
        self.spawn.assert_called_once()
        self.assertEqual(self.cli('down'), 0)
        self.assertEqual(self.cli('down'), 0)
        self.stop.assert_called_once_with(1234, record['uuid'], 'dev')
        self.assert_clean()
        self.assertFalse((logs / 'qga.sock').exists())
        self.assertTrue((logs / 'serial.log').exists())

    def inspect(self, *args):
        with patch.object(sys, 'argv', ['vmkit.py', *args, '--dir', str(self.directory)]), \
                patch.object(sys, 'stdout', new_callable=io.StringIO) as out:
            return vmkit._cli(), out.getvalue()

    def test_ps(self):
        self.assertEqual(self.cli('up'), 0)
        (self.directory / 'other.pid').write_text('5678')
        (self.directory / 'bad.vmkit.json').write_text('{')
        with patch('vmkit._verified_pid') as verify, patch('vmkit.signal.pidfd_send_signal') as send:
            verify.return_value.__enter__.return_value = 45
            rc, text = self.inspect('ps', '--json')
            self.assertEqual(rc, 0)
            rows = json.loads(text)
            self.assertEqual([(r['name'], r['status']) for r in rows], [('bad', 'unknown'), ('dev', 'running')])
            verify.assert_called_once_with(1234, json.loads(self.state.read_text())['uuid'], 'dev')
            verify.return_value.__enter__.return_value = None
            self.assertIn('stopped', self.inspect('ps')[1])
            verify.side_effect = RuntimeError('foreign PID')
            self.assertEqual(json.loads(self.inspect('ps', '--json')[1])[1]['status'], 'unknown')
            send.assert_not_called()
        self.stop.assert_not_called()

    def test_reboot(self):
        self.assertEqual(self.cli('up'), 0)
        self.assertNotIn('-no-reboot', self.spawn.call_args.args[0])
        self.assertIn('-no-reboot', vmkit.QemuVM('default')._cmd())
        before = json.loads(self.state.read_text())
        def check_reboot(*args, **kwargs):
            self.assertEqual(json.loads(self.state.read_text())['ready'], False)
            self.assertEqual(json.loads(self.inspect('ps', '--json')[1])[0]['status'], 'starting')
        with patch('vmkit._verified_pid') as verify, patch('vmkit.Console') as console, \
                patch('vmkit.login_alpine') as login, patch.object(vmkit.Guest, 'run') as run:
            verify.return_value.__enter__.return_value = 42
            run.side_effect = [Mock(returncode=0, stdout=str(vmkit.uuid.uuid4())) for _ in range(2)]
            console.return_value.sendline.side_effect = check_reboot
            self.assertEqual(self.inspect('reboot', 'dev', '--timeout', '30')[0], 0)
            self.assertEqual(run.call_count, 2)
            self.assertFalse(login.call_args.kwargs['wake'])
            console.return_value.close.assert_called_once()
        self.assertEqual(json.loads(self.state.read_text()), before)
        self.spawn.assert_called_once()
        self.overlay.assert_called_once()
        self.stop.assert_not_called()

    def test_reboot_failure_preserves_state(self):
        for error, expected in [(vmkit.Timeout('boot'), 124), (None, 125)]:
            self.assertEqual(self.cli('up'), 0)
            with patch('vmkit._verified_pid') as verify, patch('vmkit.Console') as console, \
                    patch('vmkit.login_alpine'), patch.object(vmkit.Guest, 'run') as run:
                verify.return_value.__enter__.return_value = 42
                run.return_value = Mock(returncode=0, stdout=str(vmkit.uuid.uuid4()))
                console.return_value.read_until.side_effect = error
                self.assertEqual(self.inspect('reboot', 'dev')[0], expected)
                self.assertFalse(json.loads(self.state.read_text())['ready'])
                self.assertTrue(self.disk.exists())
                self.assertEqual(self.cli('down'), 0)
                self.assert_clean()

    def test_reboot_rejects_foreign_or_legacy(self):
        self.assertEqual(self.cli('up'), 0)
        with patch('vmkit._verified_pid', side_effect=RuntimeError('foreign PID')), patch('vmkit.Console') as con:
            self.assertEqual(self.inspect('reboot', 'dev')[0], 125)
            info = json.loads(self.state.read_text())
            del info['rebootable']
            self.state.write_text(json.dumps(info))
            self.assertEqual(self.inspect('reboot', 'dev')[0], 125)
            con.assert_not_called()

    def test_gc_preview_apply(self):
        self.assertEqual(self.cli('up'), 0)
        logs = Path(json.loads(self.state.read_text())['logs'])
        other = [self.directory / f for f in ('vms.json', 'vms.pid', 'other.sock', 'other.qcow2')]
        for path in other:
            path.write_text('keep')
        with patch('vmkit._verified_pid') as verify, patch('vmkit.signal.pidfd_send_signal') as send:
            verify.return_value.__enter__.return_value = None
            rc, text = self.inspect('gc', '--json')
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(text), [dict(name='dev', action='would_remove', reason=None)])
            self.assertTrue(all(p.exists() for p in (self.disk, self.sock, self.state)))
            with self.assertRaises(SystemExit):
                self.inspect('gc', '--app')
            self.sock.unlink()
            rc, text = self.inspect('gc', '--apply', '--json')
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(text)[0]['action'], 'removed')
            self.assert_clean()
            self.assertTrue((logs / 'serial.log').exists())
            self.assertTrue(all(p.read_text() == 'keep' for p in other))
            self.assertEqual(json.loads(self.inspect('gc', '--apply', '--json')[1]), [])
            send.assert_not_called()
            self.stop.assert_not_called()

    def test_gc_skips(self):
        self.assertEqual(self.cli('up'), 0)
        info = json.loads(self.state.read_text())
        def skipped():
            rc, text = self.inspect('gc', '--apply', '--json')
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(text)[0]['action'], 'skipped')
            self.assertTrue(all(p.exists() for p in (self.disk, self.sock, self.state)))
        with patch('vmkit._verified_pid') as verify:
            for raw in ('{', json.dumps(dict(info, starting=True)), json.dumps(dict(info, pid=None))):
                self.state.write_text(raw)
                skipped()
            verify.assert_not_called()
            self.state.write_text(json.dumps(info))
            verify.return_value.__enter__.return_value = 42
            skipped()
            verify.side_effect = RuntimeError('unknown')
            skipped()
            verify.side_effect = None
            verify.return_value.__enter__.return_value = None
            with vmkit._directory_lock(self.directory):
                skipped()
            with patch.object(vmkit._Instance, 'read', side_effect=[info, dict(info, uuid=str(vmkit.uuid.uuid4()))]):
                skipped()
            self.disk.rename(self.directory / 'saved')
            self.disk.write_text('foreign')
            skipped()
            self.assertEqual(self.disk.read_text(), 'foreign')
            self.stop.assert_not_called()

    def test_wait_concurrent_up(self):
        self.assertEqual(self.cli('up'), 0)
        record = json.loads(self.state.read_text())
        with patch.object(vmkit._Instance, 'read', side_effect=[FileNotFoundError(), record, record]), \
                patch('vmkit._verified_pid') as verify:
            verify.return_value.__enter__.return_value = 43
            self.assertEqual(self.inspect('wait', 'dev'), (0, ''))

    def test_wait(self):
        self.assertEqual(self.cli('up'), 0)
        with patch('vmkit._verified_pid') as verify, patch('vmkit.Console') as console, \
                patch('vmkit.signal.pidfd_send_signal') as send:
            verify.return_value.__enter__.return_value = 43
            self.assertEqual(self.inspect('wait', 'dev'), (0, ''))
            verify.side_effect = RuntimeError('foreign PID')
            self.assertEqual(self.inspect('wait', 'dev')[0], 125)
            verify.side_effect = None
            verify.return_value.__enter__.return_value = None
            self.assertEqual(self.inspect('wait', 'dev', '--for', 'stopped')[0], 0)
            console.assert_not_called()
            send.assert_not_called()

    def test_wait_down_and_timeout(self):
        self.assertEqual(self.cli('up'), 0)
        def remove(_):
            for path in (self.sock, self.disk, self.state):
                path.unlink()
        with patch('vmkit._verified_pid') as verify, patch('vmkit.time.sleep', side_effect=remove):
            verify.return_value.__enter__.return_value = 43
            self.assertEqual(self.inspect('wait', 'dev', '--for', 'stopped')[0], 0)
        with patch('vmkit.time.monotonic', side_effect=[0, 0, 0.1]), patch('vmkit.time.sleep') as sleep:
            self.assertEqual(self.inspect('wait', 'dev', '--timeout', '0.1')[0], 124)
            sleep.assert_called_once_with(0.1)
        self.disk.touch()
        self.assertEqual(self.inspect('wait', 'dev', '--for', 'stopped')[0], 125)

    def test_wait_replacement(self):
        self.assertEqual(self.cli('up'), 0)
        record = json.loads(self.state.read_text())
        replacement = dict(record, uuid=str(vmkit.uuid.uuid4()))
        with patch.object(vmkit._Instance, 'read', side_effect=[record, replacement]), \
                patch('vmkit._verified_pid') as verify:
            verify.return_value.__enter__.return_value = 43
            self.assertEqual(self.inspect('wait', 'dev')[0], 125)

    def test_inspect(self):
        self.assertEqual(self.cli('up'), 0)
        info = json.loads(self.state.read_text())
        info['keyfile'] = 'not-for-display'
        self.state.write_text(json.dumps(info))
        with patch('vmkit._verified_pid') as verify:
            verify.return_value.__enter__.return_value = 43
            rc, text = self.inspect('inspect', 'dev', '--json')
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(text), {
                'name': 'dev', 'image': 'alpine', 'status': 'running', 'pid': 1234,
                'socket': str(self.sock), 'disk': str(self.disk),
                'logs': {k: str(Path(info['logs']) / (k + '.log')) for k in ('serial', 'qemu')},
            })
            verify.return_value.__enter__.return_value = None
            rc, text = self.inspect('inspect', 'dev')
            self.assertEqual(rc, 0)
            self.assertIn('status: stopped', text)
            self.assertNotIn('not-for-display', text)
            self.assertNotIn(info['uuid'], text)
            verify.side_effect = RuntimeError('not-for-display')
            self.assertEqual(self.inspect('inspect', 'dev', '--json'), (125, ''))
            self.assertNotIn('not-for-display', sys.stderr.getvalue())
        self.stop.assert_not_called()

    def test_inspect_missing_and_invalid(self):
        self.assertEqual(self.inspect('inspect', 'dev', '--json'), (125, ''))
        self.assertIn('not found', sys.stderr.getvalue())
        self.assertEqual(self.cli('up'), 0)
        info = json.loads(self.state.read_text())
        info['logs'] = 'not-for-display'
        self.state.write_text(json.dumps(info))
        with patch('vmkit._verified_pid') as verify:
            verify.return_value.__enter__.return_value = None
            self.assertEqual(self.inspect('inspect', 'dev', '--json'), (125, ''))
        self.state.write_text('{')
        self.assertEqual(self.inspect('inspect', 'dev'), (125, ''))
        self.assertIn('invalid', sys.stderr.getvalue())
        self.assertNotIn('not-for-display', sys.stderr.getvalue())

    def test_logs(self):
        self.assertEqual(self.cli('up'), 0)
        logs = Path(json.loads(self.state.read_text())['logs'])
        (logs / 'qemu.log').write_text('one\ntwo\nthree')
        (logs / 'serial.log').write_text('first\n' + 'x' * 70000 + '\nlast\n')
        self.assertEqual(self.inspect('logs', 'dev', '--tail', '1'), (0, 'last\n'))
        self.assertEqual(self.inspect('logs', 'dev', '--tail', '2'), (0, 'x' * 70000 + '\nlast\n'))
        self.assertEqual(self.inspect('logs', 'dev', '--tail', '0'), (0, ''))
        self.assertEqual(self.inspect('logs', 'dev', '--qemu', '--tail', '2'), (0, 'two\nthree'))
        self.assertEqual(self.inspect('logs', 'dev', '--qemu'), (0, 'one\ntwo\nthree'))

    def test_logs_reject_links_and_foreign_paths(self):
        self.assertEqual(self.cli('up'), 0)
        info = json.loads(self.state.read_text())
        logs = Path(info['logs'])
        (logs / 'serial.log').unlink()
        (logs / 'serial.log').symlink_to('qemu.log')
        self.assertEqual(self.inspect('logs', 'dev'), (125, ''))
        logs.rename(self.directory / 'foreign')
        logs.symlink_to('foreign')
        self.assertEqual(self.inspect('logs', 'dev', '--qemu'), (125, ''))
        info['logs'] = str(self.directory / 'foreign')
        self.state.write_text(json.dumps(info))
        self.assertEqual(self.inspect('logs', 'dev', '--qemu'), (125, ''))
        self.state.rename(self.directory / 'record')
        self.state.symlink_to('record')
        self.assertEqual(self.inspect('logs', 'dev'), (125, ''))

    def test_qga_metadata_old_gc_and_cleanup(self):
        self.assertEqual(self.cli('up'), 0)
        info = json.loads(self.state.read_text())
        logs = Path(info['logs'])
        qga = logs / 'qga.sock'
        # Old metadata without the qga field is still accepted and cleaned up.
        old = dict(info)
        old.pop('qga')
        self.state.write_text(json.dumps(old))
        with patch('vmkit._verified_pid') as verify:
            verify.return_value.__enter__.return_value = None
            rc, text = self.inspect('gc', '--json')
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(text)[0]['action'], 'would_remove')
            self.assertEqual(self.cli('down'), 0)
        self.assert_clean()
        self.stop.assert_called_once_with(1234, info['uuid'], 'dev')

        # Replaced qga socket is rejected by gc and cleanup.
        self.stop.reset_mock()
        self.assertEqual(self.cli('up'), 0)
        info = json.loads(self.state.read_text())
        logs = Path(info['logs'])
        qga = logs / 'qga.sock'
        qga.rename(logs / 'old-qga.sock')
        qga.write_text('foreign')
        with patch('vmkit._verified_pid') as verify:
            verify.return_value.__enter__.return_value = None
            rc, text = self.inspect('gc', '--apply', '--json')
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(text)[0], dict(name='dev', action='skipped',
                                                       reason='unverified or busy'))
        info['qga'] = ['bad']
        self.state.write_text(json.dumps(info))
        self.assertEqual(self.cli('down'), 125)
        # Restore a valid old-format record; cleanup tolerates a missing qga file.
        info = json.loads(self.state.read_text())
        info.pop('qga')
        self.state.write_text(json.dumps(info))
        self.assertEqual(self.cli('down'), 0)
        self.stop.assert_called_once()
        self.assert_clean()
        self.assertTrue(qga.exists())

    def test_gc_apply_removes_qga_socket(self):
        self.assertEqual(self.cli('up'), 0)
        info = json.loads(self.state.read_text())
        qga = Path(info['logs']) / 'qga.sock'
        self.assertTrue(qga.is_socket())
        with patch('vmkit._verified_pid') as verify:
            verify.return_value.__enter__.return_value = None
            rc, text = self.inspect('gc', '--apply', '--json')
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(text)[0]['action'], 'removed')
        self.assertFalse(qga.exists())
        self.assert_clean()
        self.stop.assert_not_called()

    def test_qga_socket_ownership_conflict_skips_gc(self):
        self.assertEqual(self.cli('up'), 0)
        import socket as socket_module
        info = json.loads(self.state.read_text())
        logs = Path(info['logs'])
        qga = logs / 'qga.sock'
        replacement = socket_module.socket(socket_module.AF_UNIX, socket_module.SOCK_STREAM)
        self.addCleanup(replacement.close)
        replacement_path = logs / 'replacement.sock'
        replacement.bind(str(replacement_path))
        replacement.listen(1)
        os.replace(replacement_path, qga)
        with patch('vmkit._verified_pid') as verify:
            verify.return_value.__enter__.return_value = None
            rc, text = self.inspect('gc', '--apply', '--json')
            self.assertEqual(rc, 0)
            row = json.loads(text)[0]
            self.assertEqual(row['action'], 'skipped')
            self.assertIn('unverified', row['reason'])
            with self.assertRaisesRegex(RuntimeError, 'qga socket ownership changed'):
                vmkit._Instance('dev', self.directory)._qga_socket(info)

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

    def test_down_missing_or_replaced_logs(self):
        self.assertEqual(self.cli('up'), 0)
        logs = Path(json.loads(self.state.read_text())['logs'])
        moved = logs.rename(self.directory / 'moved')
        logs.mkdir()
        self.assertEqual(self.cli('down'), 125)
        logs.rmdir()
        logs.symlink_to(moved)
        self.assertEqual(self.cli('down'), 125)
        logs.unlink()
        self.assertEqual(self.cli('down'), 0)
        self.assert_clean()
        self.assertTrue((moved / 'transfer.sock').exists())
        self.assertTrue((moved / 'qga.sock').exists())
        self.stop.assert_called_once()

    def test_broken_diagnostic_does_not_skip_rollback(self):
        self.login.side_effect = vmkit.Timeout('login')
        with patch.object(sys.stderr, 'write', side_effect=BrokenPipeError()):
            self.assertEqual(self.cli('up'), 124)
        self.proc.wait.assert_called_once()
        self.assert_clean()

    def test_up_rejects_alias_before_creation(self):
        alias = self.directory / 'alias'
        alias.symlink_to(self.directory)
        with self.assertRaises(ValueError):
            vmkit._Instance('dev', alias / 'nested').up('alpine')
        self.assertFalse((self.directory / 'nested').exists())

    def test_late_signal_keeps_ready_instance(self):
        with vmkit._RunSignals() as signals:
            with patch('builtins.print', side_effect=lambda *a, **kw: signals.request(15, None)):
                vmkit._Instance('dev', self.directory).up('alpine', signals)
        self.assertTrue(json.loads(self.state.read_text())['ready'])
        self.assertEqual(self.cli('down'), 0)

    def test_recover_starting_with_registered_pid(self):
        self.assertEqual(self.cli('up'), 0)
        info = json.loads(self.state.read_text())
        info.update(starting=True, ready=False, phase='starting')
        self.state.write_text(json.dumps(info))
        self.assertEqual(self.cli('down'), 0)
        self.stop.assert_called_once_with(info['pid'], info['uuid'], 'dev')
        self.assert_clean()

    def test_pre_exec_recovery_and_ambiguous_legacy_record(self):
        self.assertEqual(self.cli('up'), 0)
        info = json.loads(self.state.read_text())
        info.update(starting=True, ready=False, pid=None)
        del info['phase']
        self.state.write_text(json.dumps(info))
        self.assertEqual(self.cli('down'), 125)
        self.assertTrue(self.disk.exists())
        info['phase'] = 'creating'
        self.state.write_text(json.dumps(info))
        self.assertEqual(self.inspect('wait', 'dev', '--for', 'stopped', '--timeout', '0.01')[0], 124)
        self.assertEqual(self.cli('down'), 0)
        self.stop.assert_not_called()
        self.assert_clean()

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
        self.assertEqual(self.inspect('wait', 'dev', '--for', 'stopped', '--timeout', '0.1')[0], 0)
        self.disk.unlink()
        self.assertEqual(self.cli('down'), 0)
        self.assertEqual(self.stop.call_count, 2)
        self.assert_clean()


if __name__ == '__main__':
    unittest.main()
