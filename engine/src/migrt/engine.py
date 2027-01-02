"""The engine's library interface (spec section 2): everything the tool does is reachable
from here, with structured results. Front ends, such as the command line, hold no
conversion logic and call only this module.

A preview run (reconciliation off) of views, functions, procedures, triggers and query batches, through every layer: extraction
from one SQL Server (its self-check first), folders of files, or both; an immutable
snapshot in the engagement's control database with the name adjustments it extends;
lowering, the checker, generation, layer-1 checks, the delivered project (layout, manifest, settings,
representation rules) and the report data, which lists every SSIS package and SQL Agent job as manual work.

Reconciliation of one artefact (`reconcile`): the same extraction and generation, then the testing module's layers, with
the SQL Server side in its own scratch database on the sandbox and the PySpark side in its own Spark session.
"""
from __future__ import annotations

import dataclasses
import datetime
import functools
import hashlib
import json
import os
import pathlib
import uuid
from typing import Sequence

from .core import callgraph, checker, control_db, report, run_plan, secrets, writes
from .core.differences import Catalogue
from .core.catalog import CatalogReader, Snapshot, origin
from .core.ir import FORMAT_VERSION, Artefact
from .core import vocabulary
from .core.testing import layers
from .core.testing.inputs import CatalogSlice
from .core.testing.layers import NotBuilt
from .core.testing import verdict as verdict_definition
from .core.testing.verdict import Verdict
from .sources.sqlserver import differences as source_differences, error_comparisons, error_mapping as source_errors, extractor, lowering, names, shapes, statement_effects
from .sources.sqlserver import folders as folder_source
from .sources.sqlserver import reconciliation as source_reconciliation
from .sources.sqlserver.extractor import (ExtractorPermissionError, SettingsRequired, TimeZoneRequired,
                                          UnknownLanguage, UnsupportedServer)
from .sources.sqlserver.folders import DuplicateCreate, FolderExtractionError
from .sources.sqlserver.shapes import SandboxUnavailable
from .targets.pyspark import descriptions, differences as target_differences, generator, global_temp, project
from .targets.pyspark import types as target_types
from .targets.pyspark.layer1 import Layer1Result
from .targets.pyspark import names as target_names
from .targets.pyspark import reconciliation as target_reconciliation

__all__ = ["Engagement", "SqlServerSource", "Sandbox", "Folder", "FolderSettings", "ArtefactResult", "RunResult",
           "ExtractorPermissionError", "UnsupportedServer", "TimeZoneRequired", "SettingsRequired",
           "UnknownLanguage",
           "FolderExtractionError", "DuplicateCreate", "SandboxUnavailable", "EXTRACTION_ERRORS", "extract",
           "read_snapshot",
           "name_adjustments", "extraction_findings", "recognised_artefacts", "preview_run", "reconcile",
           "ReconcileResult", "rerun", "StaleVerdict",
           "delete_engagement_data", "TOOL_VERSION"]

TOOL_VERSION = "0.1.0"
TARGET = {"platform": "PySpark on Databricks", "runtime": "17.3 LTS"}
# Node kinds that are not operations but are constructs the report lists (spec section 4, items 5 and 6).
REPORTED_KINDS = {"opaque_fragment", "dynamic_sql_execution", "schema_change", "permission_change",
                  "external_reference"}


def _differences() -> Catalogue:
    """The silent-differences catalogue: the source's half and the target's, read together."""
    return Catalogue(source_differences.half(), target_differences.half())


@dataclasses.dataclass(frozen=True)
class Engagement:
    """One client engagement: its name, which names its control database, and the
    Postgres server that holds that database."""
    name: str
    control_server_dsn: str


@dataclasses.dataclass(frozen=True)
class SqlServerSource:
    """A live SQL Server reached through the extractor's read-only login."""
    host: str
    port: int
    login: str
    password: str
    databases: list[str]
    # The server's time zone, required only where CURRENT_TIMEZONE() fails (SQL Server 2017).
    time_zone: str | None = None

    def describe(self) -> str:
        return f"SQL Server {self.host},{self.port} as {self.login}: {', '.join(self.databases)}"


@dataclasses.dataclass(frozen=True)
class Sandbox:
    """The sandbox SQL Server, the tool's own disposable one, and a login with full rights on
    it. Procedure result shapes are described there (spec section 3); it is never the
    client's server."""
    host: str
    port: int
    login: str
    password: str
    # Names this run's scratch databases, so sessions sharing one sandbox can tell theirs apart.
    label: str = ""
    # The SQL Server image the sandbox runs, as whoever started it declares it (the server cannot say). Every verdict
    # records it; where it is not given, the verdict records it as not known.
    image: str | None = None

    def describe(self) -> str:
        return f"sandbox SQL Server {self.host},{self.port} as {self.login}"


@dataclasses.dataclass(frozen=True)
class Folder:
    """A folder of exported files (query batches, SSIS packages, job scripts, data
    definition), and the database its files belong to."""
    path: pathlib.Path
    database: str


@dataclasses.dataclass(frozen=True)
class FolderSettings:
    """What a server would have supplied, for databases extracted from folders alone, all
    required: each database's default collation and compatibility level, the time zone, the
    server's default language (DATEFIRST and DATEFORMAT follow from it), and the SQL Server release."""
    collations: dict[str, str] = dataclasses.field(default_factory=dict)
    time_zone: str | None = None
    version: str | None = None
    compatibility_levels: dict[str, int] = dataclasses.field(default_factory=dict)
    language: str | None = None


