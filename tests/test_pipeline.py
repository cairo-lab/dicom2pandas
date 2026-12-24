# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import csv
import datetime as dt
import hashlib
import os

import pandas
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from pydicom.dataset import Dataset, FileDataset, FileMetaDataset
from pydicom.sequence import Sequence
from pydicom.uid import ExplicitVRLittleEndian, generate_uid

from dicom2pandas import __version__
from dicom2pandas.cli import main
from dicom2pandas.values import fits_float32, parse_bool, parse_datetime, parse_time


def item(**attributes):
    ds = Dataset()
    for key, value in attributes.items():
        setattr(ds, key, value)
    return ds


def write(path, elements=(), **attributes):
    meta = FileMetaDataset()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    meta.MediaStorageSOPClassUID = "1.2.840.10008.5.1.4.1.1.1"
    meta.MediaStorageSOPInstanceUID = generate_uid()
    ds = FileDataset(str(path), {}, file_meta=meta, preamble=b"\0" * 128)
    ds.SOPInstanceUID = meta.MediaStorageSOPInstanceUID
    for key, value in attributes.items():
        setattr(ds, key, value)
    for tag, vr, value in elements:
        ds.add_new(tag, vr, value)
    ds.save_as(path, enforce_file_format=True)


@pytest.fixture
def source(tmp_path):
    root = tmp_path / "in"
    (root / "sub").mkdir(parents=True)
    write(
        root / "a",
        Rows=100,
        Modality="CR",
        PatientName="Secret^Name",
        ReferringPhysicianName="",
        ImageType=["DERIVED", "PRIMARY"],
        WindowCenter="100",
        StudyDate="20070427",
        StudyTime="114849.5",
        ExposureTime="50",
        SeriesNumber="1",
        Sensitivity="4.00000000E+02",
        DetectorTemperature="30.049999",
        RequestAttributesSequence=Sequence(
            [
                item(
                    RequestedProcedureID="1",
                    ScheduledProtocolCodeSequence=Sequence(
                        [item(CodeValue="BLD", CodeMeaning="secret")]
                    ),
                )
            ]
        ),
        AcquisitionContextSequence=Sequence([]),
        elements=[
            (0x60003000, "OW", b"\x01\x02" * 100),
            (0x00290010, "LO", "ACME 1.0"),
            (0x00291001, "LO", "private"),
            (0x00720082, "SV", [2**40]),  # SelectorSVValue
        ],
    )
    write(
        root / "sub" / "b",
        Rows=200,
        Modality="CR",
        ImageType=["DERIVED"],
        WindowCenter=["1.5", "2"],
        StudyDate="not-a-date",
        SeriesNumber="70000",
        ExposureTime="60",
        AcquisitionContextSequence=Sequence([]),
    )
    write(root / "c", Rows=300, Modality="CR", ImageType=["DERIVED"], RequestAttributesSequence=Sequence([]))
    (root / "empty").touch()
    return root


def run(source, tmp_path, *extra, config=None):
    output = tmp_path / "out.parquet"
    args = [str(source), "-o", str(output), *extra]
    if config:
        (tmp_path / "c.toml").write_text(config)
        args += ["--config", str(tmp_path / "c.toml")]
    return main(args), output


def read(path):
    table = pq.read_table(path)
    root = path.parent / "in"
    rows = {}
    for row in table.to_pylist():
        rows[os.path.relpath(os.path.join(row["source_dir"], row["file_name"]), root)] = row
    return table, rows


