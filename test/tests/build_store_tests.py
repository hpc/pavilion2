"""Tests for the shared build filesystem protocol."""

import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from unittest_ex import TestCaseEx

from pavilion import clean
from pavilion.build_store import BuildStore


class BuildStoreTests(TestCaseEx):
    """Exercise publication, cleanup, and cross-process exclusion."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.builds = self.root/'builds'
        self.builds.mkdir()
        self.store = BuildStore(self.builds/'0123456789abcdef')

    def test_publication_and_partial_removal(self):
        self.store.finished_path.touch()
        self.assertFalse(self.store.is_finished())
        self.store.path.mkdir()
        self.assertTrue(self.store.is_finished())
        with mock.patch.object(Path, 'unlink', side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.store.remove()
        self.assertTrue(self.store.path.exists())
        self.store.remove()
        self.assertFalse(self.store.path.exists())
        self.assertFalse(self.store.finished_path.exists())

    def test_lock_excludes_another_process(self):
        code = ("import sys\n"
                "sys.path.insert(0, sys.argv[2])\n"
                "from pathlib import Path\n"
                "from pavilion.build_store import BuildStore\n"
                "import sys\n"
                "print('waiting', flush=True)\n"
                "with BuildStore(Path(sys.argv[1])).lock():\n"
                " print('acquired', flush=True)\n")
        with self.store.lock():
            proc = subprocess.Popen([sys.executable, '-u', '-c', code,
                                     str(self.store.path),
                                     str(Path(__file__).resolve().parents[2]/
                                         'lib')],
                                    stdout=subprocess.PIPE,
                                    universal_newlines=True)
            self.addCleanup(lambda: proc.poll() is None and proc.kill())
            self.assertEqual(proc.stdout.readline().strip(), 'waiting')
            done = threading.Event()
            reader = threading.Thread(target=lambda: (proc.stdout.readline(),
                                                       done.set()))
            reader.start()
            self.assertFalse(done.wait(0.3))
        self.assertTrue(done.wait(15))
        reader.join()
        self.assertEqual(proc.wait(timeout=15), 0)
        proc.stdout.close()

    def test_cleanup_finds_short_build_hashes(self):
        self.store.path.mkdir()
        self.store.publish()
        tests = self.root/'tests'
        tests.mkdir()
        count, messages = clean.delete_unused_builds(
            {'max_threads': 1}, self.builds, tests)
        self.assertEqual((count, messages), (1, []))
        self.assertFalse(self.store.path.exists())
        self.assertFalse(self.store.finished_path.exists())

    def test_cleanup_rechecks_reference_under_build_lock(self):
        self.store.path.mkdir()
        self.store.publish()
        tests = self.root/'tests'
        tests.mkdir()
        test = tests/'1'
        test.mkdir()
        (test/'attributes').write_text('{}')

        def select(_cfg, directory):
            return SimpleNamespace(paths=[p for p in directory.iterdir()
                                          if p.is_dir()])

        result = []
        with mock.patch.object(clean.dir_db, 'select', side_effect=select):
            with self.store.lock():
                worker = threading.Thread(target=lambda: result.append(
                    clean.delete_unused_builds(None, self.builds, tests)))
                worker.start()
                # The new reference is persisted while cleanup is waiting.
                (test/'attributes').write_text(
                    '{"build_name": "0123456789abcdef"}')
            worker.join(15)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result[0][0], 0)
        self.assertTrue(self.store.is_finished())
