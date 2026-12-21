# Changelog

All notable changes to Pavilion will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- Keep build-lock handling in Pavilion while using the bundled flufl.lock
  library unchanged.
- Retain unverifiable build-lock claims and remove unlinked claims when the
  initial touch fails.
- Release a newly linked build lock if its initial refresh fails.

- Remove unused ordinary builds and handle overlapping deletion of staged
  artifacts by concurrent cleanups.

- Preserve imports from the launch directory and resume reference pruning
  after a contested batch.

- Prune stale build references in small lock-protected batches, and ensure
  the launcher loads bundled libraries before packages in the working directory.

- Report lock renewal startup failures, avoid long reference sweeps for live
  builds, and load bundled libraries before entries in ``PYTHONPATH``.
- Report filesystem timeouts as build errors, accurately report failed staged
  cleanup, and honor cancellation during build setup and publication.
- Fail builds when the finished marker cannot be written or an unfinished
  build cannot be removed, and honor cancellation while waiting for locks.
- Release build and reference locks before deleting staged cleanup artifacts,
  allowing new tests to proceed during large Spack deletions.
- Allowed build references to be published while the same build is running,
  pruned references belonging to reused test IDs, and handled rebuild
  reference errors according to the test set's error policy.
- Prevented expired build locks from causing failed tests to be scheduled.
- Coordinated cleanup with per-build references without a workspace-wide lock
  or repeated scans of all test runs.
- Kept rebuilt artifacts and references in the test's configured working area.
- Protected reuse and copying of shared builds from concurrent cleanup.
- Prevented cleanup from removing build locks and from deleting artifacts while
  their builder holds the shared lock, including builds started after the
  cleanup scan.
- Prevented an expired build lock from being broken while its owner may still
  be building, including when lock renewal fails. If an owner has stopped and
  left an expired lock behind, an administrator must verify that it is no
  longer in use before removing the lock and its associated claim file.
- Prevented concurrent Pavilion processes from deleting or rebuilding the same
  unfinished build while another process is still using it.

## [2.6.2] - 2026-08-25

### Added

- Added a provenance policy defining conventions for recording how committed artifacts
  were produced.

### Fixed

- Fixed Spack 1.0 test builds so copied run environments can load packages
  after their shared build has been removed.
- Fixed a race condition which caused result loggers to sometimes read tests' result files before
  they had been fully written, resulting in `null` results and missing keys in the result log.
- Fixed tar archive extraction on Python 3.14, allowing build-time `create_files`
  to run after extracting source archives.
- Preserved restrictive directory permissions when extracting build archives
  on Python 3.14 while retaining the tar data filter's safety checks.
- Fixed concurrent series ID counter testing on Python 3.14, whose default
  multiprocessing start method requires pickleable worker functions.
- Fixed file logging on Python 3.14, whose handler implementation requires
  an in-process lock in addition to Pavilion's cross-process file lock.
- Fixed parallel result parsing in threaded runs using spawned workers that
  initialize configured plugins without inheriting locks from the parent.
- Fixed resolved directory copying on Python 3.14, which reports circular
  symlinks as self-resolving paths instead of raising an exception.
- Fixed an issue that caused tests to be incorrectly scheduled on overlapping sets of nodes when
  using chunking.
- Fixed a bug that generated an incorrect kickoff script under certain conditions when
  `across_nodes` was specified. When `across_nodes` was specified, generated kickoff scripts for
  tests that did not use chunking and did not share an allocation with other tests would
  incorrectly omit Slurm's `-w` flag. This likely affects all advanced scheduler plugins.

### Changed

