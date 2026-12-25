"""Constructs the PySpark target cannot translate, detected before generation (spec section 5, "Generation").

Generation is never trusted to surface them: a translator that meets a form it does not know can drop it and say
nothing (a translator was seen dropping a clause of a merge statement with nothing logged). So the representation is
walked first, every node is checked against what this target has a handler for, and each finding is a node with a
reason. Generation then must account for every finding, as a manual item that replaces the node or one above it
(`generator.require_accounted`); a finding found nowhere in the file is an error, not a silent omission.

A finding is also made for a node that depends on a scope entry that may be stale (`scope_may_be_stale`, issue #43):
it is never generated as if its scope were certain.
"""
from __future__ import annotations

import dataclasses
import re
from collections.abc import Set as AbstractSet

from ...core import vocabulary
from ...core.ir import Artefact, Node

# What a construct waits for, as `waits_for` names it (never in a reason, which a client may read).
CALL_RINGS = "#160"            # artefacts that call each other: imports inside the calling function
JOINED_WRITES = "#158"         # UPDATE and DELETE over joined rows, SET IDENTITY_INSERT
TRANSACTIONS_AND_ERRORS = "#119"   # XACT_ABORT, TRY/CATCH, messages
TEMP_TABLES_AND_GUARDS = "#120"    # temp tables, table variables, SELECT @v =, guarded statements
WRITE_FORMS = "#121"           # MERGE, OUTPUT, TOP in writes, INSERT ... EXEC, global temp tables
TRIGGERS = "#122"              # triggers fired by the write wrapper
CURSORS = "#124"               # faithful cursors
UNION_AND_VALUES = "#129"      # UNION, VALUES row sources, TOP over them
SCALAR_SUBQUERY = "#130"       # a query used as one value
EXISTS = "#131"                # EXISTS
CONVERSIONS = "#132"           # CAST and CONVERT
GOTO = "#133"                  # GOTO and labels
WINDOWS = "#140"               # window functions
CTES = "#141"                  # non-recursive common table expressions
WAITFOR = "#142"               # WAITFOR
LOOKUPS = "#143"               # role and catalog lookups
SERVER_PROPERTIES = "#144"     # SERVERPROPERTY
RAISING = "#64"                # raising a construct to an expression or a set-based step, and the Python UDF fallback
VALUE_TYPES = "#134"           # bit, string conversions, table-valued parameters, the other non-number types
LOWERING_ASSIST = "#63"        # lowering assist
JSON_OUTPUT = "#48"            # the support library's JSON-output helper
NUMBER_HELPERS = "#87"         # the support library's number, date and time helpers
DOOMED_TRANSACTIONS = "#113"   # the library modelling doomed transactions, which reading XACT_STATE() depends on
STRING_HELPERS = "#47"         # the support library's comparison, collation and string helpers
COLLATION_MATRIX = "#89"       # comparing and ordering strings under more collations
LATIN1_COLLATIONS = "#278"       # comparing and ordering under Latin1_General_CI_AS and Latin1_General_100_CI_AS
VIETNAMESE_COLLATIONS = "#264"   # comparing and ordering under the collations clients with Vietnamese text use
COVERED_BY_LATIN1_COLLATIONS = re.compile(r"latin1_general(_100)?_ci_as", re.IGNORECASE)
COVERED_BY_VIETNAMESE_COLLATIONS = re.compile(
    r"vietnamese(_100)?_ci_as(_sc)?(_utf8)?|sql_latin1_general_cp1_ci_as", re.IGNORECASE)