def test_types_and_values(source, tmp_path, capsys):
    code, output = run(source, tmp_path, "--compact")
    assert code == 0
    table, rows = read(output)
    kind = lambda name: table.schema.field(name).type

    assert kind("Rows") == pa.uint16()
    assert kind("WindowCenter") == pa.list_(pa.float32())
    assert kind("SeriesNumber") == pa.uint32()
    assert kind("ExposureTime") == pa.uint8()
    assert kind("Sensitivity") == pa.uint16()
    assert kind("DetectorTemperature") == pa.float32()
    assert kind("SelectorSVValue") == pa.list_(pa.int64())
    assert kind("Modality") == pa.dictionary(pa.int32(), pa.string())
    assert kind("PatientName") == pa.string()
    assert kind("ImageType") == pa.list_(pa.dictionary(pa.int32(), pa.string()))
    assert kind("StudyDate") == pa.date32()
    assert kind("StudyTime") == pa.time64("us")

    a, b, c = rows["a"], rows["sub/b"], rows["c"]
    assert a["StudyDate"] == dt.date(2007, 4, 27) and b["StudyDate"] is None
    assert a["StudyTime"] == dt.time(11, 48, 49, 500000)
    assert a["WindowCenter"] == [100.0] and b["WindowCenter"] == [1.5, 2.0]
    assert a["OverlayData_6000"] == {
        "length": 200,
        "sha256": hashlib.sha256(b"\x01\x02" * 100).hexdigest(),
    }
    assert a["tag_0029xx01_ACME_1_0"] == "private"
    request = a["RequestAttributesSequence"][0]
    assert request["ScheduledProtocolCodeSequence"][0]["CodeValue"] == "BLD"
    assert b["RequestAttributesSequence"] is None and c["RequestAttributesSequence"] == []
    assert a["ReferringPhysicianName"] is None
    assert a["AcquisitionContextSequence"] == [] and c["AcquisitionContextSequence"] is None

    assert "empty" in (tmp_path / "out.errors.csv").read_text()
    log = capsys.readouterr().err
    assert "possible PHI in PatientName (1 files)" in log
    assert "Secret" not in log and "ReferringPhysicianName" not in log
    assert "StudyDate: 1 unparseable" in log


def test_deny_at_depth_and_overrides(source, tmp_path, capsys):
    code, output = run(
        source,
        tmp_path,
        config='deny = ["PatientName", "0008,0104"]\n[types]\nRows = "int64"\n',
    )
    assert code == 0
    table, rows = read(output)
    assert "PatientName" not in table.column_names
    code_item = rows["a"]["RequestAttributesSequence"][0]["ScheduledProtocolCodeSequence"][0]
    assert code_item == {"CodeValue": "BLD"}
    assert table.schema.field("Rows").type == pa.int64()
    assert "PatientName" not in capsys.readouterr().err


def test_pinned_schema_round_trip_and_mismatch(source, tmp_path, capsys):
    schema = tmp_path / "schema.json"
    code, output = run(source, tmp_path, "--compact", "--write-schema", str(schema))
    first = pq.read_table(output)
    code, output = run(source, tmp_path, "--schema", str(schema))
    assert code == 0 and pq.read_table(output).equals(first)

    output.unlink()
    write(source / "d", SeriesNumber="3000000000", ExposureTime="1000", KVP="70")
    code, output = run(source, tmp_path, "--schema", str(schema))
    assert code == 1 and not output.exists()
    log = capsys.readouterr().err
    assert "ExposureTime: value does not fit uint8" in log
    assert "3000000000" not in log


@pytest.mark.parametrize(
    ("value", "expected"),
    [(-1, pa.int8()), (2**32 - 1, pa.uint32()), (2**32, pa.int64())],
)
def test_int64_boundaries(tmp_path, value, expected):
    root = tmp_path / "in"
    root.mkdir()
    write(root / "a", SeriesNumber=str(value))
    code, output = run(root, tmp_path, "--compact")
    assert code == 0
    assert pq.read_table(output).schema.field("SeriesNumber").type == expected


def test_vr_conflict_and_mixed_bulk(tmp_path):
    root = tmp_path / "in"
    root.mkdir()
    # FilterMaterial is CS; some files in the wild carry it as LT.
    write(root / "a", elements=[(0x00187050, "LT", "x"), (0x00420011, "OB", b"ab")])
    write(root / "b", elements=[(0x00187050, "IS", "5"), (0x00420011, "OB", b"z" * 100)])
    code, output = run(root, tmp_path)
    assert code == 0
    table, rows = read(output)
    assert rows["a"]["FilterMaterial"] == ["x"] and rows["b"]["FilterMaterial"] == ["5"]
    assert rows["a"]["EncapsulatedDocument"]["length"] == 2
    assert rows["b"]["EncapsulatedDocument"]["length"] == 100


