"""copy_tsv: no DuckDB column type lets a raw tab, CR or LF into a TSV cell
(monarch-initiative/monarch-ingest#734), in either serialization mode."""

import duckdb
import pytest

from koza.graph_operations.utils import copy_tsv

T = "a\tb\nc\rd"


@pytest.fixture
def conn():
    c = duckdb.connect()
    c.execute("CREATE TYPE mood AS ENUM ('UNMAPPED', 'x\ty')")
    c.execute(
        """
        CREATE TABLE t AS SELECT
            $t AS s,
            'x\ty'::mood AS en,
            'UNMAPPED'::mood AS en_map,
            union_value(v := $t) AS u,
            [$t, 'z']::VARCHAR[2] AS arr,
            [$t, NULL, 'z'] AS l,
            [1, 2] AS nums,
            [['p', $t]] AS ll,
            {'k': $t} AS st,
            map(['k'], [$t]) AS m,
            '{"k":\n\t1}'::JSON AS j,
            NULL::VARCHAR AS empty,
            7 AS n,
            DATE '2026-01-02' AS d
        """,
        {"t": T},
    )
    return c


def _cells(path):
    content = path.read_bytes().decode("utf-8")
    assert "\r" not in content
    lines = content.rstrip("\n").split("\n")
    assert len(lines) == 2
    header, row = lines[0].split("\t"), lines[1].split("\t")
    assert len(row) == len(header)
    return dict(zip(header, row, strict=True))


def test_copy_tsv_sanitizes_every_type(conn, tmp_path):
    out = tmp_path / "t.tsv"
    copy_tsv(conn, "t", out)
    cells = _cells(out)
    assert cells["s"] == "a b c d"
    assert cells["en"] == "x y"
    assert cells["en_map"] == "UNMAPPED"
    assert cells["u"] == "a b c d"
    assert cells["arr"] == "[a b c d, z]"
    assert cells["l"] == "[a b c d, NULL, z]"
    assert cells["nums"] == "[1, 2]"
    assert cells["n"] == "7"
    assert cells["d"] == "2026-01-02"
    assert cells["empty"] == ""
    assert "\t" not in cells["j"] and cells["j"].replace('""', '"').strip('"') == '{"k":  1}'


def test_copy_tsv_kgx_lists(conn, tmp_path):
    out = tmp_path / "t.tsv"
    copy_tsv(conn, "t", out, kgx_lists=True)
    cells = _cells(out)
    assert cells["s"] == "a b c d"
    assert cells["en_map"] == "UNMAPPED"  # an ENUM label containing MAP is not a nested type
    assert cells["arr"] == "a b c d|z"
    assert cells["nums"] == "1|2"
    # nested values become JSON, which escapes the breaks instead of replacing them
    st_json = cells["st"].replace('""', '"').strip('"')
    assert conn.execute("SELECT json_extract_string(?, '$.k')", [st_json]).fetchall() == [(T,)]


def test_copy_tsv_where_and_query(conn, tmp_path):
    out = tmp_path / "t.tsv"
    copy_tsv(conn, "(SELECT s, n FROM t)", out, where="n = 7")
    assert _cells(out) == {"s": "a b c d", "n": "7"}
