"""Command line entry point."""

import argparse
import csv
import os
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from . import config as config_module
from . import schema
from .convert import SchemaError, write_batches
from .infer import collect, finish, infer
from .read import find_files, normalize_deny, read_batches, resolve_record
from .report import Report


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
    parser.add_argument(
        "--batch-size", type=int, default=2000, help="files held in memory at a time"
    )
    args = parser.parse_args(argv)
    if args.batch_size < 1:
        parser.error("--batch-size must be at least 1")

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
    pool = ProcessPoolExecutor(args.workers) if args.workers > 1 else None
    try:
        return _convert(args, config, pinned, files, errors_path, pool)
    finally:
        if pool:
            pool.shutdown(cancel_futures=True)


def _convert(args, config, pinned, files, errors_path, pool) -> int:
    def batches(paths):
        return read_batches(paths, args.input, config.deny, pool, args.batch_size)

    # Pass 1: find the unreadable files and summarize every column.
    _log(f"pass 1 of 2: reading {len(files)} files with {args.workers} workers")
    stats, good, bad = {}, [], []
    for results in batches(files):
        collect((r.record for r in results if r.record is not None), stats)
        for r, path in zip(results, files[len(good) + len(bad) :]):
            if r.record is None:
                bad.append(r)
            else:
                good.append(path)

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

    known = finish(stats)
    report = Report()

    def resolved():
        for results in batches(good):
            for r in results:
                if r.record is None:
                    raise ValueError(f"{r.path} changed during the run: {r.error}")
                resolve_record(r.record, known)
                report.add(r.record)
            yield results

    try:
        if pinned is None:
            columns = schema.PROVENANCE | infer(stats, config)
        else:
            columns = schema.without(pinned, normalize_deny(config.deny))
        stats.clear()
        # Pass 2: convert and write.
        _log(f"pass 2 of 2: writing {len(good)} rows")
        rows, messages = write_batches(resolved(), columns, args.output)
    except (SchemaError, ValueError) as exc:
        _log(f"error: {exc}")
        return 1
    for message in report.messages() + messages:
        _log(f"warning: {message}")

    if args.write_schema:
        schema.save(columns, args.write_schema)
    _log(f"wrote {rows} rows, {len(columns)} columns to {args.output}")
    return 0