def test_unknown_vr_is_recovered_from_other_files(tmp_path):
    root = tmp_path / "in"
    root.mkdir()
    creator = (0x00290010, "LO", "ACME")
    # An item holding one private element, implicit VR little endian.
    element = b"\x29\x00\x10\x00\x04\x00\x00\x00ACME"
    encoded = b"\xfe\xff\x00\xe0" + len(element).to_bytes(4, "little") + element
    numbers = "\\".join(["1.5"] * 30)  # longer than the inline limit
    write(
        root / "a",
        elements=[
            creator,
            (0x00291001, "SQ", Sequence([item()])),
            (0x00291002, "US", 7),
            (0x00291003, "DS", numbers.split("\\")),
        ],
    )
    write(
        root / "b",
        elements=[
            creator,
            (0x00291001, "UN", encoded),
            (0x00291002, "UN", b"\x09\x00"),
            (0x00291003, "UN", numbers.encode()),
            (0x00291004, "UN", b"z" * 100),
        ],
    )
    code, output = run(root, tmp_path)
    assert code == 0
    table, rows = read(output)
    assert len(rows["b"]["tag_0029xx01_ACME"]) == 1
    assert rows["b"]["tag_0029xx02_ACME"] == 9
    assert rows["b"]["tag_0029xx03_ACME"] == [1.5] * 30
    assert rows["b"]["tag_0029xx04_ACME"]["length"] == 100


def test_private_blocks_never_overwrite_each_other(tmp_path):
    root = tmp_path / "in"
    root.mkdir()
    write(
        root / "a",
        elements=[
            (0x00290010, "LO", "ACME"),
            (0x00290011, "LO", "ACME"),
            (0x00291001, "LO", "first"),
            (0x00291101, "LO", "second"),
            (0x00311001, "LO", "no creator 1"),
            (0x00311101, "LO", "no creator 2"),
        ],
    )
    code, output = run(root, tmp_path)
    assert code == 0
    row = read(output)[1]["a"]
    assert row["tag_0029xx01_ACME"] == "first"
    assert row["tag_0029xx01_ACME_00291101"] == "second"
    assert row["tag_00311001"] == "no creator 1"
    assert row["tag_00311101"] == "no creator 2"


def test_batch_size_does_not_change_the_result(source, tmp_path):
    # The UN value and the file that says what it is land in different batches.
    creator = (0x00290010, "LO", "ACME")
    write(source / "d", elements=[creator, (0x00291002, "UN", b"\x09\x00")])
    write(source / "e", elements=[creator, (0x00291002, "US", 7)])
    code, output = run(source, tmp_path)
    whole = pq.read_table(output)
    assert code == 0
    code, output = run(source, tmp_path, "--parallel", "--workers", "1", "--batch-size", "1")
    batched = pq.read_table(output)
    assert code == 0 and pq.ParquetFile(output).num_row_groups == batched.num_rows == 5
    assert batched.schema.equals(whole.schema)
    assert batched.to_pylist() == whole.to_pylist()
    assert read(output)[1]["d"]["tag_0029xx02_ACME"] == 9


def test_modes(source, tmp_path, capsys):
    code, output = run(source, tmp_path)
    assert code == 0 and "into memory with one process" in capsys.readouterr().err
    assert pq.ParquetFile(output).num_row_groups == 1
    code, output = run(source, tmp_path, "--parallel", "--workers", "2")
    assert code == 0 and "with 2 processes" in capsys.readouterr().err

    for flag in ("--workers", "--batch-size"):
        with pytest.raises(SystemExit):
            run(source, tmp_path, flag, "2")


@pytest.mark.parametrize("pinned", [False, True])
def test_staging_files_are_removed(source, tmp_path, pinned):
    extra = ["--parallel", "--workers", "1", "--batch-size", "1"]
    if pinned:  # a failing run must clean up too
        schema = tmp_path / "schema.json"
        schema.write_text('{"version": 1, "columns": {"Rows": "int8"}}')
        extra += ["--schema", str(schema)]
    code, output = run(source, tmp_path, *extra)
    assert code == int(pinned)
    assert not list(tmp_path.glob(".dicom2pandas-*"))


