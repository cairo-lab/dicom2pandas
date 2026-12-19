# dicom2parquet: usage and conversion logic

Converts the header metadata of a directory of DICOM files into one Parquet file,
with one row per image. Pixel data is never read.

## Usage

```bash
uv sync
uv run dicom2parquet INPUT_DIR -o meta.parquet              # in memory, one process
uv run dicom2parquet INPUT_DIR -o meta.parquet --parallel   # large file sets
```

| Option | Meaning |
|---|---|
| `INPUT_DIR` | Searched recursively. Every file is tried, whatever its extension. Symlinked directories are not followed. |
| `-o`, `--output` | Parquet file to write (required). |
| `--config FILE` | TOML configuration (see below). |
| `--write-schema FILE` | Save the schema that was used, as JSON. |
| `--schema FILE` | Use a saved schema instead of inferring one. |
| `--by-series` | One row per series instead of per file. See below. |
| `--parallel` | Use several processes and convert in batches. Default: off. See below. |
| `--workers N` | Number of processes, with `--parallel` only. Default: CPU count, at most 16. |
| `--batch-size N` | With `--parallel` only: files converted at a time, and per Parquet row group. Default: 2000. Smaller uses less memory. |

### The two modes

| | Default | `--parallel` |
|---|---|---|
| Processes | One | Several |
| Each file is read | Once | Once |
| Headers are held | In memory (about 5 GB for 36,000 MRI headers) | On disk, about two batches in memory |
| Parquet row groups | One | One per batch |

With `--parallel`, each batch is staged, exactly as read, in a temporary `.dicom2parquet-*` directory beside the output. Types are chosen once every file has been seen, and the batches are then converted. The directory is readable only by you and is removed when the run ends. **It holds the same PHI as the images**, so delete it by hand if a run is killed. It needs free space beside the output.

Both give the same data. With `--parallel` the output can be larger when there are many columns, because each row group repeats their bookkeeping.

### Outputs

- `meta.parquet`: zstd-compressed. Written through a temporary file, so a failed run does not leave a partial file.
- `meta.errors.csv`: `source_path` and error for each file that could not be read. Rewritten on every run.
- `meta.mixed_vr.csv`: columns found with more than one DICOM type (VR). One line per column and VR, with
  `count` (files, or items inside a sequence), the type it is `stored_as`, and `changes_kind`. Rewritten on every run.
- Warnings on stderr: unreadable files, possible PHI, `BurnedInAnnotation=YES`, duplicate `SOPInstanceUID`, unparseable dates.

The exit code is 0 on success and 1 if there was nothing readable or the data did not fit the schema.

**The outputs carry the same PHI as the source images.** Protect them the same way.

### One row per series

For MRI and CT, where one image series spans many files:

```bash
uv run dicom2parquet INPUT_DIR -o meta.parquet --by-series
```

| File | Rows | Columns |
|---|---|---|
| `meta.parquet` | One per `SeriesInstanceUID` | `n_files`, `varying_columns`, and every column, holding the value all files of the series share |
| `meta.files.parquet` | One per file | `SeriesInstanceUID`, `file_name`, and every column that differs within any series |

- Where files of a series differ, or only some have a value, the series table holds null and names the column in
  `varying_columns`. A null in a column not named there is missing from every file.
- A column that differs in any series is in the file table for all files.
- Nothing is lost. To rebuild one row per file:

```python
series = pd.read_parquet("meta.parquet")
files = pd.read_parquet("meta.files.parquet")
shared = series.drop(columns=files.columns.drop("SeriesInstanceUID"), errors="ignore")
everything = files.merge(shared, on="SeriesInstanceUID")
```

- Which columns land in the file table depends on the data, so it can differ between runs.
- A file without a `SeriesInstanceUID` is a series of its own, keyed `missing:<source_dir>/<file_name>`.
- `--write-schema` saves the per-file schema, which `--schema` accepts with or without `--by-series`.
- The run needs extra free space beside the output for a temporary per-file table.

