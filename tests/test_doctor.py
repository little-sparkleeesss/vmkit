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
