"""The pre-commit secret check (scripts/check_secrets.py) on staged files."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_secrets.py"
PNG_HEAD = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"


class StagedCheck(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)

    def check(self, name, data):
        (self.repo / name).write_bytes(data)
        subprocess.run(["git", "add", name], cwd=self.repo, check=True)
        return subprocess.run([sys.executable, str(SCRIPT), "--staged"], cwd=self.repo,
                              capture_output=True, text=True)

    def test_an_image_passes(self):
        r = self.check("shot.png", PNG_HEAD + bytes(range(256)) * 4)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Secret check passed (1 file(s))", r.stdout)

    def test_a_token_inside_binary_data_is_still_caught(self):
        token = ("1234567890" + ":" + "A" * 35).encode()
        r = self.check("blob.bin", PNG_HEAD + b"\n" + token + b"\n" + bytes(range(128, 256)))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("blob.bin:", r.stdout)
        self.assertNotIn(token.decode(), r.stdout)        # never prints the secret itself


if __name__ == "__main__":
    unittest.main()
