"""VMGroup tests: no QEMU, system process reads, real signals or networking."""
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, mock_open, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import vmkit


class GroupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).absolute()
        self.base = self.root / "base.raw"
        self.base.touch()
        self.logs = self.root / "logs"
        self.disks = self.root / "disks"
        self.pidfile = self.logs / "vms.pid"
        self.state = self.logs / "vms.json"
        self.g = self.group()
        self.spec = {"a": {"nics": []}}
        self.proc = Mock(pid=1234)
        self.proc.poll.return_value = None
        self.mock("sys.stdout", new=io.StringIO())
        self.mock("vmkit.subprocess.run")
        self.popen = self.mock("vmkit.subprocess.Popen", side_effect=self.spawn)
        self.remote = self.mock("vmkit._stop_group_pid")
        # Stand in for QEMU taking over the pre-bound descriptors.
        self.listen = self.mock('vmkit.socket.socket.getsockopt', return_value=1)

    def mock(self, target, **kwargs):
        context = patch(target, **kwargs)
        self.addCleanup(context.stop)
        return context.start()

    def group(self):
        return vmkit.VMGroup(self.base, self.disks, self.logs)

    def spawn(self, args, **kwargs):
        if args[args.index("-name") + 1] == "b":
            raise OSError("start failed")
        return self.proc

    def assert_clean(self):
        self.assertFalse(self.state.exists())
        self.assertFalse(self.pidfile.exists())
        self.assertFalse(list(self.disks.glob("*.raw")))
        self.assertFalse(list(self.logs.glob("*.sock")))
        self.assertTrue(self.base.exists())

    def test_serial_startup_errors(self):
        self.mock("vmkit.subprocess.Popen", return_value=self.proc)
        self.proc.poll.return_value = 9
        with self.assertRaisesRegex(RuntimeError, r"a: serial socket: QEMU exited early .*rc=9.*a.qemu.log"):
            self.g.launch(self.spec)
        self.assert_clean()
        self.proc.poll.return_value = None
        self.listen.return_value = 0
        with patch("vmkit.time.monotonic", side_effect=[0, 6]):
            with self.assertRaisesRegex(vmkit.Timeout, "a: serial socket: timeout.*a.qemu.log"):
                self.g.launch(self.spec)
        self.assert_clean()

    def test_build_connect_timeout(self):
        vm = vmkit.QemuVM("builder", log_path="build.qemu.log")
        vm.proc = self.proc
        for error in (FileNotFoundError, ConnectionRefusedError):
            with self.subTest(error=error), patch("vmkit.socket.socket") as sock, \
                    patch("vmkit.time.monotonic", side_effect=[0, 31]):
                sock.return_value.connect.side_effect = error
                with self.assertRaisesRegex(vmkit.Timeout, "serial connect: timeout.*build.qemu.log"):
                    vmkit._build_login(vm, vmkit.Console("dummy"))

    def test_build_login_errors(self):
        vm = vmkit.QemuVM("builder", log_path="build.qemu.log")
        vm.proc = self.proc
        con = vmkit.Console("dummy")
        with patch("vmkit.socket.socket") as sock:
            vm.proc.poll.return_value = 2
            with self.assertRaisesRegex(RuntimeError, "builder: serial connect: QEMU.*rc=2.*build.qemu.log"):
                vmkit._build_login(vm, con)
            sock.assert_not_called()
        with patch.object(con, "connect"), patch.object(con, "send"), patch.object(con, "_drain"):
            vm.proc.poll.return_value = 3
            with self.assertRaisesRegex(RuntimeError, "builder: guest login: QEMU.*rc=3.*build.qemu.log"):
                vmkit._build_login(vm, con)
            vm.proc.poll.return_value = None
            with patch("vmkit.login_alpine", side_effect=vmkit.Timeout("tail=boot")):
                with self.assertRaisesRegex(vmkit.Timeout, "guest login: guest readiness timeout.*build.qemu.log.*tail=boot"):
                    vmkit._build_login(vm, con)
        self.assertIsNone(con._startup_check)

    def test_partial_launch(self):
        with self.assertRaisesRegex(OSError, "start failed"):
            self.g.launch({**self.spec, "b": {"nics": []}})
        self.proc.terminate.assert_called_once()
        self.proc.wait.assert_called_once()
        self.remote.assert_not_called()
        self.assert_clean()
        self.g.stop()

    def test_gate_aborts_when_pid_save_fails(self):
        original = self.g._save
        def save():
            rec = self.g._members.get('a')
            if rec and rec['pid']:
                persisted = json.loads(self.state.read_text())['members']['a']
                self.assertEqual(persisted['phase'], 'creating')
                self.assertTrue(persisted['sock'])
                raise OSError('cannot save pid')
            original()
        with patch.object(self.g, '_save', side_effect=save), patch('vmkit.os.write') as write:
            with self.assertRaisesRegex(OSError, 'cannot save pid'):
                self.g.launch(self.spec)
            self.assertFalse(any(call.args[1] == b'1' for call in write.call_args_list))
        self.proc.wait.assert_called_once()
        self.assert_clean()

    def test_legacy_unknown_process_is_not_cleaned(self):
        self.g.launch(self.spec)
        self.g.vms['a'].logf.close()
        data = json.loads(self.state.read_text())
        rec = data['members']['a']
        rec.update(pid=None, sock=None)
        del rec['phase']
        self.state.write_text(json.dumps(data))
        (self.logs / 'a.sock').unlink()
        with self.assertRaisesRegex(RuntimeError, 'cannot verify'):
            self.group().stop()
        self.assertTrue((self.disks / 'a.raw').exists())
        self.assertTrue(self.state.exists())
        self.remote.assert_not_called()

    def test_recheck_prior_members(self):
        second = Mock(pid=2345)
        second.poll.return_value = None
        def start(*args, **kw):
            if 'b' in args[0]:
                self.proc.poll.return_value = 1
                return second
            return self.proc
        with patch('vmkit.subprocess.Popen', side_effect=start):
            with self.assertRaisesRegex(RuntimeError, 'a: group completion'):
                self.g.launch({**self.spec, 'b': {'nics': []}})
        second.wait.assert_called_once()
        self.assert_clean()

    def test_cli_stop(self):
        self.g.launch(self.spec)
        self.g.vms["a"].logf.close()
        self.assertEqual(self.pidfile.read_text(), "a 1234\n")
        token = json.loads(self.state.read_text())["members"]["a"]["uuid"]
        spec = self.root / "group.json"
        spec.write_text(json.dumps(dict(base_raw=str(self.base), disks_dir=str(self.disks),
                                        logs_dir=str(self.logs), vms=self.spec)))
        with patch.object(sys, "argv", ["vmkit.py", "stop", str(spec)]):
            self.assertEqual(vmkit._cli(), 0)
            self.assertEqual(vmkit._cli(), 0)
        self.remote.assert_called_once_with(1234, token, "a")
        self.assert_clean()

    def test_retry_after_failed_rollback(self):
        self.proc.terminate.side_effect = PermissionError("denied")
        with self.assertRaisesRegex(RuntimeError, "start failed.*denied"):
            self.g.launch({**self.spec, "b": {"nics": []}})
        self.assertTrue(self.pidfile.exists())
        self.assertTrue((self.disks / "a.raw").exists())
        self.remote.side_effect = PermissionError("denied")
        with self.assertRaisesRegex(RuntimeError, "denied"):
            self.group().stop()
        self.remote.side_effect = None
        self.group().stop()
        self.assert_clean()

    def test_existing_files_and_unsafe_names(self):
        for path in (self.disks / "a.raw", self.logs / "a.sock", self.pidfile, self.state):
            with self.subTest(path=path):
                path.write_text("existing")
                with self.assertRaises(FileExistsError):
                    self.g.launch(self.spec)
                self.assertEqual(path.read_text(), "existing")
                path.unlink()
        with self.assertRaises(ValueError):
            self.g.launch({"../base": {"nics": []}})
        self.assert_clean()

    def test_nic_config_validated_before_start(self):
        nic = {'netdev': 'user,id=n0', 'mac': '52:54:00:00:00:01'}
        invalid = {
            'missing nics': {'a': {}},
            'null nics': {'a': {'nics': None}},
            'non-list nics': {'a': {'nics': nic}},
            'missing mac': {'a': {'nics': [{'netdev': 'user,id=n0'}]}},
            'invalid mac': {'a': {'nics': [{'netdev': 'user,id=n0', 'mac': '52:54:00:00:00:a'}]}},
            'duplicate mac': {'a': {'nics': [dict(nic)]}, 'b': {'nics': [dict(nic)]}},
            'case-insensitive duplicate mac': {
                'a': {'nics': [{'netdev': 'user,id=n0', 'mac': '52:54:00:00:00:0A'}]},
                'b': {'nics': [{'netdev': 'user,id=n0', 'mac': '52:54:00:00:00:0a'}]},
            },
            'second vm invalid': {'a': {'nics': []}, 'b': {'nics': [{'netdev': 'user,id=n0'}]}},
        }
        for label, spec in invalid.items():
            with self.subTest(label=label), self.assertRaises(ValueError):
                self.g.launch(spec)
            self.popen.assert_not_called()
            self.assert_clean()

    def test_foreign_disk_and_group(self):
        self.g.launch(self.spec)
        self.g.vms["a"].logf.close()
        with self.assertRaisesRegex(RuntimeError, "ownership"):
            vmkit.VMGroup(self.base, self.root / "other", self.logs).stop()
        self.remote.assert_not_called()
        disk = self.disks / "a.raw"
        disk.rename(self.disks / "old")
        disk.write_text("foreign")
        with self.assertRaisesRegex(RuntimeError, "ownership"):
            self.group().stop()
        self.assertEqual(disk.read_text(), "foreign")
        disk.unlink()
        self.group().stop()
        self.remote.assert_called_once()
        self.assert_clean()

    def test_pidfile_alone(self):
        self.pidfile.write_text("a 1234\n")
        with self.assertRaisesRegex(RuntimeError, "ownership"):
            self.group().stop()
        self.remote.assert_not_called()
        self.assertTrue(self.pidfile.exists())


class OwnershipTests(unittest.TestCase):
    @patch("vmkit.os.close")
    @patch("vmkit.os.pidfd_open", return_value=42)
    @patch("vmkit.signal.pidfd_send_signal")
    @patch("vmkit.select.select")
    def test_same_name_foreign_uuid(self, poll, send, pidfd, close):
        poll.return_value = ([], [], [])
        args = b"qemu-system-x86_64\0-name\0a\0-uuid\0other\0"
        with patch("builtins.open", mock_open(read_data=args)):
            with self.assertRaisesRegex(RuntimeError, "ownership"):
                vmkit._stop_group_pid(1234, "ours", "a")
        send.assert_not_called()
        close.assert_called_once_with(42)
        poll.side_effect = [([], [], []), ([], [], []), ([42], [], [])]
        with patch("builtins.open", mock_open(read_data=args)):
            vmkit._stop_group_pid(1234, "other", "a")
        send.assert_called_once_with(42, vmkit.signal.SIGTERM)


if __name__ == "__main__":
    unittest.main()