# Every error an extraction raises before storing anything, for front ends to report.
EXTRACTION_ERRORS = (ExtractorPermissionError, UnsupportedServer, TimeZoneRequired, SettingsRequired, UnknownLanguage,
                     FolderExtractionError, SandboxUnavailable)


@dataclasses.dataclass(frozen=True)
class ArtefactResult:
    identity: str
    status: str
    file: pathlib.Path
    layer1: Layer1Result
    manual_items: list[generator.ManualItem]


@dataclasses.dataclass(frozen=True)
class _Generated:
    ir: Artefact
    reads: CatalogReader
    file: generator.GeneratedFile
    layer1: Layer1Result
    report_item: dict


@dataclasses.dataclass(frozen=True)
class RunResult:
    run_id: str
    snapshot_id: str
    preview: bool
    artefacts: list[ArtefactResult]
    report_data_path: pathlib.Path


def _control(engagement: Engagement) -> str:
    return control_db.ensure_database(engagement.control_server_dsn, engagement.name)


def extract(engagement: Engagement, source: SqlServerSource | None, folders: Sequence[Folder] = (),
            settings: FolderSettings | None = None, sandbox: Sandbox | None = None) -> Snapshot:
    """Extract from a live server, folders of files, or both; store the snapshot immutably,
    and extend the name adjustments for any name not recorded yet. Raises UnsupportedServer
    or ExtractorPermissionError, before reading anything, for a server v1 does not extract
    from or a grant that is missing or more than read-only; SettingsRequired without a
    server when a setting is missing; FolderExtractionError (DuplicateCreate among them)
    for folders that cannot be read as given.

    Procedure result shapes need EXECUTE, which the extractor's login never holds, so they
    are described in the `sandbox` (spec section 3), or taken from an administrator's export
    in a folder. Without either, each procedure says it was not described, with the reason.
    SandboxUnavailable is raised, before anything is stored, for a sandbox that cannot be
    reached."""
    settings = settings or FolderSettings()
    inputs = tuple(_folder_inputs(folders))
    if source is not None and settings != FolderSettings():
        raise FolderExtractionError("folder settings apply only without a server, which supplies them itself: "
                                    "remove them, or extract without the server")
    if source is not None:
        address = extractor.ServerAddress(source.host, source.port, source.login, source.password)
        snapshot = extractor.extract(address, source.databases, time_zone=source.time_zone, folder_inputs=inputs)
    else:
        options = extractor.Settings(settings.collations, settings.version, settings.compatibility_levels,
                                     settings.language)
        snapshot = extractor.extract(None, [], time_zone=settings.time_zone, folder_inputs=inputs, settings=options)
    snapshot = shapes.attach(snapshot, None if sandbox is None else shapes.SandboxAddress(
        sandbox.host, sandbox.port, sandbox.login, sandbox.password, sandbox.label))
    described = [source.describe()] if source is not None else []
    described += [f"folder {f.path} for {f.database}" for f in folders]
    described += [sandbox.describe()] if sandbox is not None else []
    dsn = _control(engagement)
    control_db.store_snapshot(dsn, snapshot, "; ".join(described))
    control_db.extend_name_adjustments(dsn, snapshot.id, target_names.scopes(list(_name_parts(snapshot).values())),
                                       target_names.RULES)
    return snapshot


def _folder_inputs(given: Sequence[Folder]) -> list[folder_source.FolderInput]:
    return [folder_source.FolderInput(pathlib.Path(f.path), f.database) for f in given]


def _name_parts(snapshot: Snapshot) -> dict[str, tuple[str, str, str, str]]:
    """identity -> (database, schema, name, kind), for every object named in a schema, and for every query batch
    read from a folder: it has no schema, and is named by its file's path inside the database's folder, without
    the extension (the target's name rules say how that becomes a module name)."""
    found = {o.identity: (*o.fact("name_parts").value, o.kind) for o in snapshot.objects if o.has_fact("name_parts")}
    for o in snapshot.objects:
        if o.kind == "query_batch":
            database, label = str(o.fact("database").value), str(o.fact("file").value)
            found[o.identity] = (database, "", os.path.splitext(label.removeprefix(f"{database}/"))[0], o.kind)
    return found


def name_adjustments(engagement: Engagement) -> dict[tuple[str, str], dict[str, str]]:
    """The recorded name adjustments: {(rule, scope): {source name: target name}}. They
    outlive snapshots: a later extraction only adds to them."""
    return control_db.name_adjustments(_control(engagement))


def extraction_findings(snapshot: Snapshot) -> dict:
    """What an extraction found that the report must show (extractor.findings), with the
    warning that pattern matching misses some secrets."""
    found = extractor.findings(snapshot)
    found["secrets"]["note"] = secrets.MISSES_SOME
    found["result_shapes"] = shapes.findings(snapshot)
    return found


def recognised_artefacts(snapshot: Snapshot) -> list[dict]:
    """Every SSIS package and SQL Agent job, as the report lists it: manual work, with its
    inventory (marked secrets masked), references and entry points."""
    return [report.recognised_artefact(**r) for r in extractor.recognised(snapshot)]


def read_snapshot(engagement: Engagement, snapshot_id: str) -> Snapshot:
    return control_db.load_snapshot(_control(engagement), snapshot_id)


