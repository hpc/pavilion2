import json
import shutil
import threading
import time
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

        # This is a normal build hash. dir_db skips it because it is not a
        # test ID, so the Spack install sweep must remove its cached build.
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

