# syntax=docker/dockerfile:1
# CI builds this once per change into GitHub's container registry and pulls it otherwise
# (.github/workflows/sandbox.yml, engine/README.md); its tag is tools/ci_paths.py's image_tag.

# The .NET libraries the engine loads through pythonnet (ScriptDom, Microsoft.Data.SqlClient),
# published in a build stage so the toolbox carries only the runtime and the assemblies.
FROM mcr.microsoft.com/dotnet/sdk:10.0 AS dotnet-libs
COPY dotnet/toolbox-libs.csproj /src/
RUN dotnet publish /src/toolbox-libs.csproj -c Release -o /out

# Pinned to Databricks Runtime 17.3 LTS: Spark 4.0.0, Delta 4.0.0, JDK 17, Python 3.12.
FROM python:3.12-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends openjdk-17-jre-headless procps \
    && rm -rf /var/lib/apt/lists/*

ENV JAVA_HOME=/usr/lib/jvm/java-17-openjdk-amd64 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DEFAULT_TIMEOUT=120 \
    PIP_RETRIES=10

# PySpark is a 430 MB download; it gets its own layer so a later change does not repeat it.
RUN pip install pyspark==4.0.0
RUN pip install delta-spark==4.0.0 pymssql==2.4.4

# Fetch the Delta jars once at build time so sessions start offline. Ivy resolves them into a
# BuildKit cache mount that outlives the build, so a rebuild finds them there instead of on Maven,
# and a failed download is retried, so one flaky fetch does not fail the build (issue #156).
# The resolved directory is then copied to Spark's default Ivy directory in the image: Spark 4.0
# names it after its Ivy version (~/.ivy2.5.2), so it moves when the pinned Spark does.
# CI keeps the cache mount in GitHub's Actions cache (.github/workflows/sandbox.yml).
RUN --mount=type=cache,id=migrt-delta-ivy,target=/var/cache/migrt-ivy,sharing=locked \
    for attempt in 1 2 3 4 5; do \
      python -c "from delta import configure_spark_with_delta_pip; from pyspark.sql import SparkSession; \
b = SparkSession.builder.master('local[1]').config('spark.jars.ivy', '/var/cache/migrt-ivy') \
  .config('spark.sql.extensions', 'io.delta.sql.DeltaSparkSessionExtension') \
  .config('spark.sql.catalog.spark_catalog', 'org.apache.spark.sql.delta.catalog.DeltaCatalog'); \
s = configure_spark_with_delta_pip(b).getOrCreate(); s.sql('select 1').collect(); s.stop()" && break; \
      if [ "$attempt" = 5 ]; then echo "the Delta jars could not be fetched after 5 attempts" >&2; exit 1; fi; \
      echo "fetching the Delta jars failed (attempt $attempt of 5); retrying in $((attempt * 20)) s" >&2; \
      sleep $((attempt * 20)); \
    done \
    && cp -a /var/cache/migrt-ivy /root/.ivy2.5.2

# The proof that sessions start offline: with no network at all, a Delta session starts from the
# jars above at Spark's default Ivy directory.
RUN --network=none python -c "from delta import configure_spark_with_delta_pip; from pyspark.sql import SparkSession; \
b = SparkSession.builder.master('local[1]').config('spark.driver.host', '127.0.0.1') \
  .config('spark.sql.extensions', 'io.delta.sql.DeltaSparkSessionExtension') \
  .config('spark.sql.catalog.spark_catalog', 'org.apache.spark.sql.delta.catalog.DeltaCatalog'); \
s = configure_spark_with_delta_pip(b).getOrCreate(); s.sql('select 1').collect(); s.stop()"

# Microsoft's ODBC driver and pyodbc, kept only as the test record of issue 34 (spec section 18);
# the product's SQL Server client is Microsoft.Data.SqlClient, below. pymssql stays for the corpus tools.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl gnupg ca-certificates \
    && curl -fsSL https://packages.microsoft.com/keys/microsoft.asc | gpg --dearmor -o /usr/share/keyrings/microsoft-prod.gpg \
    && curl -fsSL https://packages.microsoft.com/config/debian/12/prod.list -o /etc/apt/sources.list.d/mssql-release.list \
    && apt-get update \
    && ACCEPT_EULA=Y apt-get install -y --no-install-recommends msodbcsql18 unixodbc \
    && rm -rf /var/lib/apt/lists/*
RUN pip install pyodbc==5.2.0

# The .NET runtime (MIT) for pythonnet, pinned, with ICU for SqlClient's globalisation.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libicu72 \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL https://dot.net/v1/dotnet-install.sh -o /tmp/dotnet-install.sh \
    && bash /tmp/dotnet-install.sh --runtime dotnet --version 10.0.12 --install-dir /usr/share/dotnet \
    && rm /tmp/dotnet-install.sh
COPY --from=dotnet-libs /out /opt/migrt/dotnet
ENV DOTNET_ROOT=/usr/share/dotnet \
    MIGRT_DOTNET_LIBS=/opt/migrt/dotnet

# The engine's own dependencies: pythonnet for ScriptDom and SqlClient, psycopg for the
# Postgres control database, pyflakes for layer-1 lint, pytest for the engine's tests and
# pytest-xdist (MIT) to run its slow tests in parallel.
RUN pip install pythonnet==3.2.1 "psycopg[binary]==3.3.8" pyflakes==4.1.0 pytest==9.0.3 pytest-xdist==3.8.0

# Type checking for the engine (MIT); the nodejs extra bundles the Node runtime it needs,
# fetched here so checks run offline.
RUN pip install "pyright[nodejs]==1.1.414" && pyright --version

# The catalog that gives local Spark Unity Catalog's three-part names (ADR 0028), compiled against the pinned Spark's
# own jars with a JDK that is removed again in the same step.
COPY spark-catalog/src /opt/migrt/spark-catalog/src
RUN apt-get update \
    && apt-get install -y --no-install-recommends openjdk-17-jdk-headless \
    && jars="$(python -c 'import os, pyspark; print(os.path.join(os.path.dirname(pyspark.__file__), "jars"))')" \
    && mkdir /tmp/classes \
    && javac --release 17 -Xlint:all,-path -Werror -cp "$jars/*" -d /tmp/classes $(find /opt/migrt/spark-catalog/src -name '*.java') \
    && jar cf /opt/migrt/migrt-spark-catalog.jar -C /tmp/classes . \
    && apt-get purge -y openjdk-17-jdk-headless && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/* /tmp/classes
ENV MIGRT_SPARK_CATALOG_JAR=/opt/migrt/migrt-spark-catalog.jar
