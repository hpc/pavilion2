import json
import os
import time
from unittest.mock import patch

from pavilion import arguments
from pavilion import clean
from pavilion import commands
from pavilion import plugins
from pavilion.unittest import PavTestCase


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

    def test_clean_inaccessible_test(self):
        """Report an unreadable run, remove others, and retain builds."""
        tests_dir = self.working_dir/'test_runs'
        tests_dir.mkdir(exist_ok=True)
        blocked = tests_dir/'90001'
        removable = tests_dir/'90002'
        blocked.mkdir()
        removable.mkdir()
        (removable/'attributes').write_text('{}')
        builds_dir = self.working_dir/'builds'
        builds_dir.mkdir(exist_ok=True)
        build = builds_dir/'90003'
        build.mkdir()
        build.with_suffix('.finished').touch()

        args = arguments.get_parser().parse_args(['clean', '--all'])
        cmd = commands.get_command('clean')
        cmd.silence()
        blocked.chmod(0)
        try:
            if os.access(blocked, os.X_OK):
                self.skipTest('Directory permissions are not enforced')
            self.assertEqual(cmd.run(self.pav_cfg, args), 0)
        finally:
            blocked.chmod(0o700)

        self.assertTrue(blocked.exists())
        self.assertFalse(removable.exists())
        self.assertTrue(build.exists())
        self.assertIn('test_runs/90001', cmd.errfile.getvalue())
        self.assertIn('keeping builds', cmd.errfile.getvalue())

    def test_clean_remove_permission_error(self):
        """Report removal errors without stopping subsequent removals."""
        tests_dir = self.working_dir/'test_runs'
        tests_dir.mkdir(exist_ok=True)
        blocked = tests_dir/'90011'
        removable = tests_dir/'90012'
        for path in (blocked, removable):
            path.mkdir()
            (path/'attributes').write_text('{}')

        original = clean.shutil.rmtree

        def remove(path, *args, **kwargs):
            if str(path) == str(blocked):
                raise PermissionError(13, 'Permission denied', str(path))
            return original(path, *args, **kwargs)

        args = arguments.get_parser().parse_args(['clean', '--all'])
        cmd = commands.get_command('clean')
        cmd.silence()
        with patch.object(clean.shutil, 'rmtree', side_effect=remove):
            self.assertEqual(cmd.run(self.pav_cfg, args), 0)

        self.assertTrue(blocked.exists())
        self.assertFalse(removable.exists())
        self.assertIn('test_runs/90011', cmd.errfile.getvalue())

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

