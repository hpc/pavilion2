"""Tests for the test runner's selection and documentation caching."""

import os
import runpy
import types
import unittest
from pathlib import Path
from unittest import mock

import doc_tests


class RunnerTests(unittest.TestCase):
    """Exercise runner behavior without Pavilion's integration fixtures."""

    def test_selection_before_construction(self):
        """Only selected methods should instantiate test fixtures."""
        with mock.patch.dict(os.environ):
            runner = runpy.run_path(str(Path(__file__).parents[1]/'run_tests'))
        loader = runner['SelectingLoader'](['SampleTests.first'], ['second'])
        constructed = []

        class SampleTests(unittest.TestCase):
            def __init__(self, name):
                constructed.append(name)
                super().__init__(name)

            def test_first(self):
                pass

            def test_second(self):
                pass

        suite = loader.loadTestsFromTestCase(SampleTests)
        self.assertEqual(constructed, ['test_first'])
        self.assertEqual(suite.countTestCases(), 1)
        self.assertTrue(loader.matches(SampleTests, 'test_second',
                                       ['*Tests.second']))
        self.assertFalse(loader.matches(SampleTests, 'test_first',
                                        ['second']))

    def test_documentation_build_is_shared(self):
        """Separate test instances reuse the same documentation build."""
        class ExampleDocs(doc_tests.DocTests):
            pass

        first = object.__new__(ExampleDocs)
        second = object.__new__(ExampleDocs)
        with mock.patch.object(ExampleDocs, 'build_docs',
                               return_value=('output', 0)) as build:
            first.setUp()
            second.setUp()
        self.assertEqual(build.call_count, 1)
        self.assertEqual(second.docs_build_out, 'output')
        self.assertEqual(second.docs_build_ret, 0)

    def test_modules_are_assigned_once(self):
        """Each module and all its tests belong to exactly one worker."""
        with mock.patch.dict(os.environ):
            runner = runpy.run_path(str(Path(__file__).parents[1]/'run_tests'))

        class SampleTests(unittest.TestCase):
            def test_first(self):
                pass

            def test_second(self):
                pass

        module = types.ModuleType('example_module')
        module.SampleTests = SampleTests
        counts = [runner['SelectingLoader']([], [], index, 4)
                  .loadTestsFromModule(module).countTestCases()
                  for index in range(4)]
        self.assertEqual(sorted(counts), [0, 0, 0, 2])