LOWERING_GAPS = "#145"           # lowering SCHEMA_NAME, QUOTENAME, DATEFROMPARTS, IF UPDATE and some catalog views
POINT_IN_TIME = "#48"            # point-in-time reads
SMALL_GAPS = "#284"              # lowering three-part names, compound assignment, NCHAR, HASHBYTES, the JSON functions and more
# What a fragment lowering kept as written waits for, by the operation it names as not lowered (`unlowered`).
TICKET_BY_UNLOWERED = {
    "opaque_fragment(to_json)": "#273",                  # lowering the forms of to_json left over
    "opaque_fragment(recursive_named_query)": "#245",    # recursive named queries
    "opaque_fragment(quote_identifier)": LOWERING_GAPS,
    "opaque_fragment(catalog_lookup)": LOWERING_GAPS,    # SCHEMA_NAME
    "opaque_fragment(date_from_parts)": LOWERING_GAPS,
    "opaque_fragment(updated_column_test)": LOWERING_GAPS,
    "opaque_fragment(external_reference)": LOWERING_GAPS,     # the columns of the catalog views named there
    "opaque_fragment(session_value)": SERVER_PROPERTIES,
    "opaque_fragment(temp_table_index)": TEMP_TABLES_AND_GUARDS,
    "opaque_fragment(next_sequence_value)": NUMBER_HELPERS,
    "opaque_fragment(read_as_of)": POINT_IN_TIME,
    "opaque_fragment(three_part_name)": SMALL_GAPS,
    "opaque_fragment(compound_assignment)": SMALL_GAPS,
    "opaque_fragment(write_target_outside_from)": SMALL_GAPS,
    "opaque_fragment(current_user)": SMALL_GAPS,
    "opaque_fragment(character_from_code)": SMALL_GAPS,
    "opaque_fragment(hash_bytes)": SMALL_GAPS,
    "opaque_fragment(json_function)": SMALL_GAPS,
}
# A procedure that only configures SQL Server itself is manual work by decision: one finding for all of it, and no ticket.
SERVER_CONFIGURATION = "server_configuration"
CONFIGURES_SERVER_REASON = ("this procedure only configures SQL Server itself (auditing, indexes or full-text search), which "
                            "the target has no counterpart of, so all of it is manual work")


def collation_waits(collation: str) -> tuple[str, ...]:
    """The ticket that comparing or ordering strings under a collation the library cannot reproduce waits for."""
    if COVERED_BY_LATIN1_COLLATIONS.fullmatch(collation):
        return (LATIN1_COLLATIONS,)
    return (VIETNAMESE_COLLATIONS if COVERED_BY_VIETNAMESE_COLLATIONS.fullmatch(collation) else COLLATION_MATRIX,)
# The ticket that builds the generation of each statement kind not generated yet: a construct of that kind is manual work for want
# of it. A kind not here waits for nothing: no ticket has taken it, which a manual item says by an empty `waits_for`.
TICKET_BY_KIND = {
    "raise_error": TRANSACTIONS_AND_ERRORS, "emit_message": TRANSACTIONS_AND_ERRORS,
    "create_temp_table": TEMP_TABLES_AND_GUARDS, "drop_temp_table": TEMP_TABLES_AND_GUARDS,
    "declare_row_set_variable": TEMP_TABLES_AND_GUARDS, "assign_from_rows": TEMP_TABLES_AND_GUARDS,
    "assign_from_single_value": TEMP_TABLES_AND_GUARDS,
    "merge_rows": WRITE_FORMS, "return_changed_rows": WRITE_FORMS, "create_global_temp_table": WRITE_FORMS,
    "read_changed_rows": TRIGGERS,
    "jump": GOTO, "declare_label": GOTO,
    "window": WINDOWS, "row_number": WINDOWS, "named_query": CTES, "wait": WAITFOR,
    "for_each_row": RAISING, "atomic_region": RAISING, "named_result": RAISING, "column_expression_function": RAISING,
    "role_membership": LOOKUPS, "catalog_lookup": LOOKUPS, "session_value": SERVER_PROPERTIES,
    "union": UNION_AND_VALUES, "read_values": UNION_AND_VALUES, "limit": UNION_AND_VALUES,
    "scalar_query": SCALAR_SUBQUERY, "exists": EXISTS, "to_json": JSON_OUTPUT,
    "like": STRING_HELPERS, "concat_null_as_empty": STRING_HELPERS,
    "convert": CONVERSIONS, "try_convert": CONVERSIONS, "convert_with_style": CONVERSIONS,
    "concat_null_propagating": STRING_HELPERS, "trim": STRING_HELPERS, "upper": STRING_HELPERS, "left_part": STRING_HELPERS,
    "date_add": NUMBER_HELPERS, "current_time": NUMBER_HELPERS, "date_diff_boundaries": NUMBER_HELPERS,
    "round": NUMBER_HELPERS, "decimal_divide": NUMBER_HELPERS, "last_identity": NUMBER_HELPERS,
    "next_sequence_value": NUMBER_HELPERS,
    "declare_cursor": CURSORS, "open_cursor": CURSORS, "fetch_cursor": CURSORS, "fetch_status": CURSORS,
    "close_cursor": CURSORS, "deallocate_cursor": CURSORS, "write_current_row": CURSORS,
}
SPECIAL = ("opaque_fragment", "dynamic_sql_execution", "schema_change", "permission_change", "external_reference")
STALE = "scope_may_be_stale"
UNSUPPORTED_TYPE = "unsupported_type"