### Configuration

```toml
# Removed before anything else, at any depth. Keyword, column name, or "GGGG,EEEE".
deny = ["PatientName", "AccessionNumber", "0010,4000"]

# Extra keywords to treat as needed for rendering.
rendering = ["SmallestImagePixelValue", "LargestImagePixelValue"]

# Text becomes categorical if unique / non-null values is at most this.
categorical_ratio = 0.5

# Forced types. Keys: keyword, column name, or dotted path inside a sequence.
[types]
SeriesNumber = "category"
"RequestAttributesSequence.RequestedProcedureID" = "string"
```

Type names: `int8` `int16` `int32` `int64` `uint8` `uint16` `uint32` `uint64`
`float32` `float64` `string` `category` `binary` `date32` `time64` `timestamp`.

`source_dir`, `file_name` and `file_size` cannot be denied.

### Keeping the schema stable across batches

Inferred types depend on the data, so two batches can differ. Infer once, then pin:

```bash
uv run dicom2parquet batch1 -o batch1.parquet --write-schema schema.json
uv run dicom2parquet batch2 -o batch2.parquet --schema schema.json
```

With `--schema`, a new tag or a value that does not fit its type stops the run and
lists the columns. Nothing is truncated or silently dropped. A column in the schema
that the batch does not have is all null. You can edit the JSON by hand: a type is
a name, `{"list": type}` or `{"struct": {name: type}}`.

## Conversion logic

### Columns

- Named by DICOM keyword. File meta elements (such as `TransferSyntaxUID`) are included.
- Repeating groups carry the group: `OverlayData_6000`.
- Private tags: `tag_GGGGxxEE_<creator>`. Unknown public tags, and private tags with no creator: `tag_GGGGEEEE`. If one file has two blocks with the same creator, the second column also gets the full tag.
- Group length elements `(gggg,0000)` and pixel data are dropped.
- Added: `source_dir` (the folder, starting with `INPUT_DIR` as you typed it; categorical), `file_name` and `file_size`.
  `source_dir` and `file_name` together are the unique row key.

### Types

Applied to each column, including fields inside sequences. The first rule that matches wins.

1. **Override** from the config.
   Without one, `HighBit`, `PixelRepresentation` and `PlanarConfiguration` are always
   `uint8`.
2. **Bulk data** (binary over 64 bytes, LUT, overlay and curve data, or more than 256 values): `struct<length, sha256>`. `length` is in bytes. The data itself is not stored.
3. **Rendering fields** with numeric values: sized from the range of the DICOM value representation (VR), not the observed values. Decimal strings become `float64`; fields that may be US or SS become `int32`.
   These are `Rows`, `Columns`, `SamplesPerPixel`, `NumberOfFrames`, `BitsAllocated`, `BitsStored`, `PixelSpacing`, `ImagerPixelSpacing`, `PixelAspectRatio`, `PixelPaddingValue`, `PixelPaddingRangeLimit`, `RescaleIntercept`, `RescaleSlope`, `WindowCenter`, `WindowWidth`, `PixelIntensityRelationshipSign`, `LUTDescriptor`, overlay geometry, `FieldOfView*` and shutters.
4. **Dates and times** (DA, TM, DT): `date32`, `time64[us]`, `timestamp[us]`. A UTC offset is applied; values without one are kept as written. Unparseable values become null and are counted.
5. **Other numbers**: the narrowest type that holds the observed values.
6. **Text** (including UIDs and identifiers, which are never turned into numbers): `category` (Arrow dictionary) if unique / non-null is at most `categorical_ratio`, else `string`. Person names and free text (PN, LT, ST, UT) stay `string`.

#### When a column is Int64

Only when the VR is a 64-bit one (SV, or UV which gives `uint64`), when a
non-identifier integer fits neither `int32` nor `uint32`, or when an override says so.
The added `file_size` column is always `int64`.