def delete_engagement_data(engagement: Engagement) -> None:
    """Delete everything the tool holds for this engagement: drop its control database."""
    control_db.drop_database(engagement.control_server_dsn, engagement.name)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def preview_run(engagement: Engagement, source: SqlServerSource | None, artefacts: list[str],
                out_dir: pathlib.Path, folders: Sequence[Folder] = (), settings: FolderSettings | None = None,
                sandbox: Sandbox | None = None) -> RunResult:
    """Convert the named artefacts (database.schema.name) with reconciliation off, extracting
    from a live server, folders of files, or both. Writes
    generated/<Database>/<schema>/<kind>/<Name>.py and report/report-data.json under out_dir.
    Every artefact is "Not reconciled": nothing in a preview is converted (it is generated, not reconciled)."""
    started = _now()
    run_id = f"run-{started:%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:8]}"
    dsn = _control(engagement)
    snapshot = extract(engagement, source, folders, settings, sandbox)
    snapshot = control_db.load_snapshot(dsn, snapshot.id)   # generate from what was stored
    out_dir = pathlib.Path(out_dir)
    differences = _differences()
    adjusted = control_db.name_adjustments(dsn)
    parts = {identity: value[:3] for identity, value in _name_parts(snapshot).items()}

    results, report_items, run_rows, units = [], [], [], []
    project_kinds = _project_kinds(snapshot, artefacts)
    closing = closing_calls(snapshot, project_kinds)
    for identity in artefacts:
        built = _generate_artefact(snapshot, identity, differences, target_names.Names(adjusted, parts), project_kinds,
                                   closing)
        units.append(project.Unit(built.ir, built.file))
        results.append(ArtefactResult(identity, report.NOT_RECONCILED, out_dir / built.file.relative_path,
                                      built.layer1, built.file.manual_items))
        report_items.append(built.report_item)
        run_rows.append({
            "run_id": run_id, "identity": identity, "ir_format_version": FORMAT_VERSION,
            "ir_document": built.ir.document(),
            "catalog_reads": json.dumps([dataclasses.asdict(r) for r in built.reads.reads]),
            "catalog_reads_sha256": built.reads.reads_hash(),
            "generated_path": built.file.relative_path,
            "generated_sha256": _sha256(built.file.text),
            "links": json.dumps(built.file.links), "layer1": json.dumps(built.layer1.to_json()),
            "status": report.NOT_RECONCILED,
        })
    described = _descriptions(snapshot, [u.artefact for u in units], target_names.Names(adjusted, parts))
    written = project.write(out_dir, engagement=engagement.name, snapshot_id=snapshot.id, tool_version=TOOL_VERSION,
                            semantic=_semantic_settings(snapshot), runtime_identity=RUNTIME_IDENTITY, units=units,
                            error_mapping=source_errors.load(), table_descriptions=described.text)

    server = next(o for o in snapshot.objects if o.kind == "server")
    findings = extraction_findings(snapshot)
    degradations = [{"kind": "skipped check", "where": f"database {name}",
                     "text": f"Dependency cross-check skipped: {check['reason']}."}
                    for name, check in sorted(findings["dependency_cross_check"]["databases"].items())
                    if check["status"] == "skipped"]
    degradations += _extraction_degradations(findings)
    degradations += [{"kind": "reduced coverage", "where": table,
                      "text": f"Not described in {descriptions.PATH}, so a write that needs it fails: {why}."}
                     for table, why in sorted(described.left_out.items())]
    degradations.append({"kind": "assumption", "where": "settings.json", "text": findings["login_language"]["assumption"]})
    finished = _now()
    data = report.preview_report(
        engagement=engagement.name,
        snapshot=snapshot.id,
        source={"platform": "SQL Server", "version": server.fact("version").value,
                "edition": server.fact("edition").value, "collation": server.fact("collation").value,
                "assumed": sorted(f.name for f in server.facts if f.provenance.kind == "assumed")},
        target=TARGET,
        versions={"tool": TOOL_VERSION, "ir_format": FORMAT_VERSION, "vocabulary": vocabulary.version(),
                  **differences.versions(), "type_mapping": target_types.version(),
                  "report_data": report.SCHEMA_VERSION},
        artefacts=report_items,
        recognised=recognised_artefacts(snapshot),
        extraction=findings,
        project={"manifest": "manifest.json", "settings": "settings.json",
                 "representation_rules": "representation-rules.md", "entry_points": len(units),
                 "files": written},
        degradations=degradations + [{"kind": "skipped check", "where": "every artefact",
                       "text": "Preview run: layers 2 to 6 of the testing module and final validation did not run."},
                      {"kind": "skipped check", "where": "every artefact",
                       "text": "The preview packaging check (install the project in a fresh sandbox, import every "
                               "module, call each entry point on empty tables) is not built yet and did not run."}],
        run_specific={"run_id": run_id, "started": started.isoformat(), "finished": finished.isoformat(),
                      "duration_seconds": round((finished - started).total_seconds(), 3)},
    )
    report_path = out_dir / "report" / "report-data.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    text = report.dumps(data)
    report_path.write_text(text, encoding="utf-8", newline="\n")
    control_db.record_run(dsn, {"id": run_id, "snapshot_id": snapshot.id, "preview": True, "started_at": started,
                                "finished_at": finished, "report_data_sha256": _sha256(text)}, run_rows)
    return RunResult(run_id, snapshot.id, True, results, report_path)


@dataclasses.dataclass(frozen=True)
class ReconcileResult:
    """One artefact's verdict, where it is written, and what was run: the delivered project, its entry point, the target
    tables it ran over, the snapshot and the seeds."""
    verdict: Verdict
    verdict_path: pathlib.Path
    project: pathlib.Path
    module: str
    function: str
    target_tables: list[target_reconciliation.TargetTable]
    target_parameters: list[dict]               # the entry point's, as the target's runner takes them
    seeds: layers.Seeds
    snapshot_id: str
    rerun: verdict_definition.Rerun | None = None      # for a verdict run again: how it compares with its record