@dataclasses.dataclass(frozen=True)
class Finding:
    node: str          # the node's id
    kind: str          # the node's kind, or the cause (`scope_may_be_stale`, `unsupported_type`)
    reason: str
    waits_for: tuple[str, ...] = ()    # what it is manual work for want of, if anything (see `Unsupported`)


def label(node: Node) -> str:
    """A node's kind, with what is not lowered for a fragment that says: what `waits_for_kind` is asked about."""
    unlowered = node.attrs.get("unlowered")
    return f"{node.kind}({unlowered})" if unlowered else node.kind


def procedural_reason(kind: str) -> str:
    return (f"{kind} is procedural code: procedural generation (variables, control flow, temp tables, writes, "
            "and calls) is not built yet, so it is reported as manual work")


def reason_for_kind(kind: str, handled: AbstractSet[str]) -> str | None:
    """Why a node kind the target has no handler for is manual work. None for a kind it handles. `handled` is the
    generator's own answer to which kinds those are (`generator.handled_kinds()`): there is no list of them here."""
    if kind in handled:
        return None
    if kind == "dynamic_sql_execution":
        return ("dynamic SQL is not generated: the statement is assembled at run time, so it is manual work (spec "
                "section 6)")
    if kind == "schema_change":
        return "a schema change inside a routine is not generated: it is manual work (spec section 4, item 6)"
    if kind == "to_json":
        return ("the rows are formatted as one JSON text by the support library's JSON-output helper, which is not "
                "built yet, so it is manual work")
    if kind == "permission_change":
        return "a permission change is not generated: it is manual work (spec section 4, item 6)"
    if kind == "opaque_fragment":
        return "kept as written by lowering, which could not express it: lowering assist is not built yet"
    if kind == "transaction_state":
        return ("reading the state of the transaction needs the support library to model a transaction that an error has "
                "doomed, which it does not yet, so it is manual work")
    if vocabulary.part_of(kind) == "procedural" or kind == "batch":
        return procedural_reason(kind)
    return f"{kind} has no PySpark generation yet"


def waits_for_kind(kind: str, handled: AbstractSet[str]) -> tuple[str, ...]:
    """What a node kind the target has no handler for waits for: procedural generation, the helper or ticket of its
    kind, lowering assist for an opaque fragment, or, for a fragment that says what is not lowered (its `label`), the
    lowering of that. Dynamic SQL, schema and permission changes are manual work for good, and so are kinds nothing is
    planned for."""
    if kind.startswith("opaque_fragment"):
        return (TICKET_BY_UNLOWERED.get(kind, LOWERING_ASSIST),)
    if kind == "transaction_state" and kind not in handled:
        return (DOOMED_TRANSACTIONS,)
    if kind not in handled and kind in TICKET_BY_KIND:
        return (TICKET_BY_KIND[kind],)
    if kind not in handled and (vocabulary.part_of(kind) == "procedural" or kind == "batch"):
        return ()
    return ()


