#!/usr/bin/env python3
"""CLI for Koza - wraps the koza library to provide a command line interface"""

import glob
from collections import defaultdict
from pathlib import Path
from typing import Annotated

import duckdb
import typer
from loguru import logger
from tqdm import tqdm

from koza.graph_operations import (
    append_graphs,
    canonicalize_graph,
    compute_annotation_information_content,
    compute_information_content,
    compute_pairwise_similarity,
    convert_graph,
    export_graph,
    generate_connectivity_report,
    generate_edge_examples,
    closurize_graph,
    generate_edge_report,
    run_biolink_check,
    generate_graph_stats,
    generate_node_examples,
    generate_node_report,
    generate_prefix_report,
    generate_qc_report,
    generate_schema_compliance_report,
    join_graphs,
    load_graph,
    merge_graphs,
    normalize_graph,
    prepare_file_specs_from_paths,
    prepare_load_config_from_paths,
    prepare_mapping_file_specs_from_paths,
    prepare_merge_config_from_paths,
    profile_graph,
    prune_graph,
    render_profile,
    split_graph,
)
from koza.model.formats import InputFormat, OutputFormat
from koza.model.graph_operations import (
    AppendConfig,
    CanonicalizeConfig,
    ClosurizeConfig,
    ConnectivityReportConfig,
    ConvertConfig,
    EdgeExamplesConfig,
    EdgeReportConfig,
    ExportConfig,
    BiolinkCheckConfig,
    FileSpec,
    GraphStatsConfig,
    JoinConfig,
    KGXFormat,
    NodeExamplesConfig,
    NodeReportConfig,
    NormalizeConfig,
    PrefixReportConfig,
    ProfileConfig,
    PruneConfig,
    AnnotationInformationContentConfig,
    InformationContentConfig,
    PairwiseSimilarityConfig,
    QCReportConfig,
    SchemaReportConfig,
    SplitConfig,
    TabularReportFormat,
)
from koza.model.koza import KozaConfig
from koza.model.reader import CSVReaderConfig, JSONLReaderConfig, JSONReaderConfig, YAMLReaderConfig
from koza.model.transform import TransformConfig
from koza.model.writer import WriterConfig
from koza.runner import KozaRunner

typer_app = typer.Typer(
    no_args_is_help=True,
)


@typer_app.callback(invoke_without_command=True)
def callback(version: bool | None = typer.Option(None, "--version", is_eager=True)):
    if version:
        from koza import __version__

        typer.echo(f"Koza version: {__version__}")
        raise typer.Exit()


def parse_input_files(args: list[str]):
    tagged_ret: defaultdict[str, list[str]] = defaultdict(list)
    untagged_ret: list[str] = []
    parse_as_single_arg: bool | None = None
    for arg in args:
        parts = arg.split(":", 1)
        is_single_arg = len(parts) == 1

        if parse_as_single_arg is None:
            parse_as_single_arg = is_single_arg
        elif is_single_arg != parse_as_single_arg:
            raise ValueError("Cannot mix tagged and untagged input files")

        if is_single_arg:
            untagged_ret.append(parts[0])
        else:
            tagged_ret[parts[0]].append(parts[1])
    return untagged_ret if untagged_ret else dict(tagged_ret)


def _infer_input_format(files: list[str]) -> InputFormat:
    """Infer input format from file extensions.

    Args:
        files: List of file paths

    Returns:
        Inferred InputFormat

    Raises:
        ValueError: If no files provided or extension not recognized
    """
    ext_to_format = {
        ".yaml": InputFormat.yaml,
        ".yml": InputFormat.yaml,
        ".json": InputFormat.json,
        ".jsonl": InputFormat.jsonl,
        ".tsv": InputFormat.csv,
        ".csv": InputFormat.csv,
    }

    if not files:
        raise ValueError("No files provided. Cannot infer input format from empty file list.")

    ext = Path(files[0]).suffix.lower()
    if ext not in ext_to_format:
        raise ValueError(f"Cannot infer format from extension '{ext}'. Use --input-format.")

    return ext_to_format[ext]


def _resolve_tabular_format(output: str | None, fmt: "TabularReportFormat | None") -> "TabularReportFormat":
    """Resolve a tabular report's output format.

    An explicit --format always wins. Otherwise infer from the -o file extension
    (.parquet / .jsonl / .tsv / .txt), falling back to TSV — so `-o report.parquet`
    Just Works without also passing `--format parquet`.
    """
    if fmt is not None:
        return fmt
    if output:
        by_ext = {
            ".parquet": TabularReportFormat.PARQUET,
            ".jsonl": TabularReportFormat.JSONL,
            ".tsv": TabularReportFormat.TSV,
            ".txt": TabularReportFormat.TSV,
        }
        inferred = by_ext.get(Path(output).suffix.lower())
        if inferred is not None:
            return inferred
    return TabularReportFormat.TSV


@typer_app.command()
def transform(
    config_or_transform: Annotated[
        str,
        typer.Argument(help="Configuration YAML file OR Python transform file"),
    ],
    input_format: Annotated[
        InputFormat | None,
        typer.Option("--input-format", help="Input format (auto-detected if not specified)"),
    ] = None,
    output_dir: Annotated[
        str,
        typer.Option("--output-dir", "-o", help="Path to output directory"),
    ] = "./output",
    output_format: Annotated[
        OutputFormat,
        typer.Option("--output-format", "-f", help="Output format"),
    ] = OutputFormat.tsv,
    row_limit: Annotated[
        int,
        typer.Option("--limit", "-n", help="Number of rows to process (if skipped, processes entire source file)"),
    ] = 0,
    show_progress: Annotated[
        bool,
        typer.Option("--progress", "-p", help="Display progress of transform"),
    ] = False,
    quiet: Annotated[
        bool,
        typer.Option("--quiet", "-q", help="Disable log output"),
    ] = False,
    verbose: Annotated[
        bool,
        typer.Option("--verbose", "-v", help="Enable debug and trace logging (e.g. per-row 'filtered out' messages)"),
    ] = False,
    delimiter: Annotated[
        str | None,
        typer.Option("--delimiter", "-d", help="Field delimiter for CSV/TSV files (default: tab for .tsv, comma for .csv)"),
    ] = None,
    input_files: Annotated[
        list[str] | None,
        typer.Argument(help="Input files (required for .py transforms, supports shell glob expansion)"),
    ] = None,
) -> None:
    """Transform a source file.

    Accepts either a config YAML file or a Python transform file directly.

    Examples:
        # With config file (existing behavior)
        koza transform config.yaml

        # Config-free mode with transform file (shell expands the glob)
        koza transform transform.py -o ./output -f jsonl data/*.yaml

        # With output options
        koza transform transform.py -f jsonl -o ./output data/*.yaml

        # Explicit input format
        koza transform transform.py --input-format yaml data/*.dat

        # CSV with comma delimiter (default for .csv files)
        koza transform transform.py data/*.csv

        # TSV with explicit delimiter
        koza transform transform.py -d '\\t' data/*.txt
    """
    logger.remove()

    output_path = Path(output_dir)

    if output_path.exists() and not output_path.is_dir():
        raise NotADirectoryError(f"{output_dir} is not a directory")
    elif not output_path.exists():
        output_path.mkdir(parents=True)

    if not quiet:
        prompt = "{time:YYYY-MM-DD HH:mm:ss.SSS} | <level>{level}</level> | <level>{message}</level>"

        def log(msg: str):
            tqdm.write(msg, end="")

        # Default to INFO so the per-row "filtered out" trace lines don't spam a
        # normal run; --verbose opts into everything down to TRACE.
        logger.add(log, format=prompt, colorize=True, level="TRACE" if verbose else "INFO")

    input_path = Path(config_or_transform)
    is_transform_file = input_path.suffix == ".py"

    if is_transform_file:
        # Config-free mode: build config from CLI args
        if not input_files:
            raise typer.BadParameter("Input files required when using a .py transform file. Provide files as positional arguments after the transform file.")

        detected_format = input_format or _infer_input_format(input_files)

        # Create appropriate reader config based on format
        if detected_format == InputFormat.csv:
            # Infer delimiter from file extension if not provided
            if delimiter is None:
                ext = Path(input_files[0]).suffix.lower()
                inferred_delimiter = "," if ext == ".csv" else "\t"
            else:
                inferred_delimiter = delimiter
            reader_config = CSVReaderConfig(files=input_files, delimiter=inferred_delimiter)
        else:
            reader_configs = {
                InputFormat.yaml: YAMLReaderConfig,
                InputFormat.json: JSONReaderConfig,
                InputFormat.jsonl: JSONLReaderConfig,
            }
            reader_config = reader_configs[detected_format](files=input_files)

        # Default node and edge properties for KGX output
        default_node_properties = ["id", "category", "name", "description", "xref", "provided_by", "synonym"]
        default_edge_properties = ["id", "subject", "predicate", "object", "category", "provided_by"]

        config = KozaConfig(
            name=input_path.stem,
            reader=reader_config,
            transform=TransformConfig(code=str(input_path)),
            writer=WriterConfig(
                format=output_format,
                node_properties=default_node_properties,
                edge_properties=default_edge_properties,
            ),
        )

        runner = KozaRunner.from_config(
            config,
            base_directory=Path.cwd(),
            output_dir=output_dir,
            row_limit=row_limit,
            show_progress=show_progress,
        )
    else:
        # Existing behavior: load from config file
        parsed_input_files = parse_input_files(input_files) if input_files else None

        config, runner = KozaRunner.from_config_file(
            config_or_transform,
            input_files=parsed_input_files,
            output_dir=output_dir,
            output_format=output_format,
            row_limit=row_limit,
            show_progress=show_progress,
        )

    logger.info(f"Running transform for {config.name} with output to `{output_dir}`")

    runner.run()

    logger.info(f"Finished transform for {config.name}")


def _expand_file_patterns(patterns: list[str]) -> list[str]:
    """Expand glob patterns and return list of files."""
    expanded_files = []
    for pattern in patterns:
        # Expand glob pattern
        matches = glob.glob(pattern)
        if matches:
            expanded_files.extend(matches)
        else:
            # If no glob matches, treat as literal filename
            expanded_files.append(pattern)
    return expanded_files


