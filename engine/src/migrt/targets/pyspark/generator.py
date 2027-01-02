"""Generation for the PySpark target (spec sections 5 and 6).

Deterministic: the same representation always gives the same file. A view and a table-valued function become a
function of session state returning a DataFrame, a scalar function without data access a function of session
state and its arguments returning a column expression. ANSI mode is pinned in every function. Every code line
is linked to the nodes it came from, and so to their source positions, and every expression is emitted as one
contiguous, self-contained span of code that layer 1 checks (`layer1.Span`).

A node kind is generated if the generator has a handler for it: a plan step, an expression, an artefact body, a
statement or a parameter, each declared by decorating the code that generates it (`PLAN_STEPS`, `EXPRESSIONS`,
`BODIES`, `STATEMENTS`, `PARAMETERS`), and `handled_kinds()` is what they are. Adding a handler is the only edit a kind
needs; detection refuses every other kind (issue #107).

Constructs the target cannot translate are detected first (`untranslatable.detect`), and generation must account
for each of them: an operation this target cannot yet generate exactly is declared unsupported here and becomes a
manual item. Its column is emitted as `F.raise_error(...)`, so the file still runs its other columns and fails
loudly, never silently, where the item is used; a plan step that cannot be generated makes the function raise
when called. A procedure, trigger, batch script, multi-statement table function, or a scalar function that is
not one expression, is procedural generation (issue #50). A procedure, a batch or a trigger whose every statement
is generated runs as Python through session state: variables are Python values (`None` is NULL), conditions and
arithmetic go through the twins (`ss.twin`), each statement leaves in `@@ROWCOUNT` and `@@ERROR` what the source's
statement effects say, and a procedure gives back one result object (`ss.result`). One with a statement that is not
generated yet has a manual item for each such statement and raises when called, so nothing of it runs; the file holds
the signature and the reasons. A scalar function that is more than one expression, and a multi-statement table
function, still hold one manual item for each statement. A finding that no manual item covers is `DroppedConstruct`,
an error: nothing is dropped. The report lists every manual item with its reason and source position.

Where a reason or caveat comes from a silent difference, this target names the entry and
its own reason only; the wording of the difference comes from the core's catalogue, so
the source's behaviour is worded by the source half (ADR 0019).
"""
from __future__ import annotations

import ast
import contextlib
import dataclasses
import functools
import itertools
import keyword
import re
from collections.abc import Callable, Iterator, Sequence
from typing import NoReturn, Protocol

from migrt_spark import code_pages, exactness
from migrt_spark.errors import UnsupportedCollation

from ...core import vocabulary
from ...core.checker import OUTPUT
from ...core.differences import Catalogue
from ...core.ir import Artefact, Node, VType
from ...core.scopes import WRITES
from . import layer1, untranslatable
from .draft import Draft, GivenUp, Lines, ManualItem, Unsupported
from . import types as spark_types
from .names import Names

ANSI_PIN = 'spark.conf.set("spark.sql.ansi.enabled", "true")'
SESSION_SPARK = "spark = ss.spark"
FUNCTIONS_IMPORT = "from pyspark.sql import functions as F"
AGGREGATE_KINDS = {"count_values", "count_rows", "sum", "average", "minimum", "maximum"}
COMPARE = {"=": "==", "<>": "!=", ">": ">", "<": "<", ">=": ">=", "<=": "<="}
MONEY = "3.11"                # silent difference: money arithmetic
MONEY_NOT_BUILT = "it needs the support library's money type, which is not built yet"
SUM_INT = "3.14"              # silent difference: a running integer total that leaves int
STOPS_AT_ERROR = "7.2"        # silent difference: a failed statement ends the function where the source goes on (ADR 0004)
COMMITS_AFTER_FAILURE = "7.4"   # silent difference: a commit after a failed statement
ISOLATION = "7.7"             # silent difference: what an isolation level keeps a transaction from seeing
# A transaction statement -> (session state's call, the attribute holding the name it passes, its silent difference)
TRANSACTION_CALLS = {
    "begin_transaction": ("begin_transaction", "name", None),
    "commit_transaction": ("commit_transaction", None, COMMITS_AFTER_FAILURE),      # the source ignores a commit's name
    "rollback_transaction": ("rollback_transaction", "name", STOPS_AT_ERROR),
    "save_point": ("save_transaction", "name", STOPS_AT_ERROR),
    "rollback_to_save_point": ("rollback_to_save_point", "save_point", STOPS_AT_ERROR),
}
SINGLE_WRITER = ("This transaction is emulated by restoring the written tables to the versions they had, which is not "
                 "isolation: other readers see its changes before it commits. It is correct only while this job is the only "
                 "writer of those tables (the single-writer assumption); if something else writes one, a rollback is refused.")
UDF_FALLBACK = "#64"          # raising a scalar function to one expression, and the Python UDF fallback
PROJECT_PACKAGE = "generated"
DESCRIPTIONS = {"view": "a view", "inline_function": "an inline table-valued function",
                "scalar_function": "a scalar function", "table_function": "a multi-statement table-valued function",
                "procedure": "a stored procedure", "trigger": "a trigger", "query_batch": "a query batch script"}
SPECIAL_CAUSES = {*untranslatable.SPECIAL, untranslatable.STALE, untranslatable.UNSUPPORTED_TYPE}
# What a statement may be without being able to fail: reading these, comparing and assigning values cannot raise an error.
# The statements that can change, or put back, rows an earlier query read
CHANGES_ROWS = (*WRITES, "call_procedure", "rollback_transaction", "rollback_to_save_point")
CANNOT_FAIL = frozenset({"procedure_body", "trigger_body", "batch_script_body", "batch", "declare_parameter", "literal", "null",
                         "variable", "compare", "and", "or", "not", "is_null", "rows_affected", "last_statement_error",
                         "first_non_null", "between", "in_list", "null_replacement",
                         "begin_transaction", "set_isolation_level", "set_abort_on_error", "transaction_depth",
                         "declare_variable", "assign", "if", "while", "break", "continue", "return", "try_catch", "error_field"})
VALUE_TYPES = ("integer", "string")      # the types a variable's value is held as in procedural code


def outside_try_bodies(node: Node) -> Iterator[Node]:
    """The nodes of a subtree, but not the statements of a TRY body: an error there goes to the CATCH."""
    yield node
    for child in node.children:
        if not (node.kind == "try_catch" and child.role == "body"):
            yield from outside_try_bodies(child)


def own_nodes(s: Node) -> list[Node]:
    """What a statement itself evaluates, not the statements it holds: a condition of an IF or a WHILE, nothing of a TRY."""
    if s.kind == "try_catch":
        return []
    return list(s.child("condition").walk()) if s.kind in ("if", "while") else list(s.walk())


def routine_scope_name(identity: str) -> str:
    """A procedure as ERROR_PROCEDURE() gives it: schema-qualified, without the database."""
    return ".".join(identity.split(".")[-2:])


def can_fail(node: Node) -> bool:
    """Whether a statement or expression of a procedure could raise an error: setting NOCOUNT cannot, setting IDENTITY_INSERT can."""
    if node.kind == "set_session_option":
        return node.attrs.get("option") != "NOCOUNT"
    return node.kind not in CANNOT_FAIL


class Effect(Protocol):
    """What a statement leaves in `@@ROWCOUNT` and `@@ERROR`, as the source says (`rows`: keeps, rows, one, zero, fetch,
    callee or unknown; `error`: keeps, reset or unknown). The source half decides it; generation only carries it out."""
    @property
    def rows(self) -> str: ...

    @property
    def error(self) -> str: ...


class DroppedConstruct(Exception):
    """A construct detected before generation that no manual item covers: generation would have dropped it."""


@dataclasses.dataclass(frozen=True)
class Dependencies:
    """What the artefact reads, as the project sees it: the catalog kind of each thing it depends on, and which
    of them are generated into this project (a dependency there is an import)."""
    kinds: dict[str, str] = dataclasses.field(default_factory=dict)
    generated: set[str] = dataclasses.field(default_factory=set)
    closing: frozenset[str] = frozenset()      # the callees among them that call this artefact again, directly or through others


@dataclasses.dataclass
class GeneratedFile:
    relative_path: str
    text: str
    links: dict[int, list[str]]           # generated line number -> node ids
    manual_items: list[ManualItem]
    differences: dict[str, str]           # node id -> the silent difference it carries as a caveat
    escape_hatch_uses: list[str]          # node ids generated as spark.sql (none yet)
    name_adjustments: dict[str, dict[str, str]]   # rule -> {source name: the changed name this file uses}
    expressions: dict[str, layer1.Span]   # expression node id -> where its code sits
    expression_nodes: list[str]           # every expression node whose code is in the file
    findings: list[untranslatable.Finding]   # detected before generation
    settings_used: list[str]              # the named settings the code reads, for the settings file
    assumptions: list[str]                # what generation assumed, each worded for the report
    functions: list[str]                  # the functions the file defines, in order
    parameters: list[dict]                # the entry point's parameters, as the manifest lists them
    columns: list[dict] | None            # the columns of the DataFrame a view or table function returns
    result: str                           # dataframe or column: what the function returns when it runs
    signature: str                        # the arguments of the entry point, after the name
    fails_when_called: bool               # the function raises when called: all of it is manual work
    variables: list[str] = dataclasses.field(default_factory=list)   # the Python names of the source's variables
    readable: dict[str, list[str]] = dataclasses.field(default_factory=dict)   # expression node -> variables in its scope
    discarded: list[str] = dataclasses.field(default_factory=list)   # procedural functions whose code the file does not hold:
                                                                     # the ids of their roots, each with manual items under it


def spark_type(t: VType, node: Node) -> str:
    """The Spark type to cast a value to, where `cast` alone keeps the meaning."""
    found = spark_types.mapping(t)
    if found is None:
        raise Unsupported(node, f"no PySpark type mapping for {t} yet")
    if found.inexact_cast:
        raise Unsupported(node, found.inexact_cast, found.waits_for)
    return found.ddl


def prose(text: str) -> str:
    """Client text (an identity, a file's path) put in a docstring: it can never end the docstring or escape."""
    return text.replace("\\", "/").replace('"', "'")


def python_name(name: str, taken: set[str]) -> str:
    base = re.sub(r"\W", "_", name) or "_"
    if base[0].isdigit():
        base = "_" + base
    candidate, n = base, 2
    while keyword.iskeyword(candidate) or candidate in taken:
        candidate, n = f"{base}_{n}", n + 1
    taken.add(candidate)
    return candidate


class Handlers:
    """The generator's handlers for one role, by the node kind each one generates (issue #107). A handler is declared
    by decorating the code that generates the kind, and that is the only edit a kind needs: `handled_kinds()` is
    what the handlers are, and detection before generation refuses every other kind. A handler may still decline
    a particular node (a money product, a string compared by a collation) by raising `Unsupported` with its own
    reason."""

    def __init__(self, role: str):
        self.role = role
        self.by_kind: dict[str, Callable] = {}

    def __call__(self, *kinds: str):
        def register(handler):
            for kind in kinds:
                if kind in self.by_kind:
                    raise ValueError(f"{kind} has two {self.role} handlers")
                self.by_kind[kind] = handler
            return handler
        return register

    def of(self, node: Node) -> Callable:
        """The handler for a node of a kind that must have one (a malformed representation does not)."""
        found = self.by_kind.get(node.kind)
        if found is None:
            raise ValueError(f"{node.id}: no {self.role} handler for a {node.kind}")
        return found


PLAN_STEPS = Handlers("plan step")            # (generator, node) -> the variable holding the step
EXPRESSIONS = Handlers("expression")          # (generator, node, grouped) -> code
BODIES = Handlers("artefact body")            # (generator, function name, body); the file's functions
STATEMENTS = Handlers("statement")            # (generator, statement, body); a scalar function's only statement
PARAMETERS = Handlers("parameter")            # (generator, parameter node)
VALUES = Handlers("value expression")         # (generator, node) -> code of a Python value; the kind may be an expression too
ROLES = (PLAN_STEPS, EXPRESSIONS, BODIES, STATEMENTS, PARAMETERS)


def handled_kinds() -> frozenset[str]:
    """Every node kind the generator has a handler for, in any role. A kind has one handler in one role."""
    kinds = [kind for role in ROLES for kind in role.by_kind]
    if len(kinds) != len(set(kinds)):
        raise ValueError(f"a kind has handlers in two roles: {sorted(k for k in set(kinds) if kinds.count(k) > 1)}")
    return frozenset(kinds) | frozenset(VALUES.by_kind)