def detect(artefact: Artefact, handled: AbstractSet[str]) -> list[Finding]:
    """Every node the target cannot translate, in tree order: those of a kind it has no handler for (`handled`), and
    those it has one for but must not generate as they are. A procedure that only configures the server has one, for its
    whole body: nothing in it waits for anything."""
    if artefact.body.attrs.get("configures_server"):
        return [Finding(artefact.body.id, SERVER_CONFIGURATION, CONFIGURES_SERVER_REASON)]
    found: list[Finding] = []
    for node in artefact.nodes():
        found += _findings(node, handled)
    if artefact.body.kind == "procedure_body":
        # A procedure cuts and pads its string parameters at entry, so a default's cut needs nothing of its own.
        cut = {n.id for n in artefact.nodes() if n.kind == "implicit_convert" and n.role == "default"
               and n.type is not None and n.type.name == "string"}
        found = [f for f in found if not (f.node in cut and f.kind == "implicit_convert")]
    return found


def _unpadded(node: Node) -> bool:
    """Whether SQL Server types this COALESCE or CASE as a char or nchar and so pads an operand that the generated code
    would pass on as it is."""
    operands = [c for c in node.children if node.kind != "case" or c.role in ("then", "else")]
    sources = [c.children[0] if c.kind == "implicit_convert" and not c.attrs.get("fits") else c for c in operands]
    types = [s.type for s in sources if s.kind != "null" and s.type is not None and s.type.name == "string"]
    if not types or any(t.length() == "unlimited" for t in types):
        return False
    # The result takes the kind of the operand of highest precedence: nvarchar, nchar, varchar, then char.
    top = max(types, key=lambda t: (t.str_param("unit") == "utf16_units", not t.flag("fixed")))
    longest = max(int(t.length()) for t in types)
    return top.flag("fixed") and any(not t.flag("fixed") or int(t.length()) < longest for t in types)


def _findings(node: Node, handled: AbstractSet[str]) -> list[Finding]:
    out: list[Finding] = []
    reason = reason_for_kind(node.kind, handled)
    if reason is not None:
        if node.kind == "opaque_fragment":
            if node.attrs.get("unlowered"):
                reason = "kept as written by lowering, which does not express it yet"
            reason = f"{node.attrs.get('reason', 'lowering could not express it')}; {reason}"
        elif node.kind == "external_reference" and node.attrs.get("global_temp_table"):
            # a read of a ##table the artefact never creates: never generated as if the table existed
            reason = f"{node.attrs['reason']}; {reason}"
        out.append(Finding(node.id, node.kind, reason, waits_for_kind(label(node), handled)))
    if node.type is not None and node.type.name == UNSUPPORTED_TYPE:
        out.append(Finding(node.id, UNSUPPORTED_TYPE,
                           f"its type {node.type.param('source_name')} has no neutral meaning, so anything touching "
                           "it is manual work (spec section 6)"))
    if node.kind == "implicit_convert" and node.attrs.get("fits"):
        # A string is cut or padded to its length, a decimal rounded to its scale: each type's own helpers do it.
        helpers = STRING_HELPERS if node.type is not None and node.type.name == "string" else NUMBER_HELPERS
        out.append(Finding(node.id, node.kind,
                           "a store that cuts or rounds its value is reproduced by the support library's typed "
                           "assignment, which is not built yet", (helpers,)))
    if node.kind in ("first_non_null", "case") and _unpadded(node):
        out.append(Finding(node.id, node.kind, "its result is a char or nchar, which pads a shorter operand: the support "
                                               "library does not do that yet", (STRING_HELPERS,)))
    if STALE in node.attrs:
        out.append(Finding(node.id, STALE,
                           f"the scope entries it depends on may be stale after the scope barrier at "
                           f"{node.attrs[STALE]}, so it is not generated as if its scope were certain"))
    return out
