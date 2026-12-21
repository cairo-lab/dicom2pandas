# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Split a table with one row per file into a series table and a file table.

The series table holds what all files of a series share. The file table holds
every column that differs within any series. Together they lose nothing: a
file's value is in the file table if the column is there, else in its series.
"""

import os
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from .schema import pandas_metadata

KEY = "SeriesInstanceUID"


def _differing_rows(column: pa.ChunkedArray, reference: pa.Array, firsts: list) -> list[int]:
    """Rows whose value is not that of the first row of their series."""
    kind = column.type
    if pa.types.is_null(kind):
        return []
    if pa.types.is_dictionary(kind):
        column, kind = column.cast(kind.value_type), kind.value_type
    if pa.types.is_nested(kind):
        values = column.to_pylist()
        return [i for i, first in enumerate(firsts) if values[i] != values[first]]
    other = column.take(reference)
    same = pc.fill_null(pc.equal(column, other), False)
    same = pc.or_(same, pc.and_(pc.is_null(column), pc.is_null(other)))
    if pa.types.is_floating(kind):  # NaN is one value here, though NaN != NaN
        both_nan = pc.and_(
            pc.fill_null(pc.is_nan(column), False), pc.fill_null(pc.is_nan(other), False)
        )
        same = pc.or_(same, both_nan)
    return pc.indices_nonzero(pc.invert(same)).to_pylist()


def _write(arrays: dict, specs: dict, path: Path) -> None:
    table = pa.table(arrays).replace_schema_metadata({b"pandas": pandas_metadata(specs)})
    temporary = path.with_name(path.name + ".tmp")
    try:
        pq.write_table(table, temporary, compression="zstd")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def split_by_series(
    source: Path, series_path: Path, files_path: Path, columns: dict
) -> tuple[tuple[int, int], tuple[int, int], int]:
    """Write both tables from ``source``, whose types are given by ``columns``.

    Returns (rows, columns) of each table and the number of files without a
    series UID, each of which is treated as a series of its own.
    """
    table = pq.read_table(source)
    uids = table[KEY].cast(pa.string()).to_pylist()
    directories = table["source_dir"].cast(pa.string()).to_pylist()
    names = table["file_name"].to_pylist()
    keys = [
        uid if uid is not None else f"missing:{directory}/{name}"
        for uid, directory, name in zip(uids, directories, names)
    ]
    unnamed = sum(uid is None for uid in uids)

    numbers = {}  # series key -> series number, in order of first appearance
    series_of_row, first_row = [], []
    for row, key in enumerate(keys):
        number = numbers.setdefault(key, len(numbers))
        if number == len(first_row):
            first_row.append(row)
        series_of_row.append(number)
    firsts = [first_row[number] for number in series_of_row]
    reference = pa.array(firsts, type=pa.int64())
    sizes = [0] * len(numbers)
    for number in series_of_row:
        sizes[number] += 1

    varying_columns = [[] for _ in numbers]
    shared, per_file = {}, {}
    for name in table.column_names:
        if name == KEY:
            continue
        column = table[name]
        varying = {series_of_row[i] for i in _differing_rows(column, reference, firsts)}
        for number in varying:
            varying_columns[number].append(name)
        # A null index gives a null value, whatever the column's type.
        rows = [None if n in varying else first for n, first in enumerate(first_row)]
        shared[name] = column.take(pa.array(rows, type=pa.int64()))
        if varying or name == "file_name":
            per_file[name] = column

    series_arrays = {
        KEY: pa.array(list(numbers), type=pa.string()),
        "n_files": pa.array(sizes, type=pa.int64()),
        "varying_columns": pa.array(varying_columns, type=pa.list_(pa.string())),
        **shared,
    }
    file_arrays = {KEY: pa.array(keys, type=pa.string()), **per_file}
    added = {KEY: "string", "n_files": "int64", "varying_columns": {"list": "string"}}
    series_specs = added | {n: columns[n] for n in shared}
    file_specs = {KEY: "string"} | {n: columns[n] for n in per_file}
    _write(series_arrays, series_specs, series_path)
    _write(file_arrays, file_specs, files_path)
    return (
        (len(numbers), len(series_arrays)),
        (len(keys), len(file_arrays)),
        unnamed,
    )
