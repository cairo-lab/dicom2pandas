# Collected DICOM metadata
The files in \<DIR> were written by [`dicom2pandas`](https://github.com/cairo-lab/dicom2pandas).
They contain a collection of all metadata collected from one or more directories of DICOM files.
They eliminate the need to repeatedly parse the actual file headers during a Claude session.
Pixel and large binary data is excluded. **They may contain PHI** (names, IDs, free text).
Do not copy values into prompts, logs or external services.

| File                   | Contents                                                                                                                                                                                                |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `<name>.parquet`       | One row per DICOM file (one per series with `--by-series`). zstd Parquet.                                                                                                                               |
| `<name>.errors.csv`    | `source_path`, `error`: files that could not be read. Header only if none.                                                                                                                              |
| `<name>.mixed_vr.csv`  | `column`, `vr`, `count`, `stored_as`, `changes_kind`: columns seen with more than one DICOM VR. `changes_kind=yes` means the mix changed the data kind (number/text/date/binary), so check that column. |
| `<name>.files.parquet` | `--by-series` only. One row per file: `SeriesInstanceUID`, `file_name`, and the columns that vary within any series.                                                                                    |
| schema JSON            | Only if `--write-schema` was used. `{"version": 1, "columns": {name: type}}`. A type is a name, `{"list": type}` or `{"struct": {name: type}}`.                                                         |

Load with:
```python
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

df = pq.read_table("<name>.parquet").to_pandas(
    types_mapper=lambda t: pd.ArrowDtype(t) if pa.types.is_nested(t) else None
)
```
Types are restored from the file's pandas metadata.

Columns that are lists or sequences in the original DICOM are expanded as follows:
```python
df["ImageType"].explode().value_counts()

# One row per sequence item, keeping the image's index.
items = df["VOILUTSequence"].explode().dropna()
voi = pd.DataFrame(items.tolist(), index=items.index)
```

## `<name>.parquet` columns

- **Names** are DICOM keywords (`Rows`, `PatientID`). File meta elements are included.
  Repeating groups: `OverlayData_6000`. Private tags: `tag_GGGGxxEE_<creator>`.
  Unknown tags: `tag_GGGGEEEE`.
- **Provenance:** `source_dir` (category), `file_name`, `file_size`.
  `source_dir` + `file_name` is the unique row key. Paths are relative if `INPUT_DIR` was.
- **Numbers:** `Int64`/`Float64` by default; smaller types with `--compact`
  (arithmetic can overflow there).
- **Dates and times:** real date, time and timestamp types. Unparseable values are null.
- **Text:** `category` if repeated, else `string`. UIDs and IDs are never numbers.
- **Multi-valued elements:** lists. **Sequences:** list of structs, nested as deep as
  the data.
- **Bulk data** (binary over 64 bytes, LUTs, overlays, more than 256 values):
  struct `{length (bytes), sha256}`. The data itself is not stored.
- **Null** means missing or empty. For sequences, null is absent and `[]` is present but empty.
- Denied columns (config `deny`) are absent.

## `--by-series` layout

- `<name>.parquet`: one row per `SeriesInstanceUID` with `n_files`, `varying_columns`, and every column whose value is shared across the series.
- Null in a column named in `varying_columns` means it differs or is partly missing; the
  per-file values are in `<name>.files.parquet`. Null in any other column means missing everywhere.
- Rebuild one row per file:

```python
shared = series.drop(columns=files.columns.drop("SeriesInstanceUID"), errors="ignore")
everything = files.merge(shared, on="SeriesInstanceUID")
```