class StaleVerdict(Exception):
    """A verdict record reached under another test definition: running it again would not be the same verification."""


def reconcile(engagement: Engagement, source: SqlServerSource | None, artefact: str, out_dir: pathlib.Path,
              sandbox: Sandbox, folders: Sequence[Folder] = (), settings: FolderSettings | None = None,
              dependencies: Sequence[Verdict] = ()) -> ReconcileResult:
    """Reconcile one artefact (database.schema.name): extract, generate its delivered project under out_dir, and run the
    testing module's layers on it, with the original in its own scratch database on the sandbox SQL Server and the
    generated code in its own Spark session. Writes the verdict to report/verdicts/<identity>.json under out_dir.

    No LLM takes part: the verdict is computed by deterministic code from observations, and the test data is generated
    blind, from the catalog alone. Views, procedures and triggers are reconciled so far, and of procedures those that,
    with what they call, write only tables the delivered project can describe: the others are "Not reconciled". So is
    a trigger that would otherwise be run, since the project cannot describe a table with one.
    Before anything runs, an artefact holding manual work is "Not testable", one that cannot run in the sandbox is "Not
    reconcilable locally", one that fails the code checks is "Failed", and one that runs something without a
    "Reconciled" verdict is "Blocked by a dependency". Where
    every verdict of what blocks it passes every built layer, it is run too, and the verdict records the result as
    `information`, which counts for nothing.

    `dependencies` are the verdicts already reached for what the artefact runs. One counts only if it is of that artefact,
    on the same snapshot and under the current fingerprint. The members of the artefact's call cycle are not waited
    for."""
    dsn = _control(engagement)
    snapshot = extract(engagement, source, folders, settings, sandbox)
    snapshot = control_db.load_snapshot(dsn, snapshot.id)   # reconcile what was stored
    versions = _differences().versions()
    told: dict[str, str | None] = {}
    passes: dict[str, bool] = {}
    for found in dependencies:
        if found.snapshot == snapshot.id and verdict_definition.is_valid(found, versions):
            if told.get(found.artefact, verdict_definition.RECONCILED) == verdict_definition.RECONCILED:
                told[found.artefact] = found.outcome        # of several, one that is not "Reconciled" stands
            passes[found.artefact] = passes.get(found.artefact, True) and verdict_definition.passes_built_layers(found)
    return _reconcile_snapshot(engagement, dsn, snapshot, artefact, pathlib.Path(out_dir), sandbox, None, told,
                               frozenset(d for d, passed in passes.items() if passed))


def rerun(engagement: Engagement, verdict_path: pathlib.Path, out_dir: pathlib.Path, sandbox: Sandbox) -> ReconcileResult:
    """Run a verdict again from its own record: the snapshot it names, from the engagement's control database, and the
    seeds it records, never drawn again. Raises StaleVerdict, before anything runs, for a record whose fingerprint is not
    the one this tool pins: under another test definition the same seeds are not the same verification.

    The current environment is read before anything runs; the record is compared with the one the re-run ran in, as its
    runners report it, or with that reading where no runner opened (manual work, layer 1 failed). A version that differs
    is not refused (images get patched): the result's `rerun` names every one, and says whether the
    environment differed where the result differs from the record. A different result in an identical environment, every
    version known and the same, raises RerunDefect, after the new verdict is written."""
    record = Verdict.from_json(pathlib.Path(verdict_path).read_text(encoding="utf-8"))
    pinned = verdict_definition.pinned_fingerprint(_differences().versions())
    if record.fingerprint != pinned:
        raise StaleVerdict(f"the verdict of {record.artefact} was reached under the test definition {record.fingerprint}, "
                           f"and this tool pins {pinned}: reconcile it afresh instead")
    current = {**source_reconciliation.environment(_address(sandbox), sandbox.image), **target_reconciliation.environment()}
    dsn = _control(engagement)
    snapshot = control_db.load_snapshot(dsn, record.snapshot)
    again = _reconcile_snapshot(engagement, dsn, snapshot, record.artefact, pathlib.Path(out_dir), sandbox,
                                layers.Seeds.recorded(record), record.dependencies,
                                frozenset(record.dependencies if record.information is not None else ()))
    ran_in = again.verdict.environment or current                 # what the re-run ran in, where a runner opened
    report = verdict_definition.compare_rerun(record, again.verdict, ran_in)   # raises RerunDefect, loudly
    again.verdict_path.with_suffix(".rerun.json").write_text(json.dumps(report.to_json(), indent=2, sort_keys=True) + "\n",
                                                             encoding="utf-8", newline="\n")
    return dataclasses.replace(again, rerun=report)


def _address(sandbox: Sandbox) -> shapes.SandboxAddress:
    return shapes.SandboxAddress(sandbox.host, sandbox.port, sandbox.login, sandbox.password, sandbox.label)