| Source VR | Result |
|---|---|
| US, SS | at most 16 bits |
| IS, SL | at most `int32` for conforming values |
| UL | at most `uint32` |
| DS, all whole numbers | narrowest integer |
| DS, fractional | `float32` if every value survives at its written precision, else `float64` |

Parquet stores 8 and 16 bit integers as 32 bit, so narrowing mainly saves memory
after loading. Repeated values are compressed on disk for every type.

### Shape

- **Several values** (`ImageType`, `WindowCenter`): a list, if the DICOM dictionary allows more than one value or the data has more than one.
- **Sequences**: `list<struct>`, nested as deeply as the files are. The struct holds every child tag seen in any file.
- **Missing and empty**: both are null. For a sequence, absent is null and present but empty is `[]`. A sequence whose items never have any fields is `list<null>`.
- **Conflicting VRs** between files: numbers widen, anything else becomes text. A warning is printed
  only when the mix changes the kind of data: numbers, text, dates and binary do not mix, or a UN value
  could not be read as the other VR. Harmless mixes, such as `US` with `SS`, appear only in the CSV.
- **Unknown VR (UN):** some software drops the type of private tags when it rewrites a file.
  Bytes that hold an encoded sequence are parsed as one. Other UN values are decoded with
  the VR the same attribute most often has in the other files of the run. An attribute that
  is UN everywhere stays `binary`, or length and hash if over 64 bytes. Because this uses
  the other files, a pinned schema can reject a batch in which a tag is only ever UN.

A tag that is a sequence in some files and not in others stops the run; add it to `deny`.

## Reading the output

### In pandas

The file carries pandas metadata, so a plain read restores the types:

```python
import pandas as pd

df = pd.read_parquet("meta.parquet")
```

| Stored as | Loads as |
|---|---|
| Integers, including columns with nulls | `Int8` … `Int64`, `UInt8` … `UInt64` |
| Decimals | `Float32`, `Float64` |
| Text | `string` |
| Categoricals | `category` |
| Dates, times, timestamps, binary | `date32[day][pyarrow]` and similar |
| Lists, sequences, bulk data summaries | `object` |

Do not pass `dtype_backend`: it replaces these types, and categoricals become
Arrow dictionaries.

To keep lists and sequences typed as well:

```python
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

df = pq.read_table("meta.parquet").to_pandas(
    types_mapper=lambda t: pd.ArrowDtype(t) if pa.types.is_nested(t) else None
)
```

Working with list and sequence columns:

```python
df["ImageType"].explode().value_counts()

# One row per sequence item, keeping the image's index (with the plain read).
items = df["VOILUTSequence"].explode().dropna()
voi = pd.DataFrame(items.tolist(), index=items.index)
```

To rebuild file paths:

```python
paths = df["source_dir"].astype("string") + "/" + df["file_name"]
```

If `INPUT_DIR` was relative, so are these paths. Give an absolute `INPUT_DIR` to record full ones.

### In pyarrow

```python
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

# One row per sequence item.
table = pq.read_table("meta.parquet", columns=["file_name", "SourceImageSequence"])
sequence = table["SourceImageSequence"].combine_chunks()
items = pa.table({
    "file_name": table["file_name"].take(pc.list_parent_indices(sequence)),
    "item": pc.list_flatten(sequence),
}).flatten()
```

pandas is needed only to run the tests, not to convert.

## Limits

- **The Parquet file alone cannot fully render** images that use LUTs or overlays. Re-read the file at `source_dir`/`file_name` and check it against the stored `sha256`.
- Text inside pixels (`BurnedInAnnotation`) is not detected or removed.
- The PHI warnings are a prompt to review, not de-identification. Dates and UIDs are not flagged.
- With `--parallel`, file paths, `SOPInstanceUID`s and the distinct values of each column still grow with the number of files, though far more slowly than the headers.

## Tests

```bash
uv run pytest
```