def _discover_files_in_directory(directory: Path) -> tuple[list[str], list[str]]:
    """Discover node and edge files in a directory."""
    if not directory.is_dir():
        raise ValueError(f"Not a directory: {directory}")

    # Look for node files
    node_patterns = ["*_nodes.tsv", "*_nodes.jsonl", "*_nodes.parquet", "nodes.*"]
    node_files = []
    for pattern in node_patterns:
        node_files.extend(glob.glob(str(directory / pattern)))

    # Look for edge files
    edge_patterns = ["*_edges.tsv", "*_edges.jsonl", "*_edges.parquet", "edges.*"]
    edge_files = []
    for pattern in edge_patterns:
        edge_files.extend(glob.glob(str(directory / pattern)))

    return node_files, edge_files


@typer_app.command()
def join(
    node_files: Annotated[
        list[str] | None, typer.Option("--nodes", "-n", help="Node files or glob patterns (can specify multiple)")
    ] = None,
    edge_files: Annotated[
        list[str] | None, typer.Option("--edges", "-e", help="Edge files or glob patterns (can specify multiple)")
    ] = None,
    input_directory: Annotated[
        str | None, typer.Option("--input-dir", "-d", help="Directory to auto-discover KGX files")
    ] = None,
    output_database: Annotated[
        str | None, typer.Option("--output", "-o", help="Path to output database file (default: in-memory)")
    ] = None,
    output_format: Annotated[
        KGXFormat, typer.Option("--format", "-f", help="Output format for any exported files")
    ] = KGXFormat.TSV,
    schema_reporting: Annotated[
        bool, typer.Option("--schema-report", help="Generate schema compliance report")
    ] = False,
    required_node_fields: Annotated[
        list[str] | None,
        typer.Option("--required-node-field", help="Node fields that must be present and non-empty (can specify multiple)"),
    ] = None,
    required_edge_fields: Annotated[
        list[str] | None,
        typer.Option("--required-edge-field", help="Edge fields that must be present and non-empty (can specify multiple)"),
    ] = None,
    slots_file: Annotated[
        str | None,
        typer.Option(
            "--slots-file",
            help=(
                "YAML file with {nodes: [...], edges: [...]} — sets explicit JSONL "
                "schema, skipping inference. JSON keys NOT in the slot list are "
                "silently dropped at read time."
            ),
        ),
    ] = None,
    schema_overlay: Annotated[
        str | None,
        typer.Option(
            "--schema-overlay",
            help=(
                "LinkML YAML fragment applied to the seeded graph schema: "
                "slot_usage on Entity/Association to refine a column's slot, "
                "extra classes, or top-level slot overrides."
            ),
        ),
    ] = None,
    force_single_valued: Annotated[
        list[str] | None,
        typer.Option(
            "--force-single-valued",
            help=(
                "Collapse this Biolink-multivalued slot to a scalar, keeping only "
                "the first array element (repeatable). Default: none — Biolink "
                "multivalued slots are preserved as arrays. Pass e.g. "
                "--force-single-valued category for the historical Monarch convention."
            ),
        ),
    ] = None,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Suppress output")] = False,
    show_progress: Annotated[bool, typer.Option("--progress", "-p", help="Show progress bars")] = True,
) -> None:
    """Join multiple KGX files into a unified DuckDB database

    Examples:
        # Auto-discover files in directory
        koza join --input-dir tmp/ -o graph.duckdb

        # Use glob patterns
        koza join -n "tmp/*_nodes.tsv" -e "tmp/*_edges.tsv" -o graph.duckdb

        # Mix directory discovery with additional files
        koza join --input-dir tmp/ -n extra_nodes.tsv -o graph.duckdb

        # Multiple individual files
        koza join -n file1.tsv -n file2.tsv -e edges.tsv -o graph.duckdb
    """

    try:
        # Collect all node and edge files
        all_node_files = []
        all_edge_files = []

        # Auto-discover from directory if specified
        if input_directory:
            dir_path = Path(input_directory)
            discovered_nodes, discovered_edges = _discover_files_in_directory(dir_path)
            all_node_files.extend(discovered_nodes)
            all_edge_files.extend(discovered_edges)

            if not quiet:
                print(f"📂 Auto-discovered from {input_directory}:")
                print(f"   - {len(discovered_nodes)} node files")
                print(f"   - {len(discovered_edges)} edge files")

        # Add files from explicit options (with glob expansion)
        if node_files:
            expanded_nodes = _expand_file_patterns(node_files)
            all_node_files.extend(expanded_nodes)

            if not quiet and len(expanded_nodes) > len(node_files):
                print(f"🔍 Expanded {len(node_files)} node patterns to {len(expanded_nodes)} files")

        if edge_files:
            expanded_edges = _expand_file_patterns(edge_files)
            all_edge_files.extend(expanded_edges)

            if not quiet and len(expanded_edges) > len(edge_files):
                print(f"🔍 Expanded {len(edge_files)} edge patterns to {len(expanded_edges)} files")

        # Remove duplicates while preserving order
        all_node_files = list(dict.fromkeys(all_node_files))
        all_edge_files = list(dict.fromkeys(all_edge_files))

        # Validate we have at least some files
        if not all_node_files and not all_edge_files:
            if input_directory:
                raise typer.BadParameter(f"No KGX files found in directory: {input_directory}")
            else:
                raise typer.BadParameter("Must specify --input-dir, --nodes, or --edges")

        # Prepare file specifications
        node_specs, edge_specs = prepare_file_specs_from_paths(all_node_files, all_edge_files)

        # Create configuration
        config = JoinConfig(
            node_files=node_specs,
            edge_files=edge_specs,
            database_path=Path(output_database) if output_database else None,
            output_format=output_format,
            schema_reporting=schema_reporting,
            required_node_fields=required_node_fields or [],
            required_edge_fields=required_edge_fields or [],
            slots_file=Path(slots_file) if slots_file else None,
            force_single_valued=force_single_valued or [],
            schema_overlay=Path(schema_overlay) if schema_overlay else None,
            quiet=quiet,
            show_progress=show_progress,
        )

        # Execute join operation
        result = join_graphs(config)

        if not quiet:
            typer.echo("Join operation completed successfully!")

    except Exception as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)


@typer_app.command()
def load(
    node_files: Annotated[
        list[str] | None, typer.Option("--nodes", "-n", help="Node files or glob patterns (can specify multiple)")
    ] = None,
    edge_files: Annotated[
        list[str] | None, typer.Option("--edges", "-e", help="Edge files or glob patterns (can specify multiple)")
    ] = None,
    input_directory: Annotated[
        str | None, typer.Option("--input-dir", "-d", help="Directory to auto-discover KGX files")
    ] = None,
    output_database: Annotated[
        str | None, typer.Option("--output", "-o", help="Path to output database file (default: in-memory)")
    ] = None,
    output_format: Annotated[
        KGXFormat, typer.Option("--format", "-f", help="Output format for any exported files")
    ] = KGXFormat.TSV,
    slots_file: Annotated[
        str | None,
        typer.Option(
            "--slots-file",
            help=(
                "YAML file with {nodes: [...], edges: [...]} — sets explicit JSONL "
                "schema, skipping inference. JSON keys NOT in the slot list are "
                "silently dropped at read time."
            ),
        ),
    ] = None,
    schema_overlay: Annotated[
        str | None,
        typer.Option(
            "--schema-overlay",
            help=(
                "LinkML YAML fragment applied to the seeded graph schema: "
                "slot_usage on Entity/Association to refine a column's slot, "
                "extra classes, or top-level slot overrides."
            ),
        ),
    ] = None,
    required_node_fields: Annotated[
        list[str] | None,
        typer.Option("--required-node-field", help="Node fields that must be present and non-empty (can specify multiple)"),
    ] = None,
    required_edge_fields: Annotated[
        list[str] | None,
        typer.Option("--required-edge-field", help="Edge fields that must be present and non-empty (can specify multiple)"),
    ] = None,
    generate_provided_by: Annotated[
        bool,
        typer.Option(
            "--generate-provided-by",
            help="Overwrite provided_by with the source filename (cat-merge style). "
                 "Off by default: load preserves any existing provided_by.",
        ),
    ] = False,
    schema_reporting: Annotated[
        bool, typer.Option("--schema-report", help="Generate schema compliance report")
    ] = False,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Suppress output")] = False,
    show_progress: Annotated[bool, typer.Option("--progress", "-p", help="Show progress bars")] = True,
) -> None:
    """Load KGX node/edge files into a DuckDB as-is.

    The first step of a build, on its own: bring a knowledge graph that is
    already represented as node and edge files into `nodes` / `edges` tables,
    ready for analysis or downstream operations (closurize, report) — without
    the deduplicate / normalize / prune stages that `merge` runs.

    Unlike `join` (cat-merge style), `load` preserves an existing `provided_by`
    instead of overwriting it with the source filename. Pass
    `--generate-provided-by` to opt into the filename-stamping behavior.

    Examples:
        # Load a KG represented as one nodes file and one edges file
        koza load -n graph_nodes.jsonl -e graph_edges.jsonl -o graph.duckdb

        # Auto-discover from a directory
        koza load --input-dir kg/ -o graph.duckdb
    """
    try:
        # Collect all node and edge files (mirrors `join`'s input handling)
        all_node_files: list[str] = []
        all_edge_files: list[str] = []

        if input_directory:
            discovered_nodes, discovered_edges = _discover_files_in_directory(Path(input_directory))
            all_node_files.extend(discovered_nodes)
            all_edge_files.extend(discovered_edges)
            if not quiet:
                print(f"📂 Auto-discovered from {input_directory}:")
                print(f"   - {len(discovered_nodes)} node files")
                print(f"   - {len(discovered_edges)} edge files")

        if node_files:
            all_node_files.extend(_expand_file_patterns(node_files))
        if edge_files:
            all_edge_files.extend(_expand_file_patterns(edge_files))

        # Remove duplicates while preserving order
        all_node_files = list(dict.fromkeys(all_node_files))
        all_edge_files = list(dict.fromkeys(all_edge_files))

        if not all_node_files and not all_edge_files:
            if input_directory:
                raise typer.BadParameter(f"No KGX files found in directory: {input_directory}")
            raise typer.BadParameter("Must specify --input-dir, --nodes, or --edges")

        config = prepare_load_config_from_paths(
            node_files=[Path(f) for f in all_node_files],
            edge_files=[Path(f) for f in all_edge_files],
            output_database=Path(output_database) if output_database else None,
            output_format=output_format,
            slots_file=Path(slots_file) if slots_file else None,
            schema_overlay=Path(schema_overlay) if schema_overlay else None,
            required_node_fields=required_node_fields or [],
            required_edge_fields=required_edge_fields or [],
            generate_provided_by=generate_provided_by,
            schema_reporting=schema_reporting,
            quiet=quiet,
            show_progress=show_progress,
        )

        result = load_graph(config)

        if not quiet:
            typer.echo(
                f"Load completed: {result.final_stats.nodes:,} nodes, "
                f"{result.final_stats.edges:,} edges"
            )

    except Exception as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)


