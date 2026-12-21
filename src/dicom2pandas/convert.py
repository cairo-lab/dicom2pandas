# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Turn records into an Arrow table that matches a schema, and write it."""

import os
from collections import Counter
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from .read import FileResult, bulk_summary
from .schema import PROVENANCE, arrow_schema
from .values import (
    INT_RANGES,
    fits_float32,
    parse_bool,
    parse_date,
    parse_datetime,
    parse_time,
    to_int,
    to_number,
)

PARSERS = {"date32": parse_date, "time64": parse_time, "timestamp": parse_datetime}


class SchemaError(ValueError):
    """Data does not fit the schema. Messages name columns, never values."""


MAX_NAMED = 10  # columns listed by name in the warning about those left out


class _Converter:
    def __init__(self):
        self.left_out = set()  # paths of columns that are not in the schema
        self.problems = Counter()  # (path, reason)
        self.unparsed = Counter()  # path of a date or time column
        self.hashed = Counter()  # inline values in a column that holds bulk data

    def record(self, record: dict, columns: dict, prefix: str = "") -> dict:
        self.left_out.update(prefix + name for name in record.keys() - columns.keys())
        return {
            name: self.field(record.get(name), spec, prefix + name)
            for name, spec in columns.items()
        }

    def field(self, f, spec, path: str):
        if f is None:
            return None
        is_sequence = isinstance(spec, dict) and isinstance(spec["list"], dict)
        if is_sequence != (f.vr == "SQ"):
            self.problems[path, "sequence and non-sequence mixed"] += 1
            return None
        if is_sequence:
            children = spec["list"]["struct"]
            items = [self.record(item, children, path + ".") for item in f.value]
            return items if children else [None] * len(items)
        if spec == "bulk":
            if f.bulk:
                return f.value
            if not f.value:
                return None
            # The column is bulk because of other files; summarize these too.
            self.hashed[path] += 1
            if all(isinstance(v, bytes) for v in f.value):
                return bulk_summary(b"".join(f.value))
            return bulk_summary("\\".join(map(str, f.value)).encode())
        if f.bulk:
            self.problems[path, "bulk data in a non-bulk column"] += 1
            return None
        if not f.value:
            return None
        if isinstance(spec, dict):
            return [None if v is None else self.value(v, spec["list"], path) for v in f.value]
        if len(f.value) > 1:
            self.problems[path, "several values in a single-valued column"] += 1
            return None
        return self.value(f.value[0], spec, path)

    def value(self, value, kind: str, path: str):
        if value is None:
            return None
        result = None
        if kind in ("string", "category"):
            return value.decode("latin-1") if isinstance(value, bytes) else str(value)
        if kind == "bool":
            result = parse_bool(value)
        elif kind == "binary":
            result = value if isinstance(value, bytes) else None
        elif kind in PARSERS:
            result = PARSERS[kind](str(value))
            if result is None:
                self.unparsed[path] += 1
            return result
        elif kind in INT_RANGES:
            number = to_int(value)
            low, high = INT_RANGES[kind]
            result = number if number is not None and low <= number <= high else None
        elif kind == "float64" or fits_float32(value):
            number = to_number(value)
            result = None if number is None else float(number)
        if result is None:
            self.problems[path, f"value does not fit {kind}"] += 1
        return result


    def messages(self) -> list[str]:
        """Warnings about values that were not kept as written."""
        left_out = []
        if self.left_out:
            names = sorted(self.left_out)
            listed = ", ".join(names[:MAX_NAMED])
            more = len(names) - MAX_NAMED
            if more > 0:
                listed += f" and {more} more"
            left_out = [f"{len(names)} columns are not in the schema and were left out: {listed}"]
        return left_out + [
            f"{name}: {count} unparseable values stored as null"
            for name, count in sorted(self.unparsed.items())
        ] + [
            f"{name}: {count} small values stored as length and hash, like the large ones"
            for name, count in sorted(self.hashed.items())
        ]

    def table(self, results: list[FileResult], columns: dict, schema: pa.Schema) -> pa.Table:
        data_columns = {n: s for n, s in columns.items() if n not in PROVENANCE}
        rows = []
        for result in results:
            row = self.record(result.record, data_columns)
            directory, name = os.path.split(result.path)
            row["source_dir"], row["file_name"] = directory or ".", name
            row["file_size"] = result.size
            rows.append(row)
        arrays = [pa.array([row.get(f.name) for row in rows], type=f.type) for f in schema]
        return pa.Table.from_arrays(arrays, schema=schema)


def write_batches(batches, columns: dict, path: Path) -> tuple[int, list[str]]:
    """Write one row group per batch of results. Returns row count and warnings.

    Output goes to a temporary file, so a failed run leaves no partial output.
    """
    converter = _Converter()
    schema = arrow_schema(columns)
    temporary = path.with_name(path.name + ".tmp")
    rows = 0
    try:
        with pq.ParquetWriter(temporary, schema, compression="zstd") as writer:
            for results in batches:
                table = converter.table(results, columns, schema)
                # After a problem, keep going only to report all of them.
                if not converter.problems:
                    writer.write_table(table)
                    rows += table.num_rows
        if converter.problems:
            lines = [
                f"  {name}: {reason} ({count} times)"
                for (name, reason), count in sorted(converter.problems.items())
            ]
            raise SchemaError("data does not fit the schema:\n" + "\n".join(lines))
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return rows, converter.messages()
