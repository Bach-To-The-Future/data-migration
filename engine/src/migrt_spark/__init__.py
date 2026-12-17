"""migrt_spark: the support library of the PySpark target (spec section 7).

Generated code imports it to reproduce what SQL Server does and Spark does not: session state with its write wrappers,
transactions, constraint and foreign-key enforcement, triggers, identity and row-version counters, write leases and
recovery on start."""
from . import columns
from .config import VERSION, Config
from .errors import (CounterNotInitialised, ErrorFieldUnknown, ErrorMappingNotLoaded, Failure, LeaseHeld, LeaseLost,
                     LeaseWaitTimeout, ManualWrite, MissingDetail, RecoveryRefused, ResultSetsClosed, RestoreRefused,
                     RethrowOutsideHandler, ScopeAborted, SettingNotSet, TsqlError, UnknownSetting, UnknownTable, UnsupportedCollation,
                     UnsupportedRaise, VersionVacuumed, WriteAfterRefusedRestore)
from .registry import api_manifest, helper_version
from .recovery import ClearancePreview, ClearedTransaction, ForcedRecovery, Report, cleared_transactions, forced_recoveries, recover
from .procedures import DEFAULT, ProcedureResult
from .session import Guard, Message, SessionState, TryBlock
from .source_errors import Rendered, SourceErrors
from .state import create_state_table, state_table_ddl
from .target_errors import Classified, SparkFailures
from .tables import Check, Column, ForeignKey, TableSpec, Trigger, Unique
from .transactions import Transaction

__all__ = [
    "VERSION", "Config", "api_manifest", "helper_version", "columns", "SessionState", "DEFAULT", "ProcedureResult", "Transaction", "TableSpec", "Column", "Unique", "Check", "ForeignKey", "Trigger",
    "TsqlError", "UnknownTable", "ManualWrite", "UnsupportedCollation", "CounterNotInitialised", "SettingNotSet",
    "UnknownSetting", "RestoreRefused", "VersionVacuumed", "WriteAfterRefusedRestore", "RecoveryRefused", "ResultSetsClosed", "LeaseHeld", "LeaseWaitTimeout", "LeaseLost",
    "Failure", "ErrorMappingNotLoaded", "MissingDetail", "ErrorFieldUnknown", "RethrowOutsideHandler", "ScopeAborted",
    "UnsupportedRaise", "TryBlock", "Guard", "Message", "SourceErrors", "Rendered", "SparkFailures", "Classified",
    "recover", "forced_recoveries", "Report", "ForcedRecovery",
    "ClearancePreview", "ClearedTransaction", "cleared_transactions", "create_state_table", "state_table_ddl",
]
