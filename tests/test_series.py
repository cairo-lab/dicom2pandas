# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""--by-series splits the per-file table in two without losing anything."""

import pandas as pd
import pyarrow.parquet as pq
import pytest
from pydicom.sequence import Sequence

from dicom2pandas.cli import main

from test_pipeline import item, write


@pytest.fixture
def source(tmp_path):
    root = tmp_path / "in"
    root.mkdir()
    shared = dict(Modality="MR", SeriesDescription="dess")
    for number, (series, position) in enumerate(
        [("1.1", 0.0), ("1.2", 5.0), ("1.1", 1.5), ("1.1", 3.0)]
    ):
        write(
            root / f"f{number}",
            SeriesInstanceUID=series,
            SliceLocation=str(position),
            # A list and a sequence that differ between files of series 1.1.
            ImageType=["ORIGINAL", "M" if number < 3 else "P"],
            AnatomicRegionSequence=Sequence([item(CodeValue=f"v{number // 3}")]),
            ReferencedImageSequence=Sequence([item(ReferencedSOPInstanceUID="1.9")]),
            # Present in one file of a series and missing from the others.
            **({"EchoTime": "4.7"} if number == 0 else {}),
            **shared,
        )
    write(root / "g", Modality="MR")  # no series UID
    return root


def convert(source, output, *extra):
    assert main([str(source), "-o", str(output), *extra]) == 0


def read(path):
    return pq.read_table(path).to_pylist()


@pytest.mark.parametrize(
    "mode", [[], ["--parallel", "--workers", "1", "--batch-size", "1"]]
)
def test_split_loses_nothing(source, tmp_path, mode, capsys):
    convert(source, tmp_path / "flat.parquet", *mode)
    convert(source, tmp_path / "s.parquet", "--by-series", *mode)
    flat = read(tmp_path / "flat.parquet")
    series = {r["SeriesInstanceUID"]: r for r in read(tmp_path / "s.parquet")}
    files = read(tmp_path / "s.files.parquet")

    assert len(series) == 3 and len(files) == len(flat) == 5
    for original, row in zip(flat, files):
        rebuilt = series[row["SeriesInstanceUID"]] | row
        for name, value in original.items():
            if name != "SeriesInstanceUID":
                assert rebuilt[name] == value, name

    first = series["1.1"]
    assert first["n_files"] == 3 and first["Modality"] == "MR"
    assert first["SliceLocation"] is None and first["EchoTime"] is None
    assert first["ReferencedImageSequence"] is not None
    for name in ("SliceLocation", "EchoTime", "ImageType", "AnatomicRegionSequence"):
        assert name in first["varying_columns"] and name in files[0]
    for name in ("Modality", "ReferencedImageSequence", "source_dir"):
        assert name not in first["varying_columns"] and name not in files[0]
    assert series["1.2"]["varying_columns"] == [] and series["1.2"]["n_files"] == 1
    assert sum(key.startswith("missing:") for key in series) == 1
    assert "1 files have no SeriesInstanceUID" in capsys.readouterr().err
    assert not list(tmp_path.glob(".dicom2pandas-*"))


def test_loads_and_joins_in_pandas(source, tmp_path):
    convert(source, tmp_path / "s.parquet", "--by-series")
    series = pd.read_parquet(tmp_path / "s.parquet")
    files = pd.read_parquet(tmp_path / "s.files.parquet")
    assert str(series["n_files"].dtype) == "Int32"
    assert str(series["Modality"].dtype) == "category"
    assert str(files["SliceLocation"].dtype).startswith(("Float", "Int"))
    extra = series.drop(columns=files.columns.drop("SeriesInstanceUID"), errors="ignore")
    joined = files.merge(extra, on="SeriesInstanceUID")
    assert len(joined) == 5 and joined["Modality"].notna().all()


def test_needs_the_series_uid(source, tmp_path, capsys):
    (tmp_path / "c.toml").write_text('deny = ["SeriesInstanceUID"]')
    args = [str(source), "-o", str(tmp_path / "s.parquet"), "--by-series"]
    assert main([*args, "--config", str(tmp_path / "c.toml")]) == 1
    assert "needs the SeriesInstanceUID" in capsys.readouterr().err
    assert not (tmp_path / "s.parquet").exists()
