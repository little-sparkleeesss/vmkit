"""Build and provisioning tests without KVM, QEMU or network access."""
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import vmkit


class BuildValidationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).absolute()

    def test_disk_validation_includes_index(self):
        with self.assertRaisesRegex(ValueError, r"disk\[1\].*path and format"):
            vmkit.QemuVM('v', disks=[{'path': 'a', 'format': 'raw'}, {'path': 'b'}])

    def test_provision_extra_disks_strict_and_early(self):
        for extra in (['/tmp/data.qcow2'],
                      [{'path': '/tmp/data.qcow2'}],
                      [{'path': '', 'format': 'raw'}]):
            with self.subTest(extra=extra), \
                    patch.object(vmkit, 'assert_port_free') as port, \
                    patch.object(vmkit, 'QemuVM') as qemu, \
                    self.assertRaisesRegex(ValueError, r"extra_disks\[0\].*path and format"):
                vmkit.provision_cloud_vm(out_qcow2=str(self.root / 'x.qcow2'), host_port=2222,
                                         ssh_user='root', extra_disks=extra)
            port.assert_not_called()
            qemu.assert_not_called()

    def test_fedora_extra_disks_validated_before_network_or_files(self):
        with patch.object(vmkit.tempfile, 'mkdtemp') as mkdtemp, \
                patch.object(vmkit.os, 'makedirs') as makedirs, \
                self.assertRaisesRegex(ValueError, r"extra_disks\[0\]"):
            vmkit.build_fedora_cloud(out_qcow2=str(self.root / 'f.qcow2'), release=40,
                                     extra_disks=['/tmp/data.qcow2'])
        mkdtemp.assert_not_called()
        makedirs.assert_not_called()

    def test_provision_cloud_cli_config_error_is_clean(self):
        spec = self.root / 'spec.json'
        spec.write_text(json.dumps(dict(out_qcow2=str(self.root / 'x.qcow2'), host_port=2222,
                                        ssh_user='root', extra_disks=['/tmp/data.qcow2'])))
        with patch.object(sys, 'argv', ['vmkit.py', 'provision-cloud', str(spec)]), \
                patch.object(sys, 'stderr', io.StringIO()) as err:
            self.assertEqual(vmkit._cli(), 2)
        self.assertIn('extra_disks[0]', err.getvalue())
        self.assertNotIn('Traceback', err.getvalue())

    def test_provision_cloud_cli_preserves_output(self):
        spec = self.root / 'spec.json'
        spec.write_text('{}')
        with patch.object(vmkit, 'provision_cloud_vm', return_value=('done\n', 0)), \
                patch.object(sys, 'argv', ['vmkit.py', 'provision-cloud', str(spec)]), \
                patch.object(sys, 'stdout', new_callable=io.StringIO) as out:
            self.assertEqual(vmkit._cli(), 0)
        self.assertEqual(out.getvalue(), 'done\n')

    def test_print_block_does_not_double_newline(self):
        with patch('sys.stdout', new_callable=io.StringIO) as out:
            vmkit._print_block('done\n')
            vmkit._print_block('done')
            vmkit._print_block('')
        self.assertEqual(out.getvalue(), 'done\ndone\n\n')


class AlpineBuildTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).absolute()
        self.staging = self.root / "staging"
        self.staging.mkdir()
        self.out = self.root / "out.raw"

    def run_build(self, *, packages, bake_files=(), apk_repos=None, fail_when=None):
        commands = []
        snapshot = {}
        httpd = Mock()
        httpd.poll.return_value = None
        staged_dir = str(self.staging)

        class FakeConsole:
            def __init__(self, *args, **kwargs):
                pass

            def run(self, cmd, timeout=30, check=False):
                if not snapshot:
                    snapshot.update({
                        p.name: p.read_text(errors="replace")
                        for p in Path(staged_dir).iterdir() if p.is_file()
                    })
                commands.append(cmd)
                rc = 1 if fail_when and fail_when(cmd) else 0
                return subprocess.CompletedProcess(cmd, rc, 'step-output\n')

        class FakeQemuVM:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                pass

            def kill(self):
                pass

        def fake_popen(args, **kwargs):
            self.assertEqual(kwargs.get('cwd'), staged_dir)
            return httpd

        with patch.object(vmkit.tempfile, 'mkdtemp', return_value=staged_dir), \
                patch.object(vmkit.time, 'sleep'), \
                patch.object(vmkit.subprocess, 'Popen', side_effect=fake_popen), \
                patch.object(vmkit, 'QemuVM', FakeQemuVM), \
                patch.object(vmkit, 'Console', FakeConsole), \
                patch.object(vmkit, '_build_login'), \
                patch.object(sys, 'stdout', new_callable=io.StringIO) as out:
            vmkit.build_alpine(out_raw=str(self.out), packages=packages,
                               bake_files=list(bake_files), iso='dummy.iso',
                               apk_repos=apk_repos, size_gb=0, http_port=49180)
        return commands, snapshot, out.getvalue()

    def test_large_post_install_delivered_via_http(self):
        packages = [f"pkg{i:03d}" for i in range(150)]
        repos = [f"https://mirror{i}.example/alpine/v3.24/main" for i in range(50)]
        bake_files = []
        for i in range(40):
            path = self.root / f"blob-{i:02d}"
            path.write_bytes(b"x")
            bake_files.append((path, f"/usr/local/bin/blob-{i:02d}"))
        commands, staged, output = self.run_build(
            packages=packages, bake_files=bake_files, apk_repos=repos)

        self.assertTrue(all(len(cmd) < 4096 for cmd in commands))
        self.assertFalse(any('apk add' in cmd for cmd in commands))
        self.assertFalse(any('mirror0.example' in cmd for cmd in commands))
        self.assertIn('post-install.sh', staged)
        repo_content = '\n'.join(staged.values())
        self.assertIn(repos[0], repo_content)
        self.assertIn(repos[-1], repo_content)
        script = staged['post-install.sh']
        self.assertIn('apk add --root /mnt --no-cache', script)
        self.assertIn(packages[0], script)
        self.assertIn(packages[-1], script)
        self.assertIn('/usr/local/bin/blob-39', script)
        self.assertTrue(any(cmd.startswith('sh /tmp/post-install.sh') for cmd in commands))
        self.assertNotIn('step-output\n\n', output)
        self.assertEqual(subprocess.run(['sh', '-n', '-c', script], capture_output=True).returncode, 0)

    def test_guest_agent_installed_and_enabled(self):
        commands, staged, _ = self.run_build(packages=["iproute2"])
        script = staged["post-install.sh"]
        apk_line = next(line for line in script.splitlines()
                        if "apk add --root /mnt --no-cache" in line)
        self.assertEqual(apk_line.count("qemu-guest-agent"), 1)
        self.assertIn("chroot /mnt /sbin/rc-update add qemu-guest-agent default", script)
        self.assertIn('for m in tun virtio_console; do', script)
        self.assertIn('grep -qx "$m" /mnt/etc/modules', script)
        self.assertEqual(subprocess.run(['sh', '-n', '-c', script], capture_output=True).returncode, 0)
        self.assertTrue(any('modprobe virtio_console' in cmd for cmd in commands))
        self.assertTrue(any('virtio_console' in cmd and '/etc/modules' in cmd for cmd in commands))

    def test_guest_agent_package_not_duplicated(self):
        _, staged, _ = self.run_build(packages=["qemu-guest-agent", "iproute2"])
        script = staged["post-install.sh"]
        apk_line = next(line for line in script.splitlines()
                        if "apk add --root /mnt --no-cache" in line)
        self.assertEqual(apk_line.count("qemu-guest-agent"), 1)

    def test_post_install_name_collision(self):
        bake = self.root / "post-install.sh"
        bake.write_text("BAKE")
        _, staged, _ = self.run_build(
            packages=["iproute2"], bake_files=[(bake, "/usr/local/bin/post-install")])
        self.assertEqual(staged["post-install.sh"], "BAKE")
        scripts = [name for name, content in staged.items()
                   if name != "post-install.sh" and content.startswith("#!/bin/sh")]
        self.assertEqual(len(scripts), 1)
        script_name = scripts[0]
        self.assertNotEqual(script_name, "post-install.sh")
        self.assertIn("cp /tmp/post-install.sh /mnt/usr/local/bin/post-install", staged[script_name])

    def test_post_install_download_failure_aborts_build(self):
        def fail(cmd):
            return cmd.startswith('wget') and '-O /tmp/post-install.sh' in cmd

        with patch.object(sys, 'stdout', io.StringIO()), \
                self.assertRaisesRegex(RuntimeError, 'download post-install script failed'):
            self.run_build(packages=["iproute2"], fail_when=fail)

    def test_post_install_execution_failure_aborts_build(self):
        def fail(cmd):
            return cmd.startswith('sh /tmp/post-install.sh')

        with patch.object(sys, 'stdout', io.StringIO()), \
                self.assertRaisesRegex(RuntimeError, r'post-install .* failed \(rc=1\)'):
            self.run_build(packages=["iproute2"], fail_when=fail)

    def test_repos_download_failure_aborts_build(self):
        def fail(cmd):
            return cmd.startswith('wget') and '-O /etc/apk/repositories' in cmd

        with patch.object(sys, 'stdout', io.StringIO()), \
                self.assertRaisesRegex(RuntimeError, 'apk repos \\+ update failed'):
            self.run_build(packages=["iproute2"], fail_when=fail)


if __name__ == "__main__":
    unittest.main()