def detect(artefact: Artefact) -> list[untranslatable.Finding]:
    """Every node the target cannot translate, detected before generation against the kinds it has handlers for."""
    return untranslatable.detect(artefact, handled_kinds())


class Generator:
    def __init__(self, artefact: Artefact, snapshot_id: str, tool_version: str, differences: Catalogue,
                 names: Names, dependencies: Dependencies, effects: Callable[[Node], Effect] | None = None):
        self.artefact = artefact
        self.effects = effects
        self.recorded_names = names
        self.differences = differences
        self.dependencies = dependencies
        self.snapshot_id = snapshot_id
        self.tool_version = tool_version
        self.draft = Draft()
        self.handled = handled_kinds()
        self.findings = untranslatable.detect(artefact, self.handled)
        self.detected: dict[str, list[untranslatable.Finding]] = {}
        for found in self.findings:
            self.detected.setdefault(found.node, []).append(found)
        self.params: dict[str, str] = {}               # parameter name, casefolded -> its Python name
        self.parameters: list[dict] = []
        self.functions: list[str] = []
        self.columns: list[dict] | None = None
        self.result = "none"
        self.signature_text: str | None = None
        self.variables: list[str] = []                 # the Python names of the source's variables, in the file
        # the function being generated, when it is procedural
        self.depth = 1                                 # the indentation of the code being emitted, in levels
        self.collects = False                          # it gives back result sets (a procedure or a batch)
        self.result_sets = "result_sets"
        self.guards_needed = False                     # it reads @@ERROR and has a statement that could fail
        self.scopes: list[list[str]] = []              # per statement being generated: the variables in scope before it
        self.readable: dict[str, list[str]] = {}       # expression node id -> the source variables its code may read
        self.discarded: list[Node] = []                # the procedural functions whose code is not in the file
        self.write_alias: str | None = None            # the row source whose columns a write's code names without it
        self.writing = False                           # the statement being generated changes rows
        self.role = ""                                 # `procedure`, `batch` or `trigger`
        self.wrap_batches = False                      # the batches of this script run in `with ss.batch():`
        self.first_batch = True                        # the batch being generated is the first of its script
        self.in_try = 0                                # how many TRY bodies the statement being generated is in
        self.in_catch = 0                              # how many CATCH blocks it is in

    # ------------------------------------------------------------------ the file

    def generate(self) -> GeneratedFile:
        a = self.artefact
        path, name = self.recorded_names.module(a.identity, a.artefact_type)
        self.draft.taken.add(name)
        handler = BODIES.by_kind.get(a.body.kind)
        if handler is None:
            raise ValueError(f"{a.identity}: a {a.artefact_type} is not generated")
        handler(self, name, a.body)
        require_accounted(self.findings, self.draft.manual, a)
        return self.assemble(path)

    def assemble(self, path: str) -> GeneratedFile:
        a = self.artefact
        uses = {n.id for n in ast.walk(ast.parse("\n".join(self.draft.lines))) if isinstance(n, ast.Name)}
        header = Lines()
        emit = header.emit
        emit(f'"""{prose(a.identity)}, {DESCRIPTIONS[a.artefact_type]}, generated as PySpark by migrt {self.tool_version}.')
        emit("")
        emit(f"Generated from catalog snapshot {self.snapshot_id}. Never edit this file by hand: the tool")
        emit('regenerates it. Comments marked "original:" are carried unchanged from the source.')
        emit('"""')
        if "Column" in uses:
            emit("from pyspark.sql import Column")
        if "DataFrame" in uses:
            emit("from pyspark.sql import DataFrame")
        if "F" in uses:
            emit(FUNCTIONS_IMPORT)
        for line in sorted(self.draft.imports.values()):
            emit(line)
        emit("")
        emit("")
        header.append(self.draft)
        nodes = {n.id: n for n in a.nodes()}
        replaced = {n.id for m in self.draft.manual for n in nodes[m.replaces].walk()}
        replaced |= {n.id for container in self.discarded for n in container.walk()}
        expression_nodes = [n.id for n in a.nodes() if vocabulary.part_of(n.kind) == "expression"
                            and n.id not in replaced]
        used = {rule: dict(sorted(names.items())) for rule, names in sorted(self.recorded_names.used.items())}
        return GeneratedFile(path, "\n".join(header.lines) + "\n", header.links, self.draft.manual, self.draft.caveats, [],
                             used, header.spans, expression_nodes, self.findings, sorted(set(self.draft.settings_used)),
                             self.draft.assumptions, self.functions, self.parameters, self.columns, self.result,
                             self.signature_text or "ss", self.draft.fails_when_called, variables=self.variables,
                             readable=self.readable, discarded=[c.id for c in self.discarded])

    def declare_parameters(self, body: Node) -> list[Node]:
        """The parameter nodes, each with its Python name; a default is the caller's to pass (reported)."""
        declared = body.children_with("parameter")
        for p in declared:
            PARAMETERS.of(p)(self, p)
        return declared

    @PARAMETERS("declare_parameter")
    def declare_parameter(self, p: Node) -> None:
        name = p.attrs["name"]
        python = python_name(name.lstrip("@"), self.draft.taken)
        self.params[name.casefold()] = python
        spark = spark_types.mapping(p.type) if p.type is not None else None
        if spark is not None and spark.companion_column:
            self.requirement(f"parameter {name}", spark)
        self.parameters.append({"name": name, "python_name": python, "direction": p.attrs["direction"],
                                "readonly": p.attrs["readonly"], "default": p.attrs["default"],
                                "type": p.type.to_json() if p.type is not None else None,
                                "spark_type": spark.ddl if spark else None})

    def requirement(self, what: str, found: spark_types.SparkType) -> None:
        """A requirement on the target tables that the type's representation makes, listed in the report."""
        self.draft.assumptions.append(f"{self.artefact.identity}: {what} has a type held with a companion "
                                f"{found.companion_column} column in the target table, which that table must have")

    def signature(self, declared: Sequence[Node], *, positional: bool, extra: Sequence[str] = ()) -> str:
        """The arguments of the function. A procedure's are keyword-only, and one with a default can be left out (`...` is
        what the caller passes for DEFAULT, and what the function sees when it is left out). A function's are positional,
        since T-SQL does not let a call leave one out: it passes DEFAULT, and the function applies the default."""
        names = [self.params[p.attrs["name"].casefold()] + ("" if positional or not p.children_with("default") else "=...")
                 for p in declared] + list(extra)
        self.draft.taken.update(extra)
        return ", ".join(["ss"] + ([] if positional or not names else ["*"]) + names)

    def apply_defaults(self, declared: Sequence[Node], owner: Node) -> GivenUp | None:
        """For each parameter with a default: if the argument was left out or is DEFAULT (`...`), it takes the default, which
        is the value the source converts it to, as T-SQL does. Where one cannot be generated the function is manual work (its
        item replaces the whole function), and the first such item is returned."""
        failed: GivenUp | None = None
        for p in declared:
            default = p.children_with("default")
            if not default:
                continue
            python = self.params[p.attrs["name"].casefold()]
            code = self.draft.attempt(lambda: self.value(default[0]), replaces=owner)
            if isinstance(code, GivenUp):
                failed = failed or code
                continue
            self.put(f"if {python} is ...:", [_shallow(p)])
            self.put(f"    {python} = {code}", [p])
        return failed

    @property
    def pad(self) -> str:
        return "    " * self.depth

    def put(self, code: str, nodes: Sequence[Node] = ()) -> None:
        """One line of code at the indentation of the block being generated."""
        self.draft.emit(self.pad + code, nodes)

    def open_function(self, name: str, signature: str, annotation: str, docstring: str, declared: Sequence[Node],
                      *, reads_tables: bool, owner: Node | None = None) -> None:
        """The def line holds the function's own node, where it has one, and its parameters."""
        emit = self.draft.emit
        self.functions.append(name)
        self.signature_text = self.signature_text or signature
        emit(f"def {name}({signature}) -> {annotation}:", ([_shallow(owner)] if owner else []) + list(declared))
        emit(f'    """{docstring} `ss` is the session state."""')
        if reads_tables:
            emit(f"    {SESSION_SPARK}")
            emit(f"    {ANSI_PIN}")
        else:
            emit(f"    ss.{ANSI_PIN}")

    # ------------------------------------------------------------------ views and table functions

    @BODIES("view_body")
    def view_body(self, name: str, body: Node) -> None:
        self.function_returning_dataframe(name, body, "view")

    @BODIES("table_function_body")
    def table_function_body(self, name: str, body: Node) -> None:
        """Inline and multi-statement table functions share a body kind: the artefact tells them apart."""
        if self.artefact.artefact_type == "inline_function":
            self.function_returning_dataframe(name, body, "table function")
        else:
            self.stub(name, body, "DataFrame", "multi-statement table function", positional=True)

    @BODIES("procedure_body")
    def procedure_body(self, name: str, body: Node) -> None:
        if body.attrs.get("configures_server"):
            self.configuration_procedure(name, body)
            return
        self.procedural(name, body, "procedure", "object", "procedure", positional=False)

    @BODIES("trigger_body")
    def trigger_body(self, name: str, body: Node) -> None:
        self.procedural(name, body, "trigger", "None", "trigger", positional=True, extra=["inserted", "deleted"])

    def function_returning_dataframe(self, name: str, body: Node, noun: str) -> None:
        a, emit = self.artefact, self.draft.emit
        declared = self.declare_parameters(body)
        self.open_function(name, self.signature(declared, positional=True), "DataFrame",
                           f"The {noun} {prose(a.identity)}.", declared, reads_tables=True, owner=body)
        self.draft.comments(body, "    ")
        query = body.child("query")
        self.result, self.columns = "dataframe", self.result_columns(query)
        defaults = self.apply_defaults(declared, body)
        if defaults:
            self.fail_function(defaults, body, body)
            return
        result = self.draft.attempt(lambda: self.plan(query), replaces=query)
        if isinstance(result, GivenUp):
            self.fail_function(result, query, body)
        else:
            emit(f"    return {result}", [body])

    def fail_function(self, given_up: GivenUp, source: Node, body: Node) -> None:
        """What stands in the file for a function body given up: it raises on the call, not on evaluation, since an
        empty result would hide the failure."""
        self.draft.emit(f"    # source {source.span}")
        self.draft.fail_when_called(given_up.item.reason, [body])

    def result_columns(self, query: Node) -> list[dict] | None:
        """The columns the query returns, from its select list, or the one output of a `to_json`; None where the query
        has neither, which the report says."""
        node = query
        while node.kind not in ("project", "aggregate", "to_json"):
            inputs = node.children_with("input") or node.children_with("left")
            if not inputs:
                self.draft.assumptions.append(f"{self.artefact.identity}: its result is not a plain select list, so the "
                                        "manifest does not list its columns")
                return None
            node = inputs[0]
        out = []
        for output in [node] if node.kind == "to_json" else node.children_with("output"):     # to_json's one column
            found = spark_types.mapping(output.type) if output.type is not None else None
            if found is None:
                self.draft.assumptions.append(f"{self.artefact.identity}: the column {output.attrs.get('output_name')} has "
                                        f"the type {output.type}, which has no Spark type: the manifest lists it "
                                        "without one")
            if found is not None and found.companion_column:
                self.requirement(f"column {output.attrs.get('output_name')}", found)
            out.append({"name": output.attrs.get("output_name"),
                        "type": output.type.to_json() if output.type is not None else None,
                        "spark_type": found.ddl if found else None})
        return out

    # ------------------------------------------------------------------ scalar functions

    @BODIES("scalar_function_body")
    def scalar_function(self, name: str, body: Node) -> None:
        a = self.artefact
        statements = body.children_with("statement")
        simple = len(statements) == 1 and statements[0].kind == "return" and statements[0].children_with("argument")
        if not simple:
            self.stub(name, body, "Column", "scalar function", positional=True)
            return
        declared = self.declare_parameters(body)
        self.open_function(name, self.signature(declared, positional=True), "Column",
                           f"The scalar function {prose(a.identity)}, a column expression.", declared, reads_tables=False,
                           owner=body)
        self.draft.comments(body, "    ")
        self.result = "column"
        defaults = self.apply_defaults(declared, body)
        if defaults:
            self.fail_function(defaults, body, body)
            return
        STATEMENTS.of(statements[0])(self, statements[0], body)

    @STATEMENTS("return")
    def return_statement(self, ret: Node, body: Node) -> None:
        if body.kind != "scalar_function_body":
            self.return_from_routine(ret, body)
            return
        code = self.draft.attempt(lambda: self.expr(ret.child("argument"), {}), replaces=ret)
        if isinstance(code, GivenUp):
            self.fail_function(code, ret, body)
        else:
            self.draft.emit(f"    # source {ret.span}")
            self.draft.emit(f"    return {code}", [ret])

    # ------------------------------------------------------------------ procedural artefacts (issue #50)

    def procedural(self, name: str, container: Node, role: str, annotation: str, noun: str, *, positional: bool,
                   extra: Sequence[str] = (), docstring: str | None = None, link: Sequence[Node] = ()) -> None:
        """A procedure, a batch or a trigger: every statement generated, or the function raises when called and each
        statement not generated is a manual item. `role` is `procedure`, `batch` or `trigger`.

        Nothing of a function that has a manual item runs, and its file holds none of its code: the statements are
        generated one by one so that each one that cannot be is reported with its own reason, and if any was not, the
        code is taken out again and the signature and the reasons stay."""
        declared = self.declare_parameters(container)
        self.open_function(name, self.signature(declared, positional=positional, extra=extra), annotation,
                           docstring or f"The {noun} {prose(self.artefact.identity)}.", declared, reads_tables=True,
                           owner=container)
        for node in link:
            line = len(self.draft.lines)
            self.draft.links[line] = sorted({*self.draft.links.get(line, []), node.id}, key=lambda i: int(i[1:]))
        self.draft.comments(container, "    ")
        saved = self.draft.checkpoint()
        before = len(self.draft.manual)
        self.depth, self.collects = 1, role != "trigger"
        self.role, self.in_try, self.in_catch = role, 0, 0
        self.result_sets = python_name("result_sets", self.draft.taken)
        self.guards_needed = (any(n.kind == "last_statement_error" for n in container.walk())
                              and any(can_fail(n) for n in outside_try_bodies(container)))
        self.result = "procedure" if self.collects else "none"
        self.account_for_parameters(declared)
        self.apply_defaults(declared, container)
        self.hold_strings(declared)
        self.hoist_variables(container)
        if self.collects:
            self.put(f"{self.result_sets} = []", [_shallow(container)])
        if role == "procedure":
            self.put(f"with ss.scope({routine_scope_name(self.artefact.identity)!r}, procedure_call=True):",
                     [_shallow(container)])
            self.depth += 1
        elif role == "batch":
            if not self.first_batch:
                self.put("ss.statement_line = None", [_shallow(container)])  # no line of this batch is known: none of the last
            if self.wrap_batches:
                self.put("with ss.batch():", [_shallow(container)])
                self.depth += 1
        statements = container.children_with("statement")
        for statement in statements:
            self.statement(statement, container)
        self.after_abort_on(statements)
        if self.collects and not (statements and statements[-1].kind == "return"):
            self.put(f"return ss.result(0, {self.outputs(declared)}, {self.result_sets}{self.implicit(role)})",
                     [_shallow(container)])
        self.depth = 1
        added = self.draft.manual[before:]
        if added:
            self.discard(saved, added, name, noun, container)

    def after_abort_on(self, statements: list[Node]) -> None:
        """An error in a statement that follows an unconditional `SET XACT_ABORT ON` of its own routine ends the batch, as in the
        source: no 7.2 caveat. Only a direct statement of the routine counts, `ON` or `OFF`; an `OFF` nested in a branch or a loop
        may or may not have run, so from the statement that holds it on the setting is not known and 7.2 stays."""
        on = False
        for statement in statements:
            if statement.kind == "set_abort_on_error":
                on = bool(statement.attrs["value"])
            elif on:
                if any(n.kind == "set_abort_on_error" and not n.attrs["value"] for n in statement.walk()):
                    on = False
                    continue
                for n in statement.walk():
                    if self.draft.caveats.get(n.id) == STOPS_AT_ERROR:
                        del self.draft.caveats[n.id]

    @staticmethod
    def implicit(role: str) -> str:
        """A procedure that ends without `RETURN <expression>` returns what the errors of its own statements make it."""
        return ", implicit=True" if role == "procedure" else ""

    def hold_strings(self, declared: Sequence[Node]) -> None:
        """A string parameter holds what the source's type would hold, from the function's entry on: cut and padded to its
        declared length, and for varchar and char converted to the code page of its collation."""
        for p in declared:
            if p.type is None or p.type.name != "string":
                continue
            length, unit = p.type.length(), p.type.str_param("unit")
            length = None if length == "unlimited" else int(length)
            collation = str(p.type.param("collation") or "")
            page = code_pages.code_page(collation) if unit == "bytes" else None
            if unit == "bytes" and page not in code_pages.SUPPORTED:
                self.draft.manual_item_at(p, f"a varchar or char under the collation {collation} holds code page {page}, which "
                                             "the support library does not convert to yet", (untranslatable.COLLATION_MATRIX,))
                continue
            utf8 = page == code_pages.UTF8
            if length is None and (unit == "utf16_units" or utf8):
                continue        # nothing to cut, and every character can be held
            if utf8:
                self.draft.manual_item_at(p, f"under the UTF-8 collation {collation} a varchar or char holds a number of "
                                             "bytes of UTF-8, which the support library does not cut to yet", ("#89",))
                continue
            python = self.params[p.attrs["name"].casefold()]
            fixed = ", fixed=True" if p.type.flag("fixed") else ""
            held = f", code_page={page}" if unit == "bytes" else ""
            self.put(f"{python} = ss.twin.to_string({python}, length={length}, unit={unit!r}{fixed}{held})", [_shallow(p)])

    def hoist_variables(self, container: Node) -> None:
        """A variable is declared for the whole batch, and is NULL until something assigns it: a declaration run again in a
        loop does not reset it, and one in a branch not taken leaves it NULL for the code after. So every variable of the
        function starts as `None` at the top, and a declaration only assigns its initial value."""
        for node in container.walk():
            if node.kind != "declare_variable":
                continue
            name = node.attrs["name"]
            python = python_name(name.lstrip("@"), self.draft.taken)
            self.params[name.casefold()] = python
            self.variables.append(python)
            self.put(f"{python} = None", [_shallow(node)])

    def account_for_parameters(self, declared: Sequence[Node]) -> None:
        """A parameter of an unsupported type, or one on a scope that may be stale, is manual work in its own right."""
        for p in declared:
            causes = [f for f in self.detected.get(p.id, []) if f.kind in SPECIAL_CAUSES]
            if causes:
                self.draft.manual_item_at(p, "; ".join(f.reason for f in causes),
                                          sorted({w for f in causes for w in f.waits_for}))

    def discard(self, saved: dict, added: list[ManualItem], name: str, noun: str, container: Node) -> None:
        """The function has manual work, so none of its code is in the file: it is as it was before the first statement,
        and says which statements are manual and why, and raises when called."""
        self.draft.restore(saved)
        self.discarded.append(container)
        self.draft.manual += added
        reasons: dict[str, list[ManualItem]] = {}
        for item in added:
            reasons.setdefault(item.replaces, []).append(item)
        for node in container.walk():                       # the comments of every statement stay, the reasons beside theirs
            if node is not container:
                self.draft.comments(node, "    ")
            for item in reasons.get(node.id, []):
                self.draft.emit(f"    # {item.reason}")
        self.draft.fail_when_called(self.stub_message(name, noun, len(added)), [container])

    def outputs(self, declared: Sequence[Node]) -> str:
        """The output parameters as the result object holds them: by Python name, with the value each ended with."""
        names = [self.params[p.attrs["name"].casefold()] for p in declared if p.attrs["direction"] == "output"]
        return "{" + ", ".join(f"{n!r}: {n}" for n in names) + "}"

    def statement(self, node: Node, container: Node) -> None:
        """One statement of the function: generated, or given up as a manual item with its code left out."""
        self.draft.attempt(lambda: self.generate_statement(node, container), replaces=node)

    def generate_statement(self, node: Node, container: Node) -> None:
        self.refuse_detected(node)
        handler = STATEMENTS.by_kind.get(node.kind)
        if handler is None:
            raise Unsupported(node, untranslatable.procedural_reason(node.kind),
                              untranslatable.waits_for_kind(node.kind, self.handled))
        self.draft.comments(node, self.pad)
        self.scopes.append(node.attrs.get("scope", {}).get("variables", []))
        self.writing = node.kind in ("insert_rows", "update_rows", "delete_rows")
        if node.kind != "while":                            # a loop sets it before each evaluation of its condition
            self.set_line(node)
        try:
            handler(self, node, container)
        finally:
            self.scopes.pop()

    def set_line(self, s: Node) -> None:
        """`ERROR_LINE()` is the line the failing statement starts on: said before each statement that can fail, in every
        procedure and trigger, and in a batch only inside a TRY body of the first batch of a script (the lines of a later batch
        start after a `GO`, which generation does not know)."""
        if self.role == "batch" and not (self.first_batch and self.in_try):
            return
        if any(can_fail(n) for n in own_nodes(s)):
            self.put(f"ss.statement_line = {s.position.start_line}", [_shallow(s)])

    def block(self, statements: list[Node], container: Node, owner: Node) -> None:
        """The statements of a branch or a loop body, one level in."""
        self.depth += 1
        try:
            mark = len(self.draft.lines)
            for statement in statements:
                self.statement(statement, container)
            if len(self.draft.lines) == mark:
                self.put("pass", [_shallow(owner)])
        finally:
            self.depth -= 1

    def done(self, node: Node, rows: str | None = None) -> None:
        """What the statement leaves in `@@ROWCOUNT` and `@@ERROR` once it has succeeded, as the source says it does. `rows`
        is the code of the count, for a statement that leaves the number of rows it read or changed."""
        if self.effects is None:
            raise ValueError("what each statement leaves in @@ROWCOUNT and @@ERROR was not given to generation")
        effect = self.effects(node)
        counts = {"keeps": None, "one": "1", "zero": "0", "rows": rows, "callee": None}.get(effect.rows, ...)
        if counts is ... or (effect.rows == "rows" and rows is None) or effect.error not in ("keeps", "reset"):
            raise ValueError(f"{node.id}: what a {node.kind} leaves in @@ROWCOUNT and @@ERROR is not known to generation")
        if counts is None and effect.error == "keeps":
            return
        self.put(f"ss.statement_done({counts}{'' if effect.error == 'reset' else ', reset_error=False'})",
                 [_shallow(node)])

    def done_by_wrapper(self, node: Node) -> None:
        """A write wrapper leaves the number of rows it changed in `@@ROWCOUNT` and zero in `@@ERROR` itself. That is what the
        source must say the statement leaves, and generation refuses to run on if it does not."""
        if self.effects is None:
            raise ValueError("what each statement leaves in @@ROWCOUNT and @@ERROR was not given to generation")
        effect = self.effects(node)
        if (effect.rows, effect.error) != ("rows", "reset"):
            raise ValueError(f"{node.id}: a {node.kind} leaves {effect.rows} in @@ROWCOUNT and {effect.error} in @@ERROR, "
                             "which is not what a write wrapper leaves")

    # ---- the statements

    @STATEMENTS("declare_variable")
    def declare_variable(self, s: Node, container: Node) -> None:
        initial = s.children_with("initial")
        if initial:
            self.put(f"{self.params[s.attrs['name'].casefold()]} = {self.value(initial[0])}", [s])
        self.done(s)

    @STATEMENTS("assign")
    def assign(self, s: Node, container: Node) -> None:
        python = self.params.get(s.attrs["variable"].casefold())
        if python is None:
            raise Unsupported(s, f"{s.attrs['variable']} is not a parameter or a variable declared before this point")
        self.put(f"{python} = {self.value(s.child('argument'))}", [s])
        self.done(s)

    @STATEMENTS("if")
    def if_statement(self, s: Node, container: Node) -> None:
        condition = s.child("condition")
        flag = python_name("condition", self.draft.taken)
        self.put(f"{flag} = ss.twin.holds({self.value(condition)})", [_shallow(s), condition])
        self.done(s)
        self.put(f"if {flag}:", [_shallow(s)])
        self.block(s.children_with("then"), container, s)
        if s.children_with("else"):
            self.put("else:", [_shallow(s)])
            self.block(s.children_with("else"), container, s)

    @STATEMENTS("while")
    def while_statement(self, s: Node, container: Node) -> None:
        condition = s.child("condition")
        flag = python_name("condition", self.draft.taken)
        self.put("while True:", [_shallow(s)])
        self.depth += 1
        try:
            self.set_line(s)
            self.put(f"{flag} = ss.twin.holds({self.value(condition)})", [_shallow(s), condition])
            self.done(s)
            self.put(f"if not {flag}:", [_shallow(s)])
            self.put("    break", [_shallow(s)])
        finally:
            self.depth -= 1
        self.block(s.children_with("body"), container, s)

    @STATEMENTS("set_session_option")
    def set_session_option(self, s: Node, container: Node) -> None:
        option = s.attrs["option"]
        if option == "IDENTITY_INSERT":
            raise Unsupported(s, f"SET IDENTITY_INSERT {s.attrs['table']} lets a write give the identity column a value of its "
                                 "own, which the write wrappers allow only while the option is on, and generation does not "
                                 "hold the option yet", (untranslatable.JOINED_WRITES,))
        if option != "NOCOUNT":
            raise ValueError(f"{s.id}: lowering emitted SET {option}, which this generator has no handling for")
        note = (f"{self.artefact.identity}: SET NOCOUNT only records the option in session state: generated code sends no "
                "row counts to a client, so there is nothing for it to suppress")
        self.draft.assume(note)
        self.put(f"ss.set_option({option!r}, {bool(s.attrs['value'])})", [s])
        self.done(s)

    @STATEMENTS("break")
    def break_statement(self, s: Node, container: Node) -> None:
        self.put("break", [s])
        self.done(s)

    @STATEMENTS("continue")
    def continue_statement(self, s: Node, container: Node) -> None:
        self.put("continue", [s])

    def return_from_routine(self, ret: Node, container: Node) -> None:
        argument = ret.children_with("argument")
        if not self.collects:
            if argument:
                raise Unsupported(ret, "a trigger returns no value")
            self.done(ret)
            self.put("return", [ret])
            return
        code = "0"
        implicit = "" if argument else self.implicit(self.role)
        if argument:
            code = python_name("return_code", self.draft.taken)
            self.put(f"{code} = {self.value(argument[0])}", [ret])
        self.done(ret)
        self.put(f"return ss.result({code}, {self.outputs(container.children_with('parameter'))}, {self.result_sets}"
                 f"{implicit})", [ret])

    @STATEMENTS("emit_result_set")
    def emit_result_set(self, s: Node, container: Node) -> None:
        if not self.collects:
            raise Unsupported(s, "a trigger that returns a result set is not generated: the result would go nowhere")
        mark = len(self.draft.lines)
        frame = self.plan(s.child("query"))
        self.draft.indent_since(mark, "    " * (self.depth - 1))
        self.draft.caveats[s.id] = STOPS_AT_ERROR
        count = f"{frame}.count()"
        if self.changed_later(s):                       # held as it is now; otherwise it stays lazy and writes nothing
            frame, count = f"ss.result_set({frame})", f"{self.result_sets}[-1].count()"
        self.put(f"{self.result_sets}.append({frame})", [s])
        self.done(s, count)

    def changed_later(self, s: Node) -> bool:
        """Whether a statement that runs after `s` can change rows: one later in the text, or any in a loop around it."""
        nodes = list(self.artefact.body.walk())
        later = nodes[next(i for i, n in enumerate(nodes) if n.id == s.id) + 1:]
        for loop in nodes:
            if loop.kind == "while" and any(n.id == s.id for n in loop.walk()):
                later += list(loop.walk())
        return any(n.kind in CHANGES_ROWS for n in later)

    @STATEMENTS(*TRANSACTION_CALLS)
    def transaction_statement(self, s: Node, container: Node) -> None:
        if not self.collects:
            raise Unsupported(s, "a transaction statement in a trigger acts on the transaction of the write that fires the "
                                 "trigger, and triggers are not fired by the write wrappers yet", (untranslatable.TRIGGERS,))
        call, attribute, difference = TRANSACTION_CALLS[s.kind]
        name = s.attrs[attribute] if attribute else None
        if difference:
            self.draft.caveats[s.id] = difference
        self.put(f"ss.{call}({'' if name is None else repr(name)})", [s])
        self.done(s)

    @STATEMENTS("try_catch")
    def try_catch(self, s: Node, container: Node) -> None:
        body, handler = s.children_with("body"), s.children_with("handler")
        held = s.attrs.get("scope", {}).get("transaction", {})
        inside = [n for b in body for n in b.walk()]
        nodes = list(container.walk())
        earlier = nodes[:next(i for i, n in enumerate(nodes) if n.id == s.id)]
        abort_on = (any(n.kind == "set_abort_on_error" and n.attrs["value"] for n in earlier)
                    and (held.get("max") is None or held["max"] > 0))
        open_transaction = held.get("begun") or held.get("min", 0) > 0 or any(n.kind == "begin_transaction" for n in inside) or abort_on
        handled = [n for h in handler for n in h.walk()]
        acts = any(n.kind in (*WRITES, "call_procedure") for n in inside)
        # with XACT_ABORT ON an error of the body dooms the transaction, and what the handler then writes or commits meets it
        acts_after = abort_on and any(n.kind in (*WRITES, "call_procedure", "commit_transaction") for n in handled)
        caught = python_name("caught", self.draft.taken)
        self.put(f"with ss.try_catch() as {caught}:", [_shallow(s)])
        self.in_try += 1
        try:
            self.block(body, container, s)
        finally:
            self.in_try -= 1
        for n in inside:                                    # an error of the body goes to the CATCH, which is exact
            if self.draft.caveats.get(n.id) == STOPS_AT_ERROR:
                del self.draft.caveats[n.id]
        self.put(f"if {caught}.error is not None:", [_shallow(s)])
        self.put(f"    with ss.handling({caught}.error):", [_shallow(s)])
        self.depth += 1
        self.put("    ss.statement_done(0, reset_error=False)", [_shallow(s)])
        self.in_catch += 1
        try:
            self.block(handler, container, s)
        finally:
            self.in_catch -= 1
            self.depth -= 1
        if open_transaction and not (acts or acts_after) and any(
                n.kind in (*WRITES, "call_procedure", "commit_transaction") for n in handled):
            self.draft.assume(f"{self.artefact.identity}: a handler writes, commits or calls a procedure while a transaction may "
                              "be open, and runs as if the error of its TRY had not doomed the transaction; an error that ends the "
                              "batch (a failed conversion) dooms it in SQL Server even with XACT_ABORT off, and the handler's "
                              "statement then fails there")
        if open_transaction and (acts or acts_after):
            # recorded, not raised, after the body and the handler: a statement given up inside them keeps its own item (ADR 0026)
            self.draft.manual_item_at(s, "SQL Server dooms a transaction that an error caught by a TRY has hit, so that it can "
                                         "only be rolled back, and the support library does not model a doomed transaction; "
                                         "this TRY or its handler writes, commits or calls a procedure while a transaction may "
                                         "be open", (untranslatable.DOOMED_TRANSACTIONS,))
        self.done(s)

    @STATEMENTS("rethrow")
    def rethrow(self, s: Node, container: Node) -> None:
        if not self.in_catch:
            raise Unsupported(s, "THROW without arguments outside a CATCH block: SQL Server refuses to create a routine that "
                                 "has one")
        self.put("ss.rethrow()", [s])

    @STATEMENTS("set_abort_on_error")
    def set_abort_on_error(self, s: Node, container: Node) -> None:
        self.put(f"ss.set_xact_abort({bool(s.attrs['value'])})", [s])
        self.done(s)

    @STATEMENTS("set_isolation_level")
    def set_isolation_level(self, s: Node, container: Node) -> None:
        level = s.attrs["level"]
        if level != "READ UNCOMMITTED":            # the one level that asks for nothing the target does not do
            self.draft.caveats[s.id] = ISOLATION
        self.put(f"ss.set_isolation_level({level!r})", [s])
        self.done(s)

    # ------------------------------------------------------------------ writes and calls (issue #118)

    def written_table(self, s: Node) -> str:
        """The table a write names, as the project calls it, and the note that its session must describe it: the write wrappers
        enforce what the session's catalog says of a table, and refuse a table it does not describe."""
        target = s.attrs["target"]
        self.draft.assume(f"{self.artefact.identity}: it writes {target} through session state's write wrappers, which enforce "
                          "the keys, constraints, identity values and triggers of a table as the session describes it: the "
                          "session must be given the description of that table")
        return self.recorded_names.table(target)

    def refuse_write(self, s: Node) -> None:
        """What a write cannot be generated from: a target that is not a table, and anything below it that is manual work
        (an OUTPUT clause, a TOP, a common table expression, a construct of its own). The reasons are the first found."""
        kind = s.attrs["target_kind"]
        if kind in ("temp_table", "row_set"):
            raise Unsupported(s, f"a write to {'a temp table' if kind == 'temp_table' else 'a table variable'} needs temp tables "
                                 "and table variables, which are not generated yet", (untranslatable.TEMP_TABLES_AND_GUARDS,))
        if kind != "table":
            raise Unsupported(s, f"a write to a {kind.replace('_', ' ')} is not generated yet", (untranslatable.WRITE_FORMS,))
        for node in s.walk():
            self.refuse_detected(node)

    def one_table_write(self, s: Node) -> tuple[str, Node | None]:
        """What an UPDATE or DELETE of the one table it changes needs: the table as the project calls it, and the condition on its
        rows. The wrappers take a condition on the table alone, so rows from a join or from any other plan are manual work."""
        self.refuse_write(s)
        plan, condition = s.child("input"), None
        if plan.kind == "filter":
            plan, condition = plan.child("input"), plan.child("condition")
        if plan.kind != "read_table" or plan.attrs.get("table") != s.attrs["target"]:
            raise Unsupported(s, f"an {s.kind.split('_')[0].upper()} over the rows of a join or of a query, not of the one table "
                                 "it changes, is not generated yet", (untranslatable.JOINED_WRITES,))
        self.draft.caveats[s.id] = STOPS_AT_ERROR
        return self.written_table(s), condition

    @STATEMENTS("insert_rows")
    def insert_rows(self, s: Node, container: Node) -> None:
        self.refuse_write(s)
        source = s.child("source")
        if source.kind == "call_procedure":
            raise Unsupported(s, "INSERT ... EXEC takes the rows a procedure returns as the rows to insert, which is not "
                                 "generated yet", (untranslatable.WRITE_FORMS,))
        table, columns = self.written_table(s), s.attrs["columns"]
        self.draft.caveats[s.id] = STOPS_AT_ERROR
        if source.kind == "read_values":
            self.insert_values(s, source, table, columns)
        else:
            mark = len(self.draft.lines)
            frame = self.plan(source)
            self.draft.indent_since(mark, "    " * (self.depth - 1))
            self.put(f'ss.insert("{table}", {frame}.toDF({", ".join(repr(c) for c in columns)}))', [s])
        self.done_by_wrapper(s)

    def insert_values(self, s: Node, source: Node, table: str, columns: list[str]) -> None:
        """`INSERT ... VALUES`: one dictionary for each row, by column name, each value a Python value (`None` is NULL)."""
        cells = source.children_with("value")
        self.put(f'ss.insert_values("{table}", [', [_shallow(s), _shallow(source)])
        for row in range(source.attrs["rows"]):
            mine = cells[row * len(columns):(row + 1) * len(columns)]
            code = ", ".join(f"{column!r}: {self.value(cell)}" for column, cell in zip(columns, mine))
            self.put(f"    {{{code}}},", [_shallow(s), *mine])
        self.put("])", [_shallow(s)])

    @STATEMENTS("update_rows")
    def update_rows(self, s: Node, container: Node) -> None:
        table, condition = self.one_table_write(s)
        with self.unqualified(s.attrs["target_alias"]):
            assignments = ", ".join(f"{column!r}: {self.expr(value, {})}"
                                    for column, value in zip(s.attrs["columns"], s.children_with("value")))
            where = f", where={self.expr(condition, {})}" if condition is not None else ""
        self.put(f'ss.update("{table}", set={{{assignments}}}{where})', [s])
        self.done_by_wrapper(s)

    @STATEMENTS("delete_rows")
    def delete_rows(self, s: Node, container: Node) -> None:
        table, condition = self.one_table_write(s)
        with self.unqualified(s.attrs["target_alias"]):
            where = f", where={self.expr(condition, {})}" if condition is not None else ""
        self.put(f'ss.delete("{table}"{where})', [s])
        self.done_by_wrapper(s)

    @contextlib.contextmanager
    def unqualified(self, alias: str) -> Iterator[None]:
        """Columns of the row source called `alias` are written without it: the write wrappers read the table they change and
        take their conditions and values over its own columns."""
        saved, self.write_alias = self.write_alias, alias
        try:
            yield
        finally:
            self.write_alias = saved

    @PLAN_STEPS("read_values")
    def read_values(self, node: Node) -> str:
        """A list of rows is generated as the rows of an INSERT, by that statement's own handler; as a row source of a query it
        waits for the set-like row sources."""
        raise Unsupported(node, "read_values has no PySpark generation yet as a row source of a query",
                          (untranslatable.UNION_AND_VALUES,))

    def callee_parameters(self, function: str, declared: Sequence[dict]) -> dict[str, str]:
        """The Python name each parameter of the callee has in its own file: the names are given in order, and one taken (by a
        Python keyword, by the function, by `ss`, or by another parameter) is changed, as `declare_parameter` does it."""
        taken = set(Draft().taken) | {function}
        return {d["name"].casefold(): python_name(d["name"].lstrip("@"), taken) for d in declared}

    def refuse_ring(self, node: Node, callee: str) -> None:
        """A call to an artefact that calls this one again, directly or through others, would make two files import each other,
        which Python refuses at run time: it is manual work until a callee is imported where it is called. An artefact
        that calls itself is such a ring of one."""
        if callee == self.artefact.identity:
            raise Unsupported(node, f"{callee} calls itself, which is not generated yet", (untranslatable.CALL_RINGS,))
        if callee in self.dependencies.closing:
            raise Unsupported(node, f"{callee} calls this one again, directly or through others, and files that call each other "
                                    "would import each other, which is not generated yet", (untranslatable.CALL_RINGS,))

    @STATEMENTS("call_procedure")
    def call_procedure(self, s: Node, container: Node) -> None:
        callee = s.attrs["procedure"]
        if not self.collects:
            raise Unsupported(s, "a call in a trigger may give result sets, which would go nowhere", (untranslatable.TRIGGERS,))
        self.refuse_ring(s, callee)
        if callee not in self.dependencies.generated or self.dependencies.kinds.get(callee) != "procedure":
            raise Unsupported(s, f"{callee} is a procedure that is not generated in this project, so there is nothing to call")
        _, function = self.recorded_names.module(callee, "procedure")
        declared = s.attrs["declared_parameters"]
        names = self.callee_parameters(function, declared)
        passed = {a.attrs["parameter"].casefold(): a for a in s.children_with("argument")}
        defaulted = {name.casefold() for name in s.attrs["defaulted"]}
        arguments: list[str] = []
        received: list[tuple[str, str, Node, list[str]]] = []      # output parameter, its variable, the argument, collations
        for d in declared:
            key, argument = d["name"].casefold(), passed.get(d["name"].casefold())
            if d["table"]:
                raise Unsupported(s, f"{callee} takes a table-valued parameter, {d['name']}, which is not generated yet",
                                  (untranslatable.VALUE_TYPES,))
            if argument is None:
                if not d["has_default"]:
                    raise Unsupported(s, f"{callee} is called without {d['name']}, which has no default, so the call is not "
                                         "generated")
                if key in defaulted:
                    arguments.append(f"{names[key]}=...")        # DEFAULT: the callee applies its default
                continue
            code = self.value(argument)
            if argument.attrs["output"]:
                if d["direction"] != "output":
                    raise Unsupported(argument, f"{d['name']} is passed with OUTPUT but {callee} does not declare it OUTPUT, "
                                                "so the call is not generated")
                # another collation is converted to, not another type
                uncollated = [{k: v for k, v in t.items() if k not in ("collation", "origin")}
                              for t in (argument.value_type.to_json(), d["type"])]
                if uncollated[0] != uncollated[1]:
                    raise Unsupported(argument, f"the output parameter {d['name']} is received by a variable of another type "
                                                f"({argument.type}), a conversion that is not generated yet",
                                      (untranslatable.VALUE_TYPES,))
                held, own = d["type"].get("collation"), argument.value_type.param("collation")
                chain = [held, own] if d["type"].get("unit") == "bytes" and held != own else []
                received.append((names[key], self.params[argument.attrs["name"].casefold()], argument, chain))
            arguments.append(f"{names[key]}={code}")
        result = python_name("call_result", self.draft.taken)
        local = self.callee(callee, "procedure")
        self.put(f"with ss.scope({routine_scope_name(callee)!r}, procedure_call=True):", [_shallow(s)])
        self.put(f"    {result} = {local}({', '.join(['ss', *arguments])})", [s])
        if s.attrs.get("return_variable"):
            self.put(f"{self.params[s.attrs['return_variable'].casefold()]} = {result}.return_code", [_shallow(s)])
        for output, variable, argument, chain in received:
            value = f"{result}.outputs[{output!r}]"
            if chain:        # the callee's value, converted to the collation of the variable that receives it
                value = self.recollated(argument, value, column=False, chain=chain)
            self.put(f"{variable} = {value}", [_shallow(s)])
        sets = f"{result}.result_sets"
        if self.changed_later(s):                       # the callee left them lazy where it writes nothing after them
            sets = f"map(ss.result_set, {sets})"
        self.put(f"{self.result_sets}.extend({sets})", [_shallow(s)])
        self.done(s)

    # ------------------------------------------------------------------ values of procedural code

    def value(self, node: Node) -> str:
        """The code of one expression as a Python value (`None` is NULL), recorded so that layer 1 can check it alone."""
        self.refuse_detected(node)
        handler = VALUES.by_kind.get(node.kind)
        if handler is None:
            raise Unsupported(node, f"{node.kind} is not generated in procedural code yet",
                              untranslatable.waits_for_kind(node.kind, self.handled))
        code = handler(self, node)
        if node.kind != "literal":       # a literal is converted where it is written
            code = self.recollated(node, code, column=False)
        self.draft.pending.append((node.id, code))
        self.note_readable(node)
        return code

    def note_readable(self, node: Node) -> None:
        """What the code of this expression may read: the source variables in scope before its statement, as the
        representation says (a parameter is an argument of the function, and always readable)."""
        in_scope = self.scopes[-1] if self.scopes else []
        self.readable[node.id] = sorted({self.params[name.casefold()] for name in in_scope if name.casefold() in self.params})

    def values(self, node: Node) -> list[str]:
        """The code of an expression's arguments, the first generated first."""
        return [self.value(x) for x in self.arguments(node)]

    @staticmethod
    def type_waits(t: VType | None) -> tuple[str, ...]:
        """What a type with no Python value in procedural code waits for: the number, date and time helpers for a number or
        a moment, and the ticket that holds the other types for any other."""
        if t is not None and t.name in ("decimal", "money", "float", "date", "local_timestamp", "timestamp_with_offset",
                                        "time_of_day"):
            return (untranslatable.NUMBER_HELPERS,)
        return (untranslatable.VALUE_TYPES,)

    def integer_type(self, node: Node) -> tuple[int, bool]:
        """The width and sign of an integer-typed node, or the refusal to generate anything else in procedural code."""
        t = node.value_type
        if t.name != "integer":
            raise Unsupported(node, f"{node.kind} on {node.type} is not generated in procedural code yet",
                              self.type_waits(t))
        return t.int_param("bits"), t.flag("signed")

    @VALUES("literal")
    def value_literal(self, node: Node) -> str:
        if "secret_setting" in node.attrs:
            settings = node.attrs.get("secret_settings") or [node.attrs["secret_setting"]]
            if len(settings) > 1:
                raise Unsupported(node, f"the literal holds {len(settings)} marked secrets ({', '.join(settings)}): one "
                                        "setting cannot stand for all of them")
            if node.value_type.name != "string":
                raise Unsupported(node, f"a marked secret of type {node.type} is not generated in procedural code yet",
                                  self.type_waits(node.value_type))
            self.draft.settings_used.append(settings[0])
            return self.converted_setting(node, f'ss.setting("{settings[0]}")', column=False)
        if node.value_type.name not in VALUE_TYPES:
            raise Unsupported(node, f"a literal of type {node.type} is not generated in procedural code yet",
                              self.type_waits(node.value_type))
        return repr(self.held_literal(node))

    @VALUES("null")
    def value_null(self, node: Node) -> str:
        return "None"

    @VALUES("variable")
    def value_variable(self, node: Node) -> str:
        python = self.params.get(str(node.attrs["name"]).casefold())
        if python is None:
            raise Unsupported(node, f"{node.attrs['name']} is not a parameter or a variable declared before this point")
        return python

    @VALUES("compare")
    def value_compare(self, node: Node) -> str:
        operator, operands = node.attrs["operator"], self.arguments(node)
        rule = self.twin_rule("comparing strings", node, *operands, ordering=operator not in ("=", "<>"))
        a, b = self.values(node)
        if self.is_guid(operands[0]):
            return f'ss.twin.guid_compare("{operator}", {a}, {b})'
        return f'ss.twin.compare("{operator}", {a}, {b}{rule})'

    def twin_rule(self, what: str, node: Node, *operands: Node, ordering: bool = False) -> str:
        """The keyword arguments that give a twin the node's comparison rule; none for a comparison without one."""
        if not node.attrs.get("rule"):
            return ""
        return ", " + self.collation_arguments(what, node, *operands, ordering=ordering)

    @VALUES("and", "or")
    def value_and_or(self, node: Node) -> str:
        a, b = self.values(node)
        return f"ss.twin.{node.kind}_({a}, {b})"

    @VALUES("not")
    def value_not(self, node: Node) -> str:
        return f"ss.twin.not_({self.values(node)[0]})"

    @VALUES("is_null")
    def value_is_null(self, node: Node) -> str:
        return f"ss.twin.is_null({self.values(node)[0]})"

    @VALUES("add", "subtract", "multiply", "modulo", "integer_divide")
    def value_arithmetic(self, node: Node) -> str:
        if node.type is not None and node.type.name == "money":
            self.refuse_money(node)
        bits, signed = self.integer_type(node)
        a, b = self.values(node)
        self.draft.caveats[node.id] = STOPS_AT_ERROR
        return f"ss.twin.{node.kind}({a}, {b}, bits={bits}, signed={signed})"

    @VALUES("implicit_convert")
    def value_implicit_convert(self, node: Node) -> str:
        [argument] = self.arguments(node)
        source, target = argument.value_type, node.value_type
        if source.name == target.name == "string" and (source.param("unit") != "utf16_units"
                                                        or target.param("unit") == "utf16_units"):
            return self.value(argument)     # the same characters; what a parameter's default cuts is cut at entry
        if argument.value_type.name == "integer" and node.value_type.name == "integer":
            bits, signed = self.integer_type(node)
            self.draft.caveats[node.id] = STOPS_AT_ERROR
            return f"ss.twin.to_integer({self.value(argument)}, bits={bits}, signed={signed})"
        raise Unsupported(node, f"the conversion of {argument.type} to {node.type} is not generated in procedural code yet",
                          self.type_waits(node.value_type if argument.value_type.name == "string" else argument.value_type))

    @VALUES("negate")
    def value_negate(self, node: Node) -> str:
        bits, signed = self.integer_type(node)
        self.draft.caveats[node.id] = STOPS_AT_ERROR
        return f"ss.twin.negate({self.values(node)[0]}, bits={bits}, signed={signed})"

    @VALUES("first_non_null")
    def value_first_non_null(self, node: Node) -> str:
        first, *rest = self.values(node)
        return f"ss.twin.first_non_null({', '.join([first] + [f'lambda: {code}' for code in rest])})"

    @VALUES("between")
    def value_between(self, node: Node) -> str:
        operands = self.arguments(node)
        rule = self.twin_rule("BETWEEN over strings", node, *operands, ordering=True)
        value, low, high = self.values(node)
        if self.is_guid(operands[0]):
            return (f"ss.twin.and_(ss.twin.guid_compare('>=', {value}, {low}), "
                    f"ss.twin.guid_compare('<=', {value}, {high}))")
        return f"ss.twin.between({value}, {low}, {high}{rule})"

    @VALUES("in_list")
    def value_in_list(self, node: Node) -> str:
        operand = self.arguments(node)[0]
        rule = self.twin_rule("IN over strings", node, operand, *node.children_with("item"))
        value = self.value(operand)
        items = [self.value(x) for x in node.children_with("item")]
        if self.is_guid(operand):
            return functools.reduce(lambda a, b: f"ss.twin.or_({a}, {b})",
                                    [f"ss.twin.guid_compare('=', {value}, {item})" for item in items])
        return f"ss.twin.in_list({', '.join([value, *items])}{rule})"

    @VALUES("null_replacement")
    def value_null_replacement(self, node: Node) -> str:
        """`ISNULL(a, b)`: `a`, or `b` where `a` is NULL. Only where `b` already has `a`'s type: a replacement SQL Server would
        convert is left to the conversions."""
        a, b = self.arguments(node)
        if b.value_type != node.value_type or node.value_type.name not in VALUE_TYPES:
            raise Unsupported(node, f"ISNULL with a replacement of type {b.type} for {node.type} is not generated in procedural "
                                    "code yet", self.type_waits(node.value_type))
        return f"ss.twin.first_non_null({self.value(a)}, lambda: {self.value(b)})"

    @VALUES("rows_affected")
    def value_rows_affected(self, node: Node) -> str:
        return "ss.rowcount"

    @VALUES("error_field")
    def value_error_field(self, node: Node) -> str:
        return f"ss.error_{node.attrs['field']}()"

    @VALUES("transaction_depth")
    def value_transaction_depth(self, node: Node) -> str:
        return self.transaction_depth()

    def transaction_depth(self) -> str:
        """`@@TRANCOUNT` as the statement sees it. One that changes rows runs in a level of its own, above the open ones or,
        with none open, above the statement's own transaction (measured on SQL Server). A trigger never reads 0, because the
        write wrapper fires it inside a statement transaction."""
        return "((ss.trancount or 1) + 1)" if self.writing else "ss.trancount"

    @VALUES("last_statement_error")
    def value_last_statement_error(self, node: Node) -> str:
        if self.guards_needed:
            raise Unsupported(node, "a procedure that reads @@ERROR and has a statement that could fail needs each statement "
                                    "in a guarded block, so that the error number is there to read and the procedure goes "
                                    "on: guarded blocks are not generated yet", (untranslatable.TEMP_TABLES_AND_GUARDS,))
        return "ss.at_error"

    @BODIES("batch_script_body")
    def batches(self, module_name: str, body: Node) -> None:
        names = []
        self.wrap_batches = any(n.kind == "set_abort_on_error" for n in body.walk())
        for number, batch in enumerate(body.children_with("batch"), start=1):
            name = python_name(f"batch_{number}", self.draft.taken)
            names.append(name)
            if number > 1:
                self.draft.emit("")
                self.draft.emit("")
            self.params = {}                          # a variable is declared for its own batch only
            BODIES.of(batch)(self, name, batch)
        self.draft.emit("")
        self.draft.emit("")
        self.draft.emit(f"BATCHES = [{', '.join(names)}]")

    @BODIES("batch")
    def batch(self, name: str, batch: Node) -> None:
        """One `GO`-separated batch of a script: a function of session state that gives back its result sets."""
        parent = self.artefact.body
        number = parent.children_with("batch").index(batch) + 1
        self.first_batch = number == 1
        self.procedural(name, batch, "batch", "object", f"batch {number}", positional=True,
                        docstring=f"Batch {number} of the script {prose(self.artefact.identity)}.",
                        link=[parent] if number == 1 else [])

    # ------------------------------------------------------------------ functions that are not one expression: reported, not generated

    def stub(self, name: str, body: Node, annotation: str, noun: str, *, positional: bool,
             extra: Sequence[str] = ()) -> None:
        declared = self.declare_parameters(body)
        self.open_function(name, self.signature(declared, positional=positional, extra=extra), annotation,
                           f"The {noun} {prose(self.artefact.identity)}.", declared, reads_tables=False, owner=body)
        self.report_block(body, body.children_with("statement"), name, noun, [body])

    def configuration_procedure(self, name: str, body: Node) -> None:
        """A procedure that only configures the server: its signature, and one manual item for all of it."""
        [found] = self.detected[body.id]
        declared = self.declare_parameters(body)
        self.open_function(name, self.signature(declared, positional=False), "object",
                           f"The procedure {prose(self.artefact.identity)}.", declared, reads_tables=False, owner=body)
        item = self.draft.manual_item_at(body, found.reason)
        self.draft.comments(body, "    ")
        self.draft.emit(f"    # {item.reason}")
        self.draft.fail_when_called(self.stub_message(name, "procedure", 1), [body])

    def report_block(self, container: Node, statements: list[Node], name: str, noun: str, link: list[Node],
                     roots: Sequence[Node] = ()) -> None:
        """One manual item for each statement (and each batch), and for each node below one that is kept as
        written, dynamic, a schema or permission change, of an unsupported type, or on a scope that may be stale."""
        wanted = {n.id for n in statements} | {n.id for n in roots}
        items = []
        for node in container.walk():
            causes = self.detected.get(node.id, [])
            special = [f for f in causes if f.kind in SPECIAL_CAUSES]
            if node.id not in wanted and not special:
                continue
            if causes:
                reasons, waits_for = [f.reason for f in causes], sorted({w for f in causes for w in f.waits_for})
            else:
                reason, waits_for = self.statement_reason(container, node)
                reasons = [reason]
            items.append((node, self.draft.manual_item_at(node, "; ".join(reasons), waits_for)))
        for node, item in items:
            self.draft.comments(node, "    ")
            self.draft.emit(f"    # {item.reason}")
        self.draft.fail_when_called(self.stub_message(name, noun, len(items)), link)

    @staticmethod
    def statement_reason(container: Node, node: Node) -> tuple[str, tuple[str, ...]]:
        """Why a statement no finding covers is manual work, and what it waits for: a scalar function waits for raising it to one
        expression, and a multi-statement table function for the table variable that is its result."""
        if container.kind == "scalar_function_body":
            return ("this function is more than one expression, so it is not a column expression; raising it to "
                    "one and the Python UDF fallback are not built yet", (UDF_FALLBACK,))
        return untranslatable.procedural_reason(node.kind), (untranslatable.TEMP_TABLES_AND_GUARDS,)

    @staticmethod
    def stub_message(name: str, noun: str, count: int) -> str:
        return (f"{name}: {count} parts of this {noun} are manual work (see the Manual work comments in the file); "
                "it cannot run until they are done")

    # ------------------------------------------------------------------ manual work

    def failing_column(self, item: ManualItem, output: Node) -> str:
        """A column that fails loudly on any row, typed as the output where the type allows, so its shape holds. A
        type with no Spark type leaves the column without a cast, and the report says so: the DataFrame's column
        then has the type of `raise_error`, not the output's. (A cast that Spark's `cast` alone would not keep
        exactly leaves the column bare too; the column fails on every row, and this is not recorded.)"""
        code = f"F.raise_error(F.lit({item.reason!r}))"
        found = spark_types.mapping(output.value_type)
        if found is None:
            self.draft.assumptions.append(
                f"{self.artefact.identity}: the column {output.attrs['output_name']} is generated without a cast: its "
                f"type {output.type} has no Spark type")
            return code
        return code if found.inexact_cast else f'{code}.cast("{found.ddl}")'

    # ------------------------------------------------------------------ plan steps

    def plan(self, node: Node) -> str:
        """Emit the statements for one plan step and return the variable holding it."""
        self.refuse_detected(node)
        for definition in node.children_with("definition"):
            raise Unsupported(definition, untranslatable.reason_for_kind(definition.kind, self.handled) or "not generated",
                              untranslatable.waits_for_kind(definition.kind, self.handled))
        handler = PLAN_STEPS.by_kind.get(node.kind)
        if handler is None:
            raise self.no_handler(node)
        return handler(self, node)

    def no_handler(self, node: Node) -> Unsupported:
        """Refusing a node of a kind this role has no handler for: detection's reason for the kind, or the plain one."""
        return Unsupported(node, untranslatable.reason_for_kind(node.kind, self.handled)
                           or f"{node.kind} has no PySpark generation yet",
                           untranslatable.waits_for_kind(node.kind, self.handled))

    @PLAN_STEPS("join")
    def join(self, node: Node) -> str:
        if node.attrs["kind"] == "cross" or not node.children_with("condition"):
            raise Unsupported(node, "a cross join has no PySpark generation yet")
        left, right = self.plan(node.child("left")), self.plan(node.child("right"))
        condition = self.expr(node.child("condition"), {})
        var = python_name("joined", self.draft.taken)
        self.step(node, f'{var} = {left}.join({right}, {condition}, "{node.attrs["kind"]}")')
        return var

    @PLAN_STEPS("filter")
    def filter_step(self, node: Node) -> str:
        source = self.plan(node.child("input"))
        var = python_name("filtered", self.draft.taken)
        self.step(node, f"{var} = {source}.filter({self.expr(node.child('condition'), {})})")
        return var

    def refuse_detected(self, node: Node) -> None:
        """A node detected before generation as untranslatable is never generated, whatever else is known of it."""
        found = self.detected.get(node.id)
        if found:
            raise Unsupported(node, "; ".join(f.reason for f in found),
                              tuple(sorted({w for f in found for w in f.waits_for})))

    @PLAN_STEPS("read_table")
    def read_table(self, node: Node) -> str:
        if node.attrs.get("named_query"):
            raise Unsupported(node, "reading a named query has no PySpark generation yet")
        if node.attrs.get("temp_table") or node.attrs.get("row_set"):
            raise Unsupported(node, "reading a temp table or a table variable is procedural code, which is not "
                                    "generated yet", (untranslatable.TEMP_TABLES_AND_GUARDS,))
        if node.attrs.get("global_temp_table"):
            raise Unsupported(node, "reading a global temp table is not generated yet", (untranslatable.WRITE_FORMS,))
        table, alias = node.attrs["table"], node.attrs["alias"]
        var = python_name(alias, self.draft.taken)
        kind = self.dependencies.kinds.get(table, "table")
        if kind == "table":
            code = f'spark.read.table("{self.recorded_names.table(table)}").alias("{alias}")'
        elif kind == "view" and table in self.dependencies.generated:
            code = f'{self.callee(table, kind)}(ss).alias("{alias}")'
        elif kind == "view":
            raise Unsupported(node, f"{table} is a view that is not generated in this project, so there is "
                                    "nothing to import or read: a view is not a table in the target")
        else:
            raise Unsupported(node, f"reading {table}, a {kind}, has no PySpark generation yet")
        self.step(node, f"{var} = {code}")
        return var

    def callee(self, identity: str, kind: str) -> str:
        """The Python name of another generated artefact, imported as the module its file is (a dependency is an
        import), under a different name if its own is taken in this file."""
        path, function = self.recorded_names.module(identity, kind)
        module = path.removesuffix(".py").replace("/", ".")
        for local, line in self.draft.imports.items():
            if line.startswith(f"from {module} import "):
                return local
        local = python_name(function, self.draft.taken) if function in self.draft.taken else function
        self.draft.taken.add(local)
        self.draft.imports[local] = (f"from {module} import {function}" if local == function
                               else f"from {module} import {function} as {local}")
        return local

    def step(self, node: Node, code: str) -> None:
        self.draft.comments(node, "    ")
        self.draft.emit(f"    # source {node.span}")
        self.draft.emit(f"    {code}", [node] if node.kind == "read_table" else [_shallow(node)])

    @PLAN_STEPS("project")
    def project(self, node: Node) -> str:
        source = self.plan(node.child("input"))
        var = python_name("projected", self.draft.taken)
        self.draft.comments(node, "    ")
        self.draft.emit(f"    # source {node.span}")
        self.draft.emit(f"    {var} = {source}.select(", [_shallow(node)])
        for output in node.children_with("output"):
            self.output_line(output, lambda o: self.expr(o, {}))
        self.draft.emit("    )", [_shallow(node)])
        return var

    @PLAN_STEPS("aggregate")
    def aggregate(self, node: Node) -> str:
        if node.children_with("having"):
            raise Unsupported(node, "HAVING has no PySpark generation yet")
        source = self.plan(node.child("input"))
        keys = node.children_with("key")
        outputs = node.children_with("output")
        key_alias: dict[tuple[str, str], str] = {}
        used: set[str] = {o.attrs["output_name"] for o in outputs}
        normalised: dict[str, tuple[str, str]] = {}    # key node id -> the call around its column that gives what to group on
        for key in keys:
            if key.kind != "column":
                raise Unsupported(key, "grouping by an expression is not generated yet")
            if key.attrs.get("rule"):
                arguments = self.collation_arguments("grouping by strings", key, key)
                normalised[key.id] = ("ss.columns.key(", f", {arguments})")
            elif self.is_guid(key):
                normalised[key.id] = ("ss.columns.guid_sort_key(", ")")
            ref = (key.attrs["relation"], key.attrs["column"])
            exact = [o.attrs["output_name"] for o in outputs if o.kind == "column"
                     and (o.attrs["relation"], o.attrs["column"]) == ref]
            key_alias[ref] = exact[0] if exact else python_name(f"{ref[0]}_{ref[1]}", used)
        var = python_name("grouped", self.draft.taken)
        self.draft.comments(node, "    ")
        self.draft.emit(f"    # source {node.span}")
        self.draft.emit(f"    {var} = {source}.groupBy(", [_shallow(node)])
        spellings = []                                 # grouped on a normalised value: an original spelling is returned
        for number, key in enumerate(keys):
            ref = (key.attrs["relation"], key.attrs["column"])
            code = f'F.col("{ref[0]}.{ref[1]}")'
            held = self.recollated(key, code, column=True)       # grouped as converted, spelled as read
            self.draft.pending.append((key.id, held))
            if key.id in normalised:
                before, after = normalised[key.id]
                self.draft.emit(f'        {before}{held}{after}.alias("__key{number}"),', [key])
                spellings.append((key, f'F.first({code}).alias("{key_alias[ref]}")'))
            else:
                self.draft.emit(f'        {held}.alias("{key_alias[ref]}"),', [key])
        self.draft.emit("    ).agg(", [_shallow(node)])
        for key, spelling in spellings:
            self.draft.emit(f"        {spelling},", [key])
        if spellings:
            self.draft.assume(f"{self.artefact.identity}: values that SQL Server groups as equal come out of GROUP BY as "
                              "one of their spellings; which one is fixed by neither SQL Server nor the generated code")
        in_agg = [o for o in outputs if any(n.kind in AGGREGATE_KINDS for n in o.walk())]
        manual_outputs = set()
        for output in in_agg:
            code = self.draft.attempt(functools.partial(self.expr, output, {}), output=output)
            if isinstance(code, GivenUp):
                manual_outputs.add(output.id)
                continue
            self.draft.comments(output, "        ")
            self.draft.emit(f'        {code}.alias("{output.attrs["output_name"]}"),', [output])
        if len(manual_outputs) == len(in_agg) and not spellings:
            # Spark's agg needs one expression; a count keeps the groups when every one is manual.
            self.draft.emit('        F.count(F.lit(1)).alias("__groups"),', [_shallow(node)])
        self.draft.emit("    )", [_shallow(node)])
        selected = python_name("selected", self.draft.taken)
        self.draft.emit(f"    {selected} = {var}.select(", [_shallow(node)])
        manual_by_node = {m.node: m for m in self.draft.manual}
        for output in outputs:
            name = output.attrs["output_name"]
            if output.id in manual_by_node:
                self.draft.comments(output, "        ")
                self.draft.emit(f'        {self.failing_column(manual_by_node[output.id], output)}.alias("{name}"),', [output])
            elif output.id in {o.id for o in in_agg}:
                self.draft.emit(f'        F.col("{name}"),', [output])
            else:
                self.output_line(output, lambda o: self.expr(o, key_alias))
        self.draft.emit("    )", [_shallow(node)])
        return selected

    @PLAN_STEPS("sort")
    def sort(self, node: Node) -> str:
        """ORDER BY: nulls first ascending and last descending. Rows with equal keys come in no defined order, so the report says
        so. Over an aggregate, a key is a column of the select list (by name or position): a key that is an expression over the
        grouped rows is manual work."""
        source = self.plan(node.child("input"))
        over_aggregate = any(n.kind == "aggregate" for n in node.child("input").walk())
        keys = []
        for key in node.children_with("order"):
            if over_aggregate and not (key.kind == "column" and key.attrs["relation"] == OUTPUT):
                raise Unsupported(key, "sorting grouped rows by an expression over them, rather than by a column of the select "
                                       "list, is not generated yet")
            ascending = key.attrs["direction"] == "ascending"
            code = self.expr(key, {})
            if key.attrs.get("rule"):
                code = f"ss.columns.sort_key({code}, {self.collation_arguments('sorting by strings', key, key, ordering=True)})"
            elif self.is_guid(key):
                code = f"ss.columns.guid_sort_key({code})"
            keys.append(f"{code}.{'asc_nulls_first' if ascending else 'desc_nulls_last'}()")
        note = (f"{self.artefact.identity}: rows with equal sort keys come in no defined order, so a result set that is sorted "
                "by keys that do not separate its rows may list those rows in another order from run to run")
        self.draft.assume(note)
        if self.artefact.artefact_type in ("view", "inline_function", "table_function"):
            self.draft.assume(f"{self.artefact.identity}: its rows are sorted, but a query that reads it is free to list them in "
                              "another order, so the order holds only for a read of it on its own")
        var = python_name("sorted_rows", self.draft.taken)
        self.step(node, f"{var} = {source}.orderBy({', '.join(keys)})")
        return var

    def output_line(self, output: Node, generate) -> None:
        name = output.attrs["output_name"]
        code = self.draft.attempt(functools.partial(generate, output), output=output)
        if isinstance(code, GivenUp):
            code = self.failing_column(code.item, output)
        self.draft.comments(output, "        ")
        self.draft.emit(f'        {code}.alias("{name}"),', [output])

    # ------------------------------------------------------------------ expressions

    def expr(self, node: Node, grouped: dict) -> str:
        """Code for one expression, recorded so that layer 1 can check it alone. `grouped` maps (relation,
        column) of grouping keys to their names after grouping; it is empty before grouping."""
        self.refuse_detected(node)
        code = self.expression(node, grouped)
        self.draft.pending.append((node.id, code))
        self.note_readable(node)
        return code

    def expression(self, node: Node, grouped: dict) -> str:
        handler = EXPRESSIONS.by_kind.get(node.kind)
        if handler is None:
            raise self.no_handler(node)
        code = handler(self, node, grouped)
        return code if node.kind == "literal" else self.recollated(node, code, column=True)

    @staticmethod
    def arguments(node: Node) -> list[Node]:
        return node.children_with("argument")

    def operands(self, node: Node, grouped: dict) -> tuple[str, str]:
        """The code of a binary expression's two arguments, the left generated first."""
        a, b = (self.expr(x, grouped) for x in self.arguments(node))
        return a, b

    @EXPRESSIONS("column")
    def expr_column(self, node: Node, grouped: dict) -> str:
        if node.attrs["relation"] == OUTPUT:         # a sort key that names a column of the select list
            return f'F.col("{node.attrs["column"]}")'
        ref = (node.attrs["relation"], node.attrs["column"])
        if self.write_alias is not None and ref[0] == self.write_alias and not grouped:
            return f'F.col("{ref[1]}")'
        if grouped:
            if ref not in grouped:
                raise Unsupported(node, "a column outside an aggregate that is not a grouping key")
            return f'F.col("{grouped[ref]}")'
        return f'F.col("{ref[0]}.{ref[1]}")'

    @EXPRESSIONS("variable")
    def expr_variable(self, node: Node, grouped: dict) -> str:
        return self.parameter_value(node)

    @EXPRESSIONS("transaction_depth")
    def expr_transaction_depth(self, node: Node, grouped: dict) -> str:
        if self.artefact.artefact_type not in ("procedure", "trigger", "query_batch"):
            raise Unsupported(node, "the transaction depth a function or a view reads depends on the statement that reads it, "
                                    "which generated code does not pass to it")
        return f'F.lit({self.transaction_depth()}).cast("int")'      # as the query is built, which is at its statement

    @EXPRESSIONS("null")
    def expr_null(self, node: Node, grouped: dict) -> str:
        found = spark_types.mapping(node.value_type)
        if found is None:
            raise Unsupported(node, f"a NULL of type {node.type} has no Spark type to cast to")
        return f'F.lit(None).cast("{found.ddl}")'

    @EXPRESSIONS("literal")
    def expr_literal(self, node: Node, grouped: dict) -> str:
        if "secret_setting" in node.attrs:
            return self.secret(node)
        if node.value_type.name not in ("integer", "boolean", "string"):
            raise Unsupported(node, f"a literal of type {node.type} has no PySpark generation yet")
        return f"F.lit({self.held_literal(node)!r})"

    @EXPRESSIONS("call_scalar_function")
    def expr_call_scalar_function(self, node: Node, grouped: dict) -> str:
        function = node.attrs["function"]
        self.refuse_ring(node, function)
        if function not in self.dependencies.generated:
            raise Unsupported(node, f"{function} is a function that is not generated in this project, so there "
                                    "is nothing to import")
        local = self.callee(function, "scalar_function")
        return f"{local}({', '.join(['ss'] + [self.expr(x, grouped) for x in self.arguments(node)])})"

    @EXPRESSIONS("implicit_convert")
    def expr_implicit_convert(self, node: Node, grouped: dict) -> str:
        args = self.arguments(node)
        source = args[0].value_type
        if node.attrs.get("fits"):
            raise Unsupported(node, "a store that cuts or rounds its value is reproduced by the support "
                                    "library's typed assignment, which is not built yet")
        if source.name == node.value_type.name == "string" and (source.param("unit") != "utf16_units"
                                                                or node.value_type.param("unit") == "utf16_units"):
            return self.expr(args[0], grouped)      # the same characters: both are held as a Spark string
        if source.name in ("integer", "boolean") and node.value_type.name == "integer":
            # A bit converts to 1 or 0, as a boolean cast does; an integer to a wider or narrower integer casts.
            return f'{self.expr(args[0], grouped)}.cast("{spark_type(node.value_type, node)}")'
        raise Unsupported(node, f"the conversion of {source} to {node.type} has no PySpark generation yet")

    def refuse_money(self, node: Node) -> NoReturn:
        """The target has no money type yet: money arithmetic is manual work, whatever the node's own type."""
        raise Unsupported(node, f"{self.differences.difference(MONEY)}; {MONEY_NOT_BUILT}",
                          (untranslatable.NUMBER_HELPERS,))

    def refuse_money_typed(self, node: Node) -> None:
        """A sum, an average or a sum of two values of type money is money arithmetic too."""
        if node.type is not None and node.type.name == "money":
            self.refuse_money(node)

    @EXPRESSIONS("money_multiply", "money_divide")
    def expr_money_arithmetic(self, node: Node, grouped: dict) -> str:
        self.refuse_money(node)

    @EXPRESSIONS("add", "subtract")
    def expr_add_subtract(self, node: Node, grouped: dict) -> str:
        self.refuse_money_typed(node)
        return self.integer_arithmetic(node, grouped)

    @EXPRESSIONS("multiply", "modulo")
    def expr_multiply_modulo(self, node: Node, grouped: dict) -> str:
        return self.integer_arithmetic(node, grouped)

    def integer_arithmetic(self, node: Node, grouped: dict) -> str:
        k = node.kind
        if node.value_type.name != "integer":
            raise Unsupported(node, f"{k} on {node.type} has no PySpark generation yet")
        op = {"add": "+", "subtract": "-", "multiply": "*", "modulo": "%"}[k]
        a, b = self.operands(node, grouped)
        return f'({a} {op} {b}).cast("{spark_type(node.value_type, node)}")'

    @EXPRESSIONS("integer_divide")
    def expr_integer_divide(self, node: Node, grouped: dict) -> str:
        if node.value_type.param("bits") == 64:
            raise Unsupported(node, "bigint division needs an exact integer-division helper, not built yet",
                              (untranslatable.NUMBER_HELPERS,))
        a, b = self.operands(node, grouped)
        # A quotient of integers within int is exact in a double, so the cast truncates
        # toward zero exactly as SQL Server does; dividing by zero raises in both.
        return f'({a} / {b}).cast("{spark_type(node.value_type, node)}")'

    @EXPRESSIONS("count_values")
    def expr_count_values(self, node: Node, grouped: dict) -> str:
        argument = self.arguments(node)[0]
        code = self.expr(argument, {})
        if node.attrs.get("rule"):
            code = f"ss.columns.key({code}, {self.collation_arguments('COUNT(DISTINCT) over strings', node, argument)})"
        elif node.attrs.get("distinct") and self.is_guid(argument):
            code = f"ss.columns.guid_sort_key({code})"
        fn = "F.count_distinct" if node.attrs.get("distinct") else "F.count"
        return f'{fn}({code}).cast("int")'

    @EXPRESSIONS("count_rows")
    def expr_count_rows(self, node: Node, grouped: dict) -> str:
        return 'F.count(F.lit(1)).cast("int")'

    @EXPRESSIONS("sum", "average")
    def expr_sum_average(self, node: Node, grouped: dict) -> str:
        k = node.kind
        self.refuse_money_typed(node)
        if node.value_type.param("bits") != 32:
            raise Unsupported(node, f"{k} returning {node.type} is not generated yet")
        a = self.expr(self.arguments(node)[0], {})
        self.draft.caveats[node.id] = SUM_INT
        if k == "sum":
            return f'F.sum({a}).cast("int")'
        # AVG over int is the int sum divided by the count of values, truncated toward zero.
        return f'(F.sum({a}).cast("int") / F.count({a})).cast("int")'

    @EXPRESSIONS("minimum", "maximum")
    def expr_minimum_maximum(self, node: Node, grouped: dict) -> str:
        k = node.kind
        argument = self.arguments(node)[0]
        code = self.expr(argument, {})
        if node.attrs.get("rule"):
            return f"ss.columns.{k}({code}, {self.collation_arguments(f'{k} over strings', node, argument, ordering=True)})"
        return f"F.{'min' if k == 'minimum' else 'max'}({code})"

    @EXPRESSIONS("negate")
    def expr_negate(self, node: Node, grouped: dict) -> str:
        self.refuse_money_typed(node)
        if node.value_type.name != "integer":
            raise Unsupported(node, f"negate on {node.type} has no PySpark generation yet", (untranslatable.NUMBER_HELPERS,))
        return f'(-{self.expr(self.arguments(node)[0], grouped)}).cast("{spark_type(node.value_type, node)}")'

    @EXPRESSIONS("first_non_null")
    def expr_first_non_null(self, node: Node, grouped: dict) -> str:
        return f"F.coalesce({', '.join(self.expr(x, grouped) for x in self.arguments(node))})"

    @staticmethod
    def is_guid(node: Node) -> bool:
        return node.type is not None and node.type.name == "guid"

    def collation_arguments(self, what: str, node: Node, *operands: Node, ordering: bool = False) -> str:
        """The `collation=, unit=` arguments of a helper comparing the string operands by the node's rule; manual work where
        the library does not do it exactly."""
        rule = node.attrs["rule"]
        collation = rule["collation"]
        unit = "utf16_units" if any(o.value_type.param("unit") == "utf16_units" for o in operands) else "bytes"
        try:
            if ordering:
                exactness.check_ordering(collation)
            else:
                exactness.fold_table(collation, unit)
        except UnsupportedCollation as e:
            raise Unsupported(node, f"{what}: {e}", untranslatable.collation_waits(collation)) from None
        if unit == "utf16_units" and not rule["binary"]:
            self.draft.assume(f"{self.artefact.identity}: nvarchar strings compared under the collation {collation} are exact "
                              "for the characters of code page 1252 only: equality and ordering fail the query on any character "
                              "beyond it, and ordering on any character but the ASCII letters, digits and space")
        return f"collation={collation!r}, unit={unit!r}"

    @EXPRESSIONS("between")
    def expr_between(self, node: Node, grouped: dict) -> str:
        operands = self.arguments(node)
        value, low, high = (self.expr(x, grouped) for x in operands)
        if node.attrs.get("rule"):
            arguments = self.collation_arguments("BETWEEN over strings", node, *operands, ordering=True)
            return f"ss.columns.between({value}, {low}, {high}, {arguments})"
        if self.is_guid(operands[0]):
            return f"(ss.columns.guid_compare('>=', {value}, {low}) & ss.columns.guid_compare('<=', {value}, {high}))"
        return f"{value}.between({low}, {high})"

    @EXPRESSIONS("in_list")
    def expr_in_list(self, node: Node, grouped: dict) -> str:
        operand = self.arguments(node)[0]
        value = self.expr(operand, grouped)
        items = [self.expr(x, grouped) for x in node.children_with("item")]
        if node.attrs.get("rule"):
            arguments = self.collation_arguments("IN over strings", node, operand, *node.children_with("item"))
            return f"ss.columns.in_list({value}, [{', '.join(items)}], {arguments})"
        if self.is_guid(operand):
            return "(" + " | ".join(f"ss.columns.guid_compare('=', {value}, {item})" for item in items) + ")"
        return f"{value}.isin({', '.join(items)})"

    @EXPRESSIONS("null_replacement")
    def expr_null_replacement(self, node: Node, grouped: dict) -> str:
        a, b = self.operands(node, grouped)
        return f'F.coalesce({a}, {b}.cast("{spark_type(node.value_type, node)}"))'

    @EXPRESSIONS("null_if_equal")
    def expr_null_if_equal(self, node: Node, grouped: dict) -> str:
        a, b = self.operands(node, grouped)
        if node.attrs.get("rule"):
            arguments = self.collation_arguments("NULLIF over strings", node, *self.arguments(node))
            if "compared_in" in node.attrs:
                first = self.arguments(node)[0]
                compared = self.recollated(first, a, column=True,
                                           chain=[first.value_type.str_param("collation"), node.attrs["compared_in"]])
                if compared != a:       # converted to be compared, returned as it is
                    return f"F.when(ss.columns.equal({compared}, {b}, {arguments}), F.lit(None)).otherwise({a})"
            return f"ss.columns.null_if_equal({a}, {b}, {arguments})"
        if self.is_guid(self.arguments(node)[0]):
            return f"F.when(ss.columns.guid_compare('=', {a}, {b}), F.lit(None)).otherwise({a})"
        return f"F.nullif({a}, {b})"

    @EXPRESSIONS("compare")
    def expr_compare(self, node: Node, grouped: dict) -> str:
        a, b = self.operands(node, grouped)
        operator = node.attrs["operator"]
        if node.attrs.get("rule"):
            arguments = self.collation_arguments("comparing strings", node, *self.arguments(node),
                                                 ordering=operator not in ("=", "<>"))
            return f"ss.columns.compare({operator!r}, {a}, {b}, {arguments})"
        if self.is_guid(self.arguments(node)[0]):
            return f"ss.columns.guid_compare({operator!r}, {a}, {b})"
        return f"({a} {COMPARE[operator]} {b})"

    @EXPRESSIONS("and", "or")
    def expr_and_or(self, node: Node, grouped: dict) -> str:
        a, b = self.operands(node, grouped)
        return f"({a} {'&' if node.kind == 'and' else '|'} {b})"

    @EXPRESSIONS("not")
    def expr_not(self, node: Node, grouped: dict) -> str:
        return f"(~{self.expr(self.arguments(node)[0], grouped)})"

    @EXPRESSIONS("is_null")
    def expr_is_null(self, node: Node, grouped: dict) -> str:
        return f"{self.expr(self.arguments(node)[0], grouped)}.isNull()"

    def parameter_value(self, node: Node) -> str:
        """A parameter or a variable read as a column: `F.lit` of a value, or of a column, which it returns as it is. A
        procedure's or a batch's string already holds what its type holds."""
        python = self.params.get(str(node.attrs["name"]).casefold())
        if python is None:
            raise Unsupported(node, f"{node.attrs['name']} is not a parameter of this function")
        if self.collects and node.value_type.name == "string":
            return f'F.lit({python}).cast("string")'
        return f'F.lit({python}).cast("{spark_type(node.value_type, node)}")'

    def secret(self, node: Node) -> str:
        """A literal inside a marked secret is the value of its named setting, read by session state."""
        settings = node.attrs.get("secret_settings") or [node.attrs["secret_setting"]]
        if len(settings) > 1:
            raise Unsupported(node, f"the literal holds {len(settings)} marked secrets ({', '.join(settings)}): one "
                                    "setting cannot stand for all of them")
        self.draft.settings_used.append(settings[0])
        code = f'F.lit(ss.setting("{settings[0]}"))'
        if node.value_type.name == "string":
            return self.converted_setting(node, code, column=True)
        return f'{code}.cast("{spark_type(node.value_type, node)}")'

    # ------------------------------------------------------------------ code pages

    def refuse_conflicting_pages(self, node: Node) -> None:
        conflict = node.attrs.get("collation_conflict")
        if conflict and code_pages.code_page(conflict[0]) != code_pages.code_page(conflict[1]):
            raise Unsupported(node, f"a collation conflict between {conflict[0]} and {conflict[1]}, whose code pages differ")

    def recollated(self, node: Node, code: str, *, column: bool, chain: Sequence[str] | None = None) -> str:
        """`code`, a varchar or char of `node`, converted as SQL Server converts it at each change of code page on its way
        through the collations of `chain`; manual work where the support library does not convert from or to a page."""
        steps: Sequence[str] = chain or node.attrs.get("recollated") or ()
        self.refuse_conflicting_pages(node)
        for source, target in itertools.pairwise(steps):
            page, wanted = code_pages.code_page(source), code_pages.code_page(target)
            if page == wanted and page is not None:
                continue
            if page not in code_pages.SUPPORTED or wanted not in code_pages.SUPPORTED:
                raise Unsupported(node, f"a string of the collation {source} (code page {page}) converted to the collation "
                                        f"{target} (code page {wanted}): the support library does not convert between "
                                        "these yet", (untranslatable.COLLATION_MATRIX,))
            if wanted != code_pages.UTF8:
                code = self.to_page(code, wanted, column=column)
        return code

    @staticmethod
    def to_page(code: str, page: int | None, *, column: bool) -> str:
        if column:
            return f"ss.columns.to_code_page({code}, code_page={page})"
        return f"ss.twin.to_string({code}, length=None, unit='bytes', code_page={page})"

    @staticmethod
    def collation_chain(node: Node) -> list[str]:
        """The collations a varchar or char passes through, its own first; none for any other value."""
        t = node.value_type
        if t.name != "string" or t.param("unit") != "bytes":
            return []
        return node.attrs.get("recollated") or [t.str_param("collation")]

    def held_literal(self, node: Node):
        """A literal's value as SQL Server holds it: one written without N is converted to the code page of the database's
        collation, then to that of each collation it takes, and the report names one that this changes."""
        value = node.attrs["value"]
        chain = self.collation_chain(node)
        if not chain or value.isascii():
            return value
        self.refuse_conflicting_pages(node)
        held = value
        for collation in chain:
            if held.isascii():
                break
            page = code_pages.code_page(collation)
            if page not in code_pages.SUPPORTED:
                raise Unsupported(node, f"the literal holds a character beyond ASCII, and the support library does not "
                                        f"convert to code page {page} of the collation {collation} yet",
                                  (untranslatable.COLLATION_MATRIX,))
            held = code_pages.convert(held, page)
        if held != value:
            self.draft.assume(f"{self.artefact.identity}: the literal {value!r} is generated as {held!r}, converted to the "
                              f"code page of the collation {', then '.join(chain)}")
        return held

    def converted_setting(self, node: Node, code: str, *, column: bool) -> str:
        """A marked secret written without N, converted when the code runs: its text is not known here."""
        chain = self.collation_chain(node)
        if not chain:
            return code
        page = code_pages.code_page(chain[0])
        if page != code_pages.UTF8:
            code = self.to_page(code, page, column=column)
        return self.recollated(node, code, column=column, chain=chain)

    @EXPRESSIONS("case")
    def case(self, node: Node, grouped: dict) -> str:
        children = node.children
        code = ""
        otherwise = None
        for i, child in enumerate(children):
            if child.role == "else":
                otherwise = self.expr(child, {})
            elif child.role == "when":
                then = children[i + 1]
                code += ("F.when" if not code else ".when") + f"({self.expr(child, {})}, {self.expr(then, {})})"
        return code + (f".otherwise({otherwise})" if otherwise is not None else "")


