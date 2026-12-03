"""Alias for tests/test_router_probe_reaper.py under the name the #110 acceptance command uses
(`python3 -B -m unittest tests.test_probe_reaper tests.test_child_tasks`).

Named directly (`-m unittest tests.test_probe_reaper`), it loads every test of tests.test_router_probe_reaper. Under
discovery (`discover -s tests -t .`, which passes a pattern) it adds nothing, so the probe reaper's tests run once per
suite, from their own module. No test lives here.
"""
import unittest


def load_tests(loader: unittest.TestLoader, standard_tests: unittest.TestSuite, pattern):
    if pattern is not None:                   # discovery: tests.test_router_probe_reaper is discovered on its own
        return standard_tests
    from tests import test_router_probe_reaper
    return loader.loadTestsFromModule(test_router_probe_reaper)
