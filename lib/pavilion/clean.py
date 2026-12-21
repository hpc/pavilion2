"""Provides utility functions for deleting Pavilion working_dir files."""
import os
import shutil
from functools import partial
from pathlib import Path
from typing import List, Tuple

from pavilion import dir_db
from pavilion import groups
from pavilion.builder import TestBuilder
from pavilion.test_run import TestAttributes
from pavilion.timing import RateLimiter

from flufl.lock import Lock


def delete_tests(pav_cfg, id_dir: Path, filter_func, verbose: bool = False):
    """Delete tests using the dir_db 'filter' function"""

    if filter_func is None:
        filter_func = dir_db.default_filter
    errors = []

    def load_test(path: Path):
        try:
            return TestAttributes(path)
        except PermissionError as err:
            errors.append("Could not inspect test {}: {}".format(path, err))
            raise

    # Preserve the existing index name used by TestAttributes.
    load_test.__name__ = TestAttributes.__name__
    count, msgs = dir_db.delete(pav_cfg, id_dir, filter_func,
                                transform=load_test, verbose=verbose)
    return count, errors + msgs


def _delete_series_filter(path: Path) -> bool:
    """True if the series does not have any valid symlinked tests."""

    for test_path in path.iterdir():
        if (test_path.is_symlink() and
                test_path.exists() and
                test_path.resolve().exists()):
            return False

    return True


def delete_series(pav_cfg, id_dir: Path, verbose: bool = False) -> int:
    """Delete series if all associated tests have been deleted."""

    return dir_db.delete(pav_cfg, id_dir, _delete_series_filter, verbose=verbose)


def delete_unused_builds(pav_cfg, builds_dir: Path, tests_dir: Path, verbose: bool = False):
    """Delete all build directories that are unused by any test run.

    :param pav_cfg: The pavilion config.
    :param builds_dir: Path to the pavilion builds directory.
    :param tests_dir: Path to the pavilion test_runs directory.
    :param verbose: Bool to determine if verbose output or not.
    """

    try:
        used_build_paths = _get_used_build_paths(pav_cfg, tests_dir)
    except PermissionError as err:
        return 0, ["Could not inspect test runs; keeping builds: {}".format(err)]

    filter_builds = partial(_filter_unused_builds, used_build_paths)

    count = 0

    lock_path = builds_dir.with_suffix('.lock')
    msgs = []
    with Lock(lock_path, lifetime=3) as lock:
        refresh_limiter = RateLimiter(lock.refresh, cooldown=0.3)

        for path in dir_db.select(pav_cfg, builds_dir, filter_builds)[0]:
            refresh_limiter()
            try:
                shutil.rmtree(path.as_posix())
                path.with_suffix(TestBuilder.FINISHED_SUFFIX).unlink()
            except OSError as err:
                msgs.append("Could not remove build {}: {}"
                            .format(path, err))
                continue
            count += 1
            if verbose:
                msgs.append('Removed build {}.'.format(path.name))

        # Spack install trees outlive their corresponding build directories.
        # Sweep them separately, because a failed build can be moved into a
        # test run or a completed shared build can be removed before cleanup.
        spack_installs_dir = builds_dir.parent/'spack_installs'
        if spack_installs_dir.exists():
            for path in spack_installs_dir.iterdir():
                if path.name in used_build_paths or not path.is_dir():
                    continue

                refresh_limiter()
                build_path = builds_dir/path.name
                try:
                    if build_path.exists():
                        shutil.rmtree(build_path.as_posix())
                        if verbose:
                            msgs.append('Removed build {}.'.format(build_path.name))
                    try:
                        build_path.with_suffix(TestBuilder.FINISHED_SUFFIX).unlink()
                    except FileNotFoundError:
                        pass
                except OSError as err:
                    msgs.append("Could not remove build {} or its finished marker "
                                "associated with Spack install tree {}: {}"
                                .format(build_path, path, err))
                    continue

                try:
                    shutil.rmtree(path.as_posix())
                except OSError as err:
                    msgs.append("Could not remove Spack install tree {}: {}"
                                .format(path, err))
                    continue

                count += 1
                if verbose:
                    msgs.append('Removed Spack install tree {}.'
                                .format(path.name))

    return count, msgs


def clean_groups(pav_cfg) -> Tuple[int, List[str]]:
    """Remove members that no longer exist from groups, and delete empty groups.
    Returns the number of groups deleted and a list of error messages."""

    groups_dir = pav_cfg.working_dir/groups.TestGroup.GROUPS_DIR

    if not groups_dir.exists():
        return 0, []

    msgs = []
    deleted = 0
    for group_path in groups_dir.iterdir():
        group = groups.TestGroup(pav_cfg, group_path.name)
        for error in group.clean():
            msgs.append(error.pformat())
        if not group.exists():
            deleted += 1

    return deleted, msgs


def _filter_unused_builds(used_build_paths: List[Path], build_path: Path) -> bool:
    """Return whether a build is not used."""
    return build_path.name not in used_build_paths


def _get_used_build_paths(pav_cfg, tests_dir: Path) -> set:
    """Generate a set of all build paths currently used by one or more test
    runs."""

    used_builds = set()

    for path in dir_db.select(pav_cfg, tests_dir).paths:
        # The saved build name is available even if a build failed or the
        # shared build directory has since been removed.
        build_name = TestAttributes(path).build_name
        if build_name is not None:
            used_builds.add(build_name)
            continue

        # Retain compatibility with older test runs that only record their
        # builder through a build_origin symlink. Read the link itself so a
        # broken symlink still protects the associated Spack install tree.
        build_origin_symlink = path/'build_origin'
        if build_origin_symlink.is_symlink():
            try:
                used_builds.add(Path(os.readlink(
                    build_origin_symlink.as_posix())).name)
            except PermissionError:
                raise
            except OSError:
                pass

    return used_builds


def delete_lingering_build_files(pav_cfg, build_dir: Path, tests_dir: Path,
                                 verbose: bool = False):
    """
    Delete any lingering build related files that don't get handled in
    delete_builds. Mainly used to remove .lock and .log files that are
    associated with build hash dirs that do not exist.

    :param pav_cfg: The pavilion config.
    :param build_dir:  Path to the pavilion builds directory.
    :param tests_dir: Path to the pavilion test_runs directory.
    :param verbose: Print output
    """

    # Avoid anything that matches build hash in this list
    try:
        used_build_paths = _get_used_build_paths(pav_cfg, tests_dir)
    except PermissionError as err:
        return ["Could not inspect test runs; keeping build files: {}".format(err)]

    msgs = []
    for path in build_dir.iterdir():
        # Not responsible for deleting build hash directories.
        if path.is_dir():
            continue
        # Don't remove anything associated with a used build hash.
        if path.stem in used_build_paths:
            continue

        # Only remove .lock and .log files.
        if path.name.endswith(".lock") or path.name.endswith(".log"):
            path.unlink()
            if verbose:
                msgs.append("Removed lingering build file {}."
                            .format(path.name))

    return msgs
