"""The support library's code page conversion (issues #257 and #258): `code_pages`, `ss.twin.to_string` and
`ss.columns.to_code_page` give the text SQL Server holds when text becomes a varchar. SQL Server is the oracle for every
expected value; the strings tried are inputs only. Criteria 1 and 6, and the library's side of criterion 3."""
from __future__ import annotations

import importlib.resources
import json
import pathlib
import re
import tomllib

import pytest

import migrt_spark as lib
from conftest import sa_connection

ROOT = pathlib.Path(__file__).parents[2]
PYPROJECT = pathlib.Path(__file__).parents[1] / "pyproject.toml"
# A collation of each code page the library converts to.
PAGES = {1252: "SQL_Latin1_General_CP1_CI_AS", 1258: "Vietnamese_CI_AS"}
UNSUPPORTED_PAGES = [437, 850, 874, 932, 936, 1250, 1251, 1253, 1257]
SUPPLEMENTARY = ["\U0001f600", "\U00020000", "\U0001d11e", "a\U0001f600b"]
# Best fits, `?`, characters only one of the two pages holds, combining marks and surrogate pairs.
STRINGS = [None, "", " ", "abc", "abŁ", "abã", "abõ", "abŠ", "abþ", "đab", "ΩĀā", "日本語", "ſ‐ −", "a\U0001f600b",
           "\U0001f600\U0001f600", "Łódź  ", "ơưăâê", "a\u0301\u0309", "€™œ", "\x00\x01\t\n\x7f", "ＡＢＣ１２３", "Việt Nam"]


def nliteral(text: str) -> str:
    return "N'" + text.replace("'", "''") + "'"


@pytest.fixture(scope="module", params=sorted(PAGES))
def every_character(request) -> tuple[int, dict[str, str]]:
    """(page, character -> what SQL Server holds for it in a varchar of the page), for every BMP code point but the
    surrogates, and some supplementary strings."""
    page = request.param
    collation = PAGES[page]
    with sa_connection() as conn:
        rows = conn.query(
            f"SELECT n, CAST(CAST(NCHAR(n) COLLATE {collation} AS varchar(4)) AS nvarchar(4)) AS v FROM "
            "(SELECT TOP (65536) ROW_NUMBER() OVER (ORDER BY (SELECT NULL)) - 1 AS n FROM sys.all_columns a CROSS JOIN "
            "sys.all_columns b) t WHERE n NOT BETWEEN 55296 AND 57343")
        held = {chr(r["n"]): r["v"] for r in rows}
        assert len(held) == 65536 - 2048
        for text in SUPPLEMENTARY:
            [row] = conn.query(f"SELECT CAST(CAST({nliteral(text)} COLLATE {collation} AS varchar(20)) AS nvarchar(20)) AS v")
            held[text] = row["v"]
    return page, held


def wrong(expected: dict, actual: dict) -> None:
    found = [(k, v, actual.get(k)) for k, v in expected.items() if actual.get(k) != v]
    assert not found, (f"{len(found)} of {len(expected)} differ from SQL Server; first (value, SQL Server, library): "
                       f"{found[:8]!r}")


# ---------------------------------------------------------------- 1: conversion

def test_257_c1_code_page_of_every_collation_is_sql_servers():
    from migrt_spark import code_pages

    with sa_connection() as conn:
        rows = conn.query("SELECT name, COLLATIONPROPERTY(name, 'CodePage') AS p FROM sys.fn_helpcollations()")
    expected = {r["name"]: r["p"] for r in rows}
    assert len(expected) > 1000

    wrong(expected, {n: code_pages.code_page(n) for n in expected})
    wrong(expected, {n: code_pages.code_page(n.lower()) for n in expected})
    wrong(expected, {n: code_pages.code_page(n.upper()) for n in expected})
    for unknown in ("", "nope", "Latin1_General_CI", "SQL_Latin1_General_CP1_CI_AS_UTF8", "Vietnamese"):
        assert code_pages.code_page(unknown) is None, unknown


def test_257_c1_the_code_page_data_is_in_the_package_and_listed_in_package_data():
    data = importlib.resources.files("migrt_spark").joinpath("code_pages.json")
    assert data.is_file()
    assert json.loads(data.read_text(encoding="utf-8"))
    listed = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["tool"]["setuptools"]["package-data"]["migrt_spark"]
    assert "code_pages.json" in listed


def test_257_c1_convert_gives_sql_servers_text_for_every_code_point(every_character):
    from migrt_spark import code_pages

    page, held = every_character
    wrong(held, {c: code_pages.convert(c, page) for c in held})
    # One long string converts as its characters do: nothing depends on the neighbours.
    assert code_pages.convert("".join(held), page) == "".join(held.values())
    assert code_pages.convert("", page) == ""


