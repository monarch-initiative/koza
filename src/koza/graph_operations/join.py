"""
Join operation for combining multiple KGX files into a unified DuckDB database.
"""

import re
import time
from pathlib import Path

import yaml
from loguru import logger
from tqdm import tqdm

from koza.model.graph_operations import FileLoadResult, FileSpec, JoinConfig, JoinResult, KGXFileType, OperationSummary

from .graph_schema import (
    discover_declared_outputs,
    load_biolink_schemaview,
    load_schema_overlay,
    seed_schema,
)
from .schema import generate_schema_report, print_schema_summary, write_schema_report_yaml
from .utils import GraphDatabase, print_operation_summary


def _check_required_fields(
    db: GraphDatabase,
    file_result: FileLoadResult,
    required_fields: list[str],
) -> None:
    """
    Validate that required fields exist and are non-empty in a loaded file's temp table.

    Checks two things for each required field:
    1. The column exists in the temp table
    2. No rows have NULL or empty string values for that column

    Args:
        db: GraphDatabase instance with active connection
        file_result: FileLoadResult from loading the file (must have temp_table_name)
        required_fields: List of field names that must be present and non-empty

    Raises:
        ValueError: If any required field is missing or has NULL/empty values,
            with a message identifying the file and the specific violations
    """
    if not required_fields or not file_result.temp_table_name or file_result.errors:
        return

    # Validate field names to prevent SQL injection
    _IDENTIFIER_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
    invalid_names = [f for f in required_fields if not _IDENTIFIER_RE.match(f)]
    if invalid_names:
        raise ValueError(
            f"Invalid required field name(s): {', '.join(repr(n) for n in invalid_names)}. "
            f"Field names must contain only letters, digits, and underscores."
        )

    temp_table = file_result.temp_table_name
    file_name = file_result.file_spec.source_name or file_result.file_spec.path.name

    # Get columns present in the temp table
    columns_result = db.conn.execute(f"DESCRIBE {temp_table}").fetchall()
    existing_columns = {row[0] for row in columns_result}

    missing_columns = [f for f in required_fields if f not in existing_columns]
    if missing_columns:
        raise ValueError(
            f"Required field(s) missing from {file_name}: {', '.join(missing_columns)}"
        )

    # Check for NULL or empty values in required fields
    for field in required_fields:
        count_result = db.conn.execute(
            f"""SELECT COUNT(*) FROM {temp_table}
                WHERE "{field}" IS NULL OR TRIM(CAST("{field}" AS VARCHAR)) = ''"""
        ).fetchone()
        null_count = count_result[0] if count_result else 0
        if null_count > 0:
            total_result = db.conn.execute(f"SELECT COUNT(*) FROM {temp_table}").fetchone()
            total_count = total_result[0] if total_result else 0
            raise ValueError(
                f"Required field '{field}' has {null_count} empty/null values "
                f"(out of {total_count} rows) in {file_name}"
            )


