"""Release checks reject synthetic secrets without exposing their values."""

import contextlib
import io
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tools.check_release import check, inspect_text, private_path


class ReleaseCheckTests(unittest.TestCase):
    def test_empty_public_template_is_allowed(self):
        path = Path(".env.example")
        self.assertFalse(private_path(path))
        self.assertEqual(inspect_text(path, "DEEPSEEK_API_KEY=\n"), [])

    def test_runtime_files_are_rejected(self):
        for name in (".env", ".env.local", "nested/.env.prod", "events.jsonl", "animon.db-wal",
                     "animon.sqlite-shm", "audio_samples/reply.wav", "credentials.json"):
            with self.subTest(name=name):
                self.assertTrue(private_path(Path(name)))

    def test_common_secret_and_literal_assignment_are_found(self):
        fake = "sk-" + "a" * 40
        hits = inspect_text(Path("client.py"), f'API_KEY = "{fake}"\n')
        self.assertIn((1, "provider credential"), hits)
        self.assertIn((1, "literal credential assignment"), hits)
        self.assertTrue(inspect_text(Path(".env.example"), "DEEPSEEK_API_KEY=not_public\n"))

    def test_output_does_not_print_values(self):
        fake = "sk-" + "b" * 40
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "client.py").write_text(f'API_KEY = "{fake}"\n')
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                _, findings = check(root)
            self.assertGreater(findings, 0)
            self.assertNotIn(fake, output.getvalue())

    @unittest.skipUnless(shutil.which("git"), "Git is required to test staged blobs")
    def test_index_scan_reads_staged_blob_instead_of_clean_worktree(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            def git(*args):
                return subprocess.check_output(["git", "-C", str(root), *args], stderr=subprocess.DEVNULL)
            git("init", "--quiet")
            fake = "sk-" + "c" * 40
            path = root / "client.py"
            path.write_text(f'API_KEY = "{fake}"\n')
            git("add", "client.py")
            path.write_text("# clean working copy\n")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                _, staged_findings = check(root, staged=True)
                _, worktree_findings = check(root)
            self.assertGreater(staged_findings, 0)
            self.assertEqual(worktree_findings, 0)
            self.assertNotIn(fake, output.getvalue())


if __name__ == "__main__":
    unittest.main()
