"""Regenerate `migrt_spark/code_pages.json` from SQL Server: the code page of every collation
(`COLLATIONPROPERTY(name,'CodePage')`), and for pages 1252 and 1258 what every BMP code point becomes in a varchar. The
data is read from SQL Server, never derived from Python's or Spark's codecs. Run in the sandbox toolbox:

    docker compose -f sandbox/docker-compose.yml --profile tools run --no-deps --rm -T tools python tools/code_pages.py

A surrogate is not listed: it becomes `?`, one for each UTF-16 unit, which the library knows.
"""
from __future__ import annotations

import json
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine" / "src"))
from migrt.sources.sqlserver.connection import Connection          # noqa: E402  (found on the path just added)

OUTPUT = ROOT / "engine" / "src" / "migrt_spark" / "code_pages.json"
TABLES = {1252: "Latin1_General_CI_AS", 1258: "Vietnamese_CI_AS"}      # one collation of each page

CONVERSIONS = """WITH n AS (SELECT TOP 65536 ROW_NUMBER() OVER (ORDER BY (SELECT 1)) - 1 AS n
    FROM sys.all_objects a CROSS JOIN sys.all_objects b)
SELECT n, DATALENGTH(v) AS bytes, UNICODE(CONVERT(nvarchar(4), v)) AS held
FROM (SELECT n, CONVERT(varchar(4), NCHAR(n) COLLATE {collation}) AS v FROM n WHERE n NOT BETWEEN 55296 AND 57343) x
ORDER BY n"""


def main() -> None:
    with Connection(os.environ.get("MSSQL_HOST", "sqlserver"), 1433, "sa", os.environ["MSSQL_SA_PASSWORD"]) as server:
        collations: dict[str, list[str]] = {}
        for row in server.query("SELECT name, COLLATIONPROPERTY(name, 'CodePage') AS page FROM sys.fn_helpcollations()"):
            collations.setdefault(str(row["page"]), []).append(row["name"])
        tables = {}
        for page, collation in TABLES.items():
            rows = server.query(CONVERSIONS.format(collation=collation))
            if len(rows) != 65536 - 2048 or any(r["bytes"] != 1 for r in rows):
                raise RuntimeError(f"code page {page}: not one byte for each of the BMP's code points")
            best_fit = [(chr(r["n"]), chr(r["held"])) for r in rows if r["held"] != r["n"] and r["held"] != ord("?")]
            tables[str(page)] = {"held": "".join(chr(r["n"]) for r in rows if r["held"] == r["n"]),
                                 "best_fit_from": "".join(a for a, _ in best_fit),
                                 "best_fit_to": "".join(b for _, b in best_fit)}
    data = {"collations": {page: " ".join(sorted(names)) for page, names in sorted(collations.items(), key=lambda x: int(x[0]))},
            "tables": tables}
    OUTPUT.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {OUTPUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