def _reconcile_snapshot(engagement: Engagement, dsn: str, snapshot: Snapshot, artefact: str, out_dir: pathlib.Path,
                        sandbox: Sandbox, seeds: layers.Seeds | None, told: dict[str, str | None],
                        layers_passed: frozenset[str]) -> ReconcileResult:
    """Generate one artefact's delivered project from a stored snapshot and run the testing module's layers on it, with
    the given seeds, or with the ones drawn for this snapshot and artefact. `told` holds the outcomes known of what it
    runs, and `layers_passed` those of it whose verdicts pass every built layer."""
    differences = _differences()
    parts = {identity: value[:3] for identity, value in _name_parts(snapshot).items()}
    adjusted = target_names.Names(control_db.name_adjustments(dsn), parts)
    [resolved] = _project_kinds(snapshot, [artefact])
    # What it reads or calls belongs to the project, so that the code reaching it is generated and not manual work.
    used_modules = source_reconciliation.modules_used(snapshot, resolved)
    project_kinds = _project_kinds(snapshot, [resolved, *used_modules])
    closing = closing_calls(snapshot, project_kinds)
    built = _generate_artefact(snapshot, artefact, differences, adjusted, project_kinds, closing)
    identity = built.ir.identity
    if built.ir.artefact_type not in ("view", "procedure", "trigger"):
        raise ValueError(f"{identity} is a {built.ir.artefact_type}; only views, procedures and triggers are reconciled "
                         "so far")
    procedure = built.ir.artefact_type == "procedure"
    trigger = built.ir.artefact_type == "trigger"
    reader = CatalogReader(snapshot, names.resolve)
    # The artefact and every procedure it calls, directly or further down: what running it writes and handles.
    call_tree = [built.ir, *(lowering.lower_source(reader, m) for m in used_modules if reader.kind_of(m) == "procedure")]
    described = _descriptions(snapshot, call_tree, adjusted)

    @functools.cache
    def dependencies_of(current: str) -> Sequence[str]:
        if current == identity:
            return built.ir.dependencies
        if not reader.value(current, "extractable"):
            return ()
        return lowering.lower_source(reader, current).dependencies

    @functools.cache
    def runs(current: str) -> frozenset[str]:
        return run_plan.runs_directly(reader, current, dependencies_of(current))

    waits_on = {d: told.get(d) for d in sorted(run_plan.run_outside_cycle(identity, runs))}
    tables = source_reconciliation.slice_of(snapshot, identity)
    parameters = source_reconciliation.parameters_of(snapshot, identity) if procedure else ()
    subject = layers.Subject(identity, snapshot.id, built.layer1.passed, tuple(built.layer1.failures),
                             tuple(f"{m.id}: {m.reason}" for m in built.file.manual_items),
                             source_reconciliation.shape_of(snapshot, identity), tables, procedure=procedure,
                             carries_on=source_errors.carries_on(*call_tree) if procedure else frozenset(),
                             unchecked=(*(_unchecked_of_writes(call_tree) if procedure or trigger else ()),
                                        *_unchecked_keys(snapshot, tables)),
                             cannot_run=(source_reconciliation.memory_optimized_use(snapshot, identity)
                                         or source_reconciliation.unrecreatable_use(snapshot, identity)),
                             dependencies=waits_on, waiting=_without_verdicts(reader, waits_on), parameters=parameters,
                             layers_passed=layers_passed,
                             trigger=source_reconciliation.trigger_of(snapshot, identity) if trigger else None)
    # The project holds what the artefact reads and calls where it is run. One that is not is written without them:
    # what it waits for may not generate at all.
    others = [_generate_artefact(snapshot, m, differences, adjusted, project_kinds, closing)
              for m in (used_modules if subject.will_run else ())]
    project.write(out_dir, engagement=engagement.name, snapshot_id=snapshot.id, tool_version=TOOL_VERSION,
                  semantic=_semantic_settings(snapshot), runtime_identity=RUNTIME_IDENTITY,
                  units=[project.Unit(made.ir, made.file) for made in (built, *others)],
                  error_mapping=source_errors.load(),
                  table_descriptions=described.text)
    module = built.file.relative_path.removesuffix(".py").replace("/", ".")
    function = built.file.functions[0]
    ran_over = tables
    if procedure or trigger:    # the generator fills what foreign keys reach; the target runs over what is read or written
        used = source_reconciliation.tables_used(snapshot, identity)        # or what a write's checks read
        ran_over = CatalogSlice(tuple(t for t in tables.tables if t.identity in used))
    target_tables, cannot = [], None
    try:
        target_reconciliation.check_parameters(parameters)
        if procedure and described.not_reproduced:
            raise NotBuilt("Neither sandbox reproduces what the source does with a table this procedure's writes need: "
                           + "; ".join(f"{t} has {what}" for t, what in sorted(described.not_reproduced.items())) + ".",
                           target_reconciliation.TABLE_BEHAVIOURS)
        if procedure and described.not_carried:
            raise NotBuilt("The delivered project cannot describe a table this procedure's writes need: "
                           + "; ".join(f"{t} has {what}" for t, what in sorted(described.not_carried.items())) + ".",
                           target_reconciliation.TABLE_DESCRIPTIONS)
        if trigger:
            refused = _trigger_refused(reader, identity)
            try:
                target_tables = target_reconciliation.target_tables(ran_over, adjusted)
            except NotBuilt as also:                # both are said
                raise NotBuilt(f"{refused.reason} {also.reason}.",
                               tuple(dict.fromkeys((*refused.waits_for, *also.waits_for)))) from None
            raise refused
        target_tables = target_reconciliation.target_tables(ran_over, adjusted)
    except NotBuilt as refused:
        cannot = refused

    def open_target() -> target_reconciliation.Runner:
        if cannot is not None:
            raise cannot
        return target_reconciliation.Runner(out_dir, module, function, target_tables, settings=out_dir / "settings.json",
                                            errors=out_dir / "error-mapping.json", label=sandbox.label,
                                            parameters=built.file.parameters)

    address = _address(sandbox)
    seeds = seeds or layers.seeds_for(f"{snapshot.id}:{identity}")
    verdict = layers.verify(subject, open_source=lambda: source_reconciliation.Runner(address, snapshot, identity,
                                                                                       image=sandbox.image),
                            open_target=open_target, same_type=target_reconciliation.same_type, seeds=seeds,
                            catalogue_versions=differences.versions())
    path = out_dir / "report" / "verdicts" / f"{identity}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(verdict.to_json() + "\n", encoding="utf-8", newline="\n")
    return ReconcileResult(verdict, path, out_dir, module, function, target_tables, built.file.parameters, seeds,
                           snapshot.id)


