"""Disposable VM tests using mocked QEMU, overlay creation and serial I/O."""
import base64
import io
import os
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import vmkit


class RunTests(unittest.TestCase):
    def mock(self, name, **kwargs):
        ctx = patch(name, **kwargs)
        self.addCleanup(ctx.stop)
        return ctx.start()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).absolute()
        self.mock("vmkit.tempfile.tempdir", new=str(self.root))
        self.spec = dict(disk="base.raw", format="raw", transport="serial", cpus=2, memory=512)
        self.mock("vmkit.load_image", return_value=self.spec)
        self.overlay = self.mock("vmkit.create_overlay", side_effect=lambda base, path, **kw: Path(path).touch())
        self.proc = Mock()
        self.proc.poll.return_value = None
        self.popen = self.mock("vmkit.subprocess.Popen", return_value=self.proc)
        self.login = self.mock("vmkit._build_login")
        self.send = self.mock("vmkit.Console.sendline")
        self.read = self.mock("vmkit.Console.read_until", side_effect=self.reply)
        self.rc = 0
        self.out = self.mock("sys.stdout", new=io.StringIO())
        self.err = self.mock("sys.stderr", new=io.StringIO())

    def reply(self, end, timeout):
        line = self.send.call_args.args[0]
        token = end.split(b":")[0]
        return (b"SHELL> " + line.encode() + b"\r\n" + token + b":begin\r\n  out\r\ntext"
                + token + b":end:" + str(self.rc).encode() + b"\r\n")

    def make_guest(self):
        return vmkit.Guest(Mock(proc=self.proc), vmkit.Console("unused"), "unused")

    def assert_virtio_serial(self, cmd):
        self.assertEqual(cmd[cmd.index("-nic") + 1], "none")
        self.assertNotIn("-netdev", cmd)
        self.assertTrue(any("virtio-serial" in arg for arg in cmd), cmd)
        self.assertEqual(cmd[cmd.index('-serial') + 1], 'chardev:vmkit_uart')
        sockets = []
        for i, arg in enumerate(cmd[:-1]):
            if arg == "-chardev":
                spec = cmd[i + 1]
                if spec.startswith(("socket,id=vmkit_uart,", "socket,id=transfer,",
                                    "socket,id=qga,")) and "path=" in spec:
                    sockets.append(spec.split("path=", 1)[1].split(",", 1)[0])
        self.assertTrue(sockets, f"expected a Unix socket file chardev: {cmd}")
        self.assertEqual(len(set(sockets)), 3, cmd)
        self.assertIn('virtserialport,chardev=qga,name=org.qemu.guest_agent.0', cmd)

    def cli(self, *args):
        with patch.object(sys, "argv", ["vmkit.py", "run", "demo", "--timeout", "7", "--", *args]):
            return vmkit._cli()

    def test_success(self):
        args = ["printf", "%s", "' \" $", "", "a\nb", "--help"]
        self.assertEqual(self.cli(*args), 0)
        self.assertEqual(self.out.getvalue(), "  out\ntext")
        self.assertEqual(self.err.getvalue(), "")
        self.assertEqual(self.read.call_args.kwargs["timeout"], 7)
        line = self.send.call_args.args[0]
        encoded = re.search(r"printf %s (\S+)", line).group(1)
        self.assertEqual(base64.b64decode(encoded).decode(), shlex.join(args) + ".")
        cmd = self.popen.call_args.args[0]
        self.assert_virtio_serial(cmd)
        self.assertEqual(cmd.count("-drive"), 1)
        self.assertNotIn("-daemonize", cmd)
        self.proc.wait.assert_called_once()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_direct_kernel(self):
        kernel = self.root / 'kernel file'
        initrd = self.root / 'initrd'
        for path in (kernel, initrd):
            path.write_bytes(b'mock')
        args = 'root=LABEL=test ro console=ttyS0'
        rc, report = self.json_run('--kernel', str(kernel), '--initrd', str(initrd), '--append', args)
        self.assertEqual(rc, 0, report)
        cmd = self.popen.call_args.args[0]
        for flag, value in [('-kernel', str(kernel)), ('-initrd', str(initrd)), ('-append', args), ('-nic', 'none')]:
            self.assertEqual(cmd[cmd.index(flag) + 1], value)
        self.assertIn('-drive', cmd)
        self.assertIn('-serial', cmd)
        self.assert_virtio_serial(cmd)
        with vmkit.vm('demo', kernel=kernel, append=args):
            cmd = self.popen.call_args.args[0]
            self.assertNotIn('-initrd', cmd)
            self.assert_virtio_serial(cmd)
        self.assertEqual(set(self.root.iterdir()), {kernel, initrd})

    def test_kernel_preflight(self):
        kernel = self.root / 'kernel'
        kernel.write_bytes(b'mock')
        empty = self.root / 'empty'
        empty.touch()
        for options in [('--initrd', str(empty)), ('--append', 'test'), ('--kernel', str(kernel)),
                        ('--kernel', str(kernel), '--append', ' '),
                        ('--kernel', str(self.root / 'missing'), '--append', 'console=ttyS0'),
                        ('--kernel', str(kernel), '--initrd', str(empty), '--append', 'console=ttyS0')]:
            with self.subTest(options=options):
                rc, report = self.json_run(*options)
                self.assertEqual(rc, 125)
                self.assertEqual(report['cleanup'], 'not_needed')
        self.popen.assert_not_called()
        self.overlay.assert_not_called()

    def json_run(self, *options):
        self.out.seek(0)
        self.out.truncate()
        with patch.object(sys, "argv", ["vmkit.py", "run", "demo", "--json", *options, "--", "test"]):
            rc = vmkit._cli()
        return rc, json.loads(self.out.getvalue())

    def test_json_guest_status(self):
        for self.rc in (0, 124, 125):
            rc, report = self.json_run()
            self.assertEqual(rc, self.rc)
            self.assertEqual(report["returncode"], self.rc)
            self.assertEqual(report["ok"], rc == 0)
            self.assertEqual(report["phase"], "completed")
            self.assertEqual(report["stdout"], "  out\ntext")
            self.assertIsNone(report["error"])
            self.assertEqual(report["cleanup"], "completed")
            self.assertEqual(set(report["logs"]), {"qemu", "serial"} if rc else set())

    def test_json_failures(self):
        self.login.side_effect = vmkit.Timeout("boot")
        rc, report = self.json_run()
        self.assertEqual((rc, report["phase"], report["error"]["code"]), (124, "login", "timeout"))
        self.assertIsNone(report["returncode"])
        self.login.side_effect = None
        self.rc = 7
        with patch.object(vmkit.Guest, "get", side_effect=[None, RuntimeError("failed")]):
            rc, report = self.json_run("--cp", "demo:/a", "one", "--cp", "demo:/b", "two")
        self.assertEqual((rc, report["phase"], report["error"]["code"]), (125, "collect", "infrastructure"))
        self.assertEqual(report["collected"], ["one"])
        self.assertEqual((report["returncode"], report["stdout"]), (7, "  out\ntext"))
        self.proc.wait.side_effect = subprocess.TimeoutExpired("qemu", 5)
        rc, report = self.json_run()
        self.assertEqual((rc, report["phase"], report["cleanup"]), (125, "cleanup", "failed"))
        self.assertEqual(report["returncode"], 7)
        self.spec["transport"] = "ssh"
        rc, report = self.json_run()
        self.assertEqual((rc, report["phase"], report["cleanup"]), (125, "image", "not_needed"))

    def setup_shares(self):
        self.mock('vmkit.os.geteuid', return_value=1000)
        self.mock('vmkit.os.getuid', return_value=1000)
        self.mock('vmkit.os.getgid', return_value=1001)
        self.which = self.mock('vmkit.shutil.which', return_value='virtiofsd')
        self.helpers = []
        def spawn(cmd, **kwargs):
            if '--socket-path' not in cmd:
                return self.proc
            Path(cmd[cmd.index('--socket-path') + 1]).touch()
            helper = Mock()
            helper.poll.return_value = None
            self.helpers.append(helper)
            return helper
        self.popen.side_effect = spawn
        self.src = self.root / 'inputs'
        self.src.mkdir()

    def test_share_preflight_checks_all_sources(self):
        self.setup_shares()
        other = self.root / 'other'
        other.mkdir()
        work = self.src / 'work'
        work.mkdir()
        alias = self.root / 'alias'
        alias.symlink_to(work)
        with self.assertRaisesRegex(ValueError, 'work directory'):
            vmkit._start_shares(None, alias, [(other, '/a'), (self.src, '/b')], None)
        self.popen.assert_not_called()

    def test_device_config(self):
        for spec in [dict(disks=['disk']), dict(disks=[dict(path='disk')]),
                     dict(disks=[dict(path='disk', format='raw', bus='ide')]),
                     dict(nics=[('user,id=n0', 'mac')]), dict(serial='none', serial_sock='x')]:
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                vmkit.QemuVM.from_spec('vm', spec)
        with self.assertRaises(TypeError):
            vmkit.QemuVM.from_spec('vm', {'meme': 512})

    def test_device_config_validation_details(self):
        disks = (d for d in [dict(path='disk', format='raw')])
        nics = (n for n in [dict(netdev='user,id=n0', mac='52:54:00:00:00:0A')])
        vm = vmkit.QemuVM('v', disks=disks, nics=nics)
        for _ in range(2):
            cmd = vm._cmd()
            self.assertEqual(cmd.count('-drive'), 1)
            self.assertEqual(cmd.count('-netdev'), 1)
            self.assertIn('mac=52:54:00:00:00:0A', ' '.join(cmd))
        with self.assertRaisesRegex(ValueError, r"disk\[1\].*path and format"):
            vmkit.QemuVM('v', disks=[{'path': 'a', 'format': 'raw'}, {'path': 'b'}])
        for nic in [{'netdev': 'user,id=n0', 'mac': '52:54:00:00:00:a'},
                    {'netdev': 'user,id=n0', 'mac': ''},
                    {'netdev': 'user,id=n0', 'mac': None},
                    {'netdev': 'user,id=n0', 'mac': 123},
                    {'netdev': 'noid'}]:
            with self.subTest(nic=nic), self.assertRaises(ValueError):
                vmkit.QemuVM('v', nics=[nic])

    def test_comma_values(self):
        cmd = vmkit.QemuVM('v', serial_sock='a,b', disks=[dict(path='c,d', format='raw')])._cmd()
        self.assertIn('file=c,,d,if=virtio,format=raw,index=0', cmd)
        self.assertIn('socket,id=vmkit_uart,path=a,,b,server=on,wait=off', cmd)
        self.assertIn('chardev:vmkit_uart', cmd)

    def test_dead_at_completion(self):
        with self.assertRaisesRegex(RuntimeError, 'completion'), vmkit.vm('demo'):
            self.proc.poll.return_value = 9
        self.assertLogsOnly()

    def test_signal_during_cleanup(self):
        self.proc.terminate.side_effect = lambda: vmkit.signal.getsignal(vmkit.signal.SIGTERM)(15, None)
        rc, report = self.json_run()
        self.assertEqual((rc, report['ok'], report['cleanup']), (0, True, 'completed'))

    def test_readonly_mounts(self):
        self.setup_shares()
        self.which.side_effect = [None, '/usr/libexec/virtiofsd']
        with patch.object(vmkit.Guest, 'run', return_value=Mock(returncode=0, stdout='ok')) as run:
            rc, report = self.json_run('-v', f'{self.src}:/mnt:ro', '-v', f'{self.src}:/data:ro')
            self.assertEqual(rc, 0, report)
            for i, helper in enumerate(self.helpers):
                cmd = self.popen.call_args_list[i].args[0]
                self.assertEqual(cmd[0], '/usr/libexec/virtiofsd')
                self.assertIn('--readonly', cmd)
                self.assertEqual(cmd[cmd.index('--sandbox') + 1], 'namespace')
                self.assertIn(':0:1000:1:', cmd)
                self.assertIn(':0:1001:1:', cmd)
                self.assertIn(f'mount -t virtiofs -o ro fs{i}', run.call_args_list[i].args[0])
                helper.wait.assert_called_once()
            self.assertEqual(len(self.helpers), 2)
            cmd = self.popen.call_args.args[0]
            self.assertIn('memory-backend-memfd,id=mem,size=512M,share=on', cmd)
            self.assert_virtio_serial(cmd)
            mount_chardevs = [arg for arg in cmd if arg.startswith('socket,id=fs')]
            self.assertEqual([arg.split('id=', 1)[1].split(',', 1)[0] for arg in mount_chardevs],
                             ['fs0', 'fs1'])
            for i in range(2):
                self.assertTrue(any(arg.startswith('vhost-user-fs-pci') and f'chardev=fs{i}' in arg
                                    and f'tag=fs{i}' in arg for arg in cmd), cmd)
            self.assertEqual(list(self.root.iterdir()), [self.src])

    def test_mount_preflight(self):
        self.setup_shares()
        link = self.root / 'link'
        link.symlink_to(self.src)
        for spec in (f'{self.src}:/mnt', f'{self.src}:/mnt:rw'):
            with self.assertRaises(SystemExit) as exc:
                self.json_run('-v', spec)
            self.assertEqual(exc.exception.code, 2)
        for spec in (f'{link}:/mnt:ro', f'{self.src}:/:ro', f'{self.src}:relative:ro'):
            self.assertEqual(self.json_run('-v', spec)[0], 125)
        with patch('vmkit.os.geteuid', return_value=0):
            self.assertEqual(self.json_run('-v', f'{self.src}:/mnt:ro')[0], 125)
        self.which.return_value = None
        rc, report = self.json_run('-v', f'{self.src}:/mnt:ro')
        self.assertEqual((rc, report['phase']), (125, 'mount'))
        self.assertIn('virtiofsd', report['error']['message'])
        self.popen.assert_not_called()

    def test_mount_failure_and_cancellation(self):
        self.setup_shares()
        with patch.object(vmkit.Guest, 'run', return_value=Mock(returncode=1)) as run:
            rc, report = self.json_run('-v', f'{self.src}:/mnt:ro')
            self.assertEqual((rc, report['phase']), (125, 'mount'))
            self.assertIn('fs0', report['logs'])
            self.assertIn('ls -A', run.call_args.args[0])
            run.assert_called_once()
        with patch.object(vmkit.Guest, 'run', side_effect=vmkit._RunCancelled(15)):
            self.assertEqual(self.json_run('-v', f'{self.src}:/mnt:ro')[0], 143)
        self.assertFalse(list(self.root.rglob('*.sock')))
        for helper in self.helpers:
            helper.wait.assert_called_once()

    def test_upload_failure_and_logs(self):
        path = self.root / "input"
        path.write_bytes(b"x")
        with patch.object(vmkit.Guest, "_transfer", side_effect=RuntimeError("upload failed")) as transfer:
            rc, report = self.json_run("--cp", str(path), "demo:/tmp/in", "--", "unexpected")
        self.assertEqual((rc, report["phase"], report["returncode"]), (125, "upload", None))
        self.assertEqual(report["error"]["code"], "infrastructure")
        self.assertFalse(report["ok"])
        self.assertEqual((report["stdout"], report["collected"]), ("", []))
        self.assertEqual(report["cleanup"], "completed")
        transfer.assert_called_once()
        self.send.assert_not_called()
        self.assertEqual(set(report["logs"]), {"qemu", "serial"})
        for value in report["logs"].values():
            self.assertTrue(Path(value).is_file())
        self.assertFalse(list(self.root.rglob("*.sock")))

    def test_upload_preflight_missing_source(self):
        path = self.root / "missing"
        rc, report = self.json_run("--cp", str(path), "demo:/tmp/in")
        self.assertEqual(rc, 125)
        self.assertEqual((report["phase"], report["returncode"], report["cleanup"]),
                         ("upload", None, "not_needed"))
        self.assertIn("local source not found", report["error"]["message"])
        self.popen.assert_not_called()
        self.overlay.assert_not_called()

    def test_upload_preflight_accepts_large_and_symlink(self):
        large = self.root / "large"
        with large.open("wb") as f:
            f.truncate(512 * 1024 * 1024 + 1)
        link = self.root / "link"
        link.symlink_to("missing")
        with patch.object(vmkit.Guest, "put") as put, \
                patch.object(vmkit.Guest, "run", return_value=Mock(returncode=0, stdout="ok")):
            rc, report = self.json_run("--cp", str(large), "demo:/tmp/large",
                                       "--cp", str(link), "demo:/tmp/link")
        self.assertEqual(rc, 0, report)
        self.assertEqual([c.args[0] for c in put.call_args_list], [str(large), str(link)])

    def test_custom_kernel_upload(self):
        kernel = self.root / "kernel"
        kernel.write_bytes(b"mock")
        path = self.root / "input"
        path.write_bytes(b"x" * 65536)
        with patch.object(vmkit.Guest, "put") as put, \
                patch.object(vmkit.Guest, "run", return_value=Mock(returncode=0, stdout="ok")):
            rc, report = self.json_run("--kernel", str(kernel), "--append", "console=ttyS0",
                                       "--cp", str(path), "demo:/tmp/input")
        self.assertEqual((rc, report["stdout"]), (0, "ok"))
        put.assert_called_once()
        self.assertEqual(str(put.call_args.args[0]), str(path))
        self.assertEqual(put.call_args.args[1], "/tmp/input")
        cmd = self.popen.call_args.args[0]
        self.assertEqual(cmd[cmd.index("-kernel") + 1], str(kernel))
        self.assertEqual(cmd[cmd.index("-append") + 1], "console=ttyS0")
        self.assertEqual(cmd.count("-drive"), 1)
        self.assert_virtio_serial(cmd)

    def test_upload_mode_removed(self):
        with self.assertRaises(SystemExit) as raised:
            self.json_run("--upload-mode", "serial")
        self.assertEqual(raised.exception.code, 2)
        self.popen.assert_not_called()

    def test_removed_transfer_flags(self):
        for flag, path in [('--copy', 'local:/in'), ('--collect', '/out:local')]:
            with patch.object(sys, 'argv', ['vmkit', 'run', 'demo', flag, path, '--', 'true']), \
                    patch.object(sys, 'stderr', io.StringIO()), self.assertRaises(SystemExit) as exc:
                vmkit._cli()
            self.assertEqual(exc.exception.code, 2)
        self.popen.assert_not_called()

    def test_copy(self):
        app, inp = str(self.root / 'app'), str(self.root / 'in')
        Path(app).touch()
        Path(inp).touch()
        with patch.object(vmkit.Guest, "put") as put, patch.object(sys, "argv", [
                "vmkit.py", "run", "demo", "--cp", app, "demo:/tmp/app", "--cp", inp, "demo:/tmp/in",
                "--", "/tmp/app", "/tmp/in"]):
            self.assertEqual(vmkit._cli(), 0)
            self.assertEqual([(str(c.args[0]), c.args[1]) for c in put.call_args_list],
                             [(app, "/tmp/app"), (inp, "/tmp/in")])
            self.send.reset_mock()
            put.side_effect = RuntimeError("upload failed")
            self.assertEqual(vmkit._cli(), 125)
            self.send.assert_not_called()
            Path(app).unlink()
            Path(inp).unlink()
            self.assertLogsOnly()

    def test_collect_cli(self):
        with patch.object(vmkit.Guest, "get") as get, patch.object(sys, "argv", [
                "vmkit.py", "run", "demo", "--cp", "demo:/tmp/a", "one", "--cp", "demo:/tmp/b", "two",
                "--", "false"]):
            self.rc = 7
            self.assertEqual(vmkit._cli(), 7)
            self.assertEqual([(c.args[0], str(c.args[1])) for c in get.call_args_list],
                             [("/tmp/a", "one"), ("/tmp/b", "two")])
            self.rc = 0
            get.side_effect = RuntimeError("collection failed")
            self.assertEqual(vmkit._cli(), 125)
            get.side_effect = vmkit.Timeout("collection timeout")
            self.assertEqual(vmkit._cli(), 124)

    def test_put_transfer(self):
        remote = "/tmp/a' $name"
        path = self.root / "input"
        path.write_bytes(bytes(range(256)) * 7)
        directory = self.root / "dir"
        directory.mkdir()
        link = self.root / "link"
        link.symlink_to(path)
        for local, kwargs, timeout in [(path, {"timeout": 12}, 12),
                                       (directory, {}, 900), (link, {}, 900)]:
            with self.subTest(local=local):
                seen = {}
                def record(remote_arg, local_arg, upload, t):
                    seen.update(remote=remote_arg, local=local_arg, upload=upload, timeout=t)
                guest = self.make_guest()
                with patch.object(guest, "_transfer", side_effect=record) as transfer:
                    guest.put(local, remote, **kwargs)
                transfer.assert_called_once()
                self.assertEqual((seen["remote"], seen["local"], seen["upload"], seen["timeout"]),
                                 (remote, str(local), True, timeout))
                self.assertFalse(guest.failed or guest.upload_failed or guest.collect_failed)

    def test_get_transfer(self):
        remote = "/tmp/name' $var"
        dst = self.root / "out"
        dst.write_bytes(b"existing")
        for local, kwargs, timeout in [(dst, {}, 900), (str(dst) + '/', {"timeout": 13}, 13)]:
            with self.subTest(local=local):
                seen = {}
                def record(remote_arg, local_arg, upload, t):
                    seen.update(remote=remote_arg, local=local_arg, upload=upload, timeout=t)
                guest = self.make_guest()
                with patch.object(guest, "_transfer", side_effect=record) as transfer:
                    guest.get(remote, local, **kwargs)
                transfer.assert_called_once()
                self.assertEqual((seen["remote"], seen["local"], seen["upload"], seen["timeout"]),
                                 (remote, str(dst), False, timeout))
                self.assertFalse(guest.failed or guest.upload_failed or guest.collect_failed)

    def test_transfer_validation(self):
        path = self.root / "input"
        path.write_bytes(b"data")
        directory = self.root / "dir"
        directory.mkdir()
        link = self.root / "link"
        link.symlink_to(path)
        dangling = self.root / "dangling"
        dangling.symlink_to(self.root / "missing-target")
        existing = self.root / "existing"
        existing.write_bytes(b"keep")
        guest = self.make_guest()
        invalid = [
            (guest.put, (path, "relative")),
            (guest.put, (path, "/tmp/")),
            (guest.put, (path, "/tmp/.")),
            (guest.put, (path, "/tmp/with\0nul")),
            (guest.put, (self.root / "missing", "/tmp/out")),
            (guest.get, ("relative", self.root / "out")),
            (guest.get, ("/tmp/", self.root / "out")),
            (guest.get, ("/tmp/..", self.root / "out")),
            (guest.get, ("/tmp/with\0nul", self.root / "out")),
            (guest.get, ("/tmp/in", "")),
            (guest.get, ("/tmp/in", self.root / "with\0nul")),
            (guest.get, ("/tmp/in", self.root / "out" / "..")),
        ]
        for method, args in invalid:
            with self.subTest(method=method.__name__, args=args):
                with patch.object(guest, "_transfer") as transfer:
                    with self.assertRaises(ValueError):
                        method(*args)
                    transfer.assert_not_called()
        for method, args in ((guest.put, (directory, "/tmp/out")),
                             (guest.put, (link, "/tmp/link")),
                             (guest.put, (dangling, "/tmp/dangling")),
                             (guest.get, ("/tmp/in", existing))):
            with self.subTest(valid=args), patch.object(guest, "_transfer") as transfer:
                method(*args)
                transfer.assert_called_once()
        for timeout in (0, -1, float("inf"), float("nan")):
            for method, args in ((guest.put, (path, "/tmp/out")),
                                 (guest.get, ("/tmp/in", self.root / "out"))):
                with self.subTest(timeout=timeout, method=method.__name__):
                    with patch.object(guest, "_transfer") as transfer:
                        with self.assertRaises(ValueError):
                            method(*args, timeout=timeout)
                        transfer.assert_not_called()

    def test_transfer_failures(self):
        path = self.root / "input"
        path.write_bytes(b"payload")
        guest = self.make_guest()
        seen = {}
        def fail(remote_arg, local_arg, upload, timeout):
            seen.update(local=local_arg, upload=upload)
            raise RuntimeError("transfer failed")
        with patch.object(guest, "_transfer", side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, "transfer failed"):
                guest.put(path, "/tmp/out")
        self.assertEqual(seen, {"local": str(path), "upload": True})
        self.assertTrue(guest.upload_failed and guest.failed)
        self.assertFalse(guest.collect_failed)

        guest = self.make_guest()
        dst = self.root / "out"
        seen = {}
        def partial(remote_arg, local_arg, upload, timeout):
            seen.update(local=local_arg, upload=upload)
            Path(local_arg).write_bytes(b"partial")
            raise vmkit.Timeout("transfer timeout")
        with patch.object(guest, "_transfer", side_effect=partial):
            with self.assertRaises(vmkit.Timeout):
                guest.get("/tmp/in", dst)
        self.assertEqual(seen, {"local": str(dst), "upload": False})
        self.assertEqual(dst.read_bytes(), b"partial")
        self.assertTrue(guest.collect_failed and guest.failed)
        self.assertFalse(guest.upload_failed)

    def test_no_upload_size_limit(self):
        path = self.root / "large"
        with path.open("wb") as f:
            f.truncate(512 * 1024 * 1024 + 1)
        guest = self.make_guest()
        with patch.object(guest, "_transfer") as transfer:
            guest.put(path, "/tmp/large")
            transfer.assert_called_once_with("/tmp/large", str(path), True, 900)
        self.assertFalse(guest.failed or guest.upload_failed or guest.collect_failed)

    def test_nonzero(self):
        self.rc = 127
        self.assertEqual(self.cli("false"), 127)
        self.assertEqual(self.out.getvalue(), "  out\ntext")
        self.assertIn("command failed", self.err.getvalue())
        self.assertLogsOnly()

    def assertLogsOnly(self):
        directory, = self.root.iterdir()
        self.assertEqual({f.name for f in directory.iterdir()}, {"qemu.log", "serial.log"})
        self.assertIn(str(directory), self.err.getvalue())

    def test_timeout(self):
        self.read.side_effect = vmkit.Timeout("test timeout")
        self.assertEqual(self.cli("sleep", "100"), 124)
        self.proc.terminate.assert_called_once()
        self.assertLogsOnly()

    def test_early_exit(self):
        self.login.side_effect = RuntimeError("QEMU exited early")
        self.assertEqual(self.cli("true"), 125)
        self.assertIn("login failed", self.err.getvalue())
        self.proc.wait.assert_called_once()
        self.assertLogsOnly()

    def test_failure_cleanup_removes_qga_and_transfer_sockets(self):
        def create_sockets(machine, con):
            directory = os.path.dirname(con.sock_path)
            for name in ('transfer.sock', 'qga.sock'):
                Path(directory, name).write_bytes(b'')

        self.login.side_effect = create_sockets
        with self.assertRaisesRegex(RuntimeError, 'boom'):
            with vmkit.vm('demo'):
                raise RuntimeError('boom')
        self.assertLogsOnly()
        self.assertFalse(list(self.root.rglob('*.sock')))

    def test_failed_cleanup_keeps_disk(self):
        self.proc.wait.side_effect = subprocess.TimeoutExpired("qemu", 5)
        self.assertEqual(self.cli("true"), 125)
        self.proc.kill.assert_called_once()
        self.assertTrue(list(self.root.glob("*/disk.qcow2")))
        self.assertIn("cleanup", self.err.getvalue())

    def test_ssh_refused(self):
        self.spec["transport"] = "ssh"
        self.assertEqual(self.cli("true"), 125)
        self.popen.assert_not_called()
        self.overlay.assert_not_called()

    def test_python_check(self):
        self.rc = 41
        with self.assertRaises(subprocess.CalledProcessError) as raised:
            with vmkit.vm("demo") as guest:
                guest.run("exit 41", check=True)
        self.assertEqual(raised.exception.returncode, 41)
        self.assertLogsOnly()

    def test_guest_run_validation_does_not_mark_failed(self):
        guest = self.make_guest()
        for command, timeout in [('true', 0), ({'echo': 'hello'}, 30), ('x' * 3000, 30)]:
            with self.subTest(command=type(command), timeout=timeout), self.assertRaises(ValueError):
                guest.run(command, timeout=timeout)
        self.assertFalse(guest.failed)
        self.send.assert_not_called()

    def test_guest_run_execution_failure_still_marks_failed(self):
        self.rc = 3
        guest = self.make_guest()
        with patch.object(vmkit, "_check_startup"):
            result = guest.run("false", timeout=10)
        self.assertEqual(result.returncode, 3)
        self.assertTrue(guest.failed)
        self.send.assert_called_once()


class FramingTests(unittest.TestCase):
    def test_split_exit_code(self):
        con = vmkit.Console("unused")
        machine = Mock()
        machine.proc.poll.return_value = None
        guest = vmkit.Guest(machine, con, "unused")
        chunks = iter([b"echo\nt:begin\r\nline\r\nt:end:1", b"27\r", b"\nSHELL> "])
        with patch.object(con, "sendline"), patch.object(vmkit.uuid, "uuid4", return_value=Mock(hex="t")), \
                patch.object(con, "_drain", side_effect=lambda _: con.buf.extend(next(chunks))):
            result = guest.run("exit 127")
        self.assertEqual((result.stdout, result.returncode), ("line\n", 127))
        self.assertEqual(con.buf, b"SHELL> ")


if __name__ == "__main__":
    unittest.main()
