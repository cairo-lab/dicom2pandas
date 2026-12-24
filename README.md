# dicom2pandas

Convert the header metadata of thousands of DICOM files into a typed Parquet
file that loads straight into pandas. Pixel data is never read.

## Why

Anytime I'm handed a pile of medical images for a research project, my first step is
to examine the metadata for inconsistencies. Even in an age of LLM-based
programming, using this script saves you tokens by gathering the relevant
information in one place.

DICOM metadata is messy. It is not just a set of element names and values. Elements can be lists or sequences that have child lists and sequences. This script eliminates the parsing and typing decisions to get the data into pandas.

The output is Apache Parquet because it is a stable format good for long-term storage. Pickle files are great if you expect to only re-read a file the next day, but not meant for much more. The project isn't dicom2parquet because the way the data is saved in Parquet specifying pandas data types.

### Warning

> **Privacy:** the output copies the headers, including names, IDs and free text.
> It is **not** de-identified. Protect it like the images themselves.
> This is a research tool, not for clinical use.

## Install

```bash
pip install "dicom2pandas[pandas]"   # or: uv tool install dicom2pandas
```

Python 3.11 or later. Tested on Linux. The `pandas` extra is only needed to load
the output in the same environment.

## Quick start
In a clone of the source, put `uv run` before each command.
```bash
dicom2pandas INPUT_DIR -o meta.parquet              # 1 row per file
dicom2pandas INPUT_DIR -o meta.parquet --parallel   # large file sets
dicom2pandas INPUT_DIR -o meta.parquet --by-series  # 1 row per series (e.g. MRI)
dicom2pandas DIR_1 DIR_2 -o meta.parquet            # several directories, one file
dicom2pandas INPUT_DIR -o meta.parquet --compact    # smaller number types, no math
```

```python
import pandas as pd

df = pd.read_parquet("meta.parquet")
```

## What you get

- Typed columns: categoricals for repeated text, numbers safe for arithmetic, real dates and times.
- DICOM sequences kept as nested columns.
- A schema you can save and pin, so separate batches match.
- Warnings about possible PHI, mixed data types and unreadable files.

## Usage