@typer_app.command()
def split(
    file: Annotated[str, typer.Argument(help="Path to the KGX file to split")],
    fields: Annotated[str, typer.Argument(help="Comma-separated list of fields to split on")],
    output_dir: Annotated[
        str, typer.Option("--output-dir", "-o", help="Output directory for split files")
    ] = "./output",
    output_format: Annotated[
        KGXFormat | None, typer.Option("--format", "-f", help="Output format (default: preserve input format)")
    ] = None,
    remove_prefixes: Annotated[
        bool, typer.Option("--remove-prefixes", help="Remove prefixes from values in filenames")
    ] = False,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Suppress output")] = False,
    show_progress: Annotated[bool, typer.Option("--progress", "-p", help="Show progress bars")] = True,
) -> None:
    """Split a KGX file by specified fields with format conversion support"""

    try:
        # Create file specification
        input_path = Path(file)
        if not input_path.exists():
            raise FileNotFoundError(f"Input file not found: {file}")

        file_spec = FileSpec(path=input_path)

        # Parse split fields
        split_fields = [field.strip() for field in fields.split(",")]

        # Create configuration
        config = SplitConfig(
            input_file=file_spec,
            split_fields=split_fields,
            output_directory=Path(output_dir),
            output_format=output_format,
            remove_prefixes=remove_prefixes,
            quiet=quiet,
            show_progress=show_progress,
        )

        # Execute split operation
        result = split_graph(config)

        if not quiet:
            typer.echo("Split operation completed successfully!")

    except Exception as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)


@typer_app.command(name="schema-export")
def schema_export(  # noqa: PLR0913
    database: Annotated[str, typer.Argument(help="Path to a koza-built DuckDB containing _koza_schema")],
    output: Annotated[str, typer.Option(
        "--output", "-o",
        help="Path to write the exported schema YAML"
    )],
    raw: Annotated[bool, typer.Option(
        "--raw",
        help="Export the schema as-is (DenormalizedEntity/DenormalizedAssociation preserved). "
             "Default is to project denormalized classes to consumer-facing Entity/Association names."
    )] = False,
) -> None:
    """Export the koza graph schema from a DuckDB as a YAML release artifact.

    By default, the wide post-closurize classes are renamed to Entity /
    Association (matching monarch-app's convention) and the narrow post-merge
    classes are dropped. Use --raw to preserve the full internal naming —
    note that downstream consumers (monarch-app's import target, lsolr
    create-schema invocations) expect the projected names, so --raw output
    isn't drop-in compatible with the default downstream toolchain.
    """
    from koza.graph_operations.graph_schema import export_schema

    conn = duckdb.connect(database, read_only=True)
    try:
        yaml_text = export_schema(conn, project_denormalized=not raw)
    finally:
        conn.close()
    Path(output).write_text(yaml_text, encoding="utf-8")
    typer.echo(f"Wrote {output}")


@typer_app.command()
def closurize(
    database: Annotated[str, typer.Argument(help="Path to the DuckDB database file to closurize")],
    closure_file: Annotated[str | None, typer.Option(
        "--closure-file", "-c",
        help="Path to the relation-graph TSV file (subject_id, predicate_id, object_id). "
             "Omit to build denormalized views without closure: no *_closure / "
             "*_closure_label slots and no node-level has_descendant* slots."
    )] = None,
    node_fields: Annotated[list[str] | None, typer.Option(
        "--node-field", help="Predicate to expand into per-node aggregations (repeatable)"
    )] = None,
    edge_fields: Annotated[list[str] | None, typer.Option(
        "--edge-field", help="Edge field to fully expand (label + category + namespace + closure) (repeatable)"
    )] = None,
    edge_fields_to_label: Annotated[list[str] | None, typer.Option(
        "--edge-field-to-label",
        help="Edge field to expand with label/category/namespace only — no closure (repeatable)"
    )] = None,
    additional_node_constraints: Annotated[str | None, typer.Option(
        "--additional-node-constraints",
        help="SQL WHERE-clause fragment applied to per-predicate node aggregation joins. "
             "Reference edges columns via the alias `e` (e.g. `e.negated IS NULL`)."
    )] = None,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Suppress output")] = False,
) -> None:
    """Apply closure expansion to a merged graph: produce denormalized_nodes and
    denormalized_edges, evolve the stored schema to include DenormalizedEntity
    and DenormalizedAssociation classes.

    Examples:
        # Monarch-style: expand subject/object/disease-context with full closure,
        # label-only expansion for the qualifier fields, has_phenotype per-node
        # aggregation.
        koza closurize graph.duckdb -c phenio-relation-filtered.tsv \\
            --edge-field subject --edge-field object \\
            --edge-field disease_context_qualifier \\
            --edge-field-to-label species_context_qualifier \\
            --edge-field-to-label stage_qualifier \\
            --edge-field-to-label sex_qualifier \\
            --edge-field-to-label onset_qualifier \\
            --edge-field-to-label frequency_qualifier \\
            --node-field has_phenotype \\
            --additional-node-constraints "e.negated IS NULL OR e.negated = false OR e.negated = 'False'"
    """
    try:
        # Pass-through: let ClosurizeConfig own defaults so they aren't
        # duplicated between the CLI and the model.
        config_kwargs = {
            "database_path": Path(database),
            "closure_file": Path(closure_file) if closure_file is not None else None,
            "additional_node_constraints": additional_node_constraints,
            "quiet": quiet,
        }
        if node_fields is not None:
            config_kwargs["node_fields"] = node_fields
        if edge_fields is not None:
            config_kwargs["edge_fields"] = edge_fields
        if edge_fields_to_label is not None:
            config_kwargs["edge_fields_to_label"] = edge_fields_to_label
        config = ClosurizeConfig(**config_kwargs)
        result = closurize_graph(config)
        if not quiet:
            typer.echo(
                f"Closurize completed: {result.denormalized_nodes_count:,} nodes, "
                f"{result.denormalized_edges_count:,} edges"
            )
    except Exception as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)


@typer_app.command(name="information-content")
def information_content(
    database: Annotated[str, typer.Argument(help="Path to an already-closurized DuckDB database file")],
    closure_predicate: Annotated[list[str] | None, typer.Option(
        "--closure-predicate",
        help="Closure predicate(s) that define ancestry for IC / closure-size "
             "(repeatable). Default: rdfs:subClassOf",
    )] = None,
    association_category: Annotated[list[str] | None, typer.Option(
        "--association-category",
        help="Narrow the closure-size table to these edge categories (repeatable). "
             "Default: no category filter — every entity with an association-predicate "
             "edge gets a size, whatever its category",
    )] = None,
    association_predicate: Annotated[str | None, typer.Option(
        "--association-predicate",
        help="Edge predicate for entity->term associations. Default: biolink:has_phenotype",
    )] = None,
    include_negated: Annotated[bool, typer.Option(
        "--include-negated",
        help="Include negated associations in the closure-size table (default: excluded)",
    )] = False,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Suppress output")] = False,
) -> None:
    """Compute information-content and closure-size tables for a closurized graph.

    Reads the `closure` table produced by `closurize` plus the `edges` table,
    and writes two tables a downstream similarity engine can read instead of
    rebuilding per process:

      information_content  (term, ic)     -- information content per closure term
      closure_size         (entity, size) -- distinct closure subsumers per entity

    `closure_size` covers every entity with an association-predicate edge, so
    genotypes, variants and cases get sizes alongside genes and diseases.

    Run after `closurize`.

    Examples:
        # Defaults: rdfs:subClassOf closure, every has_phenotype entity
        koza information-content monarch-kg.duckdb

        # Custom closure predicate, narrowed to one association category
        koza information-content graph.duckdb \\
            --closure-predicate rdfs:subClassOf --closure-predicate BFO:0000050 \\
            --association-category biolink:GeneToPhenotypicFeatureAssociation \\
            --association-predicate biolink:has_phenotype
    """
    try:
        # Pass-through: let InformationContentConfig own defaults so they aren't
        # duplicated between the CLI and the model.
        config_kwargs = {
            "database_path": Path(database),
            "include_negated": include_negated,
            "quiet": quiet,
        }
        if closure_predicate is not None:
            config_kwargs["closure_predicates"] = closure_predicate
        if association_category is not None:
            config_kwargs["association_categories"] = association_category
        if association_predicate is not None:
            config_kwargs["association_predicate"] = association_predicate
        result = compute_information_content(InformationContentConfig(**config_kwargs))
        if not quiet:
            typer.echo(
                f"Information-content completed: {result.ic_term_count:,} terms, "
                f"{result.closure_size_entity_count:,} entities"
            )
    except Exception as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)


