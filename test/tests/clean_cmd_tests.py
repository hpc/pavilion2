import errno
import json
import shutil
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from pavilion import arguments
from pavilion import builder
from pavilion import clean
from pavilion import commands
from pavilion import plugins
from pavilion.builder import _build_file_lock
from pavilion.unittest import PavTestCase


def _unlink_if_present(path):
    """Remove a test artifact if it is still present."""
    try:
        path.unlink()
    except FileNotFoundError:
        pass


class CancelCmdTests(PavTestCase):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.link_files(
                    "hosts/this",
                    "suites/clean_test.yaml")

    def setUp(self):
        plugins.initialize_plugins(self.pav_cfg)
        commands.load('run', 'clean')

    def test_clean(self):
        """Test clean command with no arguments."""

        arg_parser = arguments.get_parser()

        args = arg_parser.parse_args([
            'run',
            '-H', 'this',
            'clean_test'
        ])
        run_cmd = commands.get_command(args.command_name)
        run_cmd.silence()
        run_cmd.run(self.pav_cfg, args)

        for test in run_cmd.last_tests:
            test.wait(timeout=10)

        args = arg_parser.parse_args([
            'clean'
        ])

        clean_cmd = commands.get_command(args.command_name)
        clean_cmd.silence()

        self.assertEqual(clean_cmd.run(self.pav_cfg, args), 0)

    def test_clean_wait(self):
        """Test clean command after waiting for tests to finish."""

        arg_parser = arguments.get_parser()

        args = arg_parser.parse_args([
            'run',
            '-H', 'this',
            'clean_test'
        ])
        run_cmd = commands.get_command(args.command_name)
        run_cmd.silence()
        run_cmd.run(self.pav_cfg, args)

        time.sleep(1)

        args = arg_parser.parse_args([
            'clean'
        ])

        clean_cmd = commands.get_command(args.command_name)
        clean_cmd.silence()

        self.assertEqual(clean_cmd.run(self.pav_cfg, args), 0)

    def test_clean_unused_spack_installs(self):
        """Clean orphaned Spack installs without removing those in use."""

        builds_dir = self.working_dir/'builds'
        spack_installs_dir = self.working_dir/'spack_installs'
        tests_dir = self.working_dir/'test_runs'
        builds_dir.mkdir(exist_ok=True)

        # This represents a retained run whose shared build was removed.
        retained_test_dir = tests_dir/'1'
        retained_test_dir.mkdir(parents=True)
        used_install = spack_installs_dir/'used_spack_install'
        used_install.mkdir(parents=True)
        (retained_test_dir/'attributes').write_text(
            json.dumps({'build_name': used_install.name}))

        # A normal build and its Spack install are removed together.
        unused_build = builds_dir/'0123456789abcdef'
        unused_build.mkdir()
        unused_build.with_suffix('.finished').touch()
        unused_install = spack_installs_dir/unused_build.name
        unused_install.mkdir()

        missing_build = builds_dir/'fedcba9876543210'
        missing_marker = missing_build.with_suffix('.finished')
        missing_marker.touch()
        orphan_install = spack_installs_dir/missing_build.name
        orphan_install.mkdir()

        removed, _ = clean.delete_unused_builds(
            self.pav_cfg, builds_dir, tests_dir)

        self.assertEqual(removed, 2)
        self.assertTrue(used_install.exists())
        self.assertFalse(unused_build.exists())
        self.assertFalse(unused_build.with_suffix('.finished').exists())
        self.assertFalse(unused_install.exists())
        self.assertFalse(missing_marker.exists())
        self.assertFalse(orphan_install.exists())

    def test_clean_unused_build_without_spack(self):
        """Select ordinary build hashes and leave unrelated directories."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            builds = root/'builds'
            tests = root/'test_runs'
            builds.mkdir()
            tests.mkdir()
            build = builds/'a123456789abcdef'
            build.mkdir()
            (build/'payload').touch()
            marker = build.with_suffix('.finished')
            marker.touch()
            unrelated = builds/'other-data'
            unrelated.mkdir()

            count, msgs = clean.delete_unused_builds(
                {'max_threads': 1}, builds, tests)
            self.assertEqual((count, msgs), (1, []))
            self.assertFalse(build.exists())
            self.assertFalse(marker.exists())
            self.assertTrue(unrelated.exists())

    def test_clean_skips_build_started_after_scan(self):
        """A stale scan must not let cleanup remove an active build's files."""
        builds = self.working_dir/'builds'
        tests = self.working_dir/'test_runs'
        installs = self.working_dir/'spack_installs'
        builds.mkdir(exist_ok=True)
        tests.mkdir(exist_ok=True)
        name = 'aa23456789abcdef'
        build = builds/name
        build.mkdir()
        self.addCleanup(shutil.rmtree, build, ignore_errors=True)
        marker = build.with_suffix('.finished')
        marker.touch()
        self.addCleanup(_unlink_if_present, marker)
        log = build.with_suffix('.log')
        log.touch()
        self.addCleanup(_unlink_if_present, log)
        install = installs/name
        install.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, install, ignore_errors=True)
        lock_path = build.with_suffix('.lock')
        acquired = threading.Event()
        release = threading.Event()

        def hold_lock():
            with _build_file_lock(lock_path):
                acquired.set()
                release.wait(15)

        thread = threading.Thread(target=hold_lock)
        scan = clean._get_used_build_paths

        def scan_then_start(*args):
            result = scan(*args)
            if thread.ident is None:
                thread.start()
                self.assertTrue(acquired.wait(10))
            return result

        try:
            with mock.patch.object(clean, '_get_used_build_paths',
                                   side_effect=scan_then_start):
                clean.delete_lingering_build_files(self.pav_cfg, builds, tests)
                clean.delete_unused_builds(self.pav_cfg, builds, tests)
            for path in (build, marker, log, install, lock_path):
                self.assertTrue(path.exists(), str(path))
        finally:
            release.set()
            if thread.ident is not None:
                thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertFalse(lock_path.exists())

    def test_cleanup_reports_expired_build_locks(self):
        """Report blocked paths without removing expired locks or artifacts."""
        cases = (('build', 'build'), ('build', 'reference'),
                 ('spack', 'build'), ('spack', 'reference'),
                 ('references', 'reference'), ('staged', 'build'),
                 ('log', 'build'))
        for artifact, lock_type in cases:
            for verbose in (False, True):
                with self.subTest(artifact=artifact, lock=lock_type,
                                  verbose=verbose), \
                        tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    builds = root/'builds'
                    tests = root/'test_runs'
                    builds.mkdir()
                    tests.mkdir()
                    name = 'a123456789abcdef'
                    build = builds/name
                    if artifact == 'build':
                        target = build
                        target.mkdir()
                    elif artifact == 'spack':
                        target = root/'spack_installs'/name
                        target.mkdir(parents=True)
                    elif artifact == 'references':
                        target = root/'build_refs'/name
                        target.mkdir(parents=True)
                        (target/'s1.1').touch()
                    elif artifact == 'staged':
                        target = builds/(clean._STAGING_PREFIX + name + '--' +
                                         uuid.uuid4().hex)
                        target.mkdir()
                    else:
                        target = build.with_suffix('.log')
                        target.touch()
                    lock_path = (builder._build_reference_lock_path(build)
                                 if lock_type == 'reference'
                                 else build.with_suffix('.lock'))
                    owner = builder._BuildLock(lock_path, lifetime=-60)
                    with owner:
                        if artifact == 'log':
                            msgs = clean.delete_lingering_build_files(
                                {'max_threads': 1}, builds, tests, verbose)
                        else:
                            count, msgs = clean.delete_unused_builds(
                                {'max_threads': 1}, builds, tests, verbose)
                            self.assertEqual(count, 0)
                        self.assertEqual(len(msgs), 1, msgs)
                        self.assertIn(str(lock_path), msgs[0])
                        self.assertIn('may still be in use', msgs[0])
                        self.assertIn('Verify its owner has stopped', msgs[0])
                        self.assertIn('lock and its claim file', msgs[0])
                        self.assertTrue(target.exists())
                        self.assertTrue(lock_path.exists())
                        self.assertTrue(owner._claimfile.exists())

    def test_cleanup_keeps_ordinary_contention_quiet(self):
        """A fresh lock skips cleanup without warning or removal."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            builds = root/'builds'
            tests = root/'test_runs'
            builds.mkdir()
            tests.mkdir()
            build = builds/'a123456789abcdef'
            build.mkdir()
            lock_path = build.with_suffix('.lock')
            with builder._BuildLock(lock_path):
                for verbose in (False, True):
                    count, msgs = clean.delete_unused_builds(
                        {'max_threads': 1}, builds, tests, verbose)
                    self.assertEqual((count, msgs), (0, []))
                    self.assertTrue(build.exists())
                    self.assertTrue(lock_path.exists())

    def test_clean_command_reports_expired_locks(self):
        """Both normal and verbose cleanup show the recovery message."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            builds = root/'builds'
            tests = root/'test_runs'
            builds.mkdir()
            tests.mkdir()
            build = builds/'a123456789abcdef'
            build.mkdir()
            build.with_suffix('.log').touch()
            lock_path = build.with_suffix('.lock')
            clean_cmd = commands.get_command('clean')
            with builder._BuildLock(lock_path, lifetime=-60):
                for verbose in (False, True):
                    with self.subTest(verbose=verbose):
                        clean_cmd.silence()
                        flags = ['clean', '--verbose'] if verbose else ['clean']
                        args = arguments.get_parser().parse_args(flags)
                        configs = {'test': {'working_dir': root}}
                        with mock.patch.object(self.pav_cfg, 'configs', configs), \
                                mock.patch.object(clean, 'delete_tests',
                                                  return_value=(0, [])), \
                                mock.patch.object(clean, 'delete_series',
                                                  return_value=(0, [])), \
                                mock.patch.object(clean, 'clean_groups',
                                                  return_value=(0, [])):
                            self.assertEqual(clean_cmd.run(self.pav_cfg, args), 0)
                        output = clean_cmd.outfile.getvalue()
                        self.assertIn(str(lock_path), output)
                        self.assertEqual(
                            output.count('Verify its owner has stopped'), 1)
                        self.assertIn('lock and its claim file', output)
                        self.assertTrue(build.exists())

    def test_clean_scans_used_builds_once_per_pass(self):
        """Each cleanup pass scans test runs once regardless of candidates."""
        builds = self.working_dir/'builds'
        tests = self.working_dir/'test_runs'
        installs = self.working_dir/'spack_installs'
        builds.mkdir(exist_ok=True)
        tests.mkdir(exist_ok=True)
        name = 'bbdcba9876543210'
        build = builds/name
        build.mkdir()
        self.addCleanup(shutil.rmtree, build, ignore_errors=True)
        log = build.with_suffix('.log')
        log.touch()
        self.addCleanup(_unlink_if_present, log)
        install = installs/name
        install.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, install, ignore_errors=True)

        for index in range(3):
            orphan_name = 'c' * 15 + str(index)
            orphan = installs/orphan_name
            orphan.mkdir()
            self.addCleanup(shutil.rmtree, orphan, ignore_errors=True)
            orphan_log = builds/(orphan_name + '.log')
            orphan_log.touch()
            self.addCleanup(_unlink_if_present, orphan_log)

        with mock.patch.object(clean, '_get_used_build_paths',
                               return_value={name}) as scan:
            clean.delete_unused_builds(self.pav_cfg, builds, tests)
            self.assertEqual(scan.call_count, 1)
            clean.delete_lingering_build_files(self.pav_cfg, builds, tests)
            self.assertEqual(scan.call_count, 2)
        self.assertTrue(build.exists())
        self.assertTrue(install.exists())
        self.assertTrue(log.exists())

    def test_clean_prunes_live_build_references_in_batches(self):
        """Prune stale markers without monopolizing the publication lock."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            builds = root/'builds'
            tests = root/'test_runs'
            builds.mkdir()
            tests.mkdir()
            name = 'a' * 16
            test = tests/'s1.1'
            test.mkdir()
            (test/'attributes').write_text(json.dumps({'build_name': name}))
            incomplete = tests/'s1.2'
            incomplete.mkdir()
            refs = root/'build_refs'/name
            refs.mkdir(parents=True)
            (refs/'s1.1').touch()
            (refs/'s1.2').touch()
            for index in range(100):
                (refs/('s2.{}'.format(index + 1))).touch()

            # Count entries checked during each acquisition and verify a
            # publisher can take the lock between batches.
            original = clean._reference_is_live
            counts = []
            lock = clean._build_file_lock

            def check(ref, build_name, tests_dir):
                counts[-1] += 1
                return original(ref, build_name, tests_dir)

            @contextmanager
            def observed_lock(path, **kwargs):
                with lock(path, **kwargs) as held:
                    counts.append(0)
                    yield held
                with lock(path, timeout=0):
                    if len(counts) == 1:
                        published = tests/'s3.1'
                        published.mkdir()
                        (published/'attributes').write_text(
                            json.dumps({'build_name': name}))
                        (refs/'s3.1').touch()

            with mock.patch.object(clean, '_build_file_lock', observed_lock), \
                    mock.patch.object(clean, '_reference_is_live', check):
                count, msgs = clean.delete_unused_builds(
                    {'max_threads': 1}, builds, tests)
            self.assertEqual(count, 0)
            self.assertEqual(msgs, [])
            self.assertGreater(len(counts), 2)
            self.assertLessEqual(max(counts),
                                 clean._REFERENCE_SWEEP_BATCH_SIZE)
            self.assertEqual({path.name for path in refs.iterdir()},
                             {'s1.1', 's1.2', 's3.1'})

            shutil.rmtree(test)
            shutil.rmtree(incomplete)
            shutil.rmtree(tests/'s3.1')
            clean.delete_unused_builds({'max_threads': 1}, builds, tests)
            self.assertFalse(refs.exists())

    def test_reference_sweep_resumes_after_contention(self):
        """A busy later batch does not repeatedly restart at live entries."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            builds = root/'builds'
            builds.mkdir()
            tests = root/'test_runs'
            tests.mkdir()
            name = 'a' * 16
            refs = root/'build_refs'/name
            refs.mkdir(parents=True)
            live = tests/'s1.1'
            live.mkdir()
            (live/'attributes').write_text(json.dumps({'build_name': name}))
            (refs/'s1.1').touch()
            (refs/'s1.2').touch()
            lock = clean._build_file_lock

            for attempt in range(2):
                calls = []

                @contextmanager
                def contention(path, **kwargs):
                    calls.append(path)
                    if len(calls) == 2:
                        raise clean.LockTimeoutError('busy')
                    with lock(path, **kwargs) as held:
                        yield held

                with mock.patch.object(clean, '_REFERENCE_SWEEP_BATCH_SIZE', 1), \
                        mock.patch.object(clean, '_build_file_lock', contention):
                    clean.delete_unused_builds({'max_threads': 1}, builds, tests)
                if attempt == 0:
                    self.assertTrue((refs/'s1.2').exists())
            self.assertFalse((refs/'s1.2').exists())
            self.assertTrue((refs/'s1.1').exists())

            shutil.rmtree(live)
            clean.delete_unused_builds({'max_threads': 1}, builds, tests)
            self.assertFalse(refs.exists())
            self.assertFalse(clean._reference_cursor_path(builds, name).exists())

    def test_cleanup_reports_renewal_thread_start_failure(self):
        """Failure to start renewal is reported, not treated as contention."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            builds = root/'builds'
            tests = root/'test_runs'
            builds.mkdir()
            tests.mkdir()
            install = root/'spack_installs'/'a123456789abcdef'
            install.mkdir(parents=True)
            with mock.patch.object(threading.Thread, 'start',
                                   side_effect=RuntimeError('thread limit')):
                count, msgs = clean.delete_unused_builds(
                    {'max_threads': 1}, builds, tests)
            self.assertEqual(count, 0)
            self.assertTrue(install.exists())
            self.assertTrue(any('Could not start lock renewal' in msg
                                for msg in msgs))

    def test_cleanup_ignores_abandoned_workspace_lock(self):
        """A stale workspace lock cannot prevent unrelated cleanup."""
        builds = self.working_dir/'builds'
        tests = self.working_dir/'test_runs'
        builds.mkdir(exist_ok=True)
        tests.mkdir(exist_ok=True)
        with builder._BuildLock(builds.with_suffix('.lock'), lifetime=-60):
            clean.delete_unused_builds(self.pav_cfg, builds, tests)
            clean.delete_lingering_build_files(self.pav_cfg, builds, tests)

    def test_cleanup_prunes_stale_build_references(self):
        """Keep live references and remove artifacts with only stale ones."""
        builds = self.working_dir/'builds'
        tests = self.working_dir/'test_runs'
        installs = self.working_dir/'spack_installs'
        refs = self.working_dir/'build_refs'
        builds.mkdir(exist_ok=True)
        tests.mkdir(exist_ok=True)
        live_name = 'd' * 16
        stale_name = 'e' * 16
        reused_name = 'f' * 16
        live_test = tests/'s12345.1'
        live_test.mkdir()
        self.addCleanup(shutil.rmtree, live_test, ignore_errors=True)
        reused_test = tests/'s12345.3'
        reused_test.mkdir()
        (reused_test/'attributes').write_text(
            json.dumps({'build_name': 'a' * 16}))
        self.addCleanup(shutil.rmtree, reused_test, ignore_errors=True)
        for name, test_id in ((live_name, live_test.name),
                              (stale_name, 's12345.2'),
                              (reused_name, reused_test.name)):
            (refs/name).mkdir(parents=True)
            (refs/name/test_id).touch()
            (installs/name).mkdir(parents=True)
            self.addCleanup(shutil.rmtree, refs/name, ignore_errors=True)
            self.addCleanup(shutil.rmtree, installs/name, ignore_errors=True)

        # Both references appeared after the usage snapshot.
        with mock.patch.object(clean, '_get_used_build_paths', return_value=set()):
            clean.delete_unused_builds(self.pav_cfg, builds, tests)

        self.assertTrue((refs/live_name/live_test.name).exists())
        self.assertTrue((installs/live_name).exists())
        self.assertFalse((refs/stale_name).exists())
        self.assertFalse((installs/stale_name).exists())
        self.assertFalse((refs/reused_name).exists())
        self.assertFalse((installs/reused_name).exists())

    def test_cleanup_deletes_staged_spack_after_unlock(self):
        """A slow Spack deletion must not block a new test for that hash."""
        cfg = self._quick_test_cfg()
        cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
        old_test = self._quick_test(cfg, build=False, finalize=False)
        build = old_test.builder.path
        build.mkdir()
        old_test.builder.finished_path.touch()
        install = self.working_dir/'spack_installs'/old_test.builder.name
        install.mkdir(parents=True)
        (install/'old').touch()
        shutil.rmtree(old_test.path)
        self.addCleanup(shutil.rmtree, build, ignore_errors=True)
        self.addCleanup(_unlink_if_present, old_test.builder.finished_path)
        self.addCleanup(shutil.rmtree, install, ignore_errors=True)

        deleting = threading.Event()
        release = threading.Event()
        errors = []
        remove_tree = shutil.rmtree

        def slow_remove(path, *args, **kwargs):
            if (Path(path).parent == install.parent and
                    Path(path).name.startswith(clean._STAGING_PREFIX)):
                deleting.set()
                if not release.wait(10):
                    raise AssertionError('Staged deletion was not released')
            return remove_tree(path, *args, **kwargs)

        def run_cleanup():
            try:
                clean.delete_unused_builds(
                    self.pav_cfg, build.parent, self.working_dir/'test_runs')
            except Exception as err:
                errors.append(err)

        thread = threading.Thread(target=run_cleanup)
        with mock.patch.object(clean.shutil, 'rmtree', side_effect=slow_remove):
            thread.start()
            try:
                self.assertTrue(deleting.wait(10))
                self.assertFalse(build.exists())
                self.assertFalse(install.exists())
                new_test = self._quick_test(cfg, build=False, finalize=False)
                self.assertEqual(new_test.builder.name, old_test.builder.name)
                install.mkdir()
                (install/'new').touch()
            finally:
                release.set()
                thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue((install/'new').exists())

    def test_cleanup_handles_concurrent_staged_deletion(self):
        """A missing child during traversal does not cause a false error."""
        with tempfile.TemporaryDirectory() as tmp:
            staged = Path(tmp)/'staged'
            staged.mkdir()
            (staged/'payload').touch()
            unlink = clean.os.unlink
            removed = []

            def concurrently_removed(path, *args, **kwargs):
                if path == 'payload' and not removed:
                    removed.append(path)
                    unlink(path, *args, **kwargs)
                    raise FileNotFoundError(errno.ENOENT, 'already removed')
                return unlink(path, *args, **kwargs)

            msgs = []
            with mock.patch.object(clean.os, 'unlink',
                                   side_effect=concurrently_removed):
                self.assertTrue(clean._remove_staged([staged], msgs))
            self.assertEqual(removed, ['payload'])
            self.assertEqual(msgs, [])
            self.assertFalse(staged.exists())

    def test_cleanup_recovers_abandoned_staged_artifacts(self):
        """Do not sweep a staging operation that still holds its locks."""
        builds = self.working_dir/'builds'
        tests = self.working_dir/'test_runs'
        spack = self.working_dir/'spack_installs'
        builds.mkdir(exist_ok=True)
        tests.mkdir(exist_ok=True)
        staged = spack/(clean._STAGING_PREFIX + 'a' * 16 + '--' +
                        uuid.uuid4().hex)
        staged.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, staged, ignore_errors=True)
        build_path = builds/('a' * 16)
        with _build_file_lock(builder._build_reference_lock_path(build_path)):
            clean.delete_unused_builds(self.pav_cfg, builds, tests)
            self.assertTrue(staged.exists())
        clean.delete_unused_builds(self.pav_cfg, builds, tests)
        self.assertFalse(staged.exists())

    def test_cleanup_staging_rolls_back_safely(self):
        """A failed staging step cannot leave a misleading finished marker."""
        for fail_rollback in (False, True):
            with self.subTest(fail_rollback=fail_rollback), \
                    tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                builds = root/'builds'
                builds.mkdir()
                build = builds/'abcd'
                build.mkdir()
                marker = build.with_suffix('.finished')
                marker.touch()
                spack = root/'spack_installs'/'abcd'
                spack.mkdir(parents=True)
                rename = Path.rename

                def fail_rename(path, dest):
                    if path == spack:
                        raise PermissionError('staging failed')
                    if fail_rollback and dest == build:
                        raise PermissionError('rollback failed')
                    return rename(path, dest)

                with mock.patch.object(Path, 'rename', autospec=True,
                                       side_effect=fail_rename):
                    with self.assertRaises(OSError):
                        clean._stage_build_artifacts(build, spack)
                self.assertTrue(spack.exists())
                self.assertEqual(build.exists(), not fail_rollback)
                self.assertEqual(marker.exists(), not fail_rollback)

    def test_cleanup_staging_needs_no_new_directory(self):
        """Staging still works when creating directories is unavailable."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build = root/'abcd'
            build.mkdir()
            marker = build.with_suffix('.finished')
            marker.touch()
            with mock.patch.object(Path, 'mkdir',
                                   side_effect=OSError('out of inodes')):
                staged = clean._stage_build_artifacts(build)
            self.assertEqual(len(staged), 2)
            self.assertFalse(build.exists())
            self.assertFalse(marker.exists())
            self.assertTrue(all(path.exists() for path in staged))

    def test_staged_deletion_reports_missing_child(self):
        """A vanished child is not success while the staged root remains."""
        with tempfile.TemporaryDirectory() as tmp:
            staged = Path(tmp)/'staged'
            staged.mkdir()
            (staged/'remaining').touch()
            msgs = []
            with mock.patch.object(clean.shutil, 'rmtree',
                                   side_effect=FileNotFoundError('child missing')):
                self.assertFalse(clean._remove_staged([staged], msgs))
            self.assertTrue(staged.exists())
            self.assertEqual(len(msgs), 1)
            self.assertIn('child missing', msgs[0])
            msgs = []
            self.assertTrue(clean._remove_staged([Path(tmp)/'gone'], msgs))
            self.assertEqual(msgs, [])

    def test_cleanup_does_not_count_failed_staged_deletion(self):
        """An undeleted Spack tree is not reported as removed."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            builds = root/'builds'
            tests = root/'test_runs'
            installs = root/'spack_installs'
            builds.mkdir()
            tests.mkdir()
            install = installs/'a123456789abcdef'
            install.mkdir(parents=True)
            (install/'payload').touch()
            with mock.patch.object(clean.shutil, 'rmtree',
                                   side_effect=PermissionError('denied')):
                count, msgs = clean.delete_unused_builds(
                    {'max_threads': 1}, builds, tests)
            self.assertEqual(count, 0)
            self.assertTrue(any('denied' in msg for msg in msgs))
            self.assertEqual(len(list(installs.glob('.pav-clean-*'))), 1)
            clean.delete_unused_builds({'max_threads': 1}, builds, tests)
            self.assertEqual(list(installs.glob('.pav-clean-*')), [])

    def test_cleanup_reports_filesystem_timeout(self):
        """A filesystem timeout is an error, not lock contention."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            builds = root/'builds'
            tests = root/'test_runs'
            builds.mkdir()
            tests.mkdir()
            install = root/'spack_installs'/'a123456789abcdef'
            install.mkdir(parents=True)
            timeout = TimeoutError(errno.ETIMEDOUT, 'filesystem timed out')
            with mock.patch.object(clean, '_build_file_lock',
                                   side_effect=timeout):
                count, msgs = clean.delete_unused_builds(
                    {'max_threads': 1}, builds, tests)
            self.assertEqual(count, 0)
            self.assertTrue(install.exists())
            self.assertTrue(any('filesystem timed out' in msg for msg in msgs))

    def test_clean_shows_build_errors_without_verbose(self):
        """Cleanup errors must be visible with the default output options."""
        args = arguments.get_parser().parse_args(['clean'])
        clean_cmd = commands.get_command('clean')
        clean_cmd.silence()
        with mock.patch.object(clean, 'delete_tests', return_value=(0, [])), \
                mock.patch.object(clean, 'delete_series', return_value=(0, [])), \
                mock.patch.object(clean, 'delete_unused_builds',
                                  return_value=(0, ['staged deletion failed'])), \
                mock.patch.object(clean, 'delete_lingering_build_files',
                                  return_value=[]), \
                mock.patch.object(clean, 'clean_groups', return_value=(0, [])):
            self.assertEqual(clean_cmd.run(self.pav_cfg, args), 0)
        self.assertIn('staged deletion failed', clean_cmd.outfile.getvalue())

    def test_clean_with_created_flag(self):
        """Test clean command with multiple date formats."""

        arg_parser = arguments.get_parser()

        args = arg_parser.parse_args([
            'run',
            '-H', 'this',
            'clean_test'
        ])
        run_cmd = commands.get_command(args.command_name)
        run_cmd.silence()
        run_cmd.run(self.pav_cfg, args)

        args = arg_parser.parse_args([
            'clean',
            '--filter', 'created>5 weeks'
        ])

        clean_cmd = commands.get_command(args.command_name)
        clean_cmd.silence()

        self.assertEqual(clean_cmd.run(self.pav_cfg, args), 0)

        args = arg_parser.parse_args([
            'run',
            '-H', 'this',
            'clean_test'
        ])
        run_cmd = commands.get_command(args.command_name)
        run_cmd.silence()
        run_cmd.run(self.pav_cfg, args)

