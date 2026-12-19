"""Command line entry point."""

import argparse
import csv
import os
import sys
from pathlib import Path

from . import config as config_module
from . import schema
from .convert import SchemaError, build_table, write_table
from .infer import collect, infer
from .read import find_files, normalize_deny, read_all
from .report import warnings_for


def _log(message: str) -> None:
    print(message, file=sys.stderr)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="dicom2parquet", description="Convert DICOM header metadata to Parquet."
    )
    parser.add_argument("input", type=Path, help="directory of DICOM files (recursive)")
    parser.add_argument("-o", "--output", type=Path, required=True)
    parser.add_argument("--config", type=Path, help="TOML configuration")
    parser.add_argument("--schema", type=Path, help="use this schema instead of inferring")
    parser.add_argument("--write-schema", type=Path, help="save the schema used")
    parser.add_argument("--workers", type=int, default=min(16, os.cpu_count() or 1))
    args = parser.parse_args(argv)

    if not args.input.is_dir():
        parser.error(f"not a directory: {args.input}")
    try:
        config = config_module.load(args.config)
        pinned = schema.load(args.schema) if args.schema else None
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    errors_path = args.output.with_suffix(".errors.csv")
    outputs = [args.output, errors_path, args.config, args.schema, args.write_schema]
    files = find_files(args.input, exclude=[p for p in outputs if p])
    _log(f"reading {len(files)} files with {args.workers} workers")
    results = read_all(files, args.input, config.deny, args.workers)
    good = [r for r in results if r.record is not None]
    bad = [r for r in results if r.record is None]

    # Always rewritten, so that it never describes an earlier run.
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with errors_path.open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["source_path", "error"])
        writer.writerows((r.path, r.error) for r in bad)
    if bad:
        _log(f"warning: {len(bad)} files could not be read; see {errors_path}")
    if not good:
        _log("error: no readable DICOM files")
        return 1

    records = [r.record for r in good]
    for message in warnings_for(records):
        _log(f"warning: {message}")

    try:
        if pinned is None:
            columns = schema.PROVENANCE | infer(collect(records), config)
        else:
            columns = schema.without(pinned, normalize_deny(config.deny))
        table, messages = build_table(good, columns)
    except (SchemaError, ValueError) as exc:
        _log(f"error: {exc}")
        return 1
    for message in messages:
        _log(f"warning: {message}")

    write_table(table, args.output)
    if args.write_schema:
        schema.save(columns, args.write_schema)
    _log(f"wrote {table.num_rows} rows, {table.num_columns} columns to {args.output}")
    return 0