@typer_app.command(name="annotation-information-content")
def annotation_information_content(
    database: Annotated[str, typer.Argument(help="Path to an already-closurized DuckDB database file")],
    output_table: Annotated[str, typer.Option(
        "--output-table",
        help="Table to write (term, ic), e.g. information_content_mgi_mp; with --corpus, a shared "
             "(corpus, term, ic) table, e.g. annotation_information_content",
    )],
    association_category: Annotated[list[str], typer.Option(
        "--association-category",
        help="Edge category making up the annotation corpus (repeatable, required), "
             "e.g. biolink:GeneToPhenotypicFeatureAssociation",
    )],
    corpus: Annotated[str | None, typer.Option(
        "--corpus",
        help="Write this corpus's rows of a shared (corpus, term, ic) --output-table, replacing only them",
    )] = None,
    subject_prefix: Annotated[list[str] | None, typer.Option(
        "--subject-prefix", help="Keep associations whose subject has this CURIE prefix (repeatable), e.g. MGI",
    )] = None,
    object_prefix: Annotated[list[str] | None, typer.Option(
        "--object-prefix", help="Keep associations whose object has this CURIE prefix (repeatable), e.g. MP",
    )] = None,
    association_predicate: Annotated[str | None, typer.Option(
        "--association-predicate", help="Edge predicate for entity->term associations. Default: biolink:has_phenotype",
    )] = None,
    closure_predicate: Annotated[list[str] | None, typer.Option(
        "--closure-predicate",
        help="Closure predicate(s) that define ancestry (repeatable). Default: rdfs:subClassOf",
    )] = None,
    include_negated: Annotated[bool, typer.Option(
        "--include-negated", help="Include negated associations in the corpus (default: excluded)",
    )] = False,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Suppress output")] = False,
) -> None:
    """Compute annotation-based information content into a table.

    IC(t) = -log2(n(t) / N): n(t) = distinct entities annotated to t or a closure
    descendant of t, N = distinct annotated entities (oaklib's
    `information-content --use-associations`). Run once per annotation corpus.

    Run after `closurize`.

    Examples:
        # mouse gene -> MP corpus
        koza annotation-information-content monarch-kg.duckdb \\
            --output-table information_content_mgi_mp \\
            --association-category biolink:GeneToPhenotypicFeatureAssociation \\
            --subject-prefix MGI --object-prefix MP

        # the same corpus as rows of a table shared with other corpora
        koza annotation-information-content monarch-kg.duckdb \\
            --output-table annotation_information_content --corpus mgi_mp \\
            --association-category biolink:GeneToPhenotypicFeatureAssociation \\
            --subject-prefix MGI --object-prefix MP
    """
    try:
        config_kwargs = {
            "database_path": Path(database),
            "output_table": output_table,
            "corpus": corpus,
            "association_categories": association_category,
            "subject_prefixes": subject_prefix or None,
            "object_prefixes": object_prefix or None,
            "include_negated": include_negated,
            "quiet": quiet,
        }
        if association_predicate is not None:
            config_kwargs["association_predicate"] = association_predicate
        if closure_predicate is not None:
            config_kwargs["closure_predicates"] = closure_predicate
        result = compute_annotation_information_content(AnnotationInformationContentConfig(**config_kwargs))
        if not quiet:
            typer.echo(
                f"Annotation-information-content completed: {result.output_table}"
                f"{f' corpus {result.corpus}' if result.corpus else ''} "
                f"({result.term_count:,} terms, {result.entity_count:,} entities)"
            )
    except Exception as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1) from e


@typer_app.command(name="pairwise-similarity")
def pairwise_similarity(
    database: Annotated[str, typer.Argument(help="Closurized DuckDB database (opened read-only)")],
    output: Annotated[str, typer.Option("--output", "-o", help="Output file: .parquet, .tsv or .tsv.gz")],
    ic_table: Annotated[str, typer.Option(
        "--ic-table", help="Table of (term, ic) to score shared ancestors, e.g. information_content_mgi_mp",
    )],
    subject_root: Annotated[str, typer.Option("--subject-root", help="Subject terms: descendants of this term")],
    object_root: Annotated[str, typer.Option("--object-root", help="Object terms: descendants of this term")],
    subject_prefix: Annotated[list[str] | None, typer.Option(
        "--subject-prefix", help="Keep subject terms with this CURIE prefix (repeatable)")] = None,
    object_prefix: Annotated[list[str] | None, typer.Option(
        "--object-prefix", help="Keep object terms with this CURIE prefix (repeatable)")] = None,
    ic_corpus: Annotated[str | None, typer.Option(
        "--ic-corpus", help="Read only this corpus's rows of a shared (corpus, term, ic) --ic-table",
    )] = None,
    min_ancestor_ic: Annotated[float, typer.Option(
        "--min-ancestor-information-content", help="Keep pairs whose Resnik score is strictly greater",
    )] = 1.5,
    closure_predicate: Annotated[list[str] | None, typer.Option(
        "--closure-predicate", help="Closure predicate(s) defining ancestry (repeatable). Default: rdfs:subClassOf",
    )] = None,
    no_labels: Annotated[bool, typer.Option("--no-labels", help="Skip the label columns")] = False,
    batch_size: Annotated[int, typer.Option("--batch-size", help="Subject terms per SQL batch; peak memory grows with it, so lower it for large term sets")] = 500,
    memory_limit: Annotated[str | None, typer.Option(
        "--memory-limit", help="DuckDB memory limit, e.g. 64GB (set it under SLURM / CI)")] = None,
    threads: Annotated[int | None, typer.Option("--threads", help="DuckDB threads")] = None,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Suppress output")] = False,
) -> None:
    """All-by-all term similarity (Jaccard, Resnik, Phenodigm) between two term sets.

    Semsimian's all_by_all_pairwise_similarity, computed in DuckDB over the
    closure. Pairs are kept when Resnik (max IC of a shared ancestor, from
    --ic-table) is strictly above the threshold.

    Run after `closurize` and an IC operation (e.g. `annotation-information-content`).

    Examples:
        koza pairwise-similarity monarch-kg.duckdb -o HP_vs_MP.parquet \\
            --ic-table information_content_mgi_mp \\
            --subject-root HP:0000118 --subject-prefix HP \\
            --object-root MP:0000001 --object-prefix MP

        # IC from one corpus of a shared (corpus, term, ic) table
        koza pairwise-similarity monarch-kg.duckdb -o HP_vs_MP.parquet \\
            --ic-table annotation_information_content --ic-corpus mgi_mp \\
            --subject-root HP:0000118 --subject-prefix HP \\
            --object-root MP:0000001 --object-prefix MP
    """
    try:
        config_kwargs = {
            "database_path": Path(database),
            "output_path": Path(output),
            "ic_table": ic_table,
            "ic_corpus": ic_corpus,
            "subject_root": subject_root,
            "object_root": object_root,
            "subject_prefixes": subject_prefix or None,
            "object_prefixes": object_prefix or None,
            "min_ancestor_information_content": min_ancestor_ic,
            "batch_size": batch_size,
            "memory_limit": memory_limit,
            "threads": threads,
            "quiet": quiet,
        }
        if closure_predicate is not None:
            config_kwargs["closure_predicates"] = closure_predicate
        if no_labels:
            config_kwargs["labels_table"] = None
        result = compute_pairwise_similarity(PairwiseSimilarityConfig(**config_kwargs))
        if not quiet:
            typer.echo(
                f"Pairwise-similarity completed: {result.row_count:,} pairs "
                f"({result.subject_count:,} x {result.object_count:,} terms) -> {result.output_path}"
            )
    except Exception as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1) from e


@typer_app.command()
def profile(
    database: Annotated[str, typer.Argument(help="Path to the DuckDB database file to profile")],
    tables: Annotated[
        list[str] | None,
        typer.Option("--table", "-t", help="Table(s) to profile (repeatable). Default: auto-detect "
                     "nodes / edges / denormalized_* that are present."),
    ] = None,
    columns: Annotated[
        list[str] | None,
        typer.Option("--column", "-c", help="Override auto-detection — profile exactly these columns (repeatable)."),
    ] = None,
    top_n: Annotated[int, typer.Option("--top", "-n", help="Top values to show per column")] = 10,
    max_distinct: Annotated[
        int, typer.Option("--max-distinct", help="Cardinality cap for treating a column as categorical")
    ] = 50,
    max_ratio: Annotated[
        float, typer.Option("--max-ratio", help="Or distinct/row-count ratio cap for categorical")
    ] = 0.01,
    output_file: Annotated[
        str | None,
        typer.Option("--output", "-o", help="Also write long-form (table, column, value, count) to a file"),
    ] = None,
    output_format: Annotated[
        TabularReportFormat, typer.Option("--format", "-f", help="Format for --output")
    ] = TabularReportFormat.TSV,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Suppress the rendered summary")] = False,
) -> None:
    """Profile the shape of a graph: schema-smart categorical breakdowns.

    Renders per-column marginal distributions (counts by predicate, category,
    namespace, knowledge source, ...) for each table. Which columns are
    "categorical" is auto-detected from the Biolink schema (enums, the category
    designator, knowledge-source/`type` slot families) plus a DuckDB cardinality
    probe — so it adapts to whatever graph you point it at, not a fixed list.

    Examples:
        koza profile graph.duckdb
        koza profile graph.duckdb -t denormalized_edges --top 15
        koza profile graph.duckdb -o shape.parquet -f parquet
    """
    try:
        config = ProfileConfig(
            database_path=Path(database),
            tables=tables or None,
            columns=columns or None,
            top_n=top_n,
            max_distinct=max_distinct,
            max_ratio=max_ratio,
            output_file=Path(output_file) if output_file else None,
            output_format=output_format,
            quiet=quiet,
        )
        result = profile_graph(config)
        if not quiet:
            typer.echo(render_profile(result))
        if result.output_file:
            typer.echo(f"Wrote marginals to {result.output_file}")
    except Exception as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)


@typer_app.command()
def prune(
    database: Annotated[str, typer.Argument(help="Path to the DuckDB database file to prune")],
    keep_singletons: Annotated[
        bool, typer.Option("--keep-singletons", help="Keep singleton nodes in main table")
    ] = False,  # Will be set to True if remove_singletons is False
    remove_singletons: Annotated[
        bool, typer.Option("--remove-singletons", help="Move singleton nodes to separate table")
    ] = False,
    min_component_size: Annotated[
        int | None, typer.Option("--min-component-size", help="Minimum connected component size (experimental)")
    ] = None,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Suppress output")] = False,
    show_progress: Annotated[bool, typer.Option("--progress", "-p", help="Show progress bars")] = True,
) -> None:
    """Prune graph by removing dangling edges and handling singleton nodes

    Examples:
        # Keep singleton nodes, move dangling edges
        koza prune graph.duckdb

        # Remove singleton nodes to separate table
        koza prune graph.duckdb --remove-singletons

        # Experimental: filter small components
        koza prune graph.duckdb --min-component-size 10
    """

    try:
        database_path = Path(database)
        if not database_path.exists():
            raise typer.BadParameter(f"Database file not found: {database}")

        # Set default behavior: keep singletons unless explicitly removing
        if not keep_singletons and not remove_singletons:
            keep_singletons = True

        # Create configuration
        config = PruneConfig(
            database_path=database_path,
            keep_singletons=keep_singletons,
            remove_singletons=remove_singletons,
            min_component_size=min_component_size,
            quiet=quiet,
            show_progress=show_progress,
        )

        # Execute prune operation
        result = prune_graph(config)

        if not quiet:
            typer.echo("Prune operation completed successfully!")

    except Exception as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)


