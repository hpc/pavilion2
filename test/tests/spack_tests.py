"""Test the functionality of the Spack integration."""

import os
import shutil
import unittest
from pathlib import Path

from pavilion import plugins
from pavilion.unittest import PavTestCase
from pavilion.test_config.spack import SpackEnvConfig


def has_spack_path():
    """Check if we have an activated spack install."""

    spack_path = Path(__file__).parents[1]/'spack'

    return spack_path.exists()


class SpackTests(PavTestCase):

    def set_up(self):

        self.working_dir = self.pav_cfg['working_dir']
        plugins.initialize_plugins(self.pav_cfg)

    @unittest.skipIf(not has_spack_path(), "spack dir does not exist")
    def test_spack_build(self):
        """Test to ensure that a test is built correctly."""

        cfg = self._quick_test_cfg()

        cfg['build']['spack'] = {
            'install': 'gmake',
            'load': 'gmake',
        }
        cfg["build"]["timeout"] = 60
        cfg['run']['spack'] = {
            'load': 'gmake'
        }
        cfg['run']['cmds'] = [
            'which gmake'
        ]

        test = self._quick_test(cfg, 'spack_build')
        spack_build_env = test.path/'build'/'spack.yaml'

        # We should have created a spack.yaml (spack build env) file.
        self.assertTrue(spack_build_env.exists())
        with spack_build_env.open() as spack_env_file:
            # Spack adds environment-managed keys, such as ``specs``, after
            # Pavilion creates this file. Read the raw YAML so those keys do
            # not need to be part of Pavilion's configuration schema.
            spack_env = SpackEnvConfig.load_raw(spack_env_file)

        install_tree = spack_env['spack']['config']['install_tree']
        self.assertEqual(
            install_tree['root'],
            test.builder.spack_install_path.as_posix())
        self.assertEqual(install_tree['projections']['all'],
                         '{name}-{version}-{hash}')

        build_log_path = test.path/'build.log'
        with build_log_path.open() as build_log:
            build_log_str = build_log.read()

        # Ensure spack package is installed. The plus lets us know the package
        # was successfully added as a spec to the env.
        self.assertTrue("[+]" in build_log_str,
                        msg="Spack package not installed. \n{}".format(build_log_str))

        # Ensure spack package is installed in the correct location. If it
        # installed correctly, this directory should not be empty.
        spack_install_dir = test.builder.spack_install_path
        self.assertIsNot(os.listdir(str(spack_install_dir)), [])

        # Ensure spack package can be loaded in the build section. Will only
        # see the following if the package install was unsuccessful.
        self.assertFalse("==> Error: Spec 'gmake' matches no installed "
                         "packages." in build_log_str,
                         msg="Build Log:\n{}".format(build_log_str))

        # The shared builder may be removed before a scheduled run starts.
        # The copied environment and persistent install tree must still load
        # the package.
        shutil.rmtree(test.builder.path, ignore_errors=True)
        run_return = test.run()

        run_log_path = test.path/'run.log'
        with run_log_path.open() as run_log:
            run_log_str = run_log.read()

        self.assertEqual(run_return, 0,
                         msg="Run Log:\n{}".format(run_log_str))

        # Ensure spack package can be loaded in the run section.
        self.assertFalse("==> Error: Spec 'gmake' matches no installed "
                         "packages." in run_log_str,
                         msg="Run Log:\n{}".format(run_log_str))

        self.assertIn('In environment {}'.format(
            test.build_path.as_posix()), run_log_str)

        self.assertIn('has been reindexed', run_log_str,
                      msg="Run Log:\n{}".format(run_log_str))

        # Demonstrates it is using the package installed for its build.
        self.assertIn(test.builder.spack_install_path.as_posix(),
                      run_log_str,
                      msg="Run Log:\n{}".format(run_log_str))
