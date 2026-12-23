# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Command line entry point."""

import argparse
import csv
import os
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from . import __version__, schema
from . import config as config_module
from .convert import SchemaError, write_batches
from .infer import apply_overrides, collect, finish, infer
from .read import find_files, normalize_deny, read_all, read_batches, resolve_record
from .report import Report, mixed_vrs
from .series import KEY, split_by_series
from .spool import Spool

DEFAULT_WORKERS = min(16, os.cpu_count() or 1)
DEFAULT_BATCH_SIZE = 2000


def _log(message: str) -> None:
    print(message, file=sys.stderr)


def _warn(args, message: str) -> None:
    """Warnings; ``--no-warn`` silences them. Errors always use ``_log``."""
    if not args.no_warn:
        _log(f"warning: {message}")


def _info(args, message: str) -> None:
    """Progress updates; ``-q`` silences them. Warnings use ``_warn``, errors ``_log``."""
    if not args.quiet:
        _log(message)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="dicom2pandas", description="Convert DICOM header metadata to Parquet."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "input", type=Path, nargs="+", help="directories of DICOM files (recursive)"
    )
    parser.add_argument("-o", "--output", type=Path, required=True)
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="no progress updates; warnings and errors are still shown",
    )
    parser.add_argument(
        "--no-warn",
        action="store_true",
        help="no warnings; errors are still shown",
    )
    parser.add_argument("--config", type=Path, help="TOML configuration")
    parser.add_argument("--schema", type=Path, help="use this schema instead of inferring")
    parser.add_argument("--write-schema", type=Path, help="save the schema used")
    parser.add_argument(
        "--grow-schema",
        action="store_true",
        help="with --schema: add the columns it lacks instead of leaving them out",
    )
    parser.add_argument(
        "--parallel",
        action="store_true",
        help="for large file sets: several processes, staging batches on disk",
    )
    parser.add_argument(
        "--workers",
        type=int,
        help=f"reader processes with --parallel (default: {DEFAULT_WORKERS})",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        help=f"files per batch with --parallel (default: {DEFAULT_BATCH_SIZE})",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="store numbers in the smallest types that fit; arithmetic may overflow "
        "(default: Int64 and Float64)",
    )
    parser.add_argument(
        "--by-series",
        action="store_true",
        help="write one row per series to OUTPUT, and what differs between files "
        "to OUTPUT's name with .files.parquet",
    )
    args = parser.parse_args(argv)
    if args.grow_schema and not args.schema:
        parser.error("--grow-schema needs --schema")
    for flag, value in (("--workers", args.workers), ("--batch-size", args.batch_size)):
        if value is None:
            continue
        if not args.parallel:
            parser.error(f"{flag} needs --parallel")
        if value < 1:
            parser.error(f"{flag} must be at least 1")
    workers = (args.workers or DEFAULT_WORKERS) if args.parallel else 1

    for directory in args.input:
        if not directory.is_dir():
            parser.error(f"not a directory: {directory}")
    try:
        config = config_module.load(args.config)
        pinned = schema.load(args.schema) if args.schema else None
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    errors_path = args.output.with_suffix(".errors.csv")
    mixed_path = args.output.with_suffix(".mixed_vr.csv")
    outputs = [args.output, errors_path, mixed_path]
    if args.by_series:
        outputs.append(_files_path(args.output))
    outputs += [args.config, args.schema, args.write_schema]
    files = find_files(args.input, exclude=[p for p in outputs if p])
    args.output.parent.mkdir(parents=True, exist_ok=True)
    if not args.parallel:
        return _convert(args, config, pinned, files, errors_path, None, 1, [])
    # Beside the output, since it holds the same PHI and may need much space.
    # The directory is readable only by this user and is removed afterwards.
    with tempfile.TemporaryDirectory(
        prefix=".dicom2pandas-", dir=args.output.parent
    ) as directory:
        pool = ProcessPoolExecutor(workers)
        try:
            return _convert(
                args, config, pinned, files, errors_path, pool, workers, Spool(directory)
            )
        finally:
            pool.shutdown(cancel_futures=True)


def _files_path(output: Path) -> Path:
    return output.with_suffix(".files.parquet")