@pytest.mark.slow
def test_257_c1_the_twin_gives_sql_servers_text_for_every_code_point_and_keeps_null(duo, every_character):
    page, held = every_character
    twin = duo.session().twin

    wrong(held, {c: twin.to_string(c, length=None, unit="bytes", code_page=page) for c in held})
    assert twin.to_string(None, length=None, unit="bytes", code_page=page) is None


@pytest.mark.slow
def test_257_c1_the_column_helper_gives_sql_servers_text_for_every_code_point_and_keeps_null(duo, every_character):
    page, held = every_character
    columns = duo.session().columns
    values = [*held, "".join(list(held)[:3000]), "", None]
    expected = dict(enumerate([*held.values(), "".join(list(held.values())[:3000]), "", None]))
    frame = duo.spark.createDataFrame(list(enumerate(values)), "id int, t string")

    by_column = {r[0]: r[1] for r in frame.select("id", columns.to_code_page(frame["t"], code_page=page)).collect()}
    by_name = {r[0]: r[1] for r in frame.select("id", columns.to_code_page("t", code_page=page)).collect()}

    wrong(expected, by_column)
    wrong(expected, by_name)


def test_257_c1_utf8_keeps_everything_and_another_page_converts_only_ascii():
    from migrt_spark import code_pages

    for text in STRINGS[1:]:
        assert code_pages.convert(text, 65001) == text
    ascii_text = "".join(map(chr, range(128)))
    for page in UNSUPPORTED_PAGES:
        assert code_pages.convert(ascii_text, page) == ascii_text
        for text in ("abŁ", "é", "Привет", "a\U0001f600"):
            with pytest.raises(lib.UnsupportedCollation):
                code_pages.convert(text, page)


# ---------------------------------------------------------------- 3: the twin cuts and pads what was converted

@pytest.mark.slow
def test_257_c3_the_twin_converts_then_cuts_and_pads_as_sql_server_does(duo):
    twin = duo.session().twin
    types = [("varchar", 1), ("varchar", 3), ("char", 5), ("varchar", 40)]
    found = []
    for page, collation in PAGES.items():
        for text in STRINGS:
            if text is not None and "\x00" in text:                  # a NUL cannot be written in a batch
                continue
            source = "CAST(NULL AS nvarchar(40))" if text is None else nliteral(text)
            for kind, length in types:
                [row] = duo.tsql(f"SELECT CAST(CAST({source} COLLATE {collation} AS {kind}({length})) AS "
                                 f"nvarchar({length})) AS v")
                actual = twin.to_string(text, length=length, unit="bytes", fixed=kind == "char", code_page=page)
                if actual != row["v"]:
                    found.append((page, kind, length, text, row["v"], actual))
    assert not found, f"{len(found)} differ; first (page, type, length, value, SQL Server, twin): {found[:8]!r}"


@pytest.mark.slow
def test_257_c3_the_twin_refuses_what_it_cannot_convert(duo):
    twin = duo.session().twin
    with pytest.raises(ValueError):
        twin.to_string("abc", length=3, unit="bytes")
    for text in ("abc", "abŁ"):
        with pytest.raises(lib.UnsupportedCollation):
            twin.to_string(text, length=3, unit="bytes", code_page=65001)
    assert twin.to_string("abŁ\U0001f600", length=None, unit="bytes", code_page=65001) == "abŁ\U0001f600"
    for page in (1250, 1251, 932):
        assert twin.to_string("abcdef", length=3, unit="bytes", code_page=page) == "abc"
        assert twin.to_string("ab", length=4, unit="bytes", fixed=True, code_page=page) == "ab  "
        with pytest.raises(lib.UnsupportedCollation):
            twin.to_string("abé", length=None, unit="bytes", code_page=page)


# ---------------------------------------------------------------- 6: the manifest and the catalogue

def test_257_c6_the_manifest_records_the_column_helper():
    [entry] = [e for e in lib.api_manifest()["helpers"] if e["name"] == "to_code_page"]

    assert entry["family"] == "string" and entry["version"] == "1.0.0"
    assert "2.15" in entry["differences"]
    assert entry["signature"].strip() and entry["meaning"].strip()
    assert lib.helper_version("to_code_page") == "1.0.0"


@pytest.mark.parametrize("path", ["docs/spec/annex-c-differences-sql-server.md", "docs/spec/annex-d-differences-pyspark.md",
                                  "docs/research/tsql-spark-silent-differences.md"])
def test_257_c6_difference_2_15_is_in_the_annexes_and_the_research_catalogue(path):
    rows = re.findall(r"^\| 2\.15 \|.*$", (ROOT / path).read_text(encoding="utf-8"), re.M)

    assert len(rows) == 1, path
    assert re.search(r"code page|varchar", rows[0], re.I), rows[0]


def test_257_c6_difference_2_15_is_in_both_halves_of_the_catalogue():
    from migrt.sources.sqlserver import differences as source
    from migrt.targets.pyspark import differences as target

    assert "2.15" in source.half() and "2.15" in target.half()