def _trigger_refused(reader: CatalogReader, identity: str) -> NotBuilt:
    """Why a trigger is not run on both sides."""
    table = reader.value(identity, "table")
    if not reader.value(identity, "enabled"):
        return NotBuilt(f"{identity} is disabled, so no statement on {table} fires it.", ())
    if reader.kind_of(table) == "view":
        return NotBuilt(f"{identity} is a trigger on the view {table}, which reconciliation does not run yet.",
                        target_reconciliation.WIDER_RECONCILIATION)
    enabled = sorted(t for t in reader.triggers_on(table) if reader.value(t, "enabled"))
    if len(enabled) > 1:
        return NotBuilt(f"{table} has more than one enabled trigger ({', '.join(enabled)}), and reconciliation does not "
                        "run them together yet.", target_reconciliation.WIDER_RECONCILIATION)
    return NotBuilt(f"The delivered project cannot describe a table with a trigger yet: {table} has the trigger "
                    f"{identity}.", target_reconciliation.TABLE_DESCRIPTIONS)


# The kinds `reconcile` gives no "Reconciled" verdict of their own yet, so that what runs one stays blocked.
NO_VERDICT_YET = ((("scalar_function", "inline_function", "table_function"), "a function", ("#282",)),
                  (("trigger",), "a trigger", ("#52",)))


def _without_verdicts(reader: CatalogReader, waits_on: dict[str, str | None]) -> tuple[dict, ...]:
    """What is not built for the artefacts waited for to have a "Reconciled" verdict at all."""
    out = []
    for kinds, called, tickets in NO_VERDICT_YET:
        found = [d for d, outcome in waits_on.items()
                 if outcome != verdict_definition.RECONCILED and reader.kind_of(d) in kinds]
        if found:
            out.append({"text": f"No verdict of {called} can be \"Reconciled\" yet, so what runs "
                                f"{', '.join(found)} stays blocked.", "waits_for": list(tickets)})
    return tuple(out)


def _unchecked_keys(snapshot: Snapshot, tables: CatalogSlice) -> tuple[dict, ...]:
    """What is said of the foreign keys the sandbox tables are built without."""
    left_out = source_reconciliation.keys_left_out(snapshot, (t.identity for t in tables.tables))
    return tuple({"text": f"{table} has a foreign key to {references}, which is outside the extraction: the table was "
                          "built and filled without it."} for table, references in left_out)


def _descriptions(snapshot: Snapshot, artefacts: list[Artefact], adjusted: target_names.Names
                  ) -> descriptions.Described:
    """The descriptions of the tables these artefacts' writes need."""
    made = [w for artefact in artefacts for w in writes.writes(artefact)]
    return descriptions.describe(snapshot, made, lambda t: source_reconciliation.table_of(snapshot, t), adjusted,
                                 descriptions.SourceTables(source_reconciliation.behaviours_of,
                                                           source_reconciliation.columns_not_described))


def _unchecked_of_writes(artefacts: list[Artefact]) -> tuple[dict, ...]:
    """What no layer checks yet about a procedure that writes a table, itself or through what it calls."""
    if not any(writes.writes(artefact) for artefact in artefacts):
        return ()
    return ({"text": "No input is generated to make a write break a constraint, so the errors the original raises for one "
                     "are reached only by chance.", "waits_for": list(layers.GENERATOR_WAITS_FOR)},
            {"text": "The identity counters a run leaves are not compared, only the values in the rows it leaves.",
             "waits_for": ["#54"]})


def _extraction_degradations(findings: dict) -> list[dict]:
    """What the extraction could not do, or assumed, as degradations the report shows."""
    out = []
    skipped = findings["dependency_cross_check"]["skipped"]
    if skipped:
        out.append({"kind": "skipped check", "where": f"{len(skipped)} objects parsed from files",
                    "text": "Dependency cross-check skipped: SQL Server's dependency metadata covers only objects read "
                            "from a server."})
    completeness = findings["completeness"]
    if completeness["facts"]["assumed"] or completeness["assumed_values"]:
        out.append({"kind": "assumption", "where": "the catalog",
                    "text": f"{completeness['facts']['assumed']} facts, and {completeness['assumed_values']} values "
                            "inside parsed facts, were assumed from settings or SQL Server's documented defaults, not "
                            "read from a server."})
    for missing in findings["unresolved_external_references"]:
        tables = ", ".join(r["table"] for r in missing["referenced_by"])
        out.append({"kind": "reduced coverage", "where": missing["table"],
                    "text": f"Referenced by a foreign key of {tables} but not in the extraction: those tables cannot be "
                            f"recreated faithfully, and the {missing['blocked_artefacts']} artefacts that write them "
                            "are not reconcilable locally. Extend the export to include it."})
    out += _shape_degradations(findings["result_shapes"])
    folder = findings.get("folders")
    if folder:
        for role in (folder_source.NOT_READ, folder_source.DID_NOT_PARSE):
            files = [f["file"] for f in folder["files"] if f["role"] == role]
            if files:
                what = ("nothing in them is in the catalog" if role == folder_source.NOT_READ else
                        "each is a query batch whose references are not known")
                out.append({"kind": "reduced coverage", "where": ", ".join(files), "text": f"Files {role}: {what}."})
        if folder["superseded"]:
            out.append({"kind": "reduced coverage", "where": f"{len(folder['superseded'])} statements and files",
                        "text": "Superseded by the live server, the only source of its databases' objects (ADR "
                                "0025): not replayed, each listed with its reason."})
        if folder["not_replayed"]:
            out.append({"kind": "reduced coverage", "where": f"{len(folder['not_replayed'])} statements",
                        "text": "Statements not replayed, each listed with its reason."})
        if folder["lost_without_a_server"]:
            out.append({"kind": "reduced coverage", "where": "every database read from folders alone",
                        "text": "Lost without a server: " + "; ".join(folder["lost_without_a_server"]) + "."})
    return out