def _write_by_series(args, batches, columns: dict) -> list[str]:
    """Write the per-file table aside, then split it into the two outputs."""
    if KEY not in columns:
        raise ValueError(f"--by-series needs the {KEY} column")
    files_path = _files_path(args.output)
    with tempfile.TemporaryDirectory(
        prefix=".dicom2pandas-", dir=args.output.parent
    ) as directory:
        everything = Path(directory, "files.parquet")
        _, messages = write_batches(batches, columns, everything)
        series, files, unnamed = split_by_series(
            everything, args.output, files_path, columns
        )
    if unnamed:
        messages.append(f"{unnamed} files have no {KEY}; each is a series of its own")
    _info(args, f"wrote {series[0]} series, {series[1]} columns to {args.output}")
    _info(args, f"wrote {files[0]} files, {files[1]} columns to {files_path}")
    return messages


def _write_mixed(path: Path, mixed: list) -> None:
    with path.open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["column", "vr", "count", "stored_as", "changes_kind"])
        for m in mixed:
            writer.writerows(
                (m.column, vr, count, m.stored_as, "yes" if m.changes_kind else "no")
                for vr, count in m.vrs
            )


def _convert(args, config, pinned, files, errors_path, pool, workers, staged) -> int:
    """Read every file once, then type and write what ``staged`` holds."""
    if args.parallel:
        _info(args, f"reading {len(files)} files with {workers} processes")
        size = args.batch_size or DEFAULT_BATCH_SIZE
        incoming = read_batches(files, config.deny, pool, size)
    else:
        _info(args, f"reading {len(files)} files into memory with one process")
        incoming = [read_all(files, config.deny)]

    # Summarize every column while reading; types are chosen at the end.
    stats, bad, count = {}, [], 0
    for results in incoming:
        good = [r for r in results if r.record is not None]
        bad.extend(r for r in results if r.record is None)
        collect((r.record for r in good), stats)
        if good:
            staged.append(good)
            count += len(good)

    # Always rewritten, so that it never describes an earlier run.
    with errors_path.open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["source_path", "error"])
        writer.writerows((r.path, r.error) for r in bad)
    if bad:
        _warn(args, f"{len(bad)} files could not be read; see {errors_path}")
    mixed_path = args.output.with_suffix(".mixed_vr.csv")
    _write_mixed(mixed_path, [])
    if not count:
        _log("error: no readable DICOM files")
        return 1

    known = finish(stats)
    report = Report()

    def resolved():
        for results in staged:
            for r in results:
                resolve_record(r.record, known)
                report.add(r.record)
            yield results

    try:
        if pinned is None:
            columns = schema.PROVENANCE | infer(stats, config, args.compact)
        else:
            kept = schema.without(pinned, normalize_deny(config.deny))
            kept.pop("source_path", None)  # replaced by source_dir and file_name
            columns = schema.PROVENANCE | apply_overrides(kept, stats, config)
            if args.grow_schema:
                columns, added = schema.grow(columns, infer(stats, config, args.compact))
                _info(args, f"{len(added)} columns were added to the schema")
        mixed = mixed_vrs(stats, columns)
        _write_mixed(mixed_path, mixed)
        for m in mixed:
            if m.changes_kind:
                counts = ", ".join(f"{vr}: {count}" for vr, count in m.vrs)
                _warn(args, f"{m.column} has mixed VRs ({counts}); stored as {m.stored_as}")
        if mixed:
            _info(args, f"{len(mixed)} columns have mixed VRs; all are listed in {mixed_path}")
        stats.clear()
        _info(args, f"writing {count} rows")
        if args.by_series:
            messages = _write_by_series(args, resolved(), columns)
        else:
            rows, messages = write_batches(resolved(), columns, args.output)
    except (SchemaError, ValueError) as exc:
        _log(f"error: {exc}")
        return 1
    for message in report.messages() + messages:
        _warn(args, message)

    if args.write_schema:
        schema.save(columns, args.write_schema)
    if not args.by_series:
        _info(args, f"wrote {rows} rows, {len(columns)} columns to {args.output}")
    return 0