@typer_app.command()
def append(
    database: Annotated[str, typer.Argument(help="Path to existing DuckDB database file")],
    node_files: Annotated[
        list[str] | None, typer.Option("--nodes", "-n", help="Node files or glob patterns (can specify multiple)")
    ] = None,
    edge_files: Annotated[
        list[str] | None, typer.Option("--edges", "-e", help="Edge files or glob patterns (can specify multiple)")
    ] = None,
    input_directory: Annotated[
        str | None, typer.Option("--input-dir", "-d", help="Directory to auto-discover KGX files")
    ] = None,
    deduplicate: Annotated[bool, typer.Option("--deduplicate", help="Remove duplicates during append")] = False,
    schema_reporting: Annotated[
        bool, typer.Option("--schema-report", help="Generate schema compliance report")
    ] = False,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Suppress output")] = False,
    show_progress: Annotated[bool, typer.Option("--progress", "-p", help="Show progress bars")] = True,
) -> None:
    """Append new KGX files to an existing graph database

    Examples:
        # Append specific files to existing database
        koza append graph.duckdb -n new_nodes.tsv -e new_edges.tsv

        # Auto-discover files in directory and append
        koza append graph.duckdb --input-dir new_data/

        # Append with deduplication and schema reporting
        koza append graph.duckdb -n "*.tsv" --deduplicate --schema-report
    """

    try:
        database_path = Path(database)
        if not database_path.exists():
            raise typer.BadParameter(f"Database file not found: {database}")

        # Collect all node and edge files
        all_node_files = []
        all_edge_files = []

        # Auto-discover from directory if specified
        if input_directory:
            dir_path = Path(input_directory)
            discovered_nodes, discovered_edges = _discover_files_in_directory(dir_path)
            all_node_files.extend(discovered_nodes)
            all_edge_files.extend(discovered_edges)

            if not quiet:
                print(f"📂 Auto-discovered from {input_directory}:")
                print(f"   - {len(discovered_nodes)} node files")
                print(f"   - {len(discovered_edges)} edge files")

        # Add files from explicit options (with glob expansion)
        if node_files:
            expanded_nodes = _expand_file_patterns(node_files)
            all_node_files.extend(expanded_nodes)

            if not quiet and len(expanded_nodes) > len(node_files):
                print(f"🔍 Expanded {len(node_files)} node patterns to {len(expanded_nodes)} files")

        if edge_files:
            expanded_edges = _expand_file_patterns(edge_files)
            all_edge_files.extend(expanded_edges)

            if not quiet and len(expanded_edges) > len(edge_files):
                print(f"🔍 Expanded {len(edge_files)} edge patterns to {len(expanded_edges)} files")

        # Remove duplicates while preserving order
        all_node_files = list(dict.fromkeys(all_node_files))
        all_edge_files = list(dict.fromkeys(all_edge_files))

        # Validate we have at least some files
        if not all_node_files and not all_edge_files:
            if input_directory:
                raise typer.BadParameter(f"No KGX files found in directory: {input_directory}")
            else:
                raise typer.BadParameter("Must specify --input-dir, --nodes, or --edges")

        # Prepare file specifications
        node_specs, edge_specs = prepare_file_specs_from_paths(all_node_files, all_edge_files)

        # Create configuration
        config = AppendConfig(
            database_path=database_path,
            node_files=node_specs,
            edge_files=edge_specs,
            deduplicate=deduplicate,
            schema_reporting=schema_reporting,
            quiet=quiet,
            show_progress=show_progress,
        )

        # Execute append operation
        result = append_graphs(config)

        if not quiet:
            typer.echo("Append operation completed successfully!")

    except Exception as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)


@typer_app.command()
def normalize(
    database: Annotated[str, typer.Argument(help="Path to existing DuckDB database file")],
    mapping_files: Annotated[
        list[str] | None,
        typer.Option("--mappings", "-m", help="SSSOM mapping files or glob patterns (can specify multiple)"),
    ] = None,
    mappings_directory: Annotated[
        str | None, typer.Option("--mappings-dir", "-d", help="Directory containing SSSOM mapping files")
    ] = None,
    use_match: Annotated[
        list[str] | None,
        typer.Option(
            "--use-match",
            help=(
                "SSSOM predicate CURIE to apply, e.g. skos:exactMatch (can specify multiple). "
                "Default: apply every mapping regardless of predicate_id."
            ),
        ),
    ] = None,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Suppress output")] = False,
    show_progress: Annotated[bool, typer.Option("--progress", "-p", help="Show progress bars")] = True,
) -> None:
    """Apply SSSOM mappings to normalize edge subject/object references

    This operation loads SSSOM mapping files and applies them to rewrite edge
    subject and object identifiers to their canonical/equivalent forms. Node
    identifiers themselves are not changed - only edge references are normalized.

    Examples:
        # Apply specific mapping files
        koza normalize graph.duckdb -m gene_mappings.sssom.tsv -m mondo.sssom.tsv

        # Auto-discover SSSOM files in directory
        koza normalize graph.duckdb --mappings-dir ./sssom/

        # Apply mappings with glob pattern
        koza normalize graph.duckdb -m "*.sssom.tsv"

        # Only apply exact matches, ignoring close/broad/narrow mappings
        koza normalize graph.duckdb -m "*.sssom.tsv" --use-match skos:exactMatch
    """

    try:
        database_path = Path(database)
        if not database_path.exists():
            raise typer.BadParameter(f"Database file not found: {database}")

        # Collect all mapping files
        all_mapping_files = []

        # Auto-discover from directory if specified
        if mappings_directory:
            dir_path = Path(mappings_directory)
            if not dir_path.exists():
                raise typer.BadParameter(f"Mappings directory not found: {mappings_directory}")

            # Look for SSSOM files (*.sssom.tsv)
            discovered_mappings = list(dir_path.glob("*.sssom.tsv"))
            all_mapping_files.extend([str(f) for f in discovered_mappings])

            if not quiet:
                print(f"📂 Auto-discovered {len(discovered_mappings)} SSSOM files from {mappings_directory}")

        # Add files from explicit options (with glob expansion)
        if mapping_files:
            expanded_mappings = _expand_file_patterns(mapping_files)
            all_mapping_files.extend(expanded_mappings)

            if not quiet and len(expanded_mappings) > len(mapping_files):
                print(f"🔍 Expanded {len(mapping_files)} mapping patterns to {len(expanded_mappings)} files")

        # Remove duplicates while preserving order
        all_mapping_files = list(dict.fromkeys(all_mapping_files))

        # Validate we have at least some mapping files
        if not all_mapping_files:
            if mappings_directory:
                raise typer.BadParameter(f"No SSSOM files found in directory: {mappings_directory}")
            else:
                raise typer.BadParameter("Must specify --mappings-dir or --mappings")

        # Prepare mapping file specifications
        mapping_specs = prepare_mapping_file_specs_from_paths([Path(f) for f in all_mapping_files])

        # Create configuration
        config = NormalizeConfig(
            database_path=database_path,
            mapping_files=mapping_specs,
            use_match=use_match or None,
            quiet=quiet,
            show_progress=show_progress,
        )

        # Execute normalize operation
        result = normalize_graph(config)

    except Exception as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)

    if not result.success:
        typer.echo("Normalize operation failed!", err=True)
        raise typer.Exit(1)

    if not quiet:
        typer.echo("Normalize operation completed successfully!")


@typer_app.command()
def canonicalize(
    database: Annotated[str, typer.Argument(help="Path to existing DuckDB database file")],
    context: Annotated[
        str,
        typer.Option("--context", "-c", help="prefixmaps context to canonicalize against"),
    ] = "merged",
    only: Annotated[
        list[str] | None,
        typer.Option(
            "--only",
            help="Repair only this prefix (case-insensitive, e.g. --only hgnc); repeatable. "
            "Default: every prefix with alternate casing.",
        ),
    ] = None,
    deduplicate: Annotated[
        bool,
        typer.Option(
            "--deduplicate",
            help="Nodes only: remove rewritten node rows whose id duplicates an existing node, "
            "keeping the pre-existing row. Only acts on rows rewritten in this run, so pass it on "
            "the repair run itself. Edges are never deduplicated",
        ),
    ] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Run everything and roll it back, reporting exact counts")
    ] = False,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Suppress output")] = False,
) -> None:
    """Repair CURIE prefixes with alternate casing against a prefixmaps context

    Rewrites node ids and edge subject/object references whose prefix matches a
    canonical prefix case-insensitively but not exactly (e.g. hgnc:746 ->
    HGNC:746). Each change is recorded in the prefix_canonicalization_log
    table. Prefixes unknown to the context are reported by `koza report
    prefixes` and never touched.

    Only the nodes and edges tables are rewritten. Derived tables (closure,
    denormalized_*, mappings, ...) keep the old ids, so run this before
    closurize / denormalize, or rebuild them afterwards.

    Examples:
        # Preview the repairs
        koza canonicalize graph.duckdb --dry-run

        # Apply against the default merged context
        koza canonicalize graph.duckdb

        # Repair only one prefix
        koza canonicalize graph.duckdb --only hgnc

        # Preview, then repair and remove the duplicate node rows the repair creates
        koza canonicalize graph.duckdb --dry-run --deduplicate
        koza canonicalize graph.duckdb --deduplicate

        # Use a different prefixmaps context
        koza canonicalize graph.duckdb --context bioregistry.upper
    """

    try:
        database_path = Path(database)
        if not database_path.exists():
            raise typer.BadParameter(f"Database file not found: {database}")

        config = CanonicalizeConfig(
            database_path=database_path, context=context, only=only, deduplicate=deduplicate, dry_run=dry_run, quiet=quiet
        )
        result = canonicalize_graph(config)

        if not result.success:
            raise typer.Exit(1)

        if not quiet:
            typer.echo("Canonicalize operation completed successfully!")

    except typer.Exit:
        raise
    except Exception as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)


