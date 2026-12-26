import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest


class InstallDocsTest(unittest.TestCase):
    def test_install_snippets_require_matching_sha256(self):
        payload = b"echo installer-ran\n"
        pin = hashlib.sha256(payload).hexdigest()
        with tempfile.TemporaryDirectory() as home:
            fixture = Path(home, "fixture.sh")
            fixture.write_bytes(payload)
            env = {**os.environ, "HOME": home, "INSTALLER_FIXTURE": str(fixture)}
            curl = 'curl() { while [ "$#" -gt 2 ]; do shift; done; [ "$1" = -o ] && cp "$INSTALLER_FIXTURE" "$2"; }\n'
            for name in ("README.md", "START.md", "REPORT.md"):
                doc = Path(__file__).with_name(name).read_text(encoding="utf-8")
                snippet = textwrap.dedent(doc.split("```sh\n", 1)[1].split("```", 1)[0])
                snippet = snippet.replace("{{TOWER_URL}}", "https://tower.example.invalid")
                for given_pin in (pin, "0" * 64):
                    with self.subTest(document=name, matches=given_pin == pin):
                        script = snippet.replace("填入-Mini-提供的-SHA-256", given_pin)
                        run = subprocess.run(["sh", "-c", curl + script], env=env, capture_output=True, text=True, timeout=10)
                        if given_pin == pin:
                            self.assertIn("installer-ran\n", run.stdout, run.stderr)
                        else:
                            self.assertNotIn("installer-ran\n", run.stdout)
                            self.assertIn("SHA-256 不合", run.stderr)
