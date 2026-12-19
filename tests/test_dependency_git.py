import io
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from spsheet_get import dependencies as deps
from spsheet_get.cli import read_main
from spsheet_get.dependencies import read_python_repo

BOOK = "syntheticBook1234567890"


def git(repo, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "Synthetic",
           "GIT_AUTHOR_EMAIL": "synthetic@example.invalid",
           "GIT_COMMITTER_NAME": "Synthetic",
           "GIT_COMMITTER_EMAIL": "synthetic@example.invalid"}
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, env=env).stdout.strip()


@unittest.skipUnless(shutil.which("git"), "git がない環境では実行できません")
class DependencyGitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def make_repo(self, name, files):
        repo = self.root / name
        repo.mkdir(parents=True)
        git(repo, "init", "-q")
        for filename, body in files.items():
            target = repo / filename
            target.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(body, bytes):
                target.write_bytes(body)
            else:
                target.write_text(body, encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "synthetic")
        return repo

    def blob_oid(self, repo, name):
        # ls-tree line: "<mode> blob <oid>\t<name>"
        line = git(repo, "ls-tree", "HEAD", name)
        return line.split()[2]

    def delete_blob(self, repo, oid):
        path = repo / ".git" / "objects" / oid[:2] / oid[2:]
        self.assertTrue(path.is_file(), f"loose blob object not found: {path}")
        # Git writes loose objects read-only; make the synthetic copy writable.
        path.chmod(0o600)
        path.unlink()

    def test_missing_candidate_blob_aborts_ledger_instead_of_excluding(self):
        repo = self.make_repo("missingrepo", {
            "main.py": f'gc.open_by_key("{BOOK}")\n',
            "other.py": 'gc.open_by_key("anotherBook12345678901")\n'})
        self.delete_blob(repo, self.blob_oid(repo, "main.py"))
        out = self.root / "ledger.json"
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = read_main(["dependencies", "--python-repo", str(repo),
                              "-o", str(out)])
        self.assertEqual(code, 2)
        self.assertFalse(out.exists())
        with self.assertRaises(ValueError):
            read_python_repo(repo)

    def test_missing_credential_blob_is_excluded_without_aborting(self):
        repo = self.make_repo("secretmissingrepo", {
            "main.py": f'gc.open_by_key("{BOOK}")\n',
            "secret_token.py": 'gc.open_by_key("leakedBook123456789012")\n'})
        self.delete_blob(repo, self.blob_oid(repo, "secret_token.py"))
        source, entries = read_python_repo(repo)
        self.assertEqual(source["files_scanned"], 1)
        self.assertEqual([item["path"] for item in source["excluded_files"]],
                         ["secret_token.py"])
        self.assertEqual([entry["file"] for entry in entries], ["main.py"])

    def test_small_files_contents_use_a_single_timed_batch_run(self):
        repo = self.make_repo("batchrepo", {
            "a.py": f'gc.open_by_key("{BOOK}")\n',
            "b.py": f'gc.open_by_key("{BOOK}")\n',
            "c.py": f'gc.open_by_key("{BOOK}")\n'})
        real_run = subprocess.run
        run_calls = []

        def recording_run(argv, **kwargs):
            run_calls.append((list(argv), kwargs))
            return real_run(argv, **kwargs)

        with patch.object(deps.subprocess, "run", recording_run):
            source, _entries = read_python_repo(repo)
        self.assertEqual(source["files_scanned"], 3)
        for argv, kwargs in run_calls:
            self.assertEqual(argv[0], "git")
            self.assertEqual(argv[1], "--no-lazy-fetch")
            self.assertEqual(kwargs.get("timeout"), 120)
        batch_check = [(argv, kwargs) for argv, kwargs in run_calls
                       if "--batch-check" in argv]
        self.assertEqual(len(batch_check), 1)
        self.assertEqual(len(batch_check[0][1]["input"].decode("ascii").splitlines()), 3)
        # All three small contents arrive in one timed --batch run, with no
        # per-file blob process and no per-file size process.
        content = [(argv, kwargs) for argv, kwargs in run_calls if "--batch" in argv]
        self.assertEqual(len(content), 1)
        self.assertEqual(len(content[0][1]["input"].decode("ascii").splitlines()), 3)
        self.assertFalse(any("-s" in argv for argv, _kw in run_calls))
        self.assertFalse(any("blob" in argv for argv, _kw in run_calls))

    def test_batch_check_failure_aborts_without_per_file_fallback(self):
        repo = self.make_repo("batchfailrepo", {
            "main.py": f'gc.open_by_key("{BOOK}")\n'})
        real_run = subprocess.run
        calls = []

        def failing_batch_check(argv, **kwargs):
            calls.append(list(argv))
            if "--batch-check" in argv:
                return subprocess.CompletedProcess(
                    argv, 129, stdout=b"", stderr=b"unknown option\n")
            return real_run(argv, **kwargs)

        with patch.object(deps.subprocess, "run", failing_batch_check):
            with self.assertRaises(ValueError):
                read_python_repo(repo)
        attempts = [argv for argv in calls if "--batch-check" in argv]
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0][1], "--no-lazy-fetch")

    def test_content_failure_and_timeout_abort_the_ledger(self):
        repo = self.make_repo("contentfailrepo", {
            "main.py": f'gc.open_by_key("{BOOK}")\n'})
        real_run = subprocess.run
        for mode in ("nonzero", "timeout", "malformed"):
            calls = []

            def failing_content(argv, **kwargs):
                calls.append(list(argv))
                if "--batch" in argv:
                    if mode == "timeout":
                        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))
                    if mode == "malformed":
                        return subprocess.CompletedProcess(
                            argv, 0, stdout=b"not-a-valid-header\n", stderr=b"")
                    return subprocess.CompletedProcess(
                        argv, 128, stdout=b"", stderr=b"missing\n")
                return real_run(argv, **kwargs)

            with patch.object(deps.subprocess, "run", failing_content):
                with self.assertRaises(ValueError):
                    read_python_repo(repo)
            attempts = [argv for argv in calls if "--batch" in argv]
            self.assertEqual(len(attempts), 1)
            self.assertEqual(attempts[0][1], "--no-lazy-fetch")

    def test_oversized_blob_is_excluded_and_its_content_is_never_requested(self):
        repo = self.make_repo("bigrepo", {
            "a_big.py": b"# " + b"x" * 1_000_001 + b"\n",
            "secret_token.py": 'gc.open_by_key("leakedBook123456789012")\n',
            "z_main.py": f'gc.open_by_key("{BOOK}")\n'})
        big_oid = self.blob_oid(repo, "a_big.py")
        small_oid = self.blob_oid(repo, "z_main.py")
        real_run = subprocess.run
        run_calls = []

        def recording_run(argv, **kwargs):
            run_calls.append((list(argv), kwargs))
            return real_run(argv, **kwargs)

        with patch.object(deps.subprocess, "run", recording_run):
            source, entries = read_python_repo(repo)
        self.assertEqual(source["files_scanned"], 1)
        # Excluded files keep ls-tree order across the two phases.
        self.assertEqual([item["path"] for item in source["excluded_files"]],
                         ["a_big.py", "secret_token.py"])
        self.assertEqual(source["excluded_files"][0]["reason"], "大きすぎます．")
        self.assertEqual([entry["file"] for entry in entries], ["z_main.py"])
        requested = [line for argv, kwargs in run_calls if "--batch" in argv
                     for line in kwargs["input"].decode("ascii").splitlines()]
        self.assertEqual(requested, [small_oid])
        self.assertNotIn(big_oid, requested)

    def recorded_content_chunks(self, repo, patch_max=None):
        real_run = subprocess.run
        run_calls = []

        def recording_run(argv, **kwargs):
            run_calls.append((list(argv), kwargs))
            return real_run(argv, **kwargs)

        ctx = patch.object(deps.subprocess, "run", recording_run)
        max_ctx = patch.object(deps, "MAX_PY_FILES", patch_max) \
            if patch_max is not None else None
        with ctx:
            if max_ctx is None:
                source, _entries = read_python_repo(repo)
            else:
                with max_ctx:
                    source, _entries = read_python_repo(repo)
        chunks = [kwargs["input"].decode("ascii").splitlines()
                  for argv, kwargs in run_calls if "--batch" in argv]
        return source, chunks

    def test_content_chunks_split_at_64_files(self):
        repo = self.make_repo("manyrepo", {
            f"f{i:03d}.py": f'gc.open_by_key("{BOOK}")\n' for i in range(70)})
        source, chunks = self.recorded_content_chunks(repo)
        self.assertEqual(source["files_scanned"], 70)
        self.assertEqual([len(chunk) for chunk in chunks], [64, 6])

    def test_content_chunks_split_at_total_bytes_and_scan_limit(self):
        padded = {}
        for i in range(5):
            head = f'gc.open_by_key("{BOOK}")\n# {i}\n'
            padded[f"p{i}.py"] = head + "#" * (900_000 - len(head.encode())) + "\n"
        repo = self.make_repo("paddedrepo", padded)
        source, chunks = self.recorded_content_chunks(repo)
        self.assertEqual(source["files_scanned"], 5)
        # Five ~900KB blobs exceed 4MiB in total, so the fifth starts a chunk.
        self.assertEqual([len(chunk) for chunk in chunks], [4, 1])

        small = self.make_repo("countrepo", {
            f"c{i}.py": f'gc.open_by_key("{BOOK}")\n' for i in range(5)})
        source, chunks = self.recorded_content_chunks(small, patch_max=3)
        self.assertEqual(source["files_scanned"], 3)
        self.assertEqual([len(chunk) for chunk in chunks], [3])
        self.assertEqual([item["path"] for item in source["excluded_files"]],
                         ["c3.py", "c4.py"])
        self.assertTrue(all(item["reason"] == "ファイル数が上限を超えています．"
                            for item in source["excluded_files"]))


if __name__ == "__main__":
    unittest.main()
