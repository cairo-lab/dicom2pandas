"""Type specs: a small JSON-friendly description of an Arrow schema.

A spec is a type name, ``{"list": spec}`` or ``{"struct": {name: spec}}``.
"""

import json
from pathlib import Path

import pyarrow as pa

from .values import INT_RANGES

SCALARS = {
    **{name: getattr(pa, name)() for name in INT_RANGES},
    "float32": pa.float32(),
    "float64": pa.float64(),
    "string": pa.string(),
    "category": pa.dictionary(pa.int32(), pa.string()),
    "binary": pa.binary(),
    "date32": pa.date32(),
    "time64": pa.time64("us"),
    "timestamp": pa.timestamp("us"),
    "bulk": pa.struct([("length", pa.int64()), ("sha256", pa.string())]),
}
PROVENANCE = {"source_path": "string", "file_size": "int64"}


def arrow_type(spec) -> pa.DataType:
    if isinstance(spec, str):
        return SCALARS[spec]
    if "list" in spec:
        return pa.list_(arrow_type(spec["list"]))
    fields = spec["struct"]
    if not fields:  # Parquet cannot store a struct without fields
        return pa.null()
    return pa.struct([(name, arrow_type(child)) for name, child in fields.items()])


def arrow_schema(columns: dict) -> pa.Schema:
    return pa.schema([(name, arrow_type(spec)) for name, spec in columns.items()])


def validate(spec, where: str) -> None:
    if isinstance(spec, str) and spec in SCALARS:
        return
    if isinstance(spec, dict) and set(spec) == {"list"}:
        return validate(spec["list"], where)
    if isinstance(spec, dict) and set(spec) == {"struct"}:
        for name, child in spec["struct"].items():
            validate(child, f"{where}.{name}")
        return
    raise ValueError(f"invalid type for {where}: {spec!r}")


def save(columns: dict, path: Path) -> None:
    Path(path).write_text(json.dumps({"version": 1, "columns": columns}, indent=2) + "\n")


def load(path: Path) -> dict:
    data = json.loads(Path(path).read_text())
    if data.get("version") != 1:
        raise ValueError(f"unsupported schema version in {path}")
    for name, spec in data["columns"].items():
        validate(spec, name)
    return data["columns"]


def without(columns: dict, denied: frozenset[str]) -> dict:
    """Drop denied names at any depth."""

    def prune(spec):
        if isinstance(spec, str):
            return spec
        if "list" in spec:
            return {"list": prune(spec["list"])}
        return {"struct": without(spec["struct"], denied)}

    return {n: prune(s) for n, s in columns.items() if n not in denied or n in PROVENANCE}
