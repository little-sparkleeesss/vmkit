"""Disposable VM tests using mocked QEMU, overlay creation and serial I/O."""
import base64
import io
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
        self.assertEqual(cmd[cmd.index("-nic") + 1], "none")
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
        with vmkit.vm('demo', kernel=kernel, append=args):
            self.assertNotIn('-initrd', self.popen.call_args.args[0])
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
            rc, report = self.json_run("--collect", "/a:one", "--collect", "/b:two")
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
            self.assertEqual(cmd.count('-chardev'), 2)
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

    def test_disk_upload(self):
        src, empty = self.root / 'app', self.root / 'empty'
        data = bytes(range(256)) * 256 + b'!'
        src.write_bytes(data)
        src.chmod(0o751)
        empty.touch()
        def check_disk(*args):
            cmd = self.popen.call_args.args[0]
            self.assertEqual(cmd.count('-drive'), 2)
            disk, = self.root.glob('*/uploads.raw')
            self.assertIn(f'file={disk},if=virtio,format=raw,index=1,readonly=on', cmd)
            content = disk.read_bytes()
            self.assertEqual(len(content), 3 * 65536)
            self.assertEqual(content[65536:65536 + len(data)], data)
            self.marker = content[:32].decode()
        self.login.side_effect = check_disk
        with patch.object(vmkit.Guest, 'run', return_value=Mock(returncode=0, stdout='ok')) as run:
            rc, report = self.json_run('--cp', str(src), "demo:/tmp/a'b", '--cp', str(empty), 'demo:/tmp/z')
            self.assertEqual((rc, report['stdout']), (0, 'ok'))
            first, second, command = [c.args[0] for c in run.call_args_list]
            for part in (self.marker, '/sys/block/vdb/ro', 'chmod 711', shlex.quote("/tmp/a'b"),
                         vmkit.hashlib.sha256(data).hexdigest(), 'skip=1 count=2', 'head -c 65537'):
                self.assertIn(part, first)
            self.assertIn('head -c 0', second)
            self.assertIn(vmkit.hashlib.sha256(b'').hexdigest(), second)
            self.assertEqual(command, ['test'])
        self.assertFalse(list(self.root.rglob('uploads.raw')))

    def test_disk_failure_and_limits(self):
        path = self.root / 'input'
        path.write_bytes(b'x')
        args = ('--cp', str(path), 'demo:/tmp/in')
        with patch.object(vmkit.Guest, 'run', return_value=Mock(returncode=1)) as run:
            rc, report = self.json_run('--upload-mode', 'disk', *args)
            self.assertEqual((rc, report['phase'], report['returncode']), (125, 'upload', None))
            run.assert_called_once()
        self.assertFalse(list(self.root.rglob('uploads.raw')))
        self.popen.reset_mock()
        with path.open('wb') as f:
            f.truncate(8 * 1024 * 1024)
        self.assertEqual(self.json_run(*(args * 9))[0], 125)
        with path.open('ab') as f:
            f.write(b'x')
        self.assertEqual(self.json_run(*args)[0], 125)
        self.popen.assert_not_called()

    def test_serial_override_and_custom_kernel(self):
        path = self.root / 'input'
        path.write_bytes(b'x' * 65536)
        with patch.object(vmkit.Guest, 'put') as put:
            for mode in [('--upload-mode', 'serial'), ('--kernel', str(path), '--append', 'console=ttyS0')]:
                self.assertEqual(self.json_run(*mode, '--cp', str(path), 'demo:/tmp/input')[0], 0)
                self.assertEqual(self.popen.call_args.args[0].count('-drive'), 1)
            self.assertEqual(put.call_count, 2)

    def test_copy(self):
        app, inp = str(self.root / 'app'), str(self.root / 'in')
        Path(app).touch()
        Path(inp).touch()
        with patch.object(vmkit.Guest, "put") as put, patch.object(sys, "argv", [
                "vmkit.py", "run", "demo", "--copy", app + ":/tmp/app", "--copy", inp + ":/tmp/in",
                "--", "/tmp/app", "/tmp/in"]):
            self.assertEqual(vmkit._cli(), 0)
            self.assertEqual([c.args for c in put.call_args_list], [(app, "/tmp/app"), (inp, "/tmp/in")])
            self.send.reset_mock()
            put.side_effect = RuntimeError("upload failed")
            self.assertEqual(vmkit._cli(), 125)
            self.send.assert_not_called()
            Path(app).unlink()
            Path(inp).unlink()
            self.assertLogsOnly()

    def test_collect_cli(self):
        with patch.object(vmkit.Guest, "get") as get, patch.object(sys, "argv", [
                "vmkit.py", "run", "demo", "--collect", "/tmp/a:one", "--collect", "/tmp/b:two",
                "--", "false"]):
            self.rc = 7
            self.assertEqual(vmkit._cli(), 7)
            self.assertEqual([c.args for c in get.call_args_list], [("/tmp/a", "one"), ("/tmp/b", "two")])
            self.rc = 0
            get.side_effect = RuntimeError("collection failed")
            self.assertEqual(vmkit._cli(), 125)
            get.side_effect = vmkit.Timeout("collection timeout")
            self.assertEqual(vmkit._cli(), 124)

    def test_download(self):
        con = vmkit.Console("unused")
        con.log = io.BytesIO()
        guest = vmkit.Guest(Mock(proc=self.proc), con, "unused")
        remote = "/tmp/name' $var"
        for i, data in enumerate((b"", bytes(range(256)) * 8)):
            dst = self.root / str(i)
            header = f"key:file:{len(data)}:{vmkit.hashlib.sha256(data).hexdigest()}\r\n".encode()
            frame = header + base64.encodebytes(data) + b"\r\nkey:end:0\r\n"
            chunks = iter(frame[j:j+37] for j in range(0, len(frame), 37))
            def drain(timeout, first_chunk):
                self.assertIsNone(con.log)
                self.assertTrue(first_chunk)
                self.assertFalse(dst.exists())
                con.buf.extend(next(chunks))
            with patch.object(vmkit.uuid, "uuid4", return_value=Mock(hex="key")), \
                    patch.object(con, "_drain", side_effect=drain):
                guest.get(remote, dst)
            self.assertEqual(dst.read_bytes(), data)
            self.assertEqual(dst.stat().st_mode & 0o777, 0o600)
            self.assertEqual(con.log.getvalue(), b"")
            cmd = self.send.call_args.args[0]
            script = base64.b64decode(re.search(r"printf %s (\S+)", cmd).group(1)).decode()
            self.assertIn(shlex.quote(remote), script)

    def test_download_failures(self):
        con = vmkit.Console("unused")
        guest = vmkit.Guest(Mock(proc=self.proc), con, "unused")
        dst = self.root / "out"
        header = b"key:file:1:" + b"0" * 64 + b"\n"
        for frame in (b"key:end:1\n", b"x" * 8193, header.replace(b":1:", b":8388609:"),
                      header + b"!NOTDATA\n", header + b"QQ==\nkey:end:0\n", header + b"QUI=\n"):
            con.buf = bytearray(frame)
            with patch.object(vmkit.uuid, "uuid4", return_value=Mock(hex="key")):
                with self.assertRaises((RuntimeError, ValueError)) as raised:
                    guest.get("/tmp/in", dst)
                self.assertNotIn("NOTDATA", str(raised.exception))
                self.assertEqual(list(self.root.iterdir()), [])
        with patch("vmkit.time.monotonic", side_effect=[0, 2]):
            with self.assertRaises(vmkit.Timeout):
                guest.get("/tmp/in", dst, timeout=1)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_no_overwrite(self):
        existing = self.root / "existing"
        existing.write_bytes(b"keep")
        link = self.root / "link"
        link.symlink_to("missing")
        directory = self.root / "dirlink"
        directory.symlink_to(".")
        for dst in (existing, link, directory / "new"):
            with self.assertRaises(OSError), vmkit._new_artifact(dst):
                self.fail("must not follow links or overwrite files")
        raced = self.root / "raced"
        with self.assertRaises(FileExistsError), vmkit._new_artifact(raced) as f:
            f.write(b"discard")
            raced.write_bytes(b"keep")
        self.assertEqual(raced.read_bytes(), b"keep")
        self.assertEqual(existing.read_bytes(), b"keep")
        self.assertFalse(list(self.root.glob("*.part")))

    def test_binary_upload(self):
        path = self.root / "input"
        remote = "/tmp/a' $name"
        data = bytes(range(256)) * 7
        path.write_bytes(data)
        path.chmod(0o751)
        con = vmkit.Console("unused")
        guest = vmkit.Guest(Mock(proc=self.proc), con, "unused")
        sent = []
        def drain(timeout, first_chunk):
            self.assertTrue(first_chunk)
            line = self.send.call_args.args[0]
            con.buf.extend(b"key:end:0\r\n" if line == "." else b"key:ack\r\n")
        with patch.object(vmkit.uuid, "uuid4", return_value=Mock(hex="key")), \
                patch.object(con, "send", side_effect=sent.append), patch.object(con, "_drain", side_effect=drain):
            guest.put(path, remote)
            self.assertEqual(base64.b64decode(b"".join(sent)), data)
            cmd = self.send.call_args_list[0].args[0]
            script = base64.b64decode(re.search(r"printf %s (\S+)", cmd).group(1)).decode()
            self.assertIn(shlex.quote(remote), script)
            self.assertIn("chmod 711", script)
            self.assertIn(vmkit.hashlib.sha256(data).hexdigest(), script)
            sent.clear()
            path.write_bytes(b"")
            guest.put(path, remote)
            self.assertEqual(sent, [])

    def test_upload_failures(self):
        path = self.root / "input"
        path.touch()
        con = vmkit.Console("unused")
        guest = vmkit.Guest(Mock(proc=self.proc), con, "unused")
        with patch.object(vmkit.uuid, "uuid4", return_value=Mock(hex="key")):
            con.buf.extend(b"key:ack\r\nkey:end:1\r\n")
            with self.assertRaisesRegex(RuntimeError, "SHA-256"):
                guest.put(path, "/tmp/out")
            with patch("vmkit.time.monotonic", side_effect=[0, 2]):
                with self.assertRaises(vmkit.Timeout):
                    guest.put(path, "/tmp/out", timeout=1)
        with self.assertRaises(ValueError):
            guest.put(path, "relative")
        with path.open("wb") as f:
            f.truncate(8 * 1024 * 1024 + 1)
        with self.assertRaisesRegex(ValueError, "8 MiB"):
            guest.put(path, "/tmp/out")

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