| Option | Meaning |
|---|---|
| `INPUT_DIR ...` | One or more directories, searched recursively. Every file is tried, whatever its extension. Symlinked directories are followed, and each real directory is read once per `INPUT_DIR`. A file reached through two of the directories is read once. |
| `-o`, `--output` | Parquet file to write (required). |
| `--config FILE` | TOML configuration (see below). |
| `--write-schema FILE` | Save the schema that was used, as JSON. |
| `--schema FILE` | Use a saved schema instead of inferring one. |
| `--grow-schema` | With `--schema`: add the columns the schema lacks instead of leaving them out. |
| `-q`, `--quiet` | No progress updates. Warnings and errors are still shown. |
| `--no-warn` | No warnings. Errors are still shown. |
| `--compact` | Smallest number types that fit, instead of `Int64` and `Float64`. See [Types](#types). |
| `--by-series` | One row per series instead of per file. See below. |
| `--parallel` | Use several processes and convert in batches. Default: off. See below. |
| `--workers N` | Number of processes, with `--parallel` only. Default: CPU count, at most 16. |
| `--batch-size N` | With `--parallel` only: files converted at a time, and per Parquet row group. Default: 2000. Smaller uses less memory. |

### Processing modes

| | Default | `--parallel` |
|---|---|---|
| Processes | One | Several |
| Headers are held | In memory (about 5 GB for 36,000 MRI headers) | On disk, about two batches in memory |

With `--parallel`, each batch is staged, exactly as read, in a temporary `.dicom2pandas-*` directory beside the output. Types are chosen once every file has been seen, and the batches are then converted. The directory is readable only by you and is removed when the run ends. **It holds the same PHI as the images**, so delete it by hand if a run is killed. It needs free space beside the output.

Both give the same data. With `--parallel` the output can be larger when there are many columns, because each processing batch repeats their bookkeeping.

### Outputs

- `meta.parquet`: zstd-compressed. Written through a temporary file, so a failed run does not leave a partial file.
- `meta.errors.csv`: `source_path` (starting with `INPUT_DIR` as you typed it) and error for each file that could not be read. Rewritten on every run.
- `meta.mixed_vr.csv`: columns found with more than one DICOM type (VR). One line per column and VR, with
  `count` (files, or items inside a sequence), the type it is `stored_as`, and `changes_kind`. Rewritten on every run.
- Warnings on stderr: unreadable files, possible PHI, `BurnedInAnnotation=YES`, duplicate `SOPInstanceUID`, unparseable dates.

The exit code is 0 on success and 1 if there was nothing readable or the data did not fit the schema.

**The outputs carry the same PHI as the source images.** Protect them the same way.

### One row per series

For MRI and CT, where one image series spans many files:

```bash
dicom2pandas INPUT_DIR -o meta.parquet --by-series
```

| File | Rows | Columns |
|---|---|---|
| `meta.parquet` | One per `SeriesInstanceUID` | `n_files`, `varying_columns`, and every column with a shared value across the series |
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

# Text becomes categorical if unique / non-null values is at most this.
categorical_ratio = 0.5

# Forced types. Keys: keyword, column name, or dotted path inside a sequence.
[types]
SeriesNumber = "category"
BurnedInAnnotation = "bool"
"RequestAttributesSequence.RequestedProcedureID" = "string"
```

Type names: `int8` `int16` `int32` `int64` `uint8` `uint16` `uint32` `uint64`
`float32` `float64` `bool` `string` `category` `binary` `date32` `time64` `timestamp`.

`bool` is for flags such as `BurnedInAnnotation`. DICOM has no boolean type, so a column is
only a boolean if you say so. Values `YES`/`NO`, `Y`/`N`, `TRUE`/`FALSE`, `T`/`F` and `1`/`0`
are accepted in any case. Empty values are null. Any other value stops the run and names
the column. It loads in pandas as `boolean`, which allows missing values.

`source_dir`, `file_name` and `file_size` cannot be denied.

### Keeping the schema stable across batches

Inferred types depend on the data, so two batches can differ. Infer once, then pin:

```bash
dicom2pandas batch1 -o batch1.parquet --write-schema schema.json
dicom2pandas batch2 -o batch2.parquet --schema schema.json
```

With `--schema`, the output has the schema's columns. A column that the files have
and the schema does not, including a field inside a sequence, is left out, with a
single warning that counts them and names the first ten. A column in the schema
that the batch does not have is all null. A value that does not fit its type stops
the run and lists the columns; nothing is truncated. You can edit the JSON by hand: a type is
a name, `{"list": type}` or `{"struct": {name: type}}`.

To let the schema pick up new columns as batches arrive, add `--grow-schema`:

```bash
dicom2pandas batch2 -o batch2.parquet --schema schema.json --grow-schema --write-schema schema.json
```

Columns already in the schema keep their types. New ones, including new fields
inside sequences, are typed by the rules below and appended. `--write-schema`
saves the result, and may name the same file as `--schema`. Only new columns are
added: a value that does not fit an existing type still stops the run.

## Conversion logic

### Columns

- Named by DICOM keyword. File meta elements (such as `TransferSyntaxUID`) are included.
- Repeating groups carry the group: `OverlayData_6000`.
- Private tags: `tag_GGGGxxEE_<creator>`. Unknown public tags, and private tags with no creator: `tag_GGGGEEEE`. If one file has two blocks with the same creator, the second column also gets the full tag.
- Group length elements `(gggg,0000)` and pixel data are dropped.
- Added: `source_dir` (the folder, starting with `INPUT_DIR` as you typed it; categorical), `file_name` and `file_size`.
  `source_dir` and `file_name` together are the unique row key.

### Types

Each column, including fields inside sequences, takes its type from the first of these that names it:

1. `[types]` in the config file.
2. The schema file given with `--schema`.
3. The rules below.

| Data | Type |
|---|---|
| Bulk: binary over 64 bytes, LUT, overlay and curve data, or more than 256 values | `struct<length, sha256>`. `length` is in bytes; the data is not stored. |
| Dates and times (DA, TM, DT) | `date32`, `time64[us]`, `timestamp[us]`. A UTC offset is applied; values without one are kept as written. Unparseable values become null and are counted. |
| Numbers | Depends on the mode, below. |
| Text, including UIDs and identifiers (never turned into numbers) | `category` if unique / non-null is at most `categorical_ratio`, else `string`. Person names and free text (PN, LT, ST, UT) stay `string`. |

#### Number types

| DICOM value representation | Default (safe for math) | `--compact` |
|---|---|---|
| Integers (US, SS, UL, SL, IS, SV) | `int64` | Smallest integer type that holds the values; unsigned if none is negative |
| 64-bit unsigned (UV) | `uint64` | As above |
| Decimals (DS, FL, FD) | `float64` | Whole DS values as integers above. Otherwise `float32` if every value survives at its written precision, else `float64` |

- **Default:** the types follow the DICOM standard rather than the data, so separate batches agree on them.
- **`--compact`** is for looking at values. Arithmetic between columns can overflow without any error:
  `UInt16` rows of 3000 times columns of 2500 gives 28896. Totals such as `.sum()` are safe.
  Cast first (`df["Rows"].astype("Int64")`), or convert without `--compact`.

Parquet stores 8 and 16-bit integers as 32 bit, so `--compact` mainly saves memory, not disk. On a strong case `--compact` mode only saves about 20% in memory. This mode exists for extremely large numbers of images.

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

#### In pandas, with lists and sequences
If you need to use the lists and sequences, then there is a less elegant load method that will
get you them. It has the side benefit of reducing the dataframe footprint by around 50% in MRIs.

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

### By LLM
A template [`templates/CLAUDE.md`](templates/CLAUDE.md) is provided to succinctly describe the file structures to a coding LLM. This should
save you tokens and avoid constant data searches by a coding agent.

## Limits

- **The Parquet file alone cannot fully render an image**.
- The PHI warnings are a prompt to review, not de-identification. Dates and UIDs are not flagged.
- With `--parallel`, file paths, `SOPInstanceUID`s and the distinct values of each column still grow with the number of files, though far more slowly than the headers.

## Development

```bash
uv sync
uv run pytest
```

## License

[Mozilla Public License 2.0](https://mozilla.org/MPL/2.0/)