def _shape_degradations(found: dict) -> list[dict]:
    """The result shapes that could not be described, and what the sandbox could not recreate."""
    out = []
    procedures = [e for e in found["could_not_be_described"] if e["procedure"]]
    others = [e for e in found["could_not_be_described"] if not e["procedure"]]
    for noun, entries in (("procedures", procedures), ("views and inline functions", others)):
        if entries:
            out.append({"kind": "reduced coverage", "where": f"{len(entries)} {noun}",
                        "text": f"The result shape of {len(entries)} {noun} could not be described, each with its "
                                "reason in the extraction section. The static check skips the shape comparison for "
                                "them, and the verdict says so (spec section 3)."})
    if found["not_recreated"]:
        out.append({"kind": "reduced coverage", "where": f"{len(found['not_recreated'])} objects",
                    "text": "The sandbox could not recreate these objects, each with SQL Server's reason in the "
                            "extraction section; shapes that depend on them could not be described."})
    if found["export_unmatched"]:
        out.append({"kind": "reduced coverage", "where": f"{len(found['export_unmatched'])} export entries",
                    "text": "Entries of an administrator's export of result shapes name procedures the catalog does "
                            "not hold; they were not used."})
    return out


GENERATED_KINDS = {"view", "scalar_function", "inline_function", "table_function", "procedure", "trigger",
                   "query_batch"}
# Kinds another generated artefact can import: a function of session state returning a DataFrame or a Column, or a
# procedure's function returning a ProcedureResult.
CALLABLE_KINDS = {"view", "scalar_function", "inline_function", "table_function", "procedure"}
# The values T-SQL reads from the machine, and what the Databricks runtime maps each to by default (spec section 7).
RUNTIME_IDENTITY = {
    "SUSER_SNAME": "the current Databricks user",
    "HOST_NAME": "the Databricks runtime's host name",
    "DB_NAME": "the catalog the job runs in",
    "SPID": "the Spark session's id",
}


def _resolve(reader: CatalogReader, snapshot: Snapshot, identity: str) -> str:
    """The catalog identity of an artefact named as database.schema.name, or batch:<database>/<file>."""
    if identity.startswith("batch:"):
        if not snapshot.has(identity):
            raise KeyError(f"{identity} is not in snapshot {snapshot.id}")
        return identity
    database = identity.split(".", 1)[0]
    case_sensitive = names.identifiers_case_sensitive(reader.value(database, "collation"))
    found = reader.resolve(tuple(identity.split(".")), {"database": database, "case_sensitive": case_sensitive})
    if found is None:
        raise KeyError(f"{identity} is not in snapshot {snapshot.id}")
    return found


def closing_calls(snapshot: Snapshot, project_kinds: dict[str, str]) -> dict[str, frozenset[str]]:
    """For each artefact of the project, the artefacts it imports that import it again, directly or through others: a file
    cannot import such a callee, since the two would import each other. Each artefact is lowered for its calls."""
    reader = CatalogReader(snapshot, names.resolve)
    callable_here = {i for i, k in project_kinds.items() if k in CALLABLE_KINDS}
    calls = {}
    for identity in sorted(callable_here):
        if reader.value(identity, "extractable"):
            artefact = lowering.lower_source(reader, identity)
            calls[identity] = {d for d in artefact.dependencies if d in callable_here and d != identity}
    return callgraph.closing_calls(calls)


def _project_kinds(snapshot: Snapshot, artefacts: list[str]) -> dict[str, str]:
    """The catalog kind of each artefact the run generates, which is what a dependency between them needs."""
    reader = CatalogReader(snapshot, names.resolve)
    found = {}
    for identity in artefacts:
        resolved = _resolve(reader, snapshot, identity)
        found[resolved] = reader.kind_of(resolved)
    return found


_origin = origin


def _semantic_settings(snapshot: Snapshot) -> dict:
    """The semantic settings the catalog snapshot and the engagement give (spec section 7), each with where it
    came from: read from the server, from a file, or assumed."""
    server = next(o for o in snapshot.objects if o.kind == "server")
    zone = server.fact("time_zone")
    databases = {}
    for o in sorted((o for o in snapshot.objects if o.kind == "database"), key=lambda o: o.identity):
        collation, level = o.fact("collation"), o.fact("compatibility_level", extractor.SOURCE)
        databases[o.identity] = {"default_collation": {"value": collation.value, "origin": _origin(collation)},
                                 "compatibility_level": {"value": level.value, "origin": _origin(level)}}
    language, datefirst, dateformat = extractor.language_facts(server)
    return {
        "databases": databases,
        "time_zone": {"value": zone.value, "origin": _origin(zone)},
        "datefirst": {"value": datefirst.value, "origin": _origin(datefirst)},
        "dateformat": {"value": dateformat.value, "origin": _origin(dateformat)},
        "language": {"value": language.value, "origin": _origin(language)},
        "transaction_mechanism": {"value": "compensating restore", "origin": "default (ADR 0002)"},
        "identity_mechanism": {"value": "write wrapper counters", "origin": "default (spec section 6)"},
    }