@typer_app.command()
def merge(
    node_files: Annotated[
        list[str] | None, typer.Option("--nodes", "-n", help="Node files or glob patterns (can specify multiple)")
    ] = None,
    edge_files: Annotated[
        list[str] | None, typer.Option("--edges", "-e", help="Edge files or glob patterns (can specify multiple)")
    ] = None,
    mapping_files: Annotated[
        list[str] | None,
        typer.Option("--mappings", "-m", help="SSSOM mapping files or glob patterns (can specify multiple)"),
    ] = None,
    input_directory: Annotated[
        str | None, typer.Option("--input-dir", "-d", help="Directory to auto-discover KGX files")
    ] = None,
    mappings_directory: Annotated[
        str | None, typer.Option("--mappings-dir", help="Directory containing SSSOM mapping files")
    ] = None,
    output_database: Annotated[
        str | None, typer.Option("--output", "-o", help="Path to output database file (default: temporary)")
    ] = None,
    export_final: Annotated[bool, typer.Option("--export", help="Export final clean data to files")] = False,
    export_directory: Annotated[
        str | None, typer.Option("--export-dir", help="Directory for exported files (required if --export)")
    ] = None,
    output_format: Annotated[
        KGXFormat, typer.Option("--format", "-f", help="Output format for exported files")
    ] = KGXFormat.TSV,
    archive: Annotated[bool, typer.Option("--archive", help="Export as archive (tar) instead of loose files")] = False,
    compress: Annotated[
        bool, typer.Option("--compress", help="Compress archive as tar.gz (requires --archive)")
    ] = False,
    graph_name: Annotated[
        str | None, typer.Option("--graph-name", help="Name for graph files in archive (default: merged_graph)")
    ] = None,
    skip_normalize: Annotated[bool, typer.Option("--skip-normalize", help="Skip normalization step")] = False,
    use_match: Annotated[
        list[str] | None,
        typer.Option(
            "--use-match",
            help=(
                "SSSOM predicate CURIE to apply during normalization, e.g. skos:exactMatch "
                "(can specify multiple). Default: apply every mapping regardless of predicate_id."
            ),
        ),
    ] = None,
    skip_prune: Annotated[bool, typer.Option("--skip-prune", help="Skip pruning step")] = False,
    keep_singletons: Annotated[bool, typer.Option("--keep-singletons", help="Keep singleton nodes (default)")] = True,
    remove_singletons: Annotated[
        bool, typer.Option("--remove-singletons", help="Move singleton nodes to separate table")
    ] = False,
    required_node_fields: Annotated[
        list[str] | None,
        typer.Option("--required-node-field", help="Node fields that must be present and non-empty (can specify multiple)"),
    ] = None,
    required_edge_fields: Annotated[
        list[str] | None,
        typer.Option("--required-edge-field", help="Edge fields that must be present and non-empty (can specify multiple)"),
    ] = None,
    schema_overlay: Annotated[
        str | None,
        typer.Option(
            "--schema-overlay",
            help=(
                "LinkML YAML fragment applied to the seeded graph schema: "
                "slot_usage on Entity/Association to refine a column's slot, "
                "extra classes, or top-level slot overrides."
            ),
        ),
    ] = None,
    force_single_valued: Annotated[
        list[str] | None,
        typer.Option(
            "--force-single-valued",
            help=(
                "Collapse this Biolink-multivalued slot to a scalar during the join "
                "step, keeping only the first array element (repeatable). Default: "
                "none — Biolink multivalued slots are preserved as arrays."
            ),
        ),
    ] = None,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Suppress output")] = False,
    show_progress: Annotated[bool, typer.Option("--progress", "-p", help="Show progress bars")] = True,
) -> None:
    """Complete merge pipeline: join → normalize → prune

    This composite operation orchestrates the full graph processing pipeline:
    1. Join: Load and combine multiple KGX files into a unified database
    2. Normalize: Apply SSSOM mappings to edge subject/object references
    3. Prune: Remove dangling edges and handle singleton nodes

    The pipeline can be customized by skipping steps or configuring options.

    Examples:
        # Full pipeline with auto-discovery
        koza merge --input-dir ./data/ --mappings-dir ./sssom/ -o clean_graph.duckdb

        # Specific files with export
        koza merge -n nodes.tsv -e edges.tsv -m mappings.sssom.tsv --export --export-dir ./output/

        # Skip normalization, only join and prune
        koza merge -n "*.tsv" -e "*.tsv" --skip-normalize -o graph.duckdb

        # Custom singleton handling
        koza merge --input-dir ./data/ -m "*.sssom.tsv" --remove-singletons
    """

    try:
        # Collect all input files
        all_node_files = []
        all_edge_files = []
        all_mapping_files = []

        # Auto-discover from directory if specified
        if input_directory:
            dir_path = Path(input_directory)
            if not dir_path.exists():
                raise typer.BadParameter(f"Input directory not found: {input_directory}")

            discovered_nodes, discovered_edges = _discover_files_in_directory(dir_path)
            all_node_files.extend(discovered_nodes)
            all_edge_files.extend(discovered_edges)

            if not quiet:
                print(f"📂 Auto-discovered from {input_directory}:")
                print(f"   - {len(discovered_nodes)} node files")
                print(f"   - {len(discovered_edges)} edge files")

        # Add files from explicit options (with glob expansion)
        if node_files:
            expanded_nodes = _expand_file_patterns(node_files)
            all_node_files.extend(expanded_nodes)

            if not quiet and len(expanded_nodes) > len(node_files):
                print(f"🔍 Expanded {len(node_files)} node patterns to {len(expanded_nodes)} files")

        if edge_files:
            expanded_edges = _expand_file_patterns(edge_files)
            all_edge_files.extend(expanded_edges)

            if not quiet and len(expanded_edges) > len(edge_files):
                print(f"🔍 Expanded {len(edge_files)} edge patterns to {len(expanded_edges)} files")

        # Auto-discover mappings from directory if specified
        if mappings_directory:
            dir_path = Path(mappings_directory)
            if not dir_path.exists():
                raise typer.BadParameter(f"Mappings directory not found: {mappings_directory}")

            discovered_mappings = list(dir_path.glob("*.sssom.tsv"))
            all_mapping_files.extend([str(f) for f in discovered_mappings])

            if not quiet:
                print(f"📂 Auto-discovered {len(discovered_mappings)} SSSOM files from {mappings_directory}")

        # Add mapping files from explicit options
        if mapping_files:
            expanded_mappings = _expand_file_patterns(mapping_files)
            all_mapping_files.extend(expanded_mappings)

            if not quiet and len(expanded_mappings) > len(mapping_files):
                print(f"🔍 Expanded {len(mapping_files)} mapping patterns to {len(expanded_mappings)} files")

        # Remove duplicates while preserving order
        all_node_files = list(dict.fromkeys(all_node_files))
        all_edge_files = list(dict.fromkeys(all_edge_files))
        all_mapping_files = list(dict.fromkeys(all_mapping_files))

        # Validate inputs
        if not all_node_files and not all_edge_files:
            if input_directory:
                raise typer.BadParameter(f"No KGX files found in directory: {input_directory}")
            else:
                raise typer.BadParameter("Must specify --input-dir, --nodes, or --edges")

        if not skip_normalize and not all_mapping_files:
            if mappings_directory:
                raise typer.BadParameter(f"No SSSOM files found in directory: {mappings_directory}")
            else:
                raise typer.BadParameter("Must specify --mappings-dir, --mappings, or --skip-normalize")

        if export_final and not export_directory:
            raise typer.BadParameter("Must specify --export-dir when using --export")

        if compress and not archive:
            raise typer.BadParameter("--compress requires --archive to be enabled")

        # Prepare file specifications
        config = prepare_merge_config_from_paths(
            node_files=[Path(f) for f in all_node_files],
            edge_files=[Path(f) for f in all_edge_files],
            mapping_files=[Path(f) for f in all_mapping_files],
            output_database=Path(output_database) if output_database else None,
            skip_normalize=skip_normalize,
            use_match=use_match or None,
            skip_prune=skip_prune,
            keep_singletons=keep_singletons,
            remove_singletons=remove_singletons,
            export_final=export_final,
            export_directory=Path(export_directory) if export_directory else None,
            output_format=output_format,
            archive=archive,
            compress=compress,
            graph_name=graph_name,
            required_node_fields=required_node_fields or [],
            required_edge_fields=required_edge_fields or [],
            force_single_valued=force_single_valued or [],
            schema_overlay=Path(schema_overlay) if schema_overlay else None,
            quiet=quiet,
            show_progress=show_progress,
        )

        # Execute merge pipeline
        result = merge_graphs(config)

    except Exception as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)

    if not result.success:
        for error in result.errors:
            typer.echo(f"Error: {error}", err=True)
        typer.echo("Merge pipeline failed!", err=True)
        raise typer.Exit(1)

    if not quiet:
        typer.echo("Merge pipeline completed successfully!")
        if result.exported_files:
            print(f"📁 Exported files: {len(result.exported_files)}")
            for file_path in result.exported_files:
                print(f"   - {file_path}")


# Report Commands


