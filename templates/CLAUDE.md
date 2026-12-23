# Collected DICOM metadata
Files in \<DIR> were written by [`dicom2pandas`](https://github.com/cairo-lab/dicom2pandas).
They hold the header metadata of the DICOM files, so there is no need to parse the files again.
Pixel data is excluded. **They may contain PHI** (names, IDs, free text).
Do not copy values into prompts, logs or external services.

| File                   | Contents |
| ---------------------- | -------- |
| `<name>.parquet`       | One row per DICOM file (or one per series with `--by-series`). |
| `<name>.errors.csv`    | `source_path`, `error`: files that could not be read. |
| `<name>.mixed_vr.csv`  | `column`, `vr`, `count`, `stored_as`, `changes_kind`: columns seen with more than one DICOM VR. `changes_kind=yes` means the mix changed the data kind (number/text/date/binary), so check that column. |
| `<name>.files.parquet` | `--by-series` only. One row per file: `SeriesInstanceUID`, `file_name`, and the columns that vary within any series. |

Load with:
```python
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

df = pq.read_table("<name>.parquet").to_pandas(
    types_mapper=lambda t: pd.ArrowDtype(t) if pa.types.is_nested(t) else None
)
```
Other types are restored from the file's pandas metadata. Lists and sequences are Arrow list and struct columns.

## Columns
- **Names** are DICOM keywords (`Rows`, `PatientID`). Private tags: `tag_GGGGxxEE_<creator>`.
  Unknown tags: `tag_GGGGEEEE`.
- **Row key:** `source_dir` + `file_name`. `file_size` is also added.
- **Null** means missing or empty. For sequences, null is absent and `[]` is present but empty.
- **Bulk data** (large binary, LUTs, overlays): struct `{length (bytes), sha256}`. The data is not stored.

## `--by-series` layout
- `<name>.parquet`: one row per `SeriesInstanceUID` with `n_files`, `varying_columns`, and every column whose value is shared across the series.
- Null in a column named in `varying_columns` means it differs or is partly missing; the
  per-file values are in `<name>.files.parquet`. Null in any other column means missing everywhere.
- Rebuild one row per file:

```python
shared = series.drop(columns=files.columns.drop("SeriesInstanceUID"), errors="ignore")
everything = files.merge(shared, on="SeriesInstanceUID")
```
