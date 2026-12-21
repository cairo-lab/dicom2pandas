# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The output must load in pandas with extension dtypes and no extra arguments."""

import datetime as dt

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from dicom2pandas.schema import PANDAS_DTYPES, SCALARS, arrow_schema

SAMPLES = {
    **{name: 1 for name in PANDAS_DTYPES if "int" in name},
    "float32": 1.5,
    "float64": 1.5,
    "bool": True,
    "string": "x",
    "category": "x",
    "binary": b"x",
    "date32": dt.date(2007, 4, 27),
    "time64": dt.time(11, 48),
    "timestamp": dt.datetime(2007, 4, 27, 11, 48),
}
NESTED = {
    "list": ({"list": "category"}, ["a", "b"]),
    "sequence": ({"list": {"struct": {"x": "int16"}}}, [{"x": 1}]),
    "empty_sequence": ({"list": {"struct": {}}}, []),
    "bulk": ("bulk", {"length": 1, "sha256": "ab"}),
}


def expected(name: str) -> str:
    return "category" if name == "category" else PANDAS_DTYPES[name]


@pytest.fixture
def path(tmp_path):
    specs = {name: name for name in SAMPLES} | {n: s for n, (s, _) in NESTED.items()}
    # One row of values, one of nulls, and a column that is never filled.
    rows = [SAMPLES | {n: v for n, (_, v) in NESTED.items()}, {}]
    specs |= {f"all_null_{name}": name for name in SAMPLES}
    schema = arrow_schema(specs)
    arrays = [pa.array([r.get(f.name) for r in rows], type=f.type) for f in schema]
    output = tmp_path / "typed.parquet"
    pq.write_table(pa.Table.from_arrays(arrays, schema=schema), output)
    return output


def test_every_scalar_type_is_covered():
    assert set(SAMPLES) == set(PANDAS_DTYPES) == set(SCALARS) - {"bulk"}


def test_plain_read_restores_extension_types(path):
    frame = pd.read_parquet(path)
    for name, value in SAMPLES.items():
        assert str(frame[name].dtype) == expected(name), name
        assert str(frame[f"all_null_{name}"].dtype) == expected(name), name
        assert frame[name].iloc[0] == value and pd.isna(frame[name].iloc[1]), name
    assert all(frame[name].dtype == object for name in NESTED)
    subset = pd.read_parquet(path, columns=["uint16", "category"])
    assert [str(d) for d in subset.dtypes] == ["UInt16", "category"]


def test_nested_columns_can_be_typed_when_loading(path):
    frame = pq.read_table(path).to_pandas(
        types_mapper=lambda t: pd.ArrowDtype(t) if pa.types.is_nested(t) else None
    )
    assert isinstance(frame["list"].dtype, pd.ArrowDtype)
    assert isinstance(frame["sequence"].dtype, pd.ArrowDtype)
    assert str(frame["uint16"].dtype) == "UInt16"
    assert str(frame["category"].dtype) == "category"