@typer_app.command(name="report")
def report_cmd(
    report_type: Annotated[
        str, typer.Argument(help="Type of report: qc, graph-stats, schema, connectivity, or prefixes")
    ],
    database: Annotated[str, typer.Option("--database", "-d", help="Path to DuckDB database file")],
    output: Annotated[
        str | None, typer.Option("--output", "-o", help="Path to output report file (YAML format)")
    ] = None,
    output_dir: Annotated[
        str | None,
        typer.Option("--output-dir", help="Directory for sidecar output files (used by connectivity report)"),
    ] = None,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Suppress progress output")] = False,
    context: Annotated[
        str,
        typer.Option("--context", help="prefixmaps context (prefixes report only)"),
    ] = "merged",
):
    """
    Generate comprehensive reports for KGX graph databases.

    Available report types:

    • qc: Quality control analysis by data source

    • graph-stats: Comprehensive graph statistics (similar to merged_graph_stats.yaml)

    • schema: Database schema analysis and biolink compliance

    • connectivity: Connected component analysis (requires koza[grape])

    • prefixes: CURIE prefix census against a prefixmaps context

    Examples:

        # Generate QC report
        koza report qc -d merged.duckdb -o qc_report.yaml

        # Generate graph statistics
        koza report graph-stats -d merged.duckdb -o graph_stats.yaml

        # Generate schema report
        koza report schema -d merged.duckdb -o schema_report.yaml

        # Generate connectivity report with parquet sidecars
        koza report connectivity -d merged.duckdb --output-dir cc_output/ -o cc_summary.yaml

        # Census CURIE prefixes against the merged prefixmaps context
        koza report prefixes -d merged.duckdb -o prefixes.yaml

        # Quick QC analysis (console output only)
        koza report qc -d merged.duckdb
    """

    try:
        database_path = Path(database)
        if not database_path.exists():
            raise typer.BadParameter(f"Database file not found: {database}")

        output_path = Path(output) if output else None

        if report_type == "qc":
            config = QCReportConfig(database_path=database_path, output_file=output_path, quiet=quiet)
            result = generate_qc_report(config)

            if not quiet:
                typer.echo("✓ QC report generated successfully")
                if result.output_file:
                    typer.echo(f"Report saved to: {result.output_file}")

        elif report_type == "graph-stats":
            config = GraphStatsConfig(database_path=database_path, output_file=output_path, quiet=quiet)
            result = generate_graph_stats(config)

            if not quiet:
                typer.echo("✓ Graph statistics report generated successfully")
                if result.output_file:
                    typer.echo(f"Report saved to: {result.output_file}")

        elif report_type == "schema":
            config = SchemaReportConfig(database_path=database_path, output_file=output_path, quiet=quiet)
            result = generate_schema_compliance_report(config)

            if not quiet:
                typer.echo("✓ Schema report generated successfully")
                if result.output_file:
                    typer.echo(f"Report saved to: {result.output_file}")

        elif report_type == "connectivity":
            connectivity_config = ConnectivityReportConfig(
                database_path=database_path,
                output_dir=Path(output_dir) if output_dir else None,
                output_file=output_path,
                quiet=quiet,
            )
            result = generate_connectivity_report(connectivity_config)

            if not quiet:
                typer.echo("✓ Connectivity report generated successfully")
                if result.output_file:
                    typer.echo(f"YAML summary: {result.output_file}")
                for name, path in result.parquet_files.items():
                    typer.echo(f"  {name}: {path}")

        elif report_type == "prefixes":
            prefix_config = PrefixReportConfig(
                database_path=database_path,
                context=context,
                output_file=output_path,
                quiet=quiet,
            )
            result = generate_prefix_report(prefix_config)

            if not quiet:
                typer.echo("✓ Prefix report generated successfully")
                if result.output_file:
                    typer.echo(f"Report saved to: {result.output_file}")

        else:
            raise typer.BadParameter(
                f"Unknown report type: {report_type}. Choose from: qc, graph-stats, schema, connectivity, prefixes"
            )

    except Exception as e:
        typer.echo(f"Error generating {report_type} report: {e}", err=True)
        raise typer.Exit(1)


# Tabular Report Commands


@typer_app.command(name="node-report")
def node_report_cmd(
    database: Annotated[
        str | None, typer.Option("--database", "-d", help="Path to DuckDB database file")
    ] = None,
    node_file: Annotated[
        str | None, typer.Option("--file", "-f", help="Path to node file (TSV, JSONL, or Parquet)")
    ] = None,
    output: Annotated[str, typer.Option("--output", "-o", help="Path to output report file")] = None,
    format: Annotated[
        TabularReportFormat | None,
        typer.Option("--format", help="Output format (default: infer from -o extension, else tsv)"),
    ] = None,
    columns: Annotated[
        list[str] | None,
        typer.Option("--column", "-c", help="Categorical columns to group by (can specify multiple)"),
    ] = None,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Suppress progress output")] = False,
):
    """
    Generate tabular node report with GROUP BY ALL categorical columns.

    Outputs count of nodes grouped by categorical columns (namespace, category, etc.).

    Examples:

        # From database
        koza node-report -d merged.duckdb -o node_report.tsv

        # From file
        koza node-report -f nodes.tsv -o node_report.parquet --format parquet

        # Custom columns
        koza node-report -d merged.duckdb -o report.tsv -c namespace -c category -c provided_by
    """
    try:
        if not database and not node_file:
            raise typer.BadParameter("Must specify either --database or --file")

        # Build config
        config_kwargs = {
            "output_file": Path(output) if output else None,
            "output_format": _resolve_tabular_format(output, format),
            "quiet": quiet,
        }

        if database:
            db_path = Path(database)
            if not db_path.exists():
                raise typer.BadParameter(f"Database file not found: {database}")
            config_kwargs["database_path"] = db_path
        else:
            file_path = Path(node_file)
            if not file_path.exists():
                raise typer.BadParameter(f"Node file not found: {node_file}")
            config_kwargs["node_file"] = FileSpec(path=file_path)

        if columns:
            config_kwargs["categorical_columns"] = columns

        config = NodeReportConfig(**config_kwargs)
        result = generate_node_report(config)

        if not quiet:
            typer.echo("✓ Node report generated successfully")
            if result.output_file:
                typer.echo(f"Report saved to: {result.output_file}")

    except Exception as e:
        typer.echo(f"Error generating node report: {e}", err=True)
        raise typer.Exit(1)


@typer_app.command(name="edge-report")
def edge_report_cmd(
    database: Annotated[
        str | None, typer.Option("--database", "-d", help="Path to DuckDB database file")
    ] = None,
    node_file: Annotated[
        str | None, typer.Option("--nodes", "-n", help="Path to node file (for denormalization)")
    ] = None,
    edge_file: Annotated[
        str | None, typer.Option("--edges", "-e", help="Path to edge file (TSV, JSONL, or Parquet)")
    ] = None,
    output: Annotated[str, typer.Option("--output", "-o", help="Path to output report file")] = None,
    format: Annotated[
        TabularReportFormat | None,
        typer.Option("--format", help="Output format (default: infer from -o extension, else tsv)"),
    ] = None,
    columns: Annotated[
        list[str] | None,
        typer.Option("--column", "-c", help="Categorical columns to group by (can specify multiple)"),
    ] = None,
    set_columns: Annotated[
        list[str] | None,
        typer.Option(
            "--set-column", "-s",
            help="Slots to summarize as the distinct set of values per group instead "
                 "of grouping on them (e.g. knowledge_level, agent_type, "
                 "primary_knowledge_source). Switches to the SPQO 'edge type shape' summary.",
        ),
    ] = None,
    percentile_columns: Annotated[
        list[str] | None,
        typer.Option(
            "--percentile-column", "-P",
            help="Numeric slots to summarize per group as `<slot>_avg` + `<slot>_quantiles` "
                 "(list slots summarize element count, e.g. publications; numeric slots the value).",
        ),
    ] = None,
    proportion: Annotated[
        bool,
        typer.Option("--proportion", help="Add a `proportion` column (group count / total edges)."),
    ] = False,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Suppress progress output")] = False,
):
    """
    Generate tabular edge report with denormalized node info.

    Joins edges to nodes to get subject_category, object_category, etc., then
    outputs count of edges grouped by categorical columns.

    With --set-column, switches to a kgxval-style "edge type shape" summary: one
    row per (subject_category, predicate, object_category, ...) group, with each
    set column reported as the distinct set of values that group spans.

    Examples:

        # From database
        koza edge-report -d merged.duckdb -o edge_report.tsv

        # From files
        koza edge-report -n nodes.tsv -e edges.tsv -o edge_report.parquet --format parquet

        # Custom columns
        koza edge-report -d merged.duckdb -o report.tsv \\
            -c subject_category -c predicate -c object_category -c primary_knowledge_source

        # SPQO edge-type-shape summary with proportion + term sets
        koza edge-report -d merged.duckdb -o summary.parquet --format parquet --proportion \\
            -c subject_category -c predicate -c object_category \\
            -s knowledge_level -s agent_type -s primary_knowledge_source
    """
    try:
        if not database and not edge_file:
            raise typer.BadParameter("Must specify either --database or --edges")

        # Build config
        config_kwargs = {
            "output_file": Path(output) if output else None,
            "output_format": _resolve_tabular_format(output, format),
            "quiet": quiet,
        }

        if database:
            db_path = Path(database)
            if not db_path.exists():
                raise typer.BadParameter(f"Database file not found: {database}")
            config_kwargs["database_path"] = db_path
        else:
            if edge_file:
                edge_path = Path(edge_file)
                if not edge_path.exists():
                    raise typer.BadParameter(f"Edge file not found: {edge_file}")
                config_kwargs["edge_file"] = FileSpec(path=edge_path)

            if node_file:
                node_path = Path(node_file)
                if not node_path.exists():
                    raise typer.BadParameter(f"Node file not found: {node_file}")
                config_kwargs["node_file"] = FileSpec(path=node_path)

        if columns:
            config_kwargs["categorical_columns"] = columns
        if set_columns:
            config_kwargs["set_columns"] = set_columns
        if percentile_columns:
            config_kwargs["percentile_columns"] = percentile_columns
        if proportion:
            config_kwargs["include_proportion"] = True

        config = EdgeReportConfig(**config_kwargs)
        result = generate_edge_report(config)

        if not quiet:
            typer.echo("✓ Edge report generated successfully")
            if result.output_file:
                typer.echo(f"Report saved to: {result.output_file}")

    except Exception as e:
        typer.echo(f"Error generating edge report: {e}", err=True)
        raise typer.Exit(1)