def _generate_artefact(snapshot: Snapshot, identity: str, differences: Catalogue, adjusted_names: target_names.Names,
             project_kinds: dict[str, str], closing: dict[str, frozenset[str]]) -> _Generated:
    """Lower, check, generate and run layer 1 for one artefact."""
    reader = CatalogReader(snapshot, names.resolve)
    found = _resolve(reader, snapshot, identity)
    kind = reader.kind_of(found)
    if kind not in GENERATED_KINDS:
        raise ValueError(f"{found} is a {kind}; only {', '.join(sorted(GENERATED_KINDS))} are generated so far")
    if not reader.value(found, "extractable"):
        raise ValueError(f"{found} is encrypted or unreadable: manual work, not handled yet")
    artefact, parsed = lowering.lower_source_with_tree(reader, found)   # a text that does not parse is divided, not rejected
    checker.require(artefact, lowering.columns_of(reader))
    dependencies = generator.Dependencies(
        kinds={dep: reader.kind_of(dep) for dep in artefact.dependencies if snapshot.has(dep)},
        generated={i for i, k in project_kinds.items() if k in CALLABLE_KINDS and i != found},
        closing=closing.get(found, frozenset()))
    generated = generator.generate(artefact, snapshot.id, TOOL_VERSION, differences, adjusted_names, dependencies,
                                   statement_effects.effect)
    checks = generator.check(artefact, generated)

    manual_nodes = _manual_by_node(artefact, generated.manual_items, generated.discarded)
    constructs = []
    for node in artefact.nodes():
        if vocabulary.part_of(node.kind) is None and node.kind not in REPORTED_KINDS:
            continue  # node kinds such as the view body are not constructs
        manual = manual_nodes.get(node.id)
        entry = {"node": node.id, "operation": node.kind, "source_position": str(node.span),
                 "status": report.CONSTRUCT_MANUAL if manual else report.CONSTRUCT_NOT_RECONCILED}
        if manual:
            entry["reason"], entry["manual_item"], waits_for = manual
            if waits_for:       # manual work only for want of something not built yet; the release gate looks here
                entry["waits_for"] = list(waits_for)
        if "scope_may_be_stale" in node.attrs:      # shown at the construct (spec section 4, item 5)
            entry["scope_may_be_stale"] = f"a scope barrier at {node.attrs['scope_may_be_stale']} comes before it"
        if node.id in generated.differences:
            entry["difference"] = generated.differences[node.id]
            entry["caveat"] = differences.difference(entry["difference"])
        constructs.append(entry)
    area = found.split(".")[1] if kind != "query_batch" else "batches"
    reads_setting = ("A likely secret in the source. Generated code shows this named setting in its place and "
                     "reads its value from the project's settings file, to be filled in at deployment.")
    unread_setting = ("A likely secret in the source. Generated code shows this named setting in its place; no "
                      "generated code needs its value, but the settings file lists it.")
    item = report.preview_artefact(
        name=found, artefact_type=kind, area=area, output=generated.relative_path,
        layer1=checks.to_json(), constructs=constructs,
        degradations=[{"kind": "assumption", "where": found, "text": text}
                      for text in [*artefact.assumptions, *generated.assumptions]],
        hints=[{**h, "status": report.HINT_NOT_APPLICABLE} for h in artefact.hints],
        global_temp_tables=report.global_temp_tables(artefact.body, treatment=global_temp.TREATMENT,
                                                     caveat=global_temp.CAVEAT),
        flags=[error_comparisons.flag(c) for c in error_comparisons.flagged(error_comparisons.find(parsed) if parsed is not None else [])]
              + report.single_writer_flags(artefact.body, text=generator.SINGLE_WRITER),
        secrets=[{"setting": name, "text": reads_setting if name in generated.settings_used else unread_setting}
                 for name in artefact.secret_settings],
        name_adjustments=generated.name_adjustments)
    return _Generated(artefact, reader, generated, checks, item)


def _manual_by_node(artefact: Artefact, items: list[generator.ManualItem],
                    discarded: tuple[str, ...] | list[str] = ()) -> dict[str, tuple[str, str, tuple[str, ...]]]:
    """node id -> (reason, manual item id, what the item waits for), for every node whose code the file does not
    hold. A node under the one that failed gets that item's reason; a node the failure replaced elsewhere in the
    query is reported as not generated because of it, and waits for what the item waits for. The most specific item
    wins."""
    nodes = {n.id: n for n in artefact.nodes()}
    found: dict[str, tuple[str, str, tuple[str, ...]]] = {}
    for root in discarded:       # a procedural function with manual work raises when called: none of its code runs
        under = {n.id for n in nodes[root].walk()}
        causes = [m for m in items if m.replaces in under]
        numbers = ", ".join(m.id[1:] for m in causes)
        waits = tuple(sorted({w for m in causes for w in m.waits_for}))
        for n in nodes[root].walk():
            found[n.id] = (f"its code is not generated: the function raises when called, because of manual work {numbers}",
                           causes[0].id, waits)
    for item in sorted(items, key=lambda m: -sum(1 for _ in nodes[m.replaces].walk())):
        for n in nodes[item.replaces].walk():
            found[n.id] = (f"its code is not generated, because of manual work {item.id[1:]} ({item.source_position})",
                           item.id, item.waits_for)
        for n in nodes[item.node].walk():
            found[n.id] = (item.reason, item.id, item.waits_for)
    return found
