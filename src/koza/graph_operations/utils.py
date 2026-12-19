"""
Shared utilities for graph operations using DuckDB.
"""

import os
import re
import time
from pathlib import Path

import duckdb
from duckdb.sqltypes import DuckDBPyType
from loguru import logger

from koza.model.graph_operations import (
    DatabaseStats,
    FileLoadResult,
    FileSpec,
    KGXFileType,
    KGXFormat,
    OperationSummary,
)
from koza.graph_operations.schema_utils import get_multivalued_columns


# Storage format for the graph files koza writes. duckdb 2 otherwise writes a
# format no 1.x release can open; the 1.4 format keeps a graph built under 2.x
# readable by every supported duckdb (>=1.4.2). Applies when a file is created.
DUCKDB_STORAGE_CONFIG = {"storage_compatibility_version": "v1.4.0"}

# Env var capping DuckDB's memory (e.g. "20GB") for every connection koza opens.
# DuckDB defaults to 80% of RAM, which a full graph operation can reach on a
# small host; under a cap it spills to disk instead.
DUCKDB_MEMORY_LIMIT_ENV = "DUCKDB_MEMORY_LIMIT"


def apply_memory_limit(conn: duckdb.DuckDBPyConnection) -> None:
    """Set memory_limit on `conn` from DUCKDB_MEMORY_LIMIT, if it is set."""
    limit = os.environ.get(DUCKDB_MEMORY_LIMIT_ENV)
    if limit:
        conn.execute("SET memory_limit = '{}'".format(limit.replace("'", "''")))


# Characters that must never appear raw inside a TSV cell: a tab adds a field,
# and CR/LF split the row. DuckDB's CSV writer would quote such cells (RFC 4180),
# but KGX TSV consumers routinely read line by line and split on tabs, so koza's
# graph TSV output (merge, export, split, node/edge example reports) replaces
# each of them with a single space instead. All of it goes through `copy_tsv`.
_TSV_BREAK_CHARS = "[\\t\\r\\n]"

# DuckDB type ids whose text form can never contain a tab, CR or LF.
_NO_TEXT_TYPE_IDS = frozenset(
    {
        "boolean",
        "tinyint",
        "smallint",
        "integer",
        "bigint",
        "hugeint",
        "utinyint",
        "usmallint",
        "uinteger",
        "ubigint",
        "uhugeint",
        "float",
        "double",
        "decimal",
        "date",
        "time",
        "time with time zone",
        "timestamp",
        "timestamp with time zone",
        "timestamp_s",
        "timestamp_ms",
        "timestamp_ns",
        "interval",
        "uuid",
        "blob",
        "bit",
    }
)
_NESTED_TYPE_IDS = frozenset({"list", "array", "struct", "map", "union"})


def _strip_tsv_breaks(expr: str) -> str:
    return f"regexp_replace({expr}, '{_TSV_BREAK_CHARS}', ' ', 'g')"


def _list_child(dtype: DuckDBPyType) -> tuple[DuckDBPyType, str]:
    """Element type of a LIST or fixed-size ARRAY, and the type to cast the column
    to so list functions apply (arrays are cast to the equivalent list)."""
    if dtype.id == "list":
        return dtype.child, str(dtype)
    base = str(dtype).rsplit("[", 1)[0]  # VARCHAR[2] -> VARCHAR
    return duckdb.type(base), f"{base}[]"


def tsv_column_expr(name: str, dtype: DuckDBPyType, kgx_lists: bool = False) -> str:
    """Project one column for a TSV COPY so no cell contains a raw tab, CR or LF.

    In scalar values and list elements each of those characters becomes a single
    space. Other nested values (structs, maps, unions, lists of lists) are
    sanitized in their text form, or, with ``kgx_lists``, written as JSON, which
    escapes them instead.

    Args:
        name: Column name.
        dtype: DuckDB type of the column (e.g. from ``relation.types``).
        kgx_lists: If True, also apply the KGX serialization policy used by
            `koza export`: scalar lists are ``|``-joined and nested objects are
            written as JSON. If False, values keep the text form DuckDB's CSV
            writer gives them (e.g. ``[a, b]`` for a list) and are only sanitized.
    """
    q = '"{}"'.format(name.replace('"', '""'))
    tid = dtype.id
    if tid in _NO_TEXT_TYPE_IDS:
        return q
    if tid in ("list", "array"):
        child, list_type = _list_child(dtype)
        as_list = q if tid == "list" else f"CAST({q} AS {list_type})"
        if child.id in _NESTED_TYPE_IDS:
            inner = f"to_json({q})" if kgx_lists else f"CAST({q} AS VARCHAR)"
            return f"{_strip_tsv_breaks(inner)} AS {q}"
        if kgx_lists:
            joined = f"array_to_string(CAST({as_list} AS VARCHAR[]), '|')"
            return f"{_strip_tsv_breaks(joined)} AS {q}"
        if child.id in _NO_TEXT_TYPE_IDS:
            return q
        return f"list_transform(CAST({as_list} AS VARCHAR[]), lambda x: {_strip_tsv_breaks('x')}) AS {q}"
    if tid in _NESTED_TYPE_IDS:
        inner = f"to_json({q})" if kgx_lists else f"CAST({q} AS VARCHAR)"
        return f"{_strip_tsv_breaks(inner)} AS {q}"
    # VARCHAR, JSON, ENUM and anything else: sanitize its text form.
    return f"{_strip_tsv_breaks(f'CAST({q} AS VARCHAR)')} AS {q}"