def test_output_carries_pandas_dtypes(source, tmp_path):
    for mode in ([], ["--parallel", "--workers", "1", "--batch-size", "1"]):
        code, output = run(source, tmp_path, *mode)
        frame = pandas.read_parquet(output)
        assert code == 0 and str(frame["Rows"].dtype) == "Int64"
        assert str(frame["Modality"].dtype) == "category"


def test_safe_math_is_the_default(tmp_path):
    root = tmp_path / "in"
    root.mkdir()
    write(root / "a", Rows=3000, Columns=2500, HighBit=11, SliceThickness="3")
    code, output = run(root, tmp_path)
    frame = pandas.read_parquet(output)
    assert code == 0
    for name in ("Rows", "Columns", "HighBit"):
        assert str(frame[name].dtype) == "Int64", name
    assert str(frame["SliceThickness"].dtype) == "Float64"  # DS, though whole
    assert (frame["Rows"] * frame["Columns"]).iloc[0] == 7_500_000

    code, output = run(root, tmp_path, "--compact")
    frame = pandas.read_parquet(output)
    assert str(frame["Rows"].dtype) == "UInt16" and str(frame["HighBit"].dtype) == "UInt8"
    assert str(frame["SliceThickness"].dtype) == "UInt8"


@pytest.mark.parametrize("compact", [[], ["--compact"]])
def test_config_beats_the_schema_which_beats_the_mode(tmp_path, compact):
    root = tmp_path / "in"
    root.mkdir()
    sequence = Sequence([item(SeriesNumber="1")])
    write(root / "a", Rows=5, Columns=6, AnatomicRegionSequence=sequence)
    saved = tmp_path / "schema.json"
    first = '[types]\nRows = "int16"\nColumns = "int16"\n'
    code, _ = run(root, tmp_path, "--write-schema", str(saved), config=first)
    assert code == 0

    second = '[types]\nRows = "int32"\nSeriesNumber = "string"\n'
    code, output = run(root, tmp_path, "--schema", str(saved), *compact, config=second)
    table = pq.read_table(output)
    assert code == 0
    assert table.schema.field("Rows").type == pa.int32()  # config over schema
    assert table.schema.field("Columns").type == pa.int16()  # schema over mode
    nested = table.schema.field("AnatomicRegionSequence").type.value_type
    assert nested.field("SeriesNumber").type == pa.string()


@pytest.mark.parametrize("key", ["deny"])
@pytest.mark.parametrize("value", ['"PatientName"', "[1]", '{ a = "b" }'])
def test_config_lists_must_be_lists_of_strings(source, tmp_path, capsys, key, value):
    with pytest.raises(SystemExit) as stop:
        run(source, tmp_path, config=f"{key} = {value}\n")
    assert stop.value.code == 2
    assert f"{key} must be a list of strings" in capsys.readouterr().err
    assert not (tmp_path / "out.parquet").exists()


@pytest.mark.parametrize("mode", [[], ["--parallel", "--workers", "1", "--batch-size", "1"]])
def test_several_input_directories(tmp_path, monkeypatch, mode):
    monkeypatch.chdir(tmp_path)
    for name, rows in (("two", 2), ("one", 1)):
        (tmp_path / name / "sub").mkdir(parents=True)
        write(tmp_path / name / "sub" / "a", Rows=rows)
    (tmp_path / "one" / "empty").touch()
    # A repeated directory and a nested one add no rows.
    inputs = ["two", "one", "./two/", "one/sub"]
    assert main([*inputs, "-o", "out.parquet", *mode]) == 0
    frame = pandas.read_parquet("out.parquet")
    assert frame["source_dir"].tolist() == ["two/sub", "one/sub"]  # in the order given
    assert frame["file_name"].tolist() == ["a", "a"] and frame["Rows"].tolist() == [2, 1]
    assert "one/empty," in (tmp_path / "out.errors.csv").read_text()


def test_every_input_must_be_a_directory(tmp_path, capsys):
    with pytest.raises(SystemExit):
        main([str(tmp_path), str(tmp_path / "missing"), "-o", str(tmp_path / "o.parquet")])
    assert "not a directory" in capsys.readouterr().err