def join_graphs(config: JoinConfig) -> JoinResult:
    """
    Join multiple KGX files into a unified DuckDB database.

    This operation loads node and edge files from various formats (TSV, JSONL, Parquet)
    into a single DuckDB database, combining them using UNION ALL BY NAME to handle
    schema differences across files. Each file's records are tagged with a source
    identifier for provenance tracking.

    The join process:
    1. Creates or opens a DuckDB database (in-memory if no path specified)
    2. Loads each node file into a temporary table with format auto-detection
    3. Loads each edge file into a temporary table with format auto-detection
    4. Optionally generates a schema report analyzing column types and values
    5. Combines all temporary tables into final 'nodes' and 'edges' tables

    Args:
        config: JoinConfig containing:
            - node_files: List of FileSpec objects for node files
            - edge_files: List of FileSpec objects for edge files
            - database_path: Optional path for persistent database (None for in-memory)
            - schema_reporting: Whether to generate schema analysis report
            - generate_provided_by: Whether to add provided_by column from source names
            - quiet: Suppress console output
            - show_progress: Display progress bars during loading

    Returns:
        JoinResult containing:
            - files_loaded: List of FileLoadResult with per-file statistics
            - final_stats: DatabaseStats with node/edge counts and database size
            - schema_report: Optional schema analysis if schema_reporting enabled
            - total_time_seconds: Operation duration
            - database_path: Path to the created database

    Raises:
        Exception: If file loading fails or database operations error
    """
    start_time = time.time()
    files_loaded: list[FileLoadResult] = []

    try:
        # Apply slots_file (if any) to each FileSpec by file_type. Mutates
        # the FileSpec.slots field so downstream read_json gets the explicit
        # columns clause and skips schema inference. See
        # decisions/0001-graph-schema-strict-derivation.md.
        if config.slots_file is not None:
            _apply_slots_file(config)

        # Read and check the schema overlay up front: a missing or malformed
        # overlay should fail before hours of loading, not at seed time.
        overlay = (
            load_schema_overlay(config.schema_overlay)
            if config.schema_overlay is not None and config.seed_schema
            else None
        )

        # Initialize database
        with GraphDatabase(config.database_path) as db:
            # Load node files
            if config.show_progress:
                node_progress = tqdm(config.node_files, desc="Loading node files", unit="file")
            else:
                node_progress = config.node_files

            for file_spec in node_progress:
                if config.show_progress:
                    node_progress.set_description(f"Loading {file_spec.path.name}")

                result = db.load_file(
                    file_spec,
                    generate_provided_by=config.generate_provided_by,
                    force_single_valued=set(config.force_single_valued),
                )
                files_loaded.append(result)

                if config.required_node_fields:
                    _check_required_fields(db, result, config.required_node_fields)

                if not config.quiet and not config.show_progress:
                    print(
                        f"  - {file_spec.path.name}: {result.records_loaded:,} records "
                        f"({result.detected_format.value} format)"
                    )

            # Load edge files
            if config.show_progress:
                edge_progress = tqdm(config.edge_files, desc="Loading edge files", unit="file")
            else:
                edge_progress = config.edge_files

            for file_spec in edge_progress:
                if config.show_progress:
                    edge_progress.set_description(f"Loading {file_spec.path.name}")

                result = db.load_file(
                    file_spec,
                    generate_provided_by=config.generate_provided_by,
                    force_single_valued=set(config.force_single_valued),
                )
                files_loaded.append(result)

                if config.required_edge_fields:
                    _check_required_fields(db, result, config.required_edge_fields)

                if not config.quiet and not config.show_progress:
                    print(
                        f"  - {file_spec.path.name}: {result.records_loaded:,} records "
                        f"({result.detected_format.value} format)"
                    )

            # Generate schema report BEFORE creating final tables (which cleans up temp tables)
            schema_report = None
            if config.schema_reporting:
                schema_report = generate_schema_report(db)
                logger.info(f"Generated schema report: {len(schema_report) if schema_report else 0} entries")

            # Create final tables using UNION ALL BY NAME
            db.create_final_tables(files_loaded)

            # Seed the koza graph schema into DuckDB metadata so downstream
            # operations can consult `current_schema(conn)` instead of
            # falling back to DESCRIBE. See decisions/0002-schema-lives-with-database.md.
            if config.seed_schema:
                _seed_graph_schema(db, files_loaded, overlay)

            # Get final statistics
            final_stats = db.get_stats()

        total_time = time.time() - start_time

        # Create result
        result = JoinResult(
            files_loaded=files_loaded,
            final_stats=final_stats,
            schema_report=schema_report,
            total_time_seconds=total_time,
            database_path=config.database_path,
        )

        # Print summary if not quiet
        if not config.quiet:
            _print_join_summary(result)

        # Write schema report file if requested (regardless of quiet mode)
        if result.schema_report and result.database_path:
            write_schema_report_yaml(result.schema_report, result.database_path, "join")

        return result

    except Exception as e:
        total_time = time.time() - start_time

        if not config.quiet:
            summary = OperationSummary(
                operation="Join",
                success=False,
                message=f"Operation failed: {e}",
                files_processed=len(files_loaded),
                total_time_seconds=total_time,
                errors=[str(e)],
            )
            print_operation_summary(summary)

        raise


def _apply_slots_file(config: JoinConfig) -> None:
    """Read JoinConfig.slots_file and populate FileSpec.slots for each input.

    The yaml shape is:

        nodes: [id, category, name, ...]
        edges: [id, subject, predicate, object, sources, ...]

    Both keys are optional. Files whose file_type is missing or doesn't match
    a slot list are left untouched (no implicit assumption that an unlabeled
    file is one or the other).

    Note: any JSONL key not in the slot list is silently dropped by
    `read_json(columns=...)`. An under-specified slots_file therefore drops
    data without warning — by design (the slot list is the user's contract)
    but worth knowing.
    """
    if config.slots_file is None:
        return
    with config.slots_file.open(encoding="utf-8") as f:
        loaded = yaml.safe_load(f) or {}
    if not isinstance(loaded, dict):
        raise ValueError(
            f"slots_file {config.slots_file} must be a mapping with "
            f"'nodes' and/or 'edges' keys, got {type(loaded).__name__}"
        )
    node_slots = _validated_slot_list(loaded, "nodes", config.slots_file)
    edge_slots = _validated_slot_list(loaded, "edges", config.slots_file)

    for spec in config.node_files:
        if spec.file_type == KGXFileType.NODES and node_slots and spec.slots is None:
            spec.slots = list(node_slots)
    for spec in config.edge_files:
        if spec.file_type == KGXFileType.EDGES and edge_slots and spec.slots is None:
            spec.slots = list(edge_slots)


def _validated_slot_list(loaded: dict, key: str, source: Path) -> list[str] | None:
    """Return loaded[key] as a list of strings, or None if missing/empty.

    Raises ValueError with a pointer to the offending file when the value is
    present but not shaped as `list[str]`.
    """
    value = loaded.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(s, str) for s in value):
        raise ValueError(
            f"slots_file {source}: {key!r} must be a list of strings"
        )
    return value or None