def tsv_select_list(conn: duckdb.DuckDBPyConnection, relation: str, kgx_lists: bool = False) -> str:
    """Build the SELECT list for writing `relation` (a table name or a
    parenthesized query) to TSV, with every column passed through `tsv_column_expr`."""
    rel = conn.sql(f"SELECT * FROM {relation}")
    return ", ".join(tsv_column_expr(n, t, kgx_lists=kgx_lists) for n, t in zip(rel.columns, rel.types, strict=True))


def copy_tsv(
    conn: duckdb.DuckDBPyConnection,
    relation: str,
    output_path: str | Path,
    where: str | None = None,
    kgx_lists: bool = False,
) -> None:
    """Write `relation` (a table name or a parenthesized query) to a TSV file
    with a header, so that no cell holds a raw tab, CR or LF (see `tsv_column_expr`)."""
    select = tsv_select_list(conn, relation, kgx_lists=kgx_lists)
    where_sql = f" WHERE {where}" if where else ""
    # FORMAT CSV so the format is authoritative regardless of the file suffix.
    conn.execute(
        f"COPY (SELECT {select} FROM {relation}{where_sql}) TO '{output_path}' (FORMAT CSV, HEADER, DELIMITER '\\t')"
    )


def _generate_multivalued_select(
    conn: duckdb.DuckDBPyConnection,
    temp_table: str,
    multivalued_columns: set[str],
    force_single_valued: set[str],
) -> str:
    """
    Generate a SELECT statement that transforms pipe-delimited multivalued fields into arrays.

    Args:
        conn: DuckDB connection
        temp_table: Name of temporary table to read from
        multivalued_columns: Set of column names that should be converted to arrays
        force_single_valued: Set of column names the caller has opted into
            single-valued collapse (array -> first element). Empty by default,
            so Biolink-multivalued slots are preserved as arrays.

    Returns:
        SQL SELECT statement with appropriate column transformations
    """
    # Get column names from the temporary table
    columns_result = conn.execute(f"DESCRIBE {temp_table}").fetchall()

    # Build SELECT clause with conditional column transformation
    select_parts = []
    for col_name, col_type, *_ in columns_result:
        if col_name in force_single_valued and col_type == "VARCHAR[]":
            # Flatten array to single value for fields the caller opted into
            # single-valued (e.g., JSONL has category as ["biolink:X"] and the
            # caller wants "biolink:X"). Only the first element is kept.
            select_parts.append(f"""
                CASE
                    WHEN "{col_name}" IS NULL OR len("{col_name}") = 0 THEN NULL
                    ELSE "{col_name}"[1]
                END as "{col_name}" """.strip())
        elif col_name in multivalued_columns and col_type == "VARCHAR":
            # Split pipe-delimited values into arrays, handle empty/null values
            select_parts.append(f"""
                CASE
                    WHEN "{col_name}" IS NULL OR trim("{col_name}") = '' THEN NULL
                    ELSE list_filter(string_split(trim("{col_name}"), '|'), lambda x: trim(x) != '')
                END as "{col_name}" """.strip())
        else:
            # Keep as-is
            select_parts.append(f'"{col_name}"')

    return ", ".join(select_parts)


def _injected_columns(generate_provided_by: bool) -> set[str]:
    """The columns the loader injects (`file_source`, optionally `provided_by`).

    These must be stripped from the input if it already supplies them, or
    DuckDB's UNION ALL BY NAME auto-renames the duplicates (file_source_1 etc).
    """
    injected = {"file_source"}
    if generate_provided_by:
        injected.add("provided_by")
    return injected


def _format_exclude(present: set[str], file_path: Path | None = None) -> str:
    """Render the EXCLUDE clause for whichever injected columns are present."""
    if not present:
        return ""
    for col in sorted(present):
        logger.debug(f"Excluding existing {col!r} column from {file_path}")
    return f" EXCLUDE ({', '.join(sorted(present))})"