def test_mixed_vrs_are_reported(tmp_path, capsys):
    root = tmp_path / "in"
    root.mkdir()
    creator = (0x00290010, "LO", "ACME")
    pairs = {  # element: VR and value in file a, then in file b
        0x00291001: (("US", 1), ("SS", -1)),  # both numbers
        0x00291002: (("IS", "5"), ("LO", "secret")),  # number and text
        0x00291003: (("US", 7), ("UN", b"\x09\x00")),  # recovered
        0x00291004: (("US", 7), ("UN", b"abc")),  # cannot be read as US
        0x00291005: (("LO", "x"), ("SH", "y")),  # both text
    }
    for index, name in enumerate("ab"):
        elements = [(tag, *pair[index]) for tag, pair in pairs.items()]
        sequence = Sequence([item(SeriesNumber="1")])
        write(root / name, elements=[creator, *elements], AnatomicRegionSequence=sequence)
    code, output = run(root, tmp_path)
    assert code == 0

    with (tmp_path / "out.mixed_vr.csv").open() as handle:
        rows = list(csv.DictReader(handle))
    changes = {r["column"][-7:]: r["changes_kind"] for r in rows}
    assert changes == {"01_ACME": "no", "02_ACME": "yes", "03_ACME": "no",
                       "04_ACME": "yes", "05_ACME": "no"}
    assert len(rows) == 10 and {r["count"] for r in rows} == {"1"}

    log = capsys.readouterr().err
    assert "tag_0029xx02_ACME has mixed VRs (IS: 1, LO: 1); stored as string" in log
    assert log.count("has mixed VRs") == 2 and "5 columns have mixed VRs" in log
    assert "secret" not in log


@pytest.mark.parametrize(
    ("given", "expected"),
    [("in", ["in", "in", "in/sub"]), ("./in/", ["in", "in", "in/sub"])],
)
def test_source_columns(source, tmp_path, monkeypatch, given, expected):
    monkeypatch.chdir(tmp_path)  # source_dir starts with the input as given
    assert main([given, "-o", "out.parquet"]) == 0
    frame = pandas.read_parquet("out.parquet")
    assert list(frame.columns[:3]) == ["source_dir", "file_name", "file_size"]
    assert str(frame["source_dir"].dtype) == "category"
    assert frame["source_dir"].tolist() == expected
    assert frame["file_name"].tolist() == ["a", "c", "b"]
    assert "source_path" not in frame


def test_version(capsys):
    with pytest.raises(SystemExit) as stop:
        main(["--version"])
    assert stop.value.code == 0
    assert capsys.readouterr().out == f"dicom2pandas {__version__}\n"


@pytest.mark.parametrize(
    "mode", [[], ["--parallel", "--workers", "1", "--batch-size", "1"]]
)
def test_columns_outside_the_schema_are_left_out(source, tmp_path, capsys, mode):
    schema = tmp_path / "schema.json"
    schema.write_text(
        '{"version": 1, "columns": {"Rows": "int64", "RequestAttributesSequence":'
        ' {"list": {"struct": {"RequestedProcedureID": "string"}}}}}'
    )
    code, output = run(source, tmp_path, "--schema", str(schema), *mode)
    assert code == 0
    table, rows = read(output)
    provenance = ["source_dir", "file_name", "file_size"]
    assert table.column_names == [*provenance, "Rows", "RequestAttributesSequence"]
    assert rows["a"]["RequestAttributesSequence"] == [{"RequestedProcedureID": "1"}]

    log = capsys.readouterr().err
    warnings = [line for line in log.splitlines() if "not in the schema" in line]
    assert len(warnings) == 1 and "and " in warnings[0] and "more" in warnings[0]
    assert "secret" not in log


