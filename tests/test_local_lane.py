"""Acceptance alias for the local continuation regressions (#170).

The original acceptance named this missing module. Discovery already loads the
canonical modules, so the alias loads them only for an explicit module run.
"""
def load_tests(loader, tests, pattern):
    if pattern is not None:
        return tests
    return loader.loadTestsFromNames([
        "tests.test_provider_local",
        "tests.test_provider_sensitive",
        "tests.test_provider_local_auto",
        "tests.test_provider_local_index",
    ])