def _injected_exclude_from_slots(slots: list[str], generate_provided_by: bool) -> str:
    """EXCLUDE clause derived from an explicit slot list — without reading the file.

    With an explicit `read_json(columns=...)` the read's schema *is* the slot
    list, so the injected-column collisions can be computed from the slots alone.
    Skipping the DESCRIBE probe this way means `load_file` touches the input
    exactly once on the explicit-schema path — which is what lets it read a
    non-seekable stream (a FIFO fed by `tar -xO …`), so a compressed release can
    be loaded without first extracting its multi-GB JSONL to disk.
    """
    present = set(slots) & _injected_columns(generate_provided_by)
    return _format_exclude(present)


def _build_injected_columns_exclude(
    conn: duckdb.DuckDBPyConnection,
    read_stmt: str,
    file_path: Path,
    generate_provided_by: bool,
) -> str:
    """EXCLUDE clause for an inferred-schema read: DESCRIBE the input to find
    which injected columns it already supplies.

    This reads the file. When an explicit slot list is known, use
    `_injected_exclude_from_slots` instead — it computes the same result without
    the extra read.
    """
    injected = _injected_columns(generate_provided_by)
    try:
        schema_result = conn.execute(f"DESCRIBE SELECT * FROM {read_stmt}").fetchall()
        present = {row[0] for row in schema_result} & injected
    except Exception as e:
        logger.debug(f"Could not detect schema for {file_path}: {e}")
        return ""
    return _format_exclude(present, file_path)


_SLOT_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _jsonl_explicit_columns_clause(file_spec: FileSpec) -> str | None:
    """Build a `columns={...}` clause from file_spec.slots for JSONL.

    Returns None when no slots are specified — caller falls back to schema
    inference. Imports are local to avoid pulling biolink into the import
    graph for the no-slots path.
    """
    if not file_spec.slots:
        return None
    from .graph_schema import (
        ASSOCIATION_ROOT,
        ENTITY_ROOT,
        discover_declared_outputs,
        duckdb_columns_for_slots,
        load_biolink_schemaview,
    )
    root_class = (
        ASSOCIATION_ROOT
        if file_spec.file_type == KGXFileType.EDGES
        else ENTITY_ROOT
    )
    class_label = "Association" if file_spec.file_type == KGXFileType.EDGES else "Entity"
    declared_outputs = discover_declared_outputs().get(class_label, {})
    cols = duckdb_columns_for_slots(
        slots=list(file_spec.slots),
        root_class=root_class,
        biolink_schemaview=load_biolink_schemaview(),
        declared_outputs=declared_outputs,
    )
    # Guard against SQL injection at the emitter rather than relying on
    # upstream validation. In the strict-reject path slot names come from
    # the Biolink pool / KOZA_INGEST_EXTRAS / declared_outputs and are
    # already constrained, but a permissive caller could supply arbitrary
    # identifiers.
    for slot_name in cols:
        if not _SLOT_NAME_RE.fullmatch(slot_name):
            raise ValueError(
                f"slot name {slot_name!r} contains characters disallowed in a "
                f"DuckDB identifier; refusing to interpolate into SQL"
            )
    return "{" + ", ".join(f"'{k}': '{v}'" for k, v in cols.items()) + "}"


def get_duckdb_read_statement(file_spec: FileSpec, sample_size: int | None = None) -> str:
    """
    Generate DuckDB read statement for the given file spec.

    Args:
        file_spec: FileSpec with path and format information
        sample_size: Optional sample size for JSONL schema inference (-1 for full scan).
            Ignored when file_spec.slots is set (explicit schema bypasses inference).

    Returns:
        DuckDB read statement string
    """
    file_path_str = str(file_spec.path)
    format_type = file_spec.format

    if format_type == KGXFormat.TSV:
        return f"read_csv('{file_path_str}', delim='\\t', header=true, all_varchar=true)"
    elif format_type == KGXFormat.JSONL:
        # convert_strings_to_integers=false prevents DuckDB from inferring UUID-like strings as INT128
        columns_clause = _jsonl_explicit_columns_clause(file_spec)
        if columns_clause is not None:
            # Explicit schema: skip inference entirely. sample_size is moot.
            return (
                f"read_json('{file_path_str}', columns={columns_clause}, "
                f"format='newline_delimited', convert_strings_to_integers=false)"
            )
        if sample_size is not None:
            return f"read_json('{file_path_str}', format='newline_delimited', convert_strings_to_integers=false, sample_size={sample_size})"
        return f"read_json('{file_path_str}', format='newline_delimited', convert_strings_to_integers=false)"
    elif format_type == KGXFormat.PARQUET:
        return f"read_parquet('{file_path_str}')"
    else:
        raise ValueError(f"Unsupported format: {format_type}")


def sql_string_list(values: list[str]) -> str:
    """Render strings as a SQL list body (``'a', 'b'``), single-quote-escaped."""
    return ", ".join("'" + v.replace("'", "''") + "'" for v in values)