def _seed_graph_schema(
    db: GraphDatabase, files_loaded: list[FileLoadResult], overlay: dict | None = None
) -> None:
    """Read the column lists from the final nodes/edges tables and seed the
    derived schema + Biolink YAML into the DuckDB's _koza_schema metadata,
    applying `overlay` (a parsed schema overlay) if given."""
    nodes_types = _column_types_for_table(db, "nodes")
    edges_types = _column_types_for_table(db, "edges")
    if not nodes_types and not edges_types:
        # Nothing to seed against — e.g. a join that produced no tables.
        return
    seed_schema(
        conn=db.conn,
        nodes_headers=list(nodes_types),
        edges_headers=list(edges_types),
        biolink_schemaview=load_biolink_schemaview(),
        declared_outputs=discover_declared_outputs(),
        nodes_column_types=nodes_types,
        edges_column_types=edges_types,
        overlay=overlay,
    )


def _column_types_for_table(db: GraphDatabase, table: str) -> dict[str, str]:
    """Column name → DuckDB type for `table`, in column order; empty if absent."""
    try:
        return {r[0]: r[1] for r in db.conn.execute(f"DESCRIBE {table}").fetchall()}
    except Exception:
        return {}


def _print_join_summary(result: JoinResult):
    """Print formatted join summary."""
    total_files = len(result.files_loaded)
    successful_loads = len([f for f in result.files_loaded if not f.errors])

    print(f"✓ Join completed successfully")
    print(f"  📁 Files processed: {total_files} ({successful_loads} successful)")

    # Group files by format
    format_counts = {}
    for file_result in result.files_loaded:
        format_str = file_result.detected_format.value
        if format_str not in format_counts:
            format_counts[format_str] = 0
        format_counts[format_str] += 1

    format_summary = ", ".join([f"{count} {fmt}" for fmt, count in format_counts.items()])
    print(f"  📊 Format distribution: {format_summary}")

    print(f"  📈 Final database:")
    print(f"    - Nodes: {result.final_stats.nodes:,}")
    print(f"    - Edges: {result.final_stats.edges:,}")

    if result.database_path:
        print(f"    - Database: {result.database_path} ({result.final_stats.database_size_mb:.1f} MB)")
    else:
        print(f"    - Database: in-memory")

    print(f"  ⏱️  Total time: {result.total_time_seconds:.2f}s")

    # Show schema analysis if available
    if result.schema_report:
        print_schema_summary(result.schema_report)

    # Show any errors
    error_files = [f for f in result.files_loaded if f.errors]
    if error_files:
        print(f"  ⚠️  Files with errors:")
        for file_result in error_files:
            print(f"    - {file_result.file_spec.path.name}: {len(file_result.errors)} errors")


# CLI helper function
def prepare_file_specs_from_paths(
    node_paths: list[str], edge_paths: list[str]
) -> tuple[list[FileSpec], list[FileSpec]]:
    """
    Convert file paths to FileSpec objects with format auto-detection.

    This CLI helper expands glob patterns and creates FileSpec objects for each
    matched file. The file format (TSV, JSONL, Parquet) is auto-detected from
    the file extension. Each file's stem is used as its source_name for
    provenance tracking.

    Args:
        node_paths: List of node file paths or glob patterns (e.g., "data/*.tsv")
        edge_paths: List of edge file paths or glob patterns (e.g., "data/*_edges.jsonl")

    Returns:
        Tuple of (node_file_specs, edge_file_specs) with FileSpec objects
        configured for the appropriate file type (NODES or EDGES)
    """
    import glob

    node_specs = []
    for path_str in node_paths:
        # Check if this is a glob pattern
        if "*" in path_str or "?" in path_str:
            # Expand glob pattern
            expanded_paths = glob.glob(path_str)
            for expanded_path in sorted(expanded_paths):
                path = Path(expanded_path)
                spec = FileSpec(
                    path=path,
                    file_type=KGXFileType.NODES,
                    source_name=path.stem,  # Use filename as source name
                )
                node_specs.append(spec)
        else:
            # Regular path
            path = Path(path_str)
            spec = FileSpec(
                path=path,
                file_type=KGXFileType.NODES,
                source_name=path.stem,  # Use filename as source name
            )
            node_specs.append(spec)

    edge_specs = []
    for path_str in edge_paths:
        # Check if this is a glob pattern
        if "*" in path_str or "?" in path_str:
            # Expand glob pattern
            expanded_paths = glob.glob(path_str)
            for expanded_path in sorted(expanded_paths):
                path = Path(expanded_path)
                spec = FileSpec(
                    path=path,
                    file_type=KGXFileType.EDGES,
                    source_name=path.stem,  # Use filename as source name
                )
                edge_specs.append(spec)
        else:
            # Regular path
            path = Path(path_str)
            spec = FileSpec(
                path=path,
                file_type=KGXFileType.EDGES,
                source_name=path.stem,  # Use filename as source name
            )
            edge_specs.append(spec)

    return node_specs, edge_specs
