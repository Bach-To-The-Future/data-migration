"""The API manifest of the support library: every helper that generated code reaches as `ss.columns.<name>` is recorded
here with its own version, the Annex C entries it reproduces and where it cannot match SQL Server exactly.

A helper is registered by the `helper` decorator, and `require_all` fails the import of a module that has a public
function the decorator did not record, so a helper without a manifest entry cannot exist."""
from __future__ import annotations

import inspect
import re
from types import ModuleType
from typing import Any, Callable

from .config import VERSION

_HELPERS: dict[str, dict[str, Any]] = {}
_VERSION_FORM = re.compile(r"\d+\.\d+\.\d+")


def helper(*, family: str, version: str, differences: list[str], naive_built_in: str | None = None,
           caveat: str | None = None, twin: str | None = None) -> Callable:
    """Record the decorated function as a helper of the API manifest."""
    if not _VERSION_FORM.fullmatch(version):
        raise ValueError(f"helper version {version!r} is not MAJOR.MINOR.PATCH")

    def record(fn: Callable) -> Callable:
        doc = inspect.getdoc(fn)
        if not doc:
            raise ValueError(f"helper {fn.__name__} has no docstring to give its meaning")
        _HELPERS[fn.__name__] = {
            "name": fn.__name__, "family": family, "version": version, "signature": f"{fn.__name__}{inspect.signature(fn)}",
            "meaning": doc.split("\n\n")[0].replace("\n", " "), "differences": list(differences),
            "naive_built_in": naive_built_in, "twin": twin, "caveat": caveat}
        return fn

    return record


def require_all(module: ModuleType) -> None:
    """Fail unless every public function defined in `module` is a recorded helper."""
    public = {n for n, f in vars(module).items() if inspect.isfunction(f) and f.__module__ == module.__name__ and not n.startswith("_")}
    if public != set(_HELPERS):
        raise RuntimeError(f"public functions without a manifest entry: {sorted(public - set(_HELPERS))}; "
                           f"entries without a function: {sorted(set(_HELPERS) - public)}")


def api_manifest() -> dict:
    """The library version and every helper, as a JSON-serialisable dict."""
    return {"library_version": VERSION, "helpers": [dict(h) for h in _HELPERS.values()]}


def helper_version(name: str) -> str:
    """The version of the helper `name`."""
    return _HELPERS[name]["version"]
