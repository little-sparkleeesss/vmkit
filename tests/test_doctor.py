"""Local image and doctor checks, without host tools, KVM or networking."""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import vmkit


class DoctorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)
        self.directory = Path("images/demo").absolute()
        self.directory.mkdir(parents=True)
        (self.directory / "base").touch()
        self.spec = self.directory / "image.json"
        self.image = dict(disk="base", format="raw", transport="serial")
        self.spec.write_text(json.dumps(self.image))
        access = patch("vmkit.os.access", return_value=True)
        self.access = access.start()
        self.addCleanup(access.stop)
        which = patch("vmkit.shutil.which", side_effect=lambda cmd: None if cmd == "ssh" else cmd)
        self.which = which.start()
        self.addCleanup(which.stop)

    def cli(self, *args):
        with patch.object(sys, "argv", ["vmkit.py", "doctor", *args]), \
                patch.object(sys, "stdout", new_callable=io.StringIO) as out:
            return vmkit._cli(), out.getvalue()

    def test_serial(self):
        image = vmkit.load_image("demo")
        self.assertEqual(image["disk"], str(self.directory / "base"))
        self.assertEqual((image["memory"], image["cpus"]), (256, 1))
        rc, output = self.cli("--image", "demo", "--json")
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(output)["ok"])
        self.assertEqual([call.args[0] for call in self.which.call_args_list],
                         ["qemu-system-x86_64", "qemu-img"])

    def test_ssh(self):
        self.image.update(format="qcow2", transport="ssh", user="tester", keyfile="key", cpus=2)
        self.spec.write_text(json.dumps(self.image))
        with self.assertRaisesRegex(ValueError, "keyfile"):
            vmkit.load_image("demo")
        (self.directory / "key").touch()
        image = vmkit.load_image("demo")
        self.assertEqual(image["keyfile"], str(self.directory / "key"))
        self.assertEqual(image["cpus"], 2)
        rc, output = self.cli("--image", "demo")
        self.assertEqual(rc, 1)
        self.assertIn("FAIL  ssh", output)

    def test_host_only(self):
        self.access.return_value = False
        rc, output = self.cli()
        self.assertEqual(rc, 1)
        self.assertIn("FAIL  kvm", output)
        self.access.assert_called_once_with("/dev/kvm", os.R_OK | os.W_OK)

    def test_deep_opt_in(self):
        with patch("vmkit._probe_kvm") as probe:
            self.assertEqual(self.cli()[0], 0)
            self.access.return_value = False
            self.assertEqual(self.cli("--deep")[0], 1)
            probe.assert_not_called()

    def test_deep_qmp(self):
        with patch("vmkit.tempfile.tempdir", str(Path.cwd())), \
                patch("vmkit.subprocess.run") as img, patch("vmkit.subprocess.Popen") as popen, \
                patch("vmkit.socket.socket") as serial:
            proc = popen.return_value.__enter__.return_value
            proc.returncode = 0
            for enabled in (True, False):
                proc.poll.side_effect = [None, 0]
                output = b'{"QMP":{}}\n{"event":"RESUME"}\n' + json.dumps(
                    {"return": {"enabled": enabled}, "id": "kvm"}).encode()
                proc.communicate.return_value = (output, b"")
                rc, text = self.cli("--deep", "--json")
                self.assertEqual(rc, 0 if enabled else 1)
                self.assertEqual(json.loads(text)["checks"][-1]["ok"], enabled)
                self.assertIn(b"query-kvm", proc.communicate.call_args.args[0])
                self.assertIn("qcow2", img.call_args.args[0])
                cmd = popen.call_args.args[0]
                self.assertIn("-S", cmd)
                self.assertEqual(cmd[cmd.index("-nic") + 1], "none")
                self.assertEqual(cmd[cmd.index("-qmp") + 1], "stdio")
                sock = serial.return_value.__enter__.return_value.connect.call_args.args[0]
                self.assertFalse(Path(sock).parent.exists())
            proc.kill.assert_not_called()

    def test_deep_timeout(self):
        with patch("vmkit.tempfile.tempdir", str(Path.cwd())), \
                patch("vmkit.subprocess.run"), patch("vmkit.subprocess.Popen") as popen, \
                patch("vmkit.socket.socket"), patch("vmkit.time.monotonic", side_effect=[0, 11]):
            proc = popen.return_value.__enter__.return_value
            proc.poll.return_value = None
            rc, text = self.cli("--deep", "--json")
            self.assertEqual(rc, 1)
            self.assertIn("timeout", json.loads(text)["checks"][-1]["detail"])
            proc.kill.assert_called_once()
            proc.wait.assert_called_once()
            self.assertFalse(list(Path.cwd().glob("vmkit-doctor-*")))

    def test_invalid_image(self):
        for key, value in [("memory", 0), ("cpus", True), ("format", "vdi"),
                           ("transport", "unknown"), ("disk", "missing")]:
            with self.subTest(key=key):
                self.spec.write_text(json.dumps({**self.image, key: value}))
                with self.assertRaisesRegex(ValueError, key):
                    vmkit.load_image("demo")
        self.spec.write_text("{")
        for name in ("demo", "../demo", "missing"):
            rc, output = self.cli("--image", name, "--json")
            self.assertEqual(rc, 1)
            self.assertFalse(json.loads(output)["ok"])


if __name__ == "__main__":
    unittest.main()
