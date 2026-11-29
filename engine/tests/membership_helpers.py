"""The corpus's membership (issue #38) for tests: one instance of `corpus/tools/membership.py`, the one the tools import too, and
the committed manifest's sets. A test that runs over the whole corpus prints its failures through `MEMBERS.shown`, and does the
work on each artefact inside `MEMBERS.withheld`, so nothing it prints reports on a held-out artefact. Behind both, the hook
below (imported by conftest.py) withholds the whole report of any failing test whose output still names one."""
import importlib.util
import pathlib
import sys

import pytest

MODULE = pathlib.Path(__file__).resolve().parents[2] / "corpus" / "tools" / "membership.py"


def _load():
    if "membership" in sys.modules:
        return sys.modules["membership"]
    spec = importlib.util.spec_from_file_location("membership", MODULE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


membership = _load()
MEMBERS = membership.Membership.load()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if report.failed:
        MEMBERS.withhold(report)