def table_columns(conn: duckdb.DuckDBPyConnection, table: str, catalog: str | None = None) -> dict[str, str]:
    """{lowercased column name: type} of `table` in `catalog` (default: the current database), or
    ``{}`` when there is no such table. Matched case-insensitively, as DuckDB resolves identifiers."""
    catalog_test = "table_catalog = ?" if catalog else "table_catalog = current_database()"
    params = ([catalog] if catalog else []) + [table]
    rows = conn.execute(
        "SELECT column_name, data_type FROM information_schema.columns "
        f"WHERE {catalog_test} AND table_schema = 'main' AND lower(table_name) = lower(?)",
        params,
    ).fetchall()
    return {name.lower(): data_type for name, data_type in rows}


# The columns a table shared by several annotation-IC corpora must have.
SHARED_IC_COLUMNS = {"corpus": "VARCHAR", "term": "VARCHAR", "ic": "DOUBLE"}


def check_shared_ic_table(table: str, columns: dict[str, str]) -> None:
    """Raise unless `columns` (from `table_columns`) has a shared IC table's columns and types."""
    wrong = [f"{name} {kind}" for name, kind in SHARED_IC_COLUMNS.items() if columns.get(name) != kind]
    if wrong:
        found = ", ".join(f"{name} {kind}" for name, kind in columns.items())
        raise ValueError(f"{table} is not a shared (corpus, term, ic) table: needs {', '.join(wrong)}; has {found}")


def curie_prefix_filter(column: str, prefixes: list[str] | None) -> str:
    """``AND (starts_with(col, 'P1:') OR ...)`` for CURIE prefixes (colon optional), or ``""`` when none."""
    if not prefixes:
        return ""
    tests = " OR ".join(f"starts_with({column}, {sql_string_list([p.rstrip(':') + ':'])})" for p in prefixes)
    return f" AND ({tests})"


def category_membership_filter(conn: duckdb.DuckDBPyConnection, table: str, categories: list[str],
                               column: str = "category") -> str:
    """SQL predicate testing `column` against `categories`.

    `category` may be single-valued (VARCHAR) or multivalued (VARCHAR[], koza's
    default for Biolink-multivalued slots), so this inspects the column type and
    returns a scalar ``IN`` test or a ``list_has_any`` test on the array.
    """
    col_type = conn.execute(
        "SELECT data_type FROM information_schema.columns WHERE table_name = ? AND column_name = ?",
        [table, column],
    ).fetchone()
    body = sql_string_list(categories)
    if col_type and col_type[0].endswith("[]"):
        return f"list_has_any({column}, [{body}])"
    return f"{column} IN ({body})"