def require_accounted(findings: Sequence[untranslatable.Finding], manual: Sequence[ManualItem],
                      artefact: Artefact) -> None:
    """Every construct detected before generation must be under a manual item's replaced subtree. One that is
    not would have been dropped from the file without a word, so it is an error."""
    nodes = {n.id: n for n in artefact.nodes()}
    replaced = {n.id for m in manual for n in nodes[m.replaces].walk()}
    dropped = [f for f in findings if f.node not in replaced]
    if dropped:
        raise DroppedConstruct("; ".join(f"{artefact.identity}: node {f.node} ({f.kind}) would be dropped: {f.reason}"
                                         for f in dropped))


def _shallow(node: Node) -> Node:
    """The node alone, without its subtree, for linking a line to one plan step."""
    return dataclasses.replace(node, children=[])


def generate(artefact: Artefact, snapshot_id: str, tool_version: str, differences: Catalogue, names: Names,
             dependencies: Dependencies | None = None, effects: Callable[[Node], Effect] | None = None) -> GeneratedFile:
    """`names` holds the recorded name adjustments: files, modules and tables are named by them. `dependencies`
    says what the artefact reads and which of that is generated into the same project. `effects` is the source's
    answer to what a statement leaves in `@@ROWCOUNT` and `@@ERROR`; without it no statement of a procedure, batch or
    trigger is generated."""
    return Generator(artefact, snapshot_id, tool_version, differences, names, dependencies or Dependencies(),
                     effects).generate()


def check(artefact: Artefact, generated: GeneratedFile) -> layer1.Layer1Result:
    """Layer 1 for a generated file, with the inputs the representation and generation give it."""
    spans = {n.id: (str(n.span) if n.span else None) for n in artefact.nodes()}
    return layer1.run(generated.text, links=generated.links, node_spans=spans,
                      manual_items=[m.id for m in generated.manual_items],
                      escape_hatch_uses=generated.escape_hatch_uses, expressions=generated.expressions,
                      expression_nodes=generated.expression_nodes, project_package=PROJECT_PACKAGE,
                      variables=generated.variables, readable=generated.readable)
