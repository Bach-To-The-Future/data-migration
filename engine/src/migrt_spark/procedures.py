"""What a generated procedure takes and gives back (spec section 6, "What each artefact type becomes").

A procedure is a function whose parameters are keyword arguments and whose one result is a `ProcedureResult`: the return
code, the output parameters by name and the result sets as an ordered list of DataFrames.

`DEFAULT` is what a caller passes for a parameter to get its default, as T-SQL's `DEFAULT` does; leaving the argument out
does the same. It is `Ellipsis`: a value no T-SQL value can be, written `...`, so generated code needs no import for it."""
from __future__ import annotations

from typing import Any

from pyspark.sql import DataFrame

from .errors import ResultSetsClosed

DEFAULT = Ellipsis


class ProcedureResult:
    """The return code, the output parameters and the result sets. A result set may be held in a scratch table of the
    run, which the session's `close()` drops, so `result_sets` raises `ResultSetsClosed` once the session is closed,
    whether a given set is held or lazy. A DataFrame taken from the list before the close is not guarded."""

    def __init__(self, return_code: int, outputs: dict[str, Any], result_sets: list[DataFrame], *, session: Any = None,
                 procedure: str | None = None):
        self.return_code, self.outputs = return_code, outputs
        self._result_sets, self._session, self._procedure = result_sets, session, procedure

    @property
    def result_sets(self) -> list[DataFrame]:
        if self._session is not None and self._session.closed:
            raise ResultSetsClosed(self._procedure)
        return self._result_sets

    def __repr__(self) -> str:
        return f"ProcedureResult(return_code={self.return_code!r}, outputs={self.outputs!r}, result_sets=<{len(self._result_sets)}>)"
