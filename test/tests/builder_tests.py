import copy
import errno
import io
import os
import pathlib
import shlex
import signal
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from flufl.lock import NotLockedError
from pavilion import builder, arguments, wget, plugins, commands, extract, clean
from pavilion.build_tracker import MultiBuildTracker, DummyTracker
from pavilion.errors import (LockfileError, LockTimeoutError, TestRunError,
                             TestBuilderError,
                             TestSetError)
from pavilion.series.test_set import TestSet
from pavilion.status_file import STATES
from pavilion.test_run import TestAttributes
from pavilion.unittest import PavTestCase


def _unlink_if_present(path):
    """Remove a test artifact if it is still present."""
    try:
        path.unlink()
    except FileNotFoundError:
        pass


class BuilderTests(PavTestCase):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.link_files(
                    "hosts/this.yaml",
                    "suites/circular_symlinks",
                    "test_src/binfile.*",
                    "test_src/file_tests.tgz",
                    "test_src/src*",
                    "test_src/no_encaps.*",
                    "test_src/softlink.zip",
                    "test_src/foo/bar/deep.zip",
                    "test_src/../outside.zip")

    def setUp(self):
        plugins.initialize_plugins(self.pav_cfg)
        build_cmd = commands.get_command('run')
        build_cmd.silence()

    def test_build_locking(self):
        """Make sure multiple builds of the same hash lock each other out."""

        # Make a unique build.
        test_cfg = self._quick_test_cfg()
        test_cfg['build']['cmds'] = ['sleep 0.2']

        num_tests = 3

        mb_tracker = MultiBuildTracker()
        tests = []
        threads = []

        for _ in range(num_tests):
            tests.append(self._quick_test(test_cfg, build=False, finalize=False))

        for test in tests:
            tracker = mb_tracker.register(test)
            thread = threading.Thread(target=test.builder.build, args=(test.id, tracker))
            threads.append(thread)
            thread.run()

        map(lambda x: x.join(), threads)

        states = [test.status.current().state for test in tests]
        reused = list(filter(lambda x: x == STATES.BUILD_REUSED, states))
        self.assertEqual(len(reused), num_tests - 1)
        self.assertIn(STATES.BUILD_SUCCESS, states)

    def test_build_locking_across_trackers(self):
        """Independent trackers must serialize builds with the same hash."""
        cfg = self._quick_test_cfg()
        cfg['build']['cmds'] = ['echo shared']
        cfg['build']['on_nodes'] = 'true'
        first = self._quick_test(cfg, build=False, finalize=False)
        second = self._quick_test(cfg, build=False, finalize=False)
        self.assertEqual(first.builder.path, second.builder.path)

        entered = threading.Event()
        release = threading.Event()
        second_started = threading.Event()
        results = []
        file_lock = builder._build_file_lock

        @contextmanager
        def observe_lock(path, timeout=None):
            if threading.current_thread() is second_thread:
                second_started.set()
            with file_lock(path, timeout=timeout):
                yield

        def do_build(path, cancel_event, test_id, tracker):
            entered.set()
            self.assertTrue(release.wait(10))
            path.mkdir()
            return True

        def run(test):
            tracker = MultiBuildTracker().register(test)
            results.append(test.builder.build(test.id, tracker))

        with mock.patch.object(builder.TestBuilder, '_build',
                               side_effect=do_build) as build, \
                mock.patch.object(builder, '_build_file_lock', observe_lock):
            first_thread = threading.Thread(target=run, args=(first,))
            second_thread = threading.Thread(target=run, args=(second,))
            first_thread.start()
            try:
                self.assertTrue(entered.wait(10))
                second_thread.start()
                self.assertTrue(second_started.wait(10))
                second_thread.join(0.5)
                self.assertTrue(second_thread.is_alive())
                self.assertEqual(build.call_count, 1)
            finally:
                release.set()
                first_thread.join(15)
                if second_thread.ident is not None:
                    second_thread.join(15)

            self.assertFalse(first_thread.is_alive())
            self.assertFalse(second_thread.is_alive())
            self.assertEqual(results, [True, True])
            self.assertEqual(build.call_count, 1)

    def test_lock_refresh_failure_after_link_cleans_owned_lock(self):
        """A failed initial refresh must not strand the acquired link."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'build.lock'
            touch = builder._BuildLock._touch
            calls = []

            def fail_after_link(lock, *args, **kwargs):
                calls.append(lock._claimfile)
                if len(calls) == 2:
                    raise OSError(errno.EIO, 'refresh failed')
                return touch(lock, *args, **kwargs)

            with mock.patch.object(builder._BuildLock, '_touch',
                                   autospec=True, side_effect=fail_after_link):
                with self.assertRaisesRegex(OSError, 'refresh failed'):
                    with builder._build_file_lock(path):
                        self.fail('Lock acquisition should fail')
            self.assertFalse(path.exists())
            self.assertFalse(calls[0].exists())
            with builder._build_file_lock(path, timeout=0):
                self.assertTrue(path.exists())

    def test_lock_refresh_failure_preserves_replaced_lock(self):
        """Acquisition cleanup must not remove another owner's lock."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'build.lock'
            touch = builder._BuildLock._touch
            calls = []

            def replace_after_link(lock, *args, **kwargs):
                calls.append(lock._claimfile)
                if len(calls) == 2:
                    path.unlink()
                    path.write_text('another owner')
                    raise OSError(errno.EIO, 'refresh failed')
                return touch(lock, *args, **kwargs)

            with mock.patch.object(builder._BuildLock, '_touch',
                                   autospec=True, side_effect=replace_after_link):
                with self.assertRaisesRegex(OSError, 'refresh failed'):
                    with builder._build_file_lock(path):
                        self.fail('Lock acquisition should fail')
            self.assertEqual(path.read_text(), 'another owner')
            self.assertFalse(calls[0].exists())

    def test_lock_refresh_failure_keeps_unverifiable_lock(self):
        """Keep both links if ownership cannot be checked safely."""
        for check_error in (PermissionError('cannot verify'),
                            FileNotFoundError('cannot verify')):
            with self.subTest(error=type(check_error).__name__), \
                    tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp)/'build.lock'
                touch = builder._BuildLock._touch
                calls = []

                def fail_after_link(lock, *args, **kwargs):
                    calls.append(lock._claimfile)
                    if len(calls) == 2:
                        raise OSError(errno.EIO, 'refresh failed')
                    return touch(lock, *args, **kwargs)

                with mock.patch.object(builder._BuildLock, '_touch',
                                       autospec=True,
                                       side_effect=fail_after_link), \
                        mock.patch('os.path.samefile',
                                   side_effect=check_error), \
                        mock.patch.object(
                            builder._BuildLock, '_discard_unlinked_claim',
                            side_effect=AssertionError('unsafe cleanup')):
                    with self.assertRaisesRegex(type(check_error),
                                                'cannot verify'):
                        with builder._build_file_lock(path):
                            self.fail('Lock acquisition should fail')
                self.assertTrue(path.exists())
                self.assertTrue(calls[0].exists())
                self.assertTrue(os.path.samefile(path, calls[0]))

    def test_initial_lock_touch_failure_removes_unlinked_claim(self):
        """Failed first touches do not accumulate orphan claim files."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'build.lock'
            with mock.patch.object(builder._BuildLock, '_touch',
                                   side_effect=OSError(errno.EIO,
                                                       'touch failed')):
                for _ in range(3):
                    with self.assertRaisesRegex(OSError, 'touch failed'):
                        with builder._build_file_lock(path):
                            self.fail('Lock acquisition should fail')
            self.assertEqual(list(Path(tmp).iterdir()), [])
            with builder._build_file_lock(path, timeout=0):
                self.assertTrue(path.exists())

    def test_failed_claim_write_removes_unlinked_claim(self):
        """A partially written claim is removed when acquisition fails."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'build.lock'

            def fail_write(lock):
                lock._claimfile.write_text('partial')
                raise OSError(errno.ENOSPC, 'claim write failed')

            with mock.patch.object(builder._BuildLock, '_write',
                                   autospec=True, side_effect=fail_write):
                with self.assertRaisesRegex(OSError, 'claim write failed'):
                    with builder._build_file_lock(path):
                        self.fail('Lock acquisition should fail')
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_wait_error_removes_contender_claim(self):
        """A filesystem error while waiting leaves the owner untouched."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'build.lock'
            owner = builder._BuildLock(path)
            contender = builder._BuildLock(path)
            with owner:
                with mock.patch.object(
                        builder._BuildLock, '_releasetime',
                        new_callable=mock.PropertyMock,
                        side_effect=OSError(errno.EIO, 'stat failed')):
                    with self.assertRaisesRegex(OSError, 'stat failed'):
                        contender.lock()
                self.assertTrue(os.path.samefile(path, owner._claimfile))
                self.assertFalse(contender._claimfile.exists())

    def test_initial_lock_touch_failure_retains_active_claim(self):
        """A repeated acquisition failure must not unlink an active claim."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'build.lock'
            owner = builder._BuildLock(path)
            with owner:
                with mock.patch.object(builder._BuildLock, '_touch',
                                       side_effect=OSError(errno.EIO,
                                                           'touch failed')):
                    with self.assertRaisesRegex(OSError, 'touch failed'):
                        owner.lock()
                self.assertTrue(os.path.samefile(path, owner._claimfile))

    def test_expired_build_lock_is_not_broken(self):
        """An expired lease must not allow another builder to proceed."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'build.lock'
            owner = builder._BuildLock(path, lifetime=-60)
            contender = builder._BuildLock(path, lifetime=60)
            with owner:
                with self.assertRaisesRegex(LockfileError, 'may still be in use'):
                    contender.lock()
                self.assertTrue(path.exists())
                self.assertFalse(contender._claimfile.exists())
                self.assertTrue(owner.is_locked)

    def test_build_lock_refresh_extends_lease(self):
        """The renewal thread extends the actual lock file's lease."""
        renewed = threading.Event()
        refresh_lock = builder._BuildLock.refresh
        expirations = []

        def refresh(lock):
            # Force a known old expiration without relying on wall-clock
            # progress or the filesystem's timestamp resolution.
            os.utime(lock._claimfile, (1, 1))
            before = lock._claimfile.stat().st_mtime
            refresh_lock(lock)
            expirations.append((before, lock._claimfile.stat().st_mtime))
            renewed.set()

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(builder, '_BUILD_LOCK_REFRESH_INTERVAL', 0.01), \
                mock.patch.object(builder._BuildLock, 'refresh',
                                  autospec=True, side_effect=refresh):
            with builder._build_file_lock(Path(tmp)/'build.lock'):
                self.assertTrue(renewed.wait(5))
        self.assertGreater(expirations[0][1], expirations[0][0])

    def test_build_lock_refresh_retries(self):
        """A transient renewal error must not stop later renewals."""
        renewed = threading.Event()
        calls = []
        refresh_lock = builder._BuildLock.refresh
        expirations = []

        def refresh(lock):
            calls.append(None)
            if len(calls) == 1:
                os.utime(lock._claimfile, (1, 1))
                raise OSError('temporary filesystem error')
            before = lock._claimfile.stat().st_mtime
            refresh_lock(lock)
            expirations.append((before, lock._claimfile.stat().st_mtime))
            renewed.set()

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(builder, '_BUILD_LOCK_REFRESH_INTERVAL', 0.01), \
                mock.patch.object(builder._BuildLock, 'refresh',
                                  autospec=True, side_effect=refresh), \
                self.assertLogs(builder.LOGGER, level='ERROR') as logs:
            with builder._build_file_lock(Path(tmp)/'build.lock'):
                self.assertTrue(renewed.wait(5))
        self.assertGreaterEqual(len(calls), 2)
        self.assertGreater(expirations[0][1], expirations[0][0])
        self.assertIn('temporary filesystem error', logs.output[0])

    def test_build_reports_expired_lock(self):
        """Report an expired lock without modifying the active build."""
        cfg = self._quick_test_cfg()
        cfg['build']['cmds'] = ['echo shared']
        test = self._quick_test(cfg, build=False, finalize=False)
        tracker = MultiBuildTracker().register(test)
        path = test.builder.path
        path.mkdir()
        payload = path/'active'
        payload.touch()
        lock_path = path.parent/(test.builder.name + '.lock')
        with builder._BuildLock(lock_path, lifetime=-60):
            self.assertFalse(test.builder.build(test.id, tracker))
            self.assertEqual(test.status.current().state, STATES.BUILD_ERROR)
            self.assertTrue(payload.exists())
            self.assertFalse(test.builder.finished_path.exists())

    def test_expired_lock_is_not_scheduled(self):
        """A failed lock must reach the test-set build coordinator."""
        cfg = self._quick_test_cfg()
        cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
        test = self._quick_test(cfg, build=False, finalize=False)
        test_set = TestSet(self.pav_cfg, 'lock_failure', [],
                           ignore_errors=True)
        test_set.ready_to_build = [test]
        lock_path = test.builder.path.with_suffix('.lock')

        with builder._BuildLock(lock_path, lifetime=-60):
            test_set.build()

        self.assertNotIn(test, test_set.ready_to_start)
        self.assertEqual(test.status.current().state, STATES.BUILD_ERROR)

    def test_filesystem_lock_errors_are_not_scheduled(self):
        """Acquisition and release errors both fail the test-set build."""
        for during_release in (False, True):
            with self.subTest(during_release=during_release):
                cfg = self._quick_test_cfg()
                cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
                test = self._quick_test(cfg, build=False, finalize=False)
                test_set = TestSet(self.pav_cfg, 'io_failure', [],
                                   ignore_errors=True)
                test_set.ready_to_build = [test]

                @contextmanager
                def failed_lock(path, timeout=None):
                    if not during_release:
                        raise PermissionError('cannot create lock')
                    yield
                    raise NotLockedError('lock lost')

                def rebuild(path, cancel_event, test_id, tracker):
                    path.mkdir()
                    return True

                self.addCleanup(shutil.rmtree, test.builder.path,
                                ignore_errors=True)
                self.addCleanup(_unlink_if_present, test.builder.finished_path)
                with mock.patch.object(builder, '_build_file_lock', failed_lock), \
                        mock.patch.object(test.builder, '_build',
                                          side_effect=rebuild):
                    test_set.build()
                self.assertNotIn(test, test_set.ready_to_start)
                self.assertEqual(test.status.current().state, STATES.BUILD_ERROR)

    def test_renewal_thread_failure_is_not_scheduled(self):
        """A failed renewal thread cannot make a failed build look ready."""
        cfg = self._quick_test_cfg()
        cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
        test = self._quick_test(cfg, build=False, finalize=False)
        test_set = TestSet(self.pav_cfg, 'renewal_failure', [],
                           ignore_errors=True)
        test_set.ready_to_build = [test]
        start = threading.Thread.start

        def start_or_fail(thread):
            if getattr(thread._target, '__name__', '') == 'refresh':
                raise RuntimeError("can't start new thread")
            return start(thread)

        with mock.patch.object(threading.Thread, 'start', autospec=True,
                               side_effect=start_or_fail):
            test_set.build()
        self.assertTrue(test.complete)
        self.assertEqual(test.status.current().state, STATES.BUILD_ERROR)
        self.assertIn('Could not start lock renewal', test.status.current().note)
        self.assertNotIn(test, test_set.ready_to_start)
        self.assertFalse(test.builder.path.with_suffix('.lock').exists())

    def test_launcher_prefers_bundled_libraries(self):
        """Working directory and PYTHONPATH cannot shadow bundled flufl."""
        with tempfile.TemporaryDirectory() as tmp:
            shadow = Path(tmp)/'flufl'
            shadow.mkdir()
            (shadow/'__init__.py').write_text(
                'raise ImportError("inherited flufl was loaded")\n')
            (shadow/'pavilion_probe.py').write_text('VALUE = 42\n')
            env = dict(os.environ, PYTHONPATH=tmp,
                       PAV_CONFIG_DIR=str(self.pav_config_dir))
            result = subprocess.run(
                [str(self.PAV_ROOT_DIR/'bin'/'pav'), '--version'],
                env=env, cwd=tmp, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('Pavilion ', result.stdout)

            # Also exercise the inherited path independently of the cwd.
            result = subprocess.run(
                [str(self.PAV_ROOT_DIR/'bin'/'pav'), '--version'],
                env=env, cwd=str(self.PAV_ROOT_DIR), stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)

            # Other flufl namespace members remain available after choosing
            # Pavilion's bundled lock implementation.
            env['PYTHONPATH'] = os.pathsep.join(
                (str(self.PAV_ROOT_DIR/'lib'), tmp))
            result = subprocess.run(
                [sys.executable, '-c',
                 'import pavilion; import flufl.lock, flufl.pavilion_probe; '
                 'assert flufl.pavilion_probe.VALUE == 42'],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                universal_newlines=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_launcher_loads_plugin_helper_from_cwd(self):
        """Plugins can import helpers from the launch directory."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root/'config'
            plugins_dir = config/'plugins'/'result_logger'
            plugins_dir.mkdir(parents=True)
            work = root/'work'
            work.mkdir()
            cwd = root/'cwd'
            cwd.mkdir()
            (config/'pavilion.yaml').write_text(
                'working_dir: {}\nconfig_dirs:\n  - {}\n'
                .format(work, config))
            (cwd/'pav_local_helper.py').write_text(
                'from pathlib import Path\n'
                'Path("plugin-imported").touch()\n')
            (plugins_dir/'local.yapsy-plugin').write_text(
                '[Core]\nName = local\nModule = local\n')
            (plugins_dir/'local.py').write_text(
                'import pav_local_helper\n'
                'from pavilion.result_logging import ResultLoggerPlugin\n'
                'class Local(ResultLoggerPlugin):\n'
                '    def __init__(self):\n'
                '        super().__init__(name="local", description="local")\n'
                '    def validate_config(self, config):\n'
                '        pass\n'
                '    def _make_logger(self, *args, **kwargs):\n'
                '        pass\n')
            env = dict(os.environ, PAV_CONFIG_DIR=str(config))
            env.pop('PYTHONPATH', None)
            result = subprocess.run(
                [str(self.PAV_ROOT_DIR/'bin'/'pav'), 'show', 'config'],
                env=env, cwd=str(cwd), stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((cwd/'plugin-imported').exists())

    def test_filesystem_timeout_is_not_retried(self):
        """An OS timeout must fail rather than masquerade as contention."""
        cfg = self._quick_test_cfg()
        cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
        test = self._quick_test(cfg, build=False, finalize=False)
        tracker = MultiBuildTracker().register(test)
        cancel = threading.Event()
        timeout = TimeoutError(errno.ETIMEDOUT, 'filesystem timed out')
        with mock.patch.object(builder._BuildLock, '_write',
                               side_effect=timeout) as write:
            self.assertFalse(test.builder.build(test.id, tracker, cancel))
        self.assertEqual(write.call_count, 1)
        self.assertTrue(cancel.is_set())
        self.assertEqual(test.status.current().state, STATES.BUILD_ERROR)

    def test_filesystem_timeout_matching_contention_message(self):
        """A filesystem timeout with flufl's message still propagates."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'build.lock'
            error = TimeoutError('Could not acquire the lock')
            with mock.patch.object(builder._BuildLock, '_write',
                                   side_effect=error):
                with self.assertRaises(TimeoutError) as caught:
                    with builder._build_file_lock(path, timeout=0):
                        self.fail('Lock acquisition should fail')
            self.assertIs(caught.exception, error)

    def test_contention_timeouts_remain_timeout_errors(self):
        """Local and filesystem contention use a distinct timeout type."""
        cfg = self._quick_test_cfg()
        cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
        test = self._quick_test(cfg, build=False, finalize=False)
        tracker = MultiBuildTracker().register(test).tracker
        with tracker.make_lock_context(test.builder.build_hash):
            with self.assertRaises(LockTimeoutError):
                with tracker.make_lock_context(test.builder.build_hash,
                                               timeout=0):
                    pass
        lock_path = test.builder.path.with_suffix('.lock')
        with builder._build_file_lock(lock_path):
            with self.assertRaises(LockTimeoutError):
                with builder._build_file_lock(lock_path, timeout=0):
                    pass
        self.assertTrue(issubclass(LockTimeoutError, TimeoutError))

    def test_unfinished_build_removal_error_is_not_scheduled(self):
        """An unremovable unfinished build fails the test set's build."""
        cfg = self._quick_test_cfg()
        cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
        test = self._quick_test(cfg, build=False, finalize=False)
        test.builder.path.mkdir()
        self.addCleanup(shutil.rmtree, test.builder.path, ignore_errors=True)
        test_set = TestSet(self.pav_cfg, 'removal_failure', [],
                           ignore_errors=True)
        test_set.ready_to_build = [test]
        with mock.patch.object(builder.shutil, 'rmtree',
                               side_effect=PermissionError('denied')):
            test_set.build()
        self.assertEqual(test.status.current().state, STATES.BUILD_ERROR)
        self.assertTrue(test.complete)
        self.assertNotIn(test, test_set.ready_to_start)

    def test_finished_marker_failure_does_not_publish_build(self):
        """A failed completion marker must not expose a reusable build."""
        cfg = self._quick_test_cfg()
        cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
        test = self._quick_test(cfg, build=False, finalize=False)
        cancel = threading.Event()
        touch = Path.touch

        def fail_marker(path, *args, **kwargs):
            if path == test.builder.finished_path:
                raise OSError('marker write failed')
            return touch(path, *args, **kwargs)

        def build(path, cancel_event, test_id, tracker):
            path.mkdir()
            (path/'payload').write_text('build output')
            return True

        with mock.patch.object(Path, 'touch', autospec=True,
                               side_effect=fail_marker), \
                mock.patch.object(test.builder, '_build', side_effect=build):
            self.assertFalse(test.build(cancel_event=cancel))
        self.assertTrue(cancel.is_set())
        self.assertEqual(test.status.current().state, STATES.BUILD_ERROR)
        self.assertFalse(test.builder.finished_path.exists())
        self.assertFalse(test.builder.path.exists())
        self.assertFalse(test.build_origin_path.exists())
        self.assertEqual((test.build_path/'payload').read_text(), 'build output')

    def test_cancel_build_terminates_process_group(self):
        """A cancelled build kills its script and its child process group."""
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp)/'pids'
            pending = marker.with_suffix('.tmp')
            cfg = self._quick_test_cfg()
            cfg['shebang'] = '#!/bin/bash'
            cfg['build']['cmds'] = [
                'sleep 60 &',
                'child=$!',
                "printf '%s %s' \"$$\" \"$child\" > {}".format(
                    shlex.quote(str(pending))),
                'mv {} {}'.format(shlex.quote(str(pending)),
                                  shlex.quote(str(marker))),
                'wait',
            ]
            test = self._quick_test(cfg, build=False, finalize=False)
            cancel = threading.Event()
            results = []
            processes = []
            child = None
            real_popen = subprocess.Popen
            real_killpg = os.killpg

            def launch(*args, **kwargs):
                process = real_popen(*args, **kwargs)
                processes.append(process)
                return process

            def guarded_killpg(group, sig):
                if group == os.getpgrp():
                    raise AssertionError('Build shares the test process group')
                real_killpg(group, sig)

            thread = threading.Thread(
                target=lambda: results.append(test.build(cancel_event=cancel)))
            with mock.patch.object(builder.subprocess, 'Popen',
                                   side_effect=launch), \
                    mock.patch.object(builder.os, 'killpg',
                                      side_effect=guarded_killpg) as kill_group:
                thread.start()
                try:
                    deadline = time.monotonic() + 15
                    while not marker.exists() and time.monotonic() < deadline:
                        if not thread.is_alive():
                            break
                        time.sleep(0.02)
                    self.assertTrue(marker.exists(), 'Build did not start')
                    parent, child = (int(pid) for pid in marker.read_text().split())
                    self.assertEqual(os.getpgid(parent), parent)
                    self.assertEqual(os.getpgid(child), parent)
                    cancel.set()
                    thread.join(15)
                    self.assertFalse(thread.is_alive())
                    self.assertEqual(results, [False])
                    self.assertEqual(test.status.current().state, STATES.ABORTED)
                    kill_group.assert_called_once_with(parent, signal.SIGKILL)
                finally:
                    cancel.set()
                    thread.join(15)
                    for process in processes:
                        if process.poll() is None:
                            try:
                                group = os.getpgid(process.pid)
                            except ProcessLookupError:
                                pass
                            else:
                                if group == process.pid:
                                    real_killpg(process.pid, signal.SIGKILL)
                                else:
                                    if child is not None:
                                        try:
                                            os.kill(child, signal.SIGKILL)
                                        except ProcessLookupError:
                                            pass
                                    process.kill()
                        process.wait(timeout=5)

    def test_cancel_during_build_preparation_does_not_launch(self):
        """Cancellation during source setup prevents script execution."""
        cfg = self._quick_test_cfg()
        cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
        test = self._quick_test(cfg, build=False, finalize=False)
        cancel = threading.Event()

        def setup(path, tracker):
            path.mkdir()
            cancel.set()

        with mock.patch.object(test.builder, '_setup_build_dir',
                               side_effect=setup), \
                mock.patch.object(builder.subprocess, 'Popen') as launch:
            self.assertFalse(test.build(cancel_event=cancel))
        launch.assert_not_called()
        self.assertEqual(test.status.current().state, STATES.ABORTED)
        self.assertFalse(test.builder.finished_path.exists())

    def test_cancel_after_script_exit_prevents_publication(self):
        """A successful short script must not publish after cancellation."""
        cfg = self._quick_test_cfg()
        cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
        test = self._quick_test(cfg, build=False, finalize=False)
        cancel = threading.Event()
        process = mock.Mock()

        def setup(path, tracker):
            path.mkdir()

        def wait(timeout):
            cancel.set()
            return 0

        process.wait.side_effect = wait
        with mock.patch.object(test.builder, '_setup_build_dir',
                               side_effect=setup), \
                mock.patch.object(builder.subprocess, 'Popen',
                                  return_value=process) as launch:
            self.assertFalse(test.build(cancel_event=cancel))
        launch.assert_called_once()
        self.assertEqual(test.status.current().state, STATES.ABORTED)
        self.assertFalse(test.builder.finished_path.exists())
        self.assertFalse(test.build_origin_path.exists())

    def test_cancel_before_marker_prevents_publication(self):
        """A cancellation at build completion must not create the marker."""
        cfg = self._quick_test_cfg()
        cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
        test = self._quick_test(cfg, build=False, finalize=False)
        cancel = threading.Event()

        def build(path, cancel_event, test_id, tracker):
            path.mkdir()
            cancel.set()
            return True

        with mock.patch.object(test.builder, '_build', side_effect=build):
            self.assertFalse(test.build(cancel_event=cancel))
        self.assertEqual(test.status.current().state, STATES.ABORTED)
        self.assertFalse(test.builder.finished_path.exists())

    def test_cancel_during_copy_does_not_report_success(self):
        """Cancel the run while preserving a completed shared build."""
        cfg = self._quick_test_cfg()
        cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
        test = self._quick_test(cfg, build=False, finalize=False)
        test.builder.path.mkdir()
        (test.builder.path/'payload').write_text('shared')
        test.builder.finished_path.touch()
        self.addCleanup(shutil.rmtree, test.builder.path, ignore_errors=True)
        self.addCleanup(_unlink_if_present, test.builder.finished_path)
        cancel = threading.Event()
        copy_build = test.builder.copy_build

        def copy_then_cancel(dest):
            copy_build(dest)
            cancel.set()

        with mock.patch.object(test.builder, 'copy_build',
                               side_effect=copy_then_cancel):
            self.assertFalse(test.build(cancel_event=cancel))
        self.assertEqual(test.status.current().state, STATES.ABORTED)
        self.assertTrue(test.builder.finished_path.exists())
        self.assertEqual((test.builder.path/'payload').read_text(), 'shared')

    def test_build_lock_waits_are_cancellable(self):
        """Cancellation interrupts local and cross-process lock waits."""
        for local in (True, False):
            with self.subTest(local=local):
                cfg = self._quick_test_cfg()
                cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
                test = self._quick_test(cfg, build=False, finalize=False)
                tracker = MultiBuildTracker().register(test)
                cancel = threading.Event()
                results = []
                started = threading.Event()

                def run():
                    started.set()
                    results.append(test.builder.build(test.id, tracker, cancel))

                if local:
                    held = tracker.tracker.make_lock_context(
                        test.builder.build_hash)
                else:
                    held = builder._build_file_lock(
                        test.builder.path.with_suffix('.lock'))
                thread = threading.Thread(target=run)
                with held, mock.patch.object(test.builder, '_build') as build:
                    thread.start()
                    self.assertTrue(started.wait(5))
                    thread.join(0.3)
                    self.assertTrue(thread.is_alive())
                    cancel.set()
                    thread.join(5)
                    self.assertFalse(thread.is_alive())
                    build.assert_not_called()
                self.assertEqual(results, [False])
                self.assertEqual(test.status.current().state, STATES.ABORTED)

    def test_testset_aborts_while_other_build_lock_is_held(self):
        """A failure must not wait for another process's long build."""
        cfg = self._quick_test_cfg()
        cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
        blocked = self._quick_test(cfg, build=False, finalize=False)
        cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
        failed = self._quick_test(cfg, build=False, finalize=False)
        test_set = TestSet(self.pav_cfg, 'cancel_wait', [], ignore_errors=False)
        test_set.ready_to_build = [failed, blocked]
        waiting = threading.Event()
        errors = []
        file_lock = builder._build_file_lock
        blocked_lock = blocked.builder.path.with_suffix('.lock')

        @contextmanager
        def observe_lock(path, timeout=None):
            if path == blocked_lock:
                waiting.set()
            with file_lock(path, timeout=timeout):
                yield

        def fail_build(path, cancel_event, test_id, tracker):
            if not waiting.wait(5):
                raise AssertionError('Other build did not reach its lock')
            path.mkdir()
            tracker.fail('simulated build failure')
            return False

        def run():
            try:
                test_set.build()
            except Exception as err:
                errors.append(err)

        thread = threading.Thread(target=run)
        try:
            with file_lock(blocked_lock), \
                    mock.patch.object(builder, '_build_file_lock', observe_lock), \
                    mock.patch.object(blocked.builder, '_build') as blocked_build, \
                    mock.patch.object(failed.builder, '_build', side_effect=fail_build):
                thread.start()
                thread.join(8)
                self.assertFalse(thread.is_alive())
                blocked_build.assert_not_called()
        finally:
            if thread.ident is not None:
                thread.join(10)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], TestSetError)
        self.assertTrue(blocked.complete)
        self.assertEqual(blocked.status.current().state, STATES.ABORTED)

    def test_unrelated_build_reference_does_not_wait(self):
        """An unrelated or abandoned lock must not block saving a test."""
        cfg = self._quick_test_cfg()
        cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
        first = self._quick_test(cfg, build=False, finalize=False)
        cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
        runs = []
        thread = threading.Thread(target=lambda: runs.append(
            self._quick_test(cfg, build=False, finalize=False)))
        with builder._BuildLock(self.working_dir/'builds.lock', lifetime=-60), \
                builder._build_file_lock(first.builder.path.with_suffix('.lock')):
            thread.start()
            thread.join(5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(len(runs), 1)
        self.assertNotEqual(runs[0].builder.name, first.builder.name)

    def test_same_build_reference_does_not_wait_for_build(self):
        """Saving a run need not wait for a long build of the same hash."""
        cfg = self._quick_test_cfg()
        cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
        first = self._quick_test(cfg, build=False, finalize=False)
        runs = []
        thread = threading.Thread(target=lambda: runs.append(
            self._quick_test(cfg, build=False, finalize=False)))
        with builder._build_file_lock(first.builder.path.with_suffix('.lock')):
            thread.start()
            thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(len(runs), 1)
            ref = (self.working_dir/'build_refs'/first.builder.name /
                   str(runs[0].id))
            self.assertTrue(ref.exists())
        self.assertEqual(runs[0].builder.name, first.builder.name)

    def test_rebuild_publishes_new_build_name(self):
        """Rebuilding persists the renamed build reference before use."""
        cfg = self._quick_test_cfg()
        cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
        test = self._quick_test(cfg, build=False, finalize=False)
        old_path = test.builder.path
        old_path.mkdir()
        old_marker = test.builder.finished_path
        old_marker.touch()
        self.addCleanup(shutil.rmtree, old_path, ignore_errors=True)
        self.addCleanup(_unlink_if_present, old_marker)
        test.rebuild = True
        test_set = TestSet(self.pav_cfg, 'rebuild_reference', [],
                           ignore_errors=True)
        test_set.ready_to_build = [test]

        def rebuild(path, cancel_event, test_id, tracker):
            path.mkdir()
            return True

        with mock.patch.object(test.builder, '_build', side_effect=rebuild):
            test_set.build()

        self.addCleanup(shutil.rmtree, test.builder.path, ignore_errors=True)
        self.addCleanup(_unlink_if_present, test.builder.finished_path)
        self.assertNotEqual(test.builder.path, old_path)
        self.assertEqual(TestAttributes(test.path).build_name, test.builder.name)
        refs = self.working_dir/'build_refs'
        with builder._build_file_lock(
                builder._build_reference_lock_path(old_path)):
            self.assertFalse(clean._has_live_build_references(
                old_path.parent, old_path.name, self.working_dir/'test_runs'))
        self.assertFalse((refs/old_path.name/str(test.id)).exists())
        self.assertTrue((refs/test.builder.name/str(test.id)).exists())
        self.assertIn(test, test_set.ready_to_start)

    def test_rebuild_reference_error_is_handled(self):
        """Handle reference errors for local and node builds per policy."""
        for ignore_errors in (False, True):
            for on_nodes in (False, True):
                with self.subTest(ignore_errors=ignore_errors,
                                  on_nodes=on_nodes):
                    cfg = self._quick_test_cfg()
                    cfg['build']['cmds'] = [
                        'echo {}'.format(uuid.uuid4().hex)]
                    failed = self._quick_test(cfg, build=False, finalize=False)
                    failed.builder.path.mkdir()
                    failed.builder.finished_path.touch()
                    self.addCleanup(shutil.rmtree, failed.builder.path,
                                    ignore_errors=True)
                    self.addCleanup(_unlink_if_present,
                                    failed.builder.finished_path)
                    old_name = failed.build_name
                    failed.rebuild = True
                    failed.build_local = not on_nodes

                    cfg['build']['cmds'] = [
                        'echo {}'.format(uuid.uuid4().hex)]
                    other = self._quick_test(cfg, build=False, finalize=False)
                    other.builder.path.mkdir()
                    other.builder.finished_path.touch()
                    self.addCleanup(shutil.rmtree, other.builder.path,
                                    ignore_errors=True)
                    self.addCleanup(_unlink_if_present,
                                    other.builder.finished_path)
                    test_set = TestSet(self.pav_cfg, 'ref_failure', [],
                                       ignore_errors=ignore_errors)
                    test_set.ready_to_build = [failed, other]
                    with mock.patch.object(failed, '_save_build_reference',
                                           side_effect=TestRunError('ref error')):
                        if ignore_errors:
                            test_set.build()
                        else:
                            with self.assertRaises(TestSetError):
                                test_set.build()
                    self.assertEqual(failed.status.current().state,
                                     STATES.BUILD_ERROR)
                    self.assertTrue(failed.complete)
                    self.assertNotIn(failed, test_set.ready_to_start)
                    self.assertEqual(TestAttributes(failed.path).build_name,
                                     old_name)
                    if ignore_errors:
                        self.assertIn(other, test_set.ready_to_start)
                    else:
                        self.assertTrue(other.complete)

    def test_rebuild_expired_reference_lock(self):
        """An expired reference lock reports a completed build failure."""
        cfg = self._quick_test_cfg()
        cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
        test = self._quick_test(cfg, build=False, finalize=False)
        old_path = test.builder.path
        old_path.mkdir()
        old_marker = test.builder.finished_path
        old_marker.touch()
        self.addCleanup(shutil.rmtree, old_path, ignore_errors=True)
        self.addCleanup(_unlink_if_present, old_marker)
        test.rebuild = True
        next_path = old_path.parent/test.builder.rehash_name(test.builder.name)
        test_set = TestSet(self.pav_cfg, 'expired_reference', [],
                           ignore_errors=True)
        test_set.ready_to_build = [test]
        with builder._BuildLock(builder._build_reference_lock_path(next_path),
                                lifetime=-60):
            test_set.build()
        self.assertTrue(test.complete)
        self.assertEqual(test.status.current().state, STATES.BUILD_ERROR)
        self.assertNotIn(test, test_set.ready_to_start)

    def test_rebuild_references_alternate_working_dir(self):
        """Rebuilt artifacts and references stay in the test's config area."""
        with tempfile.TemporaryDirectory() as tmp:
            working_dir = Path(tmp)
            (working_dir/'builds').mkdir()
            (working_dir/'test_runs').mkdir()
            cfg = self._quick_test_cfg()
            cfg['working_dir'] = str(working_dir)
            cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
            test = self._quick_test(cfg, build=False, finalize=False)
            old_path = test.builder.path
            old_path.mkdir()
            test.builder.finished_path.touch()
            test.rebuild = True
            test_set = TestSet(self.pav_cfg, 'alternate_rebuild', [],
                               ignore_errors=True)
            test_set.ready_to_build = [test]

            def rebuild(path, cancel_event, test_id, tracker):
                path.mkdir()
                return True

            with mock.patch.object(test.builder, '_build', side_effect=rebuild):
                test_set.build()

            self.assertEqual(test.builder.path.parent, working_dir/'builds')
            self.assertEqual(test.builder.tmp_log_path,
                             test.builder.path.with_suffix('.log'))
            self.assertTrue((working_dir/'build_refs'/test.builder.name /
                             str(test.id)).exists())
            self.assertIn(test, test_set.ready_to_start)

    def test_cleanup_during_reused_build_copy(self):
        """Cleanup cannot remove a finished build while it is copied."""
        cfg = self._quick_test_cfg()
        cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
        cfg['build']['copy_files'] = ['payload']
        test = self._quick_test(cfg, build=False, finalize=False)
        build = test.builder.path
        build.mkdir()
        (build/'payload').write_text('shared content')
        test.builder.finished_path.touch()
        install = self.working_dir/'spack_installs'/test.builder.name
        install.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, install, ignore_errors=True)
        self.addCleanup(shutil.rmtree, build, ignore_errors=True)
        self.addCleanup(_unlink_if_present, test.builder.finished_path)

        copying = threading.Event()
        release = threading.Event()
        results = []
        copy_build = test.builder.copy_build

        def wait_then_copy(dest):
            copying.set()
            if not release.wait(10):
                raise AssertionError('Copy was not released')
            return copy_build(dest)

        def run():
            results.append(test.build())

        thread = threading.Thread(target=run)
        with mock.patch.object(test.builder, 'copy_build',
                               side_effect=wait_then_copy), \
                mock.patch.object(clean, '_get_used_build_paths',
                                  return_value=set()), \
                mock.patch.object(clean, '_has_live_build_references',
                                  return_value=False):
            thread.start()
            try:
                self.assertTrue(copying.wait(10))
                clean.delete_unused_builds(
                    self.pav_cfg, build.parent, self.working_dir/'test_runs')
                self.assertTrue((build/'payload').exists())
                self.assertTrue(test.builder.finished_path.exists())
                self.assertTrue(install.exists())
            finally:
                release.set()
                thread.join(15)

        self.assertFalse(thread.is_alive())
        self.assertEqual(results, [True])
        self.assertEqual((test.build_path/'payload').read_text(),
                         'shared content')
        self.assertEqual(test.status.current().state, STATES.BUILD_DONE)

    def test_reused_build_copy_failure(self):
        """A copy error fails the run without removing the shared build."""
        cfg = self._quick_test_cfg()
        cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
        test = self._quick_test(cfg, build=False, finalize=False)
        test.builder.path.mkdir()
        test.builder.finished_path.touch()
        self.addCleanup(shutil.rmtree, test.builder.path, ignore_errors=True)
        self.addCleanup(_unlink_if_present, test.builder.finished_path)

        with mock.patch.object(test.builder, 'copy_build',
                               side_effect=TestBuilderError('copy failed')):
            self.assertFalse(test.build())

        self.assertTrue(test.builder.path.exists())
        self.assertTrue(test.builder.finished_path.exists())
        self.assertNotEqual(test.status.current().state, STATES.BUILD_DONE)

    def test_rebuild_if_cleanup_wins_lock(self):
        """Recheck the finished marker after waiting for cleanup's lock."""
        cfg = self._quick_test_cfg()
        cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
        cfg['build']['copy_files'] = ['payload']
        test = self._quick_test(cfg, build=False, finalize=False)
        build = test.builder.path
        build.mkdir()
        (build/'payload').write_text('old')
        test.builder.finished_path.touch()
        self.addCleanup(shutil.rmtree, build, ignore_errors=True)
        self.addCleanup(_unlink_if_present, test.builder.finished_path)
        waiting = threading.Event()
        results = []
        file_lock = builder._build_file_lock

        @contextmanager
        def observe_lock(path, timeout=None):
            waiting.set()
            with file_lock(path, timeout=timeout):
                yield

        def rebuild(path, cancel_event, test_id, tracker):
            path.mkdir()
            (path/'payload').write_text('rebuilt')
            return True

        thread = threading.Thread(target=lambda: results.append(test.build()))
        lock_path = build.with_suffix('.lock')
        with mock.patch.object(builder, '_build_file_lock', observe_lock), \
                mock.patch.object(test.builder, '_build', side_effect=rebuild):
            try:
                with file_lock(lock_path):
                    thread.start()
                    self.assertTrue(waiting.wait(10))
                    shutil.rmtree(build)
                    test.builder.finished_path.unlink()
            finally:
                if thread.ident is not None:
                    thread.join(15)

        self.assertFalse(thread.is_alive())
        self.assertEqual(results, [True])
        self.assertEqual((test.build_path/'payload').read_text(), 'rebuilt')

    def test_cleanup_preserves_new_build_reference(self):
        """A run saved after cleanup's snapshot protects its build."""
        cfg = self._quick_test_cfg()
        cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
        cfg['build']['copy_files'] = ['payload']
        old_test = self._quick_test(cfg, build=False, finalize=False)
        build = old_test.builder.path
        build.mkdir()
        (build/'payload').write_text('old')
        old_test.builder.finished_path.touch()
        install = self.working_dir/'spack_installs'/old_test.builder.name
        install.mkdir(parents=True)
        shutil.rmtree(old_test.path)
        self.addCleanup(shutil.rmtree, build, ignore_errors=True)
        self.addCleanup(shutil.rmtree, install, ignore_errors=True)
        self.addCleanup(_unlink_if_present, old_test.builder.finished_path)

        runs = []
        scan = clean._get_used_build_paths

        def make_run():
            runs.append(self._quick_test(cfg, build=False, finalize=False))

        thread = threading.Thread(target=make_run)

        def scan_then_start(*args):
            used = scan(*args)
            thread.start()
            thread.join(10)
            self.assertFalse(thread.is_alive())
            self.assertEqual(len(runs), 1)
            return used

        try:
            with mock.patch.object(clean, '_get_used_build_paths',
                                   side_effect=scan_then_start):
                clean.delete_unused_builds(
                    self.pav_cfg, build.parent, self.working_dir/'test_runs')
        finally:
            if thread.ident is not None:
                thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(runs), 1)
        self.assertTrue(build.exists())
        self.assertTrue(old_test.builder.finished_path.exists())
        self.assertTrue(runs[0].build())
        self.assertEqual((runs[0].build_path/'payload').read_text(), 'old')

    def test_cleanup_finishes_before_reference_publication(self):
        """A publisher waiting on cleanup rebuilds the removed build."""
        cfg = self._quick_test_cfg()
        cfg['build']['cmds'] = ['echo {}'.format(uuid.uuid4().hex)]
        cfg['build']['copy_files'] = ['payload']
        old_test = self._quick_test(cfg, build=False, finalize=False)
        build = old_test.builder.path
        build.mkdir()
        (build/'payload').write_text('old')
        old_test.builder.finished_path.touch()
        install = self.working_dir/'spack_installs'/old_test.builder.name
        install.mkdir(parents=True)
        shutil.rmtree(old_test.path)
        self.addCleanup(shutil.rmtree, build, ignore_errors=True)
        self.addCleanup(shutil.rmtree, install, ignore_errors=True)
        self.addCleanup(_unlink_if_present, old_test.builder.finished_path)
        waiting = threading.Event()
        runs = []
        file_lock = builder._build_file_lock
        check_refs = clean._has_live_build_references

        @contextmanager
        def observe_lock(path, timeout=None):
            if path == builder._build_reference_lock_path(build):
                waiting.set()
            with file_lock(path, timeout=timeout):
                yield

        thread = threading.Thread(target=lambda: runs.append(
            self._quick_test(cfg, build=False, finalize=False)))

        def start_publisher(builds_dir, name, tests_dir):
            if name == build.name and thread.ident is None:
                thread.start()
                self.assertTrue(waiting.wait(10))
            return check_refs(builds_dir, name, tests_dir)

        try:
            with mock.patch.object(builder, '_build_file_lock', observe_lock), \
                    mock.patch.object(clean, '_has_live_build_references',
                                      side_effect=start_publisher):
                clean.delete_unused_builds(
                    self.pav_cfg, build.parent, self.working_dir/'test_runs')
        finally:
            if thread.ident is not None:
                thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(runs), 1)
        self.assertFalse(build.exists())

        def rebuild(path, cancel_event, test_id, tracker):
            path.mkdir()
            (path/'payload').write_text('rebuilt')
            return True

        with mock.patch.object(runs[0].builder, '_build', side_effect=rebuild):
            self.assertTrue(runs[0].build())
        self.assertEqual((runs[0].build_path/'payload').read_text(), 'rebuilt')

    def test_setup_build_dir(self):
        """Make sure we can correctly handle all of the various archive
        formats."""

        base_config = {
            'name': 'test',
            'scheduler': 'raw',
            'build': {
                'modules': ['gcc'],
            }
        }

        # Check that decompression and setup works for all accepted types.
        archives = [
            'src.tar.gz',
            'src.xz',
            # A bz2 archive
            'src.extensions_dont_matter',
            'src.zip',
            # These archives don't have a containing directory.
            'no_encaps.tgz',
            'no_encaps.zip',
            'softlink.zip',
            'foo/bar/deep.zip',
            '../outside.zip',
        ]

        test_archives = self.pav_config_dir / 'test_src'
        original_tree = test_archives/'src'

        for archive in archives:
            config = copy.deepcopy(base_config)
            config['build']['source_path'] = archive
            config['build']['specificity'] = archive

            test = self._quick_test(config, build=False, finalize=False)

            test.builder._setup_build_dir(test.builder.path, DummyTracker())

            # Make sure the extracted archive is identical to the original
            # (Though the containing directory will have a different name)
            try:
                self._cmp_tree(test.builder.path, original_tree)
            except AssertionError as err:
                raise AssertionError("Error extracting {}".format(archive),
                                     *err.args)

        # Check directory copying
        config = copy.deepcopy(base_config)
        config['build']['source_path'] = 'src'
        test = self._quick_test(config, build=False, finalize=False)

        if test.builder.path.exists():
            shutil.rmtree(str(test.builder.path))

        test.builder._setup_build_dir(test.builder.path, DummyTracker())
        self._cmp_tree(test.builder.path, original_tree)

        # Test single compressed files.
        files = [
            'binfile.gz',
            'binfile.bz2',
            'binfile.xz',
        ]

        for file in files:
            config = copy.deepcopy(base_config)
            config['build']['source_path'] = file
            test = self._quick_test(config, build=False, finalize=False)

            if test.builder.path.exists():
                shutil.rmtree(str(test.builder.path))

            test.builder._setup_build_dir(test.builder.path, DummyTracker())
            self._cmp_files(test.builder.path/'binfile',
                            original_tree/'binfile')

        # Make sure extra files are getting copied over.
        config = copy.deepcopy(base_config)
        config['build']['source_path'] = 'src.tar.gz'
        config['build']['extra_files'] = [
            'src.tar.gz',
            'src.xz',
            '../outside.zip',
            'foo/bar/deep.zip',
        ]

        test = self._quick_test(config, build=False, finalize=False)

        if test.builder.path.exists():
            shutil.rmtree(str(test.builder.path))

        test.builder._setup_build_dir(test.builder.path, DummyTracker())

        for file in config['build']['extra_files']:
            file = pathlib.Path(file)
            self._cmp_files(test_archives/file,
                            test.builder.path/file.name)

    def test_tar_extract_ignores_missing_mode(self):
        """Ensure Python's data-filtered tar members can be extracted."""

        tar = object.__new__(extract.FixedTarFile)
        tar._umask = 0o022

        # Python 3.14's default tarfile extraction filter sets directory
        # modes to None. Pavilion must leave those permissions unchanged.
        tar.chmod(SimpleNamespace(mode=None), self.pav_cfg.working_dir)

    def test_tar_directory_permissions_in_build(self):
        """The build sees restrictive archived directory permissions."""
        archive = self.pav_cfg.working_dir / 'permissions.tar'
        with tarfile.open(str(archive), 'w') as tar:
            directory = tarfile.TarInfo('private')
            directory.type = tarfile.DIRTYPE
            directory.mode = 0o700
            tar.addfile(directory)

        config = self._quick_test_cfg()
        config['shebang'] = '#!/bin/bash'
        config['build']['source_path'] = str(archive)
        config['build']['cmds'] = [
            "python3 -c 'import os, stat; "
            "assert stat.S_IMODE(os.stat(\".\").st_mode) == 0o700'"
        ]
        old_umask = os.umask(0o022)
        try:
            self.pav_cfg['umask'] = '0022'
            test = self._quick_test(config, build=False, finalize=False)
            self.assertTrue(test.build())
        finally:
            os.umask(old_umask)

    def test_create_file(self):
        """Check that build time file creation is working correctly."""

        files_to_create = {
            'file1': ['line_0', 'line_1'],
            'wild/file2': ['line_0', 'line_1'],  # wild dir exists
            'wild/dir2/file3': ['line_0', 'line_1'],  # dir2 does not exist
            'real.txt': ['line1', 'line4']  # file exists
        }
        config = self._quick_test_cfg()
        config['build']['source_path'] = 'file_tests.tgz'
        config['build']['create_files'] = files_to_create
        test = self._quick_test(config)

        for file, lines in files_to_create.items():
            file_path = test.path/'build'/file
            self.assertTrue(file_path.exists())

            # Stage file contents for comparison.
            original = io.StringIO()
            for line in lines:
                original.write("{}\n".format(line))
            created_file = open(str(file_path), 'r', encoding='utf-8')

            # Compare contents.
            self.assertEqual(original.getvalue(), created_file.read())
            original.close()
            created_file.close()

    def test_create_file_errors(self):
        """Check build time file creation expected errors."""

        # Ensure a file can't be written outside the build context.
        files_to_fail = ['../file', '../../file', 'wild/../../file']
        for file in files_to_fail:
            file_arg = {file: []}
            config = self._quick_test_cfg()
            config['build']['source_path'] = 'file_tests.tgz'
            config['build']['create_files'] = file_arg
            with self.assertRaises(RuntimeError) as context:
                self._quick_test(config)
            self.assertTrue('outside build context' in str(context.exception))

        # Ensure a file can't overwrite existing directories.
        files_to_fail = ['wild', 'rec']
        for file in files_to_fail:
            file_arg = {file: []}
            config = self._quick_test_cfg()
            config['build']['source_path'] = 'file_tests.tgz'
            config['build']['create_files'] = file_arg
            test = self._quick_test(config, build=False, finalize=False)
            self.assertFalse(test.build())

    def test_copy_build(self):
        """Check that builds are copied correctly."""

        config = self._quick_test_cfg()
        # The copy_test source file contains several files to copy
        # for real and several to symlink.
        config['build']['source_path'] = 'file_tests.tgz'
        config['build']['copy_files'] = [
            'real.*',
            'wild/real_?i*[0-9].dat',
            'rec/**/real*',
        ]

        test = self._quick_test(config)

        # Make sure the following exist and are regular files.
        real_files = [
            'real.txt',
            'wild/real_wild1.dat',
            'wild/real_wild2.dat',
            'rec/real_r1.txt',
            'rec/rec2/real_r2.txt'
        ]

        for real in real_files:
            real = test.path/'build'/real

            self.assertTrue(real.exists(),
                            msg="Missing {}".format(real))
            self.assertTrue(real.is_file(),
                            msg="{} is not a regular file.".format(real))
            # Make sure the copied files are writable.
            mode = real.stat().st_mode
            self.assertTrue(mode & stat.S_IWGRP)
            self.assertTrue(mode & stat.S_IWUSR)

        # Make sure the following exist, but are symlinks.
        sym_files = [
            'pav_build_log',
            '.built_by',
            'sym.txt',
            'wild/sym.dat',
            'rec/sym_r1.txt',
            'rec/rec2/sym_r2.txt',
        ]

        for sym in sym_files:
            sym = test.path/'build'/sym
            self.assertTrue(sym.exists(),
                            msg="Missing {}".format(sym))
            self.assertTrue(sym.is_symlink(),
                            msg="{} is not a symlink".format(sym))

    def test_copy_build_spack_env(self):
        """Only omit the top-level Spack state from Spack builds."""

        config = self._quick_test_cfg()
        config['build']['copy_files'] = ['.spack-env/payload']
        test = self._quick_test(config, build=False, finalize=False)
        test.builder.path.mkdir()
        non_spack_payload = test.builder.path/'.spack-env'/'payload'
        non_spack_payload.parent.mkdir()
        non_spack_payload.touch()

        non_spack_dest = test.path/'non_spack_build'
        test.builder.copy_build(non_spack_dest)
        copied_payload = non_spack_dest/'.spack-env'/'payload'
        self.assertTrue(copied_payload.exists())
        self.assertFalse(copied_payload.is_symlink())

        spack_config = self._quick_test_cfg()
        spack_config['build']['spack'] = {'install': 'gmake'}
        spack_test = self._quick_test(spack_config, build=False, finalize=False)
        spack_test.builder.path.mkdir()
        top_level_spack_env = spack_test.builder.path/'.spack-env'
        top_level_spack_env.mkdir()
        nested_payload = (spack_test.builder.path/'nested'/'.spack-env' /
                          'payload')
        nested_payload.parent.mkdir(parents=True)
        nested_payload.touch()

        spack_dest = spack_test.path/'spack_build'
        spack_test.builder.copy_build(spack_dest)
        self.assertFalse((spack_dest/'.spack-env').exists())
        self.assertTrue((spack_dest/'nested'/'.spack-env'/'payload').exists())

    @unittest.skipIf(wget.missing_libs(),
                     "The wget module is missing required libs.")
    def test_src_urls(self):

        config_dir = self.pav_config_dir

        config = {
            'name': 'test',
            'scheduler': 'raw',
            'suite_path': (config_dir/'tests'/'fake_test.yaml').as_posix(),
            'build': {
                'modules': ['gcc'],
                'source_url': self.TEST_URL,
                'source_path': 'README.md',
                'source_download': 'missing',
            }
        }

        expected_path = config_dir/'test_src'/'README.md'
        if expected_path.exists():
            expected_path.unlink()

        self.assertFalse(expected_path.exists())

        test = self._quick_test(config, build=False, finalize=False)
        test.builder._setup_build_dir(test.builder.path, DummyTracker())

        self.assertEqual(self.TEST_URL_HASH,
                         self.get_hash(test.builder.path/'README.md'))
        self.assertTrue(expected_path.exists())

        # Make sure the build isn't updated even the local is different.
        with expected_path.open('a') as readme_file:
            readme_file.write("<extra>")
        orig_time = expected_path.stat().st_mtime
        self._quick_test(config, build=False, finalize=False)
        self.assertEqual(orig_time, expected_path.stat().st_mtime)

        # Here it should be updated. We're playing a weird trick here though,
        # by pointing to a completely different url.
        config = copy.deepcopy(config)
        config['build']['source_url'] = self.TEST_URL2
        config['build']['source_download'] = 'latest'
        self._quick_test(config, build=False, finalize=False)
        self.assertGreater(expected_path.stat().st_mtime, orig_time)

        config = copy.deepcopy(config)
        config['build']['source_download'] = 'never'
        config['build']['source_url'] = 'https://nowhere-that-exists.com'
        self._quick_test(config, build=False, finalize=False)
        # This should succeed, because the file exists and we're not
        # going to download it.

    def test_build(self):
        """Make sure building works."""

        config1 = {
            'name': 'build_test',
            'scheduler': 'raw',
            'build': {
                'timeout': '12',
                'cmds': ['echo "Hello World [\x1esched.num_nodes\x1e]"'],
                'source_path': 'binfile.gz',
            },
        }

        test = self._quick_test(config1, build=False, finalize=False)

        # Test a basic build, with a gzip file and an actual build script.
        self.assertTrue(test.build(), msg="Build failed")

        # Make sure the build path and build origin contain softlinks to the
        # same files.
        self._cmp_tree(test.builder.path, test.build_path)
        self._is_softlink_dir(test.build_path)

        # We're going to time out this build on purpose, to test the code
        # that waits for builds to complete.
        config = {
            'name': 'build_test',
            'scheduler': 'raw',
            'build': {
                'timeout': '1',
                'cmds': ['sleep 10'],
                'source_path': 'binfile.gz',
            },
        }

        test = self._quick_test(config, 'build_test', build=False,
                                finalize=False)

        # This build should fail.
        self.assertFalse(test.build(),
                         "Build succeeded when it should have timed out.")
        current_note = test.status.current().note
        self.assertTrue(current_note.startswith("Build timed out"),
                        msg="Actual note was {}".format(current_note))
        # Test general build failure.
        config = {
            'name': 'build_test',
            'scheduler': 'raw',
            'build': {
                'timeout': '12',
                'cmds': ['exit 0'],
                'source_path': 'binfile.gz',
            },
        }

        #  Check that building, and then re-using, a build directory works.
        test = self._quick_test(config, 'build_test', build=False,
                                finalize=False)

        # Remove the build tree to ensure we do the build fresh.
        if test.builder.path.is_dir():
            shutil.rmtree(str(test.builder.path))
        self.assertTrue(test.build())

        test2 = self._quick_test(config, 'build_test', build=False,
                                 finalize=False)
        self.assertTrue(test2.build())
        self.assertEqual(test.builder.path, test2.builder.path)

        config3 = copy.deepcopy(config)
        config3['build']['cmds'] = ['exit 1']
        # This should fail because the build exits non-zero
        test3 = self._quick_test(config3, 'build_test', build=False,
                                 finalize=False)
        self.assertFalse(test3.build(),
                         "Build succeeded when it should have failed.")
        current_note = test3.status.current().note
        self.assertTrue(current_note.startswith(
            "Build script exited with return code"))

    def test_builder_cancel(self):
        """Check build canceling through their threading event."""

        cancel_event = threading.Event()

        config = {
            'name': 'build_test',
            'scheduler': 'raw',
            'build': {
                'timeout': '11',
                'cmds': ['sleep 5'],
            },
        }

        #  Check that building, and then re-using, a build directory works.
        test = self._quick_test(config, 'build_test', build=False,
                                finalize=False)

        thread = threading.Thread(
            target=test.build,
            args=(cancel_event,)
        )
        thread.start()

        # Wait for the test to actually start building.
        timeout = 5 + time.time()
        states = [status.state for status in test.status.history()]
        while STATES.BUILDING not in states:
            if time.time() > timeout:
                self.fail("Test {} did not complete within 5 seconds."
                          .format(test.id))
            time.sleep(.5)
            states = [status.state for status in test.status.history()]

        time.sleep(.2)
        cancel_event.set()

        try:
            thread.join(timeout=1)
        except TimeoutError:
            self.fail("Build did not respond quickly enough to being canceled.")

        self.assertEqual(test.status.current().state, STATES.ABORTED)

    def test_create_files(self):
        """Make sure test config file creation works in the builder."""

        cfg = self._quick_test_cfg()
        cfg['build']['create_files'] = {
            'runtime_0': ['line_0', 'line_1'],
        }

        test = self._quick_test(cfg)
        file_path = test.path/'build'/'runtime_0'
        self.assertEqual(file_path.open().read(), 'line_0\nline_1\n')
        self.assertTrue(file_path.is_symlink())

        # Make sure errors are handled appropriately
        cfg = self._quick_test_cfg()
        cfg['build']['create_files'] = {
            '../../bad_loc': ['line_0', 'line_1'],
        }

        with self.assertRaises(TestRunError):
            self._quick_test(cfg)

    def test_hash_circular_symlinks(self):
        """Test that the builder errors out when trying to hash a directory
        containing circular symlinks."""

        arg_parser = arguments.get_parser()
        args = arg_parser.parse_args([
            'run',
            '-H', 'this',
            'circular_symlinks'
        ])

        run_cmd = commands.get_command(args.command_name)

        run_cmd.run(self.pav_cfg, args)

        last_series = run_cmd.last_series

        last_series.wait()

        self.assertEqual(last_series.status.current().state, "ERROR")