class GraphDatabase:
    """
    DuckDB connection manager for graph operations using Pydantic models.
    """

    def __init__(self, db_path: Path | None = None, read_only: bool = False):
        """
        Initialize GraphDatabase.

        Args:
            db_path: Path to persistent database file. If None, uses in-memory database.
            read_only: If True, open database in read-only mode. This allows multiple
                      concurrent readers and is required for parallel read operations.
        """
        self.db_path = db_path
        self.read_only = read_only
        if db_path and not read_only:
            self.conn = duckdb.connect(str(db_path), config=DUCKDB_STORAGE_CONFIG)
        else:
            self.conn = duckdb.connect(str(db_path) if db_path else ":memory:", read_only=read_only)
        apply_memory_limit(self.conn)
        if not read_only:
            self._setup_database()

    def _setup_database(self):
        """Setup initial database - QC tables only, main tables created dynamically."""
        # Note: Main nodes/edges tables are created dynamically during file loading
        # to handle varying schemas using UNION ALL BY NAME

        # Create QC and archive tables (will be populated later)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS file_schemas (
                filename VARCHAR,
                table_type VARCHAR,
                column_name VARCHAR,
                data_type VARCHAR,
                file_source VARCHAR
            )
        """)

        logger.info("Database schema initialized (main tables created dynamically)")

    def load_file(
        self,
        file_spec: FileSpec,
        generate_provided_by: bool = True,
        force_single_valued: set[str] | None = None,
    ) -> FileLoadResult:
        """
        Load a KGX file into a temporary table for schema analysis.

        Args:
            file_spec: FileSpec describing the file to load
            generate_provided_by: If True, add provided_by column from filename (like cat-merge).
                                  Any existing provided_by column in the input file will be replaced.
            force_single_valued: Slot names to collapse from arrays to scalars
                                  (keeping the first element). Empty/None preserves
                                  Biolink multivalued slots as arrays.

        Returns:
            FileLoadResult with load statistics
        """
        start_time = time.time()
        errors = []

        try:
            if not file_spec.path.exists():
                raise FileNotFoundError(f"File not found: {file_spec.path}")

            read_stmt = get_duckdb_read_statement(file_spec)

            # The single-read "explicit columns" optimisations below are only
            # valid when the read schema is guaranteed to equal file_spec.slots.
            # That holds for JSONL, where get_duckdb_read_statement emits
            # read_json(columns={...}) keyed by the slots; for TSV/Parquet the
            # slots are ignored and the read returns the file's real columns, so
            # we must fall back to DESCRIBE-based handling (which is seekable and
            # therefore safe for those formats).
            explicit_columns = bool(file_spec.slots) and file_spec.format == KGXFormat.JSONL

            # Create unique temp table name for this file
            safe_filename = file_spec.path.stem.replace("-", "_").replace(".", "_")
            temp_table_name = f"temp_{file_spec.file_type.value}_{safe_filename}_{id(file_spec)}"

            # Build column additions
            source_name = file_spec.source_name or file_spec.path.stem
            extra_columns = []
            extra_columns.append(f"'{source_name}' as file_source")
            if generate_provided_by:
                extra_columns.append(f"'{source_name}' as provided_by")

            # Strip any pre-existing file_source / provided_by from the input
            # so our injected versions don't collide (DuckDB UNION ALL BY NAME
            # would otherwise auto-rename to file_source_1 etc). With an explicit
            # slot list we know the read schema already, so derive the exclude
            # from the slots instead of DESCRIBE-ing the file — keeping the
            # explicit-schema path to a single read (FIFO/stream-safe).
            if explicit_columns:
                exclude_clause = _injected_exclude_from_slots(file_spec.slots, generate_provided_by)
            else:
                exclude_clause = _build_injected_columns_exclude(
                    self.conn, read_stmt, file_spec.path, generate_provided_by
                )

            # Load into temp table with source tracking and optional provided_by
            extra_cols_str = ", " + ", ".join(extra_columns) if extra_columns else ""
            create_sql = f"""
                CREATE TEMP TABLE {temp_table_name} AS
                SELECT *{exclude_clause}{extra_cols_str}
                FROM {read_stmt}
            """

            # Execute table creation
            try:
                self.conn.execute(create_sql)
            except duckdb.InvalidInputException as e:
                error_msg = str(e)
                # Catch specific JSONL schema inference failure:
                # "Invalid Input Error: JSON transform error ... has unknown key ..."
                if (
                    "unknown key" in error_msg
                    and "JSON transform error" in error_msg
                    and file_spec.format == KGXFormat.JSONL
                ):
                    logger.warning(
                        f"Schema inference failed for {file_spec.path}, retrying with full scan..."
                    )
                    read_stmt = get_duckdb_read_statement(file_spec, sample_size=-1)

                    # Re-detect collisions against the full-scan schema
                    exclude_clause = _build_injected_columns_exclude(
                        self.conn, read_stmt, file_spec.path, generate_provided_by
                    )

                    create_sql = f"""
                        CREATE TEMP TABLE {temp_table_name} AS
                        SELECT *{exclude_clause}{extra_cols_str}
                        FROM {read_stmt}
                    """
                    self.conn.execute(create_sql)
                else:
                    raise

            # Transform pipe-delimited multivalued fields to arrays
            # Skip file_source and provided_by (when generated) since we add them as literals.
            # When the user supplied explicit slots on the JSONL path, the column
            # types already reflect Biolink's multivalued declarations; the
            # single-valued flatten path would undo that, so skip the transform
            # entirely. For TSV/Parquet (read_csv/read_parquet ignore the slots)
            # the columns are still pipe-delimited scalars and need the transform.
            if not explicit_columns:
                skip_columns = {"file_source"}
                if generate_provided_by:
                    skip_columns.add("provided_by")
                self._transform_multivalued_columns(
                    temp_table_name,
                    skip_columns=skip_columns,
                    force_single_valued=force_single_valued,
                )

            # Get record count
            count_result = self.conn.execute(f"SELECT COUNT(*) FROM {temp_table_name}").fetchone()
            records_loaded = count_result[0] if count_result else 0

            # Analyze schema and store metadata
            self._analyze_file_schema(file_spec, temp_table_name)

            load_time = time.time() - start_time

            logger.info(
                f"Loaded {records_loaded} records from {file_spec.path} "
                f"into temp table {temp_table_name} ({file_spec.format.value} format) in {load_time:.2f}s"
            )

            return FileLoadResult(
                file_spec=file_spec,
                records_loaded=records_loaded,
                detected_format=file_spec.format,
                load_time_seconds=load_time,
                errors=errors,
                temp_table_name=temp_table_name,  # Store temp table name for later union
            )

        except Exception as e:
            # Strict-reject contract from ADR-0001 — propagate, do not swallow.
            from .graph_schema import UnknownSlotsError
            if isinstance(e, UnknownSlotsError):
                raise

            load_time = time.time() - start_time
            error_msg = f"Failed to load {file_spec.path}: {e}"
            errors.append(error_msg)
            logger.error(error_msg)

            return FileLoadResult(
                file_spec=file_spec,
                records_loaded=0,
                detected_format=file_spec.format,
                load_time_seconds=load_time,
                errors=errors,
            )

    def _transform_multivalued_columns(
        self,
        temp_table_name: str,
        skip_columns: set[str] | None = None,
        force_single_valued: set[str] | None = None,
    ):
        """
        Transform pipe-delimited VARCHAR columns to VARCHAR[] arrays for known multivalued fields,
        and flatten VARCHAR[] columns to VARCHAR for caller-opted single-valued fields.

        By default Biolink slot definitions are preserved (nothing is flattened);
        only fields named in `force_single_valued` are collapsed.

        Args:
            temp_table_name: Name of the temporary table to transform
            skip_columns: Set of column names to skip (e.g., columns we added as literals)
            force_single_valued: Slot names the caller explicitly opted into
                single-valued collapse. Empty/None preserves all arrays.
        """
        skip_columns = skip_columns or set()
        force_single_valued = force_single_valued or set()

        try:
            # Get column info from the temp table
            describe_result = self.conn.execute(f"DESCRIBE {temp_table_name}").fetchall()
            column_names = [row[0] for row in describe_result if row[0] not in skip_columns]
            column_types = {row[0]: row[1] for row in describe_result if row[0] not in skip_columns}

            # Identify which columns are multivalued (excluding caller-forced single-valued)
            multivalued_cols = get_multivalued_columns(column_names, force_single_valued=force_single_valued)

            # Check if any caller-opted single-valued fields arrived as arrays (e.g. from JSONL)
            fields_to_flatten = [
                col for col in column_names
                if col in force_single_valued and column_types.get(col) == "VARCHAR[]"
            ]

            if not multivalued_cols and not fields_to_flatten:
                return

            # Warn before any lossy collapse: flattening keeps only the first
            # array element, so any row with >1 value loses data.
            self._warn_on_lossy_flatten(temp_table_name, fields_to_flatten)

            # Generate SELECT with transformations
            select_sql = _generate_multivalued_select(
                self.conn, temp_table_name, multivalued_cols, force_single_valued
            )

            # Recreate the table with transformed columns
            self.conn.execute(f"""
                CREATE OR REPLACE TEMP TABLE {temp_table_name} AS
                SELECT {select_sql}
                FROM {temp_table_name}
            """)

            logger.debug(
                f"Transformed {len(multivalued_cols)} multivalued columns in {temp_table_name}: "
                f"{', '.join(sorted(multivalued_cols))}"
                + (
                    f"; flattened to single-valued: {', '.join(sorted(fields_to_flatten))}"
                    if fields_to_flatten else ""
                )
            )

        except Exception as e:
            logger.warning(f"Failed to transform multivalued columns in {temp_table_name}: {e}")

    def _warn_on_lossy_flatten(self, temp_table_name: str, fields_to_flatten: list[str]) -> None:
        """Warn when a force-single-valued collapse would discard data.

        Flattening keeps only the first element of each array, so any row whose
        array has more than one value silently loses the rest. Surface that as a
        warning rather than dropping data quietly.
        """
        for col in fields_to_flatten:
            try:
                lost = self.conn.execute(
                    f'SELECT COUNT(*) FROM {temp_table_name} '
                    f'WHERE len("{col}") > 1'
                ).fetchone()[0]
            except Exception:  # pragma: no cover - defensive; don't block the load
                continue
            if lost:
                logger.warning(
                    f"force_single_valued: collapsing '{col}' to a scalar discards "
                    f"additional values in {lost:,} row(s) (only the first element is kept)."
                )

    def _analyze_file_schema(self, file_spec: FileSpec, temp_table_name: str):
        """Analyze and store schema information for a loaded file."""
        try:
            # Get column information from temp table
            describe_result = self.conn.execute(f"DESCRIBE {temp_table_name}").fetchall()

            # Store schema metadata
            for column_name, data_type, *_ in describe_result:
                # Skip our added file_source column in analysis
                if column_name == "file_source":
                    continue

                self.conn.execute(
                    """
                    INSERT INTO file_schemas (filename, table_type, column_name, data_type, file_source)
                    VALUES (?, ?, ?, ?, ?)
                """,
                    [
                        str(file_spec.path),
                        file_spec.file_type.value,
                        column_name,
                        data_type,
                        file_spec.source_name or file_spec.path.stem,
                    ],
                )

            logger.debug(f"Analyzed schema for {file_spec.path}: {len(describe_result)} columns")

        except Exception as e:
            logger.warning(f"Failed to analyze schema for {file_spec.path}: {e}")

    def create_final_tables(self, file_results: list[FileLoadResult]):
        """Create final nodes/edges tables using UNION ALL BY NAME from temp tables."""
        # Group temp tables by type
        nodes_tables = []
        edges_tables = []

        for result in file_results:
            if result.temp_table_name and not result.errors:
                if result.file_spec.file_type == KGXFileType.NODES:
                    nodes_tables.append(result.temp_table_name)
                elif result.file_spec.file_type == KGXFileType.EDGES:
                    edges_tables.append(result.temp_table_name)

        # Create nodes table if we have node files
        if nodes_tables:
            union_stmt = " UNION ALL BY NAME ".join([f"SELECT * FROM {table}" for table in nodes_tables])
            self.conn.execute(f"CREATE OR REPLACE TABLE nodes AS {union_stmt}")
            logger.info(f"Created nodes table from {len(nodes_tables)} temp tables")

            # Create QC tables based on final nodes schema
            self.conn.execute("CREATE OR REPLACE TABLE duplicate_nodes AS SELECT * FROM nodes WHERE 1=0")
            self.conn.execute("CREATE OR REPLACE TABLE singleton_nodes AS SELECT * FROM nodes WHERE 1=0")

        # Create edges table if we have edge files
        if edges_tables:
            union_stmt = " UNION ALL BY NAME ".join([f"SELECT * FROM {table}" for table in edges_tables])
            self.conn.execute(f"CREATE OR REPLACE TABLE edges AS {union_stmt}")
            logger.info(f"Created edges table from {len(edges_tables)} temp tables")

            # Create QC tables based on final edges schema
            self.conn.execute("CREATE OR REPLACE TABLE dangling_edges AS SELECT * FROM edges WHERE 1=0")

        # Clean up temp tables if using persistent database
        if self.db_path:
            for result in file_results:
                if result.temp_table_name and not result.errors:
                    try:
                        self.conn.execute(f"DROP TABLE {result.temp_table_name}")
                        logger.debug(f"Cleaned up temp table {result.temp_table_name}")
                    except Exception as e:
                        logger.warning(f"Failed to clean up temp table {result.temp_table_name}: {e}")

    def get_schema_report(self) -> dict:
        """Generate schema analysis report from loaded files."""
        try:
            # Get schema summary by table type
            schema_query = """
            SELECT 
                table_type,
                COUNT(DISTINCT filename) as file_count,
                COUNT(DISTINCT column_name) as unique_columns,
                STRING_AGG(DISTINCT column_name, ', ' ORDER BY column_name) as all_columns
            FROM file_schemas 
            GROUP BY table_type
            """
            schema_results = self.conn.execute(schema_query).fetchall()

            # Get per-file column counts
            file_query = """
            SELECT 
                filename,
                table_type,
                COUNT(column_name) as column_count,
                STRING_AGG(column_name, ', ' ORDER BY column_name) as columns
            FROM file_schemas
            GROUP BY filename, table_type
            ORDER BY filename
            """
            file_results = self.conn.execute(file_query).fetchall()

            return {
                "summary": {
                    result[0]: {
                        "file_count": result[1],
                        "unique_columns": result[2],
                        "all_columns": result[3].split(", ") if result[3] else [],
                    }
                    for result in schema_results
                },
                "files": [
                    {
                        "filename": result[0],
                        "table_type": result[1],
                        "column_count": result[2],
                        "columns": result[3].split(", ") if result[3] else [],
                    }
                    for result in file_results
                ],
            }

        except Exception as e:
            logger.error(f"Failed to generate schema report: {e}")
            return {"error": str(e)}

    def get_stats(self) -> DatabaseStats:
        """Get database statistics."""
        stats_dict = {}

        # Get counts for each table
        for table in ["nodes", "edges", "dangling_edges", "duplicate_nodes", "singleton_nodes"]:
            try:
                result = self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
                stats_dict[table] = result[0] if result else 0
            except Exception:
                stats_dict[table] = 0

        # Get database size if persistent
        database_size_mb = None
        if self.db_path and self.db_path.exists():
            size_bytes = self.db_path.stat().st_size
            database_size_mb = size_bytes / (1024 * 1024)

        return DatabaseStats(
            nodes=stats_dict["nodes"],
            edges=stats_dict["edges"],
            dangling_edges=stats_dict["dangling_edges"],
            duplicate_nodes=stats_dict["duplicate_nodes"],
            singleton_nodes=stats_dict["singleton_nodes"],
            database_size_mb=database_size_mb,
        )

    def export_to_format(self, table_name: str, output_path: Path, format_type: KGXFormat):
        """
        Export a table to the specified format.

        Args:
            table_name: Name of the table to export
            output_path: Path for output file
            format_type: Target format
        """
        if format_type == KGXFormat.TSV:
            copy_tsv(self.conn, table_name, output_path)
        elif format_type == KGXFormat.PARQUET:
            self.conn.execute(f"COPY {table_name} TO '{output_path}' (FORMAT PARQUET)")
        elif format_type == KGXFormat.JSONL:
            self.conn.execute(f"COPY {table_name} TO '{output_path}' (FORMAT JSON)")
        else:
            raise ValueError(f"Unsupported export format: {format_type}")

        logger.info(f"Exported {table_name} to {output_path} ({format_type.value} format)")

    def export_to_archive(self, output_path: Path, graph_name: str, format: KGXFormat, compress: bool = False) -> None:
        """
        Export database tables to tar or tar.gz archive with standardized filenames.

        Args:
            output_path: Path for output archive file
            graph_name: Name to use for files inside archive
            format: Export format for the data files
            compress: If True, create tar.gz; if False, create tar
        """
        import tarfile
        import tempfile

        # Create temporary directory for intermediate files
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)

            # Generate standardized filenames
            nodes_filename, edges_filename = _generate_archive_filenames(graph_name, format)
            nodes_temp_file = temp_path / nodes_filename
            edges_temp_file = temp_path / edges_filename

            # Export database tables to temporary files
            self.export_to_format("nodes", nodes_temp_file, format)
            self.export_to_format("edges", edges_temp_file, format)

            # Create parent directories if needed
            output_path.parent.mkdir(parents=True, exist_ok=True)

            # Create archive
            mode = "w:gz" if compress else "w"
            with tarfile.open(output_path, mode) as tar:
                tar.add(nodes_temp_file, arcname=nodes_filename)
                tar.add(edges_temp_file, arcname=edges_filename)

            logger.info(f"Exported database to {'compressed ' if compress else ''}archive {output_path}")

    def export_to_loose_files(self, output_directory: Path, graph_name: str, format: KGXFormat) -> tuple[Path, Path]:
        """
        Export database tables to individual files with standardized filenames.

        Args:
            output_directory: Directory for output files
            graph_name: Name to use for files
            format: Export format for the data files

        Returns:
            Tuple of (nodes_file_path, edges_file_path)
        """
        # Generate standardized filenames
        nodes_filename, edges_filename = _generate_archive_filenames(graph_name, format)
        nodes_file = output_directory / nodes_filename
        edges_file = output_directory / edges_filename

        # Create output directory if needed
        output_directory.mkdir(parents=True, exist_ok=True)

        # Export database tables
        self.export_to_format("nodes", nodes_file, format)
        self.export_to_format("edges", edges_file, format)

        logger.info(f"Exported database to loose files in {output_directory}")

        return nodes_file, edges_file

    def close(self):
        """Close the database connection."""
        if self.conn:
            self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


def _get_file_extension(format: KGXFormat) -> str:
    """Get file extension for the given format."""
    extension_map = {KGXFormat.TSV: ".tsv", KGXFormat.JSONL: ".jsonl", KGXFormat.PARQUET: ".parquet"}
    return extension_map[format]


def _generate_archive_filenames(graph_name: str, format: KGXFormat) -> tuple[str, str]:
    """
    Generate standardized filenames for archive export.

    Args:
        graph_name: Base name for the graph
        format: Export format

    Returns:
        Tuple of (nodes_filename, edges_filename)
    """
    ext = _get_file_extension(format)
    nodes_filename = f"{graph_name}_nodes{ext}"
    edges_filename = f"{graph_name}_edges{ext}"
    return nodes_filename, edges_filename


def format_file_size(size_bytes: int) -> str:
    """Format file size in human readable format."""
    for unit in ["B", "KB", "MB", "GB"]:
        if size_bytes < 1024:
            return f"{size_bytes:.1f} {unit}"
        size_bytes /= 1024
    return f"{size_bytes:.1f} TB"


def print_operation_summary(summary: OperationSummary):
    """Print formatted operation summary to console."""
    if summary.success:
        print(f"✓ {summary.operation} completed successfully")
    else:
        print(f"✗ {summary.operation} failed")

    print(f"  {summary.message}")

    if summary.stats:
        print(f"  📊 Final stats:")
        print(f"    - Nodes: {summary.stats.nodes:,}")
        print(f"    - Edges: {summary.stats.edges:,}")
        if summary.stats.dangling_edges > 0:
            print(f"    - Dangling edges: {summary.stats.dangling_edges:,}")
        if summary.stats.database_size_mb:
            print(f"    - Database size: {summary.stats.database_size_mb:.1f} MB")

    if summary.files_processed > 0:
        print(f"  📁 Files processed: {summary.files_processed}")

    print(f"  ⏱️  Total time: {summary.total_time_seconds:.2f}s")

    if summary.warnings:
        print(f"  ⚠️  Warnings:")
        for warning in summary.warnings:
            print(f"    - {warning}")

    if summary.errors:
        print(f"  ❌ Errors:")
        for error in summary.errors:
            print(f"    - {error}")