@pytest.mark.parametrize(
    "mode", [[], ["--parallel", "--workers", "1", "--batch-size", "1"]]
)
def test_grow_schema_updates_it_in_place(source, tmp_path, capsys, mode):
    saved = tmp_path / "schema.json"
    saved.write_text(
        '{"version": 1, "columns": {"Rows": "int16", "RequestAttributesSequence":'
        ' {"list": {"struct": {"RequestedProcedureID": "string"}}}}}'
    )
    arguments = ["--schema", str(saved), "--write-schema", str(saved), "--grow-schema"]
    code, output = run(source, tmp_path, *arguments, *mode)
    assert code == 0
    grown = pq.read_table(output)
    log = capsys.readouterr().err
    assert "columns were added to the schema" in log and "not in the schema" not in log

    assert grown.schema.field("Rows").type == pa.int16()  # kept
    assert grown.schema.field("SeriesNumber").type == pa.int64()  # by the mode
    assert grown.column_names[:5] == [
        "source_dir", "file_name", "file_size", "Rows", "RequestAttributesSequence"
    ]
    nested = grown.schema.field("RequestAttributesSequence").type.value_type
    assert nested.get_field_index("ScheduledProtocolCodeSequence") == 1  # appended
    assert not list(tmp_path.glob("schema.json.tmp"))

    code, output = run(source, tmp_path, "--schema", str(saved), *mode)
    assert code == 0 and pq.read_table(output).equals(grown)
    assert "not in the schema" not in capsys.readouterr().err


def test_grow_schema_needs_a_schema(source, tmp_path, capsys):
    with pytest.raises(SystemExit):
        run(source, tmp_path, "--grow-schema")
    assert "--grow-schema needs --schema" in capsys.readouterr().err


@pytest.mark.parametrize("compact", [[], ["--compact"]])
def test_boolean_columns(tmp_path, capsys, compact):
    root = tmp_path / "in"
    root.mkdir()
    private = [(0x00290010, "LO", "ACME")]
    for name, flag, number in (("a", "YES", 1), ("b", "no", 0), ("c", "Y", 1), ("d", "", 0)):
        write(root / name, BurnedInAnnotation=flag, elements=[*private, (0x00291001, "US", number)])
    config = '[types]\nBurnedInAnnotation = "bool"\ntag_0029xx01_ACME = "bool"\n'
    code, output = run(root, tmp_path, *compact, config=config)
    assert code == 0
    table = pq.read_table(output)
    assert table.schema.field("BurnedInAnnotation").type == pa.bool_()
    assert table["BurnedInAnnotation"].to_pylist() == [True, False, True, None]
    assert table["tag_0029xx01_ACME"].to_pylist() == [True, False, True, False]
    frame = pandas.read_parquet(output)
    assert str(frame["BurnedInAnnotation"].dtype) == "boolean"
    assert frame["BurnedInAnnotation"].isna().tolist() == [False, False, False, True]


def test_a_value_that_is_not_a_boolean_stops_the_run(tmp_path, capsys):
    root = tmp_path / "in"
    root.mkdir()
    write(root / "a", BurnedInAnnotation="MAYBE")
    code, output = run(root, tmp_path, config='[types]\nBurnedInAnnotation = "bool"\n')
    log = capsys.readouterr().err
    assert code == 1 and not output.exists()
    assert "BurnedInAnnotation: value does not fit bool" in log and "MAYBE" not in log


def test_value_parsers():
    assert parse_time("24") is None
    assert parse_datetime("20070626102154+0200") == dt.datetime(2007, 6, 26, 8, 21, 54)
    assert [parse_bool(v) for v in ("YES", " n ", "True", "f", 1, 0.0, "1", "0")] == [
        True, False, True, False, True, False, True, False,
    ]
    assert [parse_bool(v) for v in ("MAYBE", "", 2, b"1", "1.0")] == [None] * 5
    assert fits_float32("0.189") and not fits_float32("123456.789012")


def test_find_files_follows_directory_links_once(tmp_path):
    from dicom2pandas.read import find_files

    root = tmp_path / "root"
    real = tmp_path / "elsewhere"
    (root / "a").mkdir(parents=True)
    real.mkdir()
    (root / "a" / "one").write_bytes(b"1")
    (real / "two").write_bytes(b"2")
    (root / "linked").symlink_to(real, target_is_directory=True)
    (root / "again").symlink_to(real, target_is_directory=True)  # same directory
    (real / "loop").symlink_to(root, target_is_directory=True)  # back to the root

    names = sorted(p.name for p in find_files([root]))
    assert names == ["one", "two"]