- Reorganized and renamed `RELEASE.txt` to `CHANGELOG.md` to follow the "Keep a Changelog"
  specification. More information about the specification can be found at
  [https://keepachangelog.com/en/1.1.0/](https://keepachangelog.com/en/1.1.0/).

## [2.6.1] - 2026-05-12

- Fixed a bug which caused some tests in a series to be loaded multiple times and others not at all.
- Fixed a bug in which test runs were placed in the wrong working directory when multiple
  configuration directories were used.
- Fixed a bug in which the wrong suite was sometimes loaded when suites with the same name existed
  in different config directories.
- Fixed a bug that caused the build and run commands to sometimes leave behind orphan processes
  on timeout or cancellation.
- Fixed a bug that that caused Spack to issue a traceback due to running in a non-interactive
  context.
- Fixed a bug in which series file result loggers were not writing result logs.
- Fixed a bug in which result logging sometimes created rogue processes. Result logging processes
  now time out after one hour if no new results have been detected. This timeout value can be
  configured by a new `result_logger_timeout` option in the Pavilion config file.
- Log files created by series file loggers are now named with both the series ID and date and time
  of creation (in ISO 8601 format) to prevent result logs from being incorrectly combined when
  series IDs are reused.

## [2.6] - 2026-03-25

- Test run directories are now named based on the series-relative IDs of test runs (e.g. `s1.1`).
  This reduces lock contention when creating test runs, since IDs in different series are now
  independent of one another.
- Added a `--run-data` option to `pav run`, which outputs information about the started test
  series.
- Added the `pav cd` command, which navigates to the test run directory for the given test.
- Added the `pav isolate` command, which isolates tests so that they can be run independently
  of Pavilion for ease of debugging.
- Improved locking for NFS systems.
- Added logging for result loggers.
- Fixed a pair of bugs in the `outliers` expression function which result in dividing by zero
  when passed the empty list or a list in which all values are the same.
- Fixed a bug in which the `command` result parser did not run commands inside the build
  directory'
- Fixed a bug in which host and platform configs were applied in the wrong order.
- Fixed a bug in which the `tasks_per_node` scheduler option was not properly set in generated
  sbatch scripts.
- Various minor bug mixes.
- Minor documentation edits.

## [2.5] - 2026-01-14

 - Tests can (and should) now be structured as suites directories, which can contain test, host,
   mode, and os configs, as well as test source code. The `test_src` directory is now deprecated.
 - Subcommands such as `status` and `cancel` now support filtering on a variety of test attributes
   via the `--filter` argument.
 - Added support for result logger plugins, which allow control over how results are logged. Added
   built-in loggers for logging all results to a single file, as well as for logging each series
   to its own file. This feature addresses a bug in which sufficiently large numbers of tests,
   running simultaneously, would cause the global results lock to fail. The `result_log` key in
   the Pavilion config is now deprecated. Please consult the documentation for instructions on how
   to configure result loggers in the config.
 - Certain subcommands, including `log` and `cat` now automatically use the most recent test or
   series ID rather than requiring it to be explicitly specified.
 - Added config options to automatically perform a module purge when building and running tests.
   This behavior is disabled by default so as not to break existing tests.
 - Replaced `os` configs with `platform` configs, which add support for OS-architecture pairs,
   such as `cos2-x86_64`.
 - Added the ability for users to cancel tests run by other users using `pav cancel`.
 - Fixed a bug in which changes to the `create_files` clause did not cause tests to be rebuilt
   when run a second time.
 - Fixed a bug in which `pav cancel` sometimes canceled the wrong series.
 - Fixed a bug in which tests sometimes showed a status of `SCHED_ERROR` but eventually ran to
   completion.
 - Fixed a bug in which tests would occasionally transition to a `BUILD_CREATED` status after
   failure.
 - Various minor bug fixes for stability.
 - In the 'modules' section of 'run' or 'build' in test configs, modules specified without a version
   no longer verify that the default was loaded.
 - Added the ability to configure module wrappers in test/host configs.
   - This breaks backwards compatibility with existing module wrapper plugins. The 'load()' method
     now takes an addtional, required 'name' argument.

 - Added the ability to extend lists via inheritance across all test configs.
 - Added `pav series sets` and `pav series cancel` commands.

   - `pav series history` is now `pav series `states`.
   - Added `-c` 'overrides' to `pav series run`, and an overrides section to the series config.
   - `pav cancel` no longer cancels series, just tests.
 - Series now only generate tests as needed, rather than all in advance, and handles test creation,
   build, and run errors gracefully.

 - The `SCHED_RUNNING` state is now `SCHED_STARTUP` - existing scheduler plugins that use
   `SCHED_RUNNING` should still work.
 - Added an '--all-passed' option to the results command
 - Added `pav log states` command, which lists all states a test has had.

## [2.4] - 2022-02-22

 - Minimum supported python version is now 3.6
 - All IO or Processor intensive parts of Pavilion have been made multi-threaded or multi-process,
   vastly speeding up many Pavilion operations.
 - Tests now have id's of the form '<label>.<id>'. The default label is 'main',
   so tests from your 'main' (PAV_CONFIG_DIR defined) pavilion config directory
   can leave off the label. Labels aren't saved, but determined when configs
   are loaded.
 - Every config directory can (and should) now have a 'config.yaml' that sets the label for tests
   built from that config directory, as well as the working_directory for tests created
   from those configs. If this does not exist, a default label is applied to the tests,
   and the general pavilion.yaml defined working directory is used.
 - Pavilion has removed all permissions management, except to operate with 'shared_group' as
   the default group. Given multiple working directories, it is now up to the user
   to set sticky bits on those directories if specific permissions are desired for those tests.
 - Test series files now have a 'repeat' config item, to specify the number of times the tests
   in the series should be repeated.
 - The code for test Series has been refactored and greatly cleaned up.
 - Scheduler plugins have been completely revamped (see below).
   - Machines can be 'chunked', and those chunks can be permuted over for smaller run sizes that
     still cover the entire system.
   - Chunk node distributions can be contiguous, random, distributed, and more.
   - You can specify a percentage of the system for chunk size or node count.
 - All builtin plugins are now directly integrated into the Pavilion code, to speed plugin search
   time.
 - Test nodes are (generally) chosen before a test is created, so you can permute over
   `sched.test_node_list` and similar.
 - Added `pav series ls command`
 - Added `pav config` commands.

 - Backwards compatibility breakso
   - Scheduler configuration has been unified under the 'schedule' key in test configs (see below).
   - Imports for the base plugin libraries have changed (but those libraries have not).
   - Tests can no longer have skip conditions that are deferred.
   - The '--wait' argument of the run command has been removed.
   - Tests can no longer set test specific group and permissions
   - The 'restart' test series config item is no longer supported.
   - Many 'sched' variables in Pavilion test configs have changed names. See
     `pav show sched --vars slurm` (or 'raw').
   - The Slurm MPI scheduler plugin has been merged with Slurm. Use the slurm specific 'mpi_cmd'
     parameter to use `mpirun` instead of `srun`. Additional `mpirun` options are also available.
   - In test series files, the 'series' key is now 'test_sets'.
   - The `pav series` command is now 'pav series run`

### Upgrade guide

#### Scheduler config

This update will unfortunately break most tests and plugins, but the fixes are simple.

 - The individual scheduler config sections are now just 'schedule'.
   - Most schedule parameters are universal, and most kept their names from when they
     were under the `slurm` section.
   - The big exception is `num_nodes` is now just 'nodes'.
     - It no longer supports node ranges (Use 'min_nodes')
   - Non-universal arguments are still in scheduler specific sections, but under `schedule`.
     See `pav show sched --config` for the full format.

In general, this means you should rename all 'slurm' sections in test/host/mode configs to
'schedule', and all 'num_nodes' to just 'nodes'. Some config values (like 'up_states') will need
to be moved as well. Also `nodes` no longer takes a range. Use `min_nodes` instead.

For example, given the following:

```
mytest:
  run:
    cmds: "echo 'I am an example!'"

  slurm:
    num_nodes: 50
    partition: foo
    up_states: ['IDLE', 'NOT_ON_FIRE']
```

would become:

```
mytest:
  run:
    cmds: "echo 'I am an example!'"

  schedule:
    nodes: 50
    partition: foo
    slurm:
        up_states: ['IDLE', 'NOT_ON_FIRE']
```

#### Scheduler Variables

Scheduler variables have also changed considerable.

  - Almost all are universal.
  - All slurm `alloc_*` variables are now `test_*`.
  - Most can be converted directly.

## [2.3] - 2021-01-20

 - Added 'flatten_results' option to the base Pavilion config. Allows for
   producing a separate result log line for each 'per_file' result, making
   charting in Splunk significantly easier. The results can be significantly
   larger, however, expecially on large machines.
 - Added unified test run filtering in 'status' and 'result'.
 - Added the 'list' command for searching test runs and series
 - Added 'maint' command for maintanence operations.
 - Results now include a 'uuid' key - A completely unique id for each test.
 - Added spack options to test config. Allows for spack packages to be built
   and/or loaded inside of a pavilion test. Requires a valid spack path to
   be provided in the Pavilion config under the new key `spack_path`.
 - Modules may now have nested paths (True lmod module organization)
 - Updated permissions management.
 - Added test series files for organizing multiple test runs.
 - Added 'pav graph' command.
 - Added 'pav show hosts' and 'pav show modes' commands.
 - Switched to using epoch time for all timestamps.
 - Test run attributes are now indexed for faster 'pav status' and 'pav result'
   searches.
 - Backwards compatibility breaks
   - 'fn' and 'n' result fields have been merged into 'per_file'.
   - The 'status', and 'result' commands now search all available test runs
     and select recent (1 day) tests by the current user on the current
     machine. For the old behavior, use ``pav status last``, etc.
   - Old tests will lack some expected properties for searching,
     as that information has been consolidated into the 'attributes' file
     which they won't have.
   - 'test_node_list' in the results has been replaced with the much shorter
     'test_node_list_short' key.
   - The results command '-l' (--show-logs) option is now '-L'.
   - The results command '--json' argument and '--oneline' argments were removed.
     Use --summary instead.

## [2.2] - 2020-07-16

 - All new test config parser.
 - Variable references are now 'expressions'.
   - In addition to variables, they can contain math and functions.
     - `'hello {{world * 2}}'`
     - Assuming 'world' has a value of 5, would be: 'hello 10'
 - Iterations (formerly sub-strings) can now contain more than one variable.
   This results in all combinations of the variables being used.
   - `'Greetings: [~hello {{name}}{{num}}~,]'`
   - With `name: ['bob', 'janet']` and `num: [1,2]` would result in:
   - 'Greetings: hello bob1, hello bob2, hello janet1, hello janet2'
 - per test permissions settings
   ```yaml
   mytest:
     group: secret_group
     umask: '007'
   ```
 - Backwards compatibility breaks
   - All duplicate keys in configs are now detected and cause errors.
   - Default values may no longer be specified using '{{foo?}}'
   - Dashes are no longer allowed in Pavilion variable names.
     - `'{{name-len}}'`
   - You can no longer have nested 'sub-strings' (now called iterations).
   - Not everything can be escaped in Pavilion strings anymore. This is now
     limited to all normal python escapes
     (https://docs.python.org/2.0/ref/strings.html),
     plus '[', '{', and '~'.
   - The results section is now 'result_parse'
   - Result parsers plugins now have explicit argument default and validation settings,
     and the _check_args method must return the modified argument dictionary.
     (rather than None before)

   ```yaml
   mytest:
     variables:
       unit_base: 100
     result_parse:
       regex:
          speed:
            regex: 'speed (\d+)'
     result_evaluate:
       speed_normalized: "speed / {{unit_base}}"
       another_thing: '"some don''t string"'
   ```
   - build.source_location has changed.
   ```yaml
   mytest:
     build:
       source_path: mytest.zip
       source_url: http://github.com/hpc/mytest/latest.zip
       source_download: latest

 - Build are now built in their final location, rather than in a tmp
   location. This fixes the issues with symlinks (as they no longer
   move, so they can be absolute), and issues with non-relocatable
   builds.

 - New config keys:
   -
   ```yaml
   mytest:
     maintainer:
       name: Paul Ferrell
       email: pferrell@lanl.gov
    ```

## [2.1.2] - 2020-03-17

 - Fixed some regressions from the 2.1.1 release.

## [2.1.1] - 2020-03-17

 - Fixed speed of draw_table with new algorithm
 - Fixed some name conflicts with the 'per_fullname' and 'per_name' result parser options.
 - Fixed issue with pipe exceptions in pav results
 - Fixed issue with slurm scheduler node selection.
 - Fixed clean command exceptions
 - Updated reserved result parser key list. Renamed 'errors' to 'pav_result_errors'.
 - and many smaller bug fixes.
 - Updated yaml_config version.
 - Updated the ls and cat commands, merged the tree command into ls.
 - Moved build code into its own module
 - Added include/exclude_nodes option to slurm.
 - Added a 'build' command. Like the 'run' command, but only builds.
 - Added '--rebuild' option to both build and run (and the capability to do so)
 - Added better build tracking output and verbosity under the 'run' command.


## [2.1] - 2019-12-19

 - Quite a few bugfixes.
 - Simplified time output (and dropped pytz dependency)
 - Updated regex parser.
 - Migrated documentation to Readthedocs and restructured text format.
   - Added API documentation
   - Added some tutorials
 - Add ls and cat commands
 - Moved exception tracking to a single log file.
 - Added the concept of hidden tests.
 - Re-organized how deferred variables work.
   - run.sh files are now regenerated when a test _run's
   - test variables are now saved in the test run directory.
 - Fixed RUN_COMPLETE files. They are now made when a test is finished,
   fails, is cancelled, and in most error cases.

## [2.0] - 2019-11-18

 - All new Pavilion 2.0 redesign
   - Pavilion was completely redesigned and reimplemented for this release.
