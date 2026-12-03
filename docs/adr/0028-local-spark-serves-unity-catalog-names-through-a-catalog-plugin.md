---
status: accepted
---

# Local Spark serves Unity Catalog's three-part names through a catalog plugin

Generated code names every table as Unity Catalog does, `catalog.schema.table` (one catalog for each source database, spec section 3). The sandbox's local Spark has one catalog, `spark_catalog`, whose Delta tables take a one-part schema, so the delivered code cannot read or write its tables there as written. Registering Delta's own catalog under a second name does not work: Spark 4.0.0 with Delta 4.0.0 fails every statement on it with `INTERNAL_ERROR`, because Delta's catalog only delegates when it is the session catalog (tested on 3 December 2026). The research on sandbox fidelity (finding T10) named two ways out and did not choose. We decided on a third: a small Spark catalog plugin of our own, `migrt.sandbox.ThreePartNames` ([`sandbox/spark-catalog`](../../sandbox/spark-catalog/)), registered once for each Unity Catalog catalog name the run needs. It serves `<catalog>.<schema>.<table>` as a Delta table of the session catalog, in a schema of its own for each catalog and schema (`uc_<length>_<catalog>_<schema>`, each part kept as it is when it holds only letters, digits and underscores, and otherwise written as `_x` and the hex of its UTF-8 bytes, so no two names meet). It changes names only: Delta reads and writes every table.

It is compiled against the pinned Spark's own jars when the toolbox image is built, with a JDK that the same step removes again, and the image gives its path as `MIGRT_SPARK_CATALOG_JAR`. The owner chose it on 3 December 2026, while building [issue #51](https://github.com/Bach-To-The-Future/data-migration/issues/51), the first ticket to run generated code against its tables.

## Considered options

- **The open-source Unity Catalog server, with its Spark connector** (the research's documented route). The most faithful to naming, and it keeps Unity Catalog's own rules. Rejected: it adds a service to the sandbox, and its releases pair with newer Delta than the 4.0.0 that Databricks Runtime 17.3 LTS pins, so it risks moving the pin.
- **Parameterise the catalog in generated code**, with each catalog's name taken from the project's settings at run time. A client could also map databases to catalogs at deployment. Rejected for now: it changes every generated file and the delivered project's settings before reconciliation can start, for a need no client has stated yet.
- **A stand-in for `ss.spark` in the runner** that maps names, as some engine tests do. The cheapest. Rejected: it puts a stand-in in the path that is judged, and SQL text passed to `spark.sql` would escape it.
- **A catalog plugin (chosen).** The delivered code runs unchanged, through Spark's own catalog interface, with no new service. The cost is about 200 lines of Java in the repository and a build step.

## Consequences

- **Delivered code is judged as written.** The PySpark runner, and later the final validator, register the plugin for each catalog the project's tables live in; nothing else changes. The final validator, which shares no code with the testing module, may use the plugin as it uses Spark itself: it is part of the sandbox, not of either judge.
- **An error Spark raises names a table by its encoded name.** That is the name itself unless the name holds a character other than a letter, a digit or `_`, which Unity Catalog allows and the session catalog does not.
- **Only names are reproduced.** Unity Catalog's governance, permissions and Databricks' multi-statement transactions are not, as before (research findings T8 and T10).
- **The plugin follows Spark's catalog interface.** A new Spark version pinned for a new runtime may need it changed; the image build compiles it with warnings as errors, so a change in the interface fails the build, not a run.