@typer_app.command(name="node-examples")
def node_examples_cmd(
    database: Annotated[
        str | None, typer.Option("--database", "-d", help="Path to DuckDB database file")
    ] = None,
    node_file: Annotated[
        str | None, typer.Option("--file", "-f", help="Path to node file (TSV, JSONL, or Parquet)")
    ] = None,
    output: Annotated[str, typer.Option("--output", "-o", help="Path to output examples file")] = None,
    format: Annotated[
        TabularReportFormat | None,
        typer.Option("--format", help="Output format (default: infer from -o extension, else tsv)"),
    ] = None,
    sample_size: Annotated[
        int, typer.Option("--sample-size", "-n", help="Number of examples per type")
    ] = 5,
    type_column: Annotated[
        str, typer.Option("--type-column", "-t", help="Column to partition examples by")
    ] = "category",
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Suppress progress output")] = False,
):
    """
    Generate sample rows per node type.

    Samples N example rows for each distinct value in the type column (default: category).

    Examples:

        # From database (5 examples per category)
        koza node-examples -d merged.duckdb -o node_examples.tsv

        # From file with 10 examples per type
        koza node-examples -f nodes.tsv -o examples.tsv -n 10

        # Group by different column
        koza node-examples -d merged.duckdb -o examples.tsv -t provided_by
    """
    try:
        if not database and not node_file:
            raise typer.BadParameter("Must specify either --database or --file")

        # Build config
        config_kwargs = {
            "output_file": Path(output) if output else None,
            "output_format": _resolve_tabular_format(output, format),
            "sample_size": sample_size,
            "type_column": type_column,
            "quiet": quiet,
        }

        if database:
            db_path = Path(database)
            if not db_path.exists():
                raise typer.BadParameter(f"Database file not found: {database}")
            config_kwargs["database_path"] = db_path
        else:
            file_path = Path(node_file)
            if not file_path.exists():
                raise typer.BadParameter(f"Node file not found: {node_file}")
            config_kwargs["node_file"] = FileSpec(path=file_path)

        config = NodeExamplesConfig(**config_kwargs)
        result = generate_node_examples(config)

        if not quiet:
            typer.echo("✓ Node examples generated successfully")
            if result.output_file:
                typer.echo(f"Examples saved to: {result.output_file}")

    except Exception as e:
        typer.echo(f"Error generating node examples: {e}", err=True)
        raise typer.Exit(1)


@typer_app.command(name="edge-examples")
def edge_examples_cmd(
    database: Annotated[
        str | None, typer.Option("--database", "-d", help="Path to DuckDB database file")
    ] = None,
    node_file: Annotated[
        str | None, typer.Option("--nodes", "-n", help="Path to node file (for denormalization)")
    ] = None,
    edge_file: Annotated[
        str | None, typer.Option("--edges", "-e", help="Path to edge file (TSV, JSONL, or Parquet)")
    ] = None,
    output: Annotated[str, typer.Option("--output", "-o", help="Path to output examples file")] = None,
    format: Annotated[
        TabularReportFormat | None,
        typer.Option("--format", help="Output format (default: infer from -o extension, else tsv)"),
    ] = None,
    sample_size: Annotated[
        int, typer.Option("--sample-size", "-s", help="Number of examples per type")
    ] = 5,
    type_columns: Annotated[
        list[str] | None,
        typer.Option("--type-column", "-t", help="Columns to partition examples by (can specify multiple)"),
    ] = None,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Suppress progress output")] = False,
):
    """
    Generate sample rows per edge type.

    Samples N example rows for each distinct combination of type columns
    (default: subject_category, predicate, object_category).

    Examples:

        # From database (5 examples per edge type)
        koza edge-examples -d merged.duckdb -o edge_examples.tsv

        # From files with 10 examples
        koza edge-examples -n nodes.tsv -e edges.tsv -o examples.tsv -s 10

        # Custom type columns
        koza edge-examples -d merged.duckdb -o examples.tsv -t predicate -t primary_knowledge_source
    """
    try:
        if not database and not edge_file:
            raise typer.BadParameter("Must specify either --database or --edges")

        # Build config
        config_kwargs = {
            "output_file": Path(output) if output else None,
            "output_format": _resolve_tabular_format(output, format),
            "sample_size": sample_size,
            "quiet": quiet,
        }

        if type_columns:
            config_kwargs["type_columns"] = type_columns

        if database:
            db_path = Path(database)
            if not db_path.exists():
                raise typer.BadParameter(f"Database file not found: {database}")
            config_kwargs["database_path"] = db_path
        else:
            if edge_file:
                edge_path = Path(edge_file)
                if not edge_path.exists():
                    raise typer.BadParameter(f"Edge file not found: {edge_file}")
                config_kwargs["edge_file"] = FileSpec(path=edge_path)

            if node_file:
                node_path = Path(node_file)
                if not node_path.exists():
                    raise typer.BadParameter(f"Node file not found: {node_file}")
                config_kwargs["node_file"] = FileSpec(path=node_path)

        config = EdgeExamplesConfig(**config_kwargs)
        result = generate_edge_examples(config)

        if not quiet:
            typer.echo("✓ Edge examples generated successfully")
            if result.output_file:
                typer.echo(f"Examples saved to: {result.output_file}")

    except Exception as e:
        typer.echo(f"Error generating edge examples: {e}", err=True)
        raise typer.Exit(1)


@typer_app.command()
def export(
    database: Annotated[str, typer.Argument(help="Path to the DuckDB graph to export")],
    output_dir: Annotated[str, typer.Option("--output-dir", "-o", help="Output directory")] = "./output",
    format: Annotated[KGXFormat, typer.Option("--format", "-f", help="Output format")] = KGXFormat.TSV,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Suppress output")] = False,
) -> None:
    """Write a koza DuckDB graph's nodes/edges out as single KGX files.

    The inverse of load/join: one file per table, no fragmentation (unlike split).
    For TSV, scalar multivalued columns are |-delimited and nested object columns
    (sources, ...) are written as JSON-in-cell; JSONL/Parquet keep nested data
    natively.

    Examples:
        koza export graph.duckdb -o output/ -f tsv
        koza export graph.duckdb -o output/ -f jsonl
    """
    try:
        result = export_graph(
            ExportConfig(
                database_path=Path(database),
                output_dir=Path(output_dir),
                output_format=format,
                quiet=quiet,
            )
        )
        if not quiet:
            for f in result.output_files:
                typer.echo(f"Wrote {f}")
    except Exception as e:
        typer.echo(f"Error during export: {e}", err=True)
        raise typer.Exit(1)


@typer_app.command()
def convert(
    node_files: Annotated[
        list[str] | None, typer.Option("--nodes", "-n", help="Node file(s) or glob(s)")
    ] = None,
    edge_files: Annotated[
        list[str] | None, typer.Option("--edges", "-e", help="Edge file(s) or glob(s)")
    ] = None,
    output_dir: Annotated[str, typer.Option("--output-dir", "-o", help="Output directory")] = "./output",
    format: Annotated[KGXFormat, typer.Option("--format", "-f", help="Output format")] = KGXFormat.TSV,
    slots_file: Annotated[
        str | None,
        typer.Option("--slots-file", help="YAML {nodes:[...], edges:[...]} explicit JSONL schema (skips inference)"),
    ] = None,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Suppress output")] = False,
) -> None:
    """One-shot KGX file format conversion (= load + export).

    Loads the input file(s) into a temporary DuckDB and writes them back out in
    the requested format, applying the same serialization policy as `export`.

    Examples:
        koza convert -e edges.jsonl -o output/ -f tsv
        koza convert -n nodes.jsonl -e edges.jsonl -o output/ -f parquet
    """
    try:
        if not node_files and not edge_files:
            raise typer.BadParameter("Specify --nodes and/or --edges")
        result = convert_graph(
            ConvertConfig(
                node_files=[Path(f) for f in _expand_file_patterns(node_files or [])],
                edge_files=[Path(f) for f in _expand_file_patterns(edge_files or [])],
                output_dir=Path(output_dir),
                output_format=format,
                slots_file=Path(slots_file) if slots_file else None,
                quiet=quiet,
            )
        )
        if not quiet:
            for f in result.output_files:
                typer.echo(f"Wrote {f}")
    except Exception as e:
        typer.echo(f"Error during convert: {e}", err=True)
        raise typer.Exit(1)


@typer_app.command(name="biolink-check")
def biolink_check(
    database: Annotated[str, typer.Argument(help="Path to the DuckDB database file to check")],
    output_dir: Annotated[
        str | None,
        typer.Option("--output-dir", "-o", help="Directory to write subobj_errors / prefix_errors tables"),
    ] = None,
    format: Annotated[
        TabularReportFormat, typer.Option("--format", "-f", help="Output format")
    ] = TabularReportFormat.PARQUET,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Suppress summary output")] = False,
) -> None:
    """Check a graph against Biolink type constraints (edge domain/range + node prefixes).

    Two Biolink-driven checks, run as set-operations over the graph's own
    nodes/edges (no row iteration):

    - subobj_errors: where each edge type MISMATCHES the current Biolink model's
      domain/range — which may be a model gap as readily as a data error (Biolink
      is stricter than widely realized; the report is triage input, the edge count
      the signal). Edges that ASSERT their association class (the edge `category`
      slot) are checked against THAT class (BAD_SUBJECT / BAD_PREDICATE /
      BAD_OBJECT); others fall back to "is this triple legal at all"
      (NOT_IN_LEGAL_TYPES — advisory). At edge-type grain, so each mismatch
      carries its edge count.
    - prefix_errors: node CURIE prefix valid for its category.

    Example:
        koza biolink-check graph.duckdb -o checks/
    """
    try:
        config = BiolinkCheckConfig(
            database_path=Path(database),
            output_dir=Path(output_dir) if output_dir else None,
            output_format=format,
            quiet=quiet,
        )
        result = run_biolink_check(config)
        if not quiet:
            typer.echo(
                f"✓ {result.subobj_strict_error_types} strict + "
                f"{result.subobj_advisory_error_types} advisory edge-type violations, "
                f"{result.prefix_error_types} prefix violations "
                f"({result.total_time_seconds:.1f}s)"
            )
            if result.output_dir:
                typer.echo(f"Tables written to: {result.output_dir}")
    except Exception as e:
        typer.echo(f"Error during biolink-check: {e}", err=True)
        raise typer.Exit(1)


if __name__ == "__main__":
    typer_app()
