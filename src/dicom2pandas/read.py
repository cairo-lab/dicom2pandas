# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Read DICOM headers into plain, picklable Python records.

A record maps a column name to a :class:`Field`. Absent tags are absent keys.
"""

import hashlib
import logging
import os
import re
import struct
import warnings
from concurrent.futures import Executor
from functools import partial
from pathlib import Path
from typing import NamedTuple

import pydicom
from pydicom.datadict import get_entry
from pydicom.dataelem import RawDataElement
from pydicom.filebase import DicomBytesIO
from pydicom.filereader import read_sequence

BINARY_VRS = {"OB", "OD", "OF", "OL", "OV", "OW", "UN"}
BULK_KEYWORDS = {
    "LUTData",
    "OverlayData",
    "CurveData",
    "RedPaletteColorLookupTableData",
    "GreenPaletteColorLookupTableData",
    "BluePaletteColorLookupTableData",
    "SegmentedRedPaletteColorLookupTableData",
    "SegmentedGreenPaletteColorLookupTableData",
    "SegmentedBluePaletteColorLookupTableData",
}
PIXEL_TAGS = {0x7FE00008, 0x7FE00009, 0x7FE00010}
MAX_INLINE_BYTES = 64
MAX_INLINE_VALUES = 256
# Unknown-VR bytes are kept up to this size until all files have been read,
# because another file may say what they are.
MAX_UNKNOWN_BYTES = 4096
ITEM_TAG = b"\xfe\xff\x00\xe0"
NUMBER_FORMATS = {
    "US": "H",
    "SS": "h",
    "UL": "I",
    "SL": "i",
    "UV": "Q",
    "SV": "q",
    "FL": "f",
    "FD": "d",
}
SINGLE_TEXT_VRS = {"LT", "ST", "UT", "UR"}  # a backslash is ordinary text


class Field(NamedTuple):
    tag: int
    vr: str
    keyword: str  # "" for private and unknown tags
    dict_vr: str  # VR in the DICOM dictionary, "" if unknown
    dict_vm: str  # VM in the DICOM dictionary, "" if unknown
    value: object  # list of values, list of records (SQ), or dict (bulk)
    bulk: bool = False


class FileResult(NamedTuple):
    path: str  # starts with the input directory as given
    size: int
    record: dict | None
    error: str | None


def _entry(tag):
    if tag.group % 2:
        return "", "", ""
    try:
        entry = get_entry(tag)
    except KeyError:
        return "", "", ""
    return entry[4], entry[0], entry[1]


def column_name(ds, tag, keyword: str) -> str:
    if keyword:
        # Repeating groups (curves, overlays) need the group to stay unique.
        if 0x5000 <= tag.group <= 0x501E or 0x6000 <= tag.group <= 0x601E:
            return f"{keyword}_{tag.group:04X}"
        return keyword
    if tag.group % 2 and tag.element > 0xFF:
        # The block number can differ between files, so it is left out of the
        # name; the private creator identifies the attribute instead.
        creator_tag = pydicom.tag.Tag(tag.group, tag.element >> 8)
        if creator_tag not in ds:  # nothing but the number identifies it
            return f"tag_{tag.group:04X}{tag.element:04X}"
        creator = str(ds[creator_tag].value)
        creator = re.sub(r"\W+", "_", creator).strip("_")
        return f"tag_{tag.group:04X}xx{tag.element & 0xFF:02X}_{creator}"
    return f"tag_{tag.group:04X}{tag.element:04X}"


def normalize_deny(deny) -> frozenset[str]:
    """Deny entries are keywords, column names, or tags as GGGG,EEEE."""
    out = set()
    for item in deny:
        text = item.strip()
        match = re.fullmatch(r"\(?([0-9a-fA-F]{4}),?\s*([0-9a-fA-F]{4})\)?", text)
        out.add((match[1] + match[2]).upper() if match else text)
    return frozenset(out)


def bulk_summary(data: bytes) -> dict:
    return {"length": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def _scalar(vr: str, value):
    """One value of a multi-valued element; None if empty."""
    if value is None:
        return None
    if vr == "DS":
        # Keep the written text: its precision decides float32 vs float64.
        return str(getattr(value, "original_string", value)).strip() or None
    if vr == "AT":
        return f"{int(value):08X}"
    if isinstance(value, bytes):
        return bytes(value)
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return float(value)
    return str(value) or None  # empty strings and person names


def _encoded_sequence(data: bytes, ds) -> list | None:
    """Items of a sequence that was stored with VR UN, or None if it is not one.

    Such content is always implicit VR little endian (PS3.5 section 6.2.2).
    """
    if not data.startswith(ITEM_TAG):
        return None
    stream = DicomBytesIO(data)
    stream.is_little_endian, stream.is_implicit_VR = True, True
    try:
        items = read_sequence(
            stream, True, True, len(data), ds.original_character_set or "iso8859"
        )
    except Exception:
        return None
    return list(items) if stream.tell() == len(data) else None


def walk(ds, deny: frozenset[str]) -> dict:
    record = {}
    for tag in sorted(ds.keys()):
        if tag.element == 0 or int(tag) in PIXEL_TAGS:
            continue
        keyword, dict_vr, dict_vm = _entry(tag)
        name = column_name(ds, tag, keyword)
        if name in deny or keyword in deny or f"{int(tag):08X}" in deny:
            continue
        if name in record:  # one creator holding two blocks
            name = f"{name}_{tag.group:04X}{tag.element:04X}"

        item = ds.get_item(tag)
        raw = item.value if isinstance(item, RawDataElement) else None
        try:
            element = ds[tag]
            vr, value = str(element.VR), element.value
        except Exception:  # malformed value: keep its text
            vr = "UN" if item.VR is None else str(item.VR)
            value = (raw or b"").decode("latin-1").rstrip(" \0")
            if vr not in BINARY_VRS:
                vr = "LO"
        if vr == "UN" and not keyword and isinstance(value, bytes):
            items = _encoded_sequence(value, ds)
            if items is not None:
                vr, value = "SQ", items
        meta = (int(tag), vr, keyword, dict_vr, dict_vm)

        if vr == "SQ":
            record[name] = Field(*meta, [walk(child, deny) for child in value])
            continue

        if isinstance(value, (bytes, bytearray)):
            data = bytes(value)
            limit = MAX_UNKNOWN_BYTES if vr == "UN" else MAX_INLINE_BYTES
            if keyword in BULK_KEYWORDS or len(data) > limit:
                record[name] = Field(*meta, bulk_summary(data), bulk=True)
            else:
                record[name] = Field(*meta, [data] if data else [])
            continue

        if isinstance(value, (list, tuple, pydicom.multival.MultiValue)):
            values = list(value)
        else:
            values = [value]
        if keyword in BULK_KEYWORDS or len(values) > MAX_INLINE_VALUES:
            if raw is None:
                raw = "\\".join(map(str, values)).encode()
            record[name] = Field(*meta, bulk_summary(raw), bulk=True)
            continue

        values = [_scalar(vr, v) for v in values]
        if all(v is None for v in values):
            values = []
        record[name] = Field(*meta, values)
    return record


def _decode(data: bytes, vr: str) -> list | None:
    """Values of raw bytes read as ``vr``, or None if they cannot be."""
    if vr in BINARY_VRS:
        return [data]
    if vr == "AT":
        if len(data) % 4:
            return None
        return [f"{g:04X}{e:04X}" for g, e in struct.iter_unpack("<HH", data)]
    if vr in NUMBER_FORMATS:
        code = "<" + NUMBER_FORMATS[vr]
        if len(data) % struct.calcsize(code):
            return None
        return [v for (v,) in struct.iter_unpack(code, data)]
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("latin-1")
    text = text.rstrip(" \0")
    parts = [text] if vr in SINGLE_TEXT_VRS else text.split("\\")
    if vr in ("DS", "IS"):
        parts = [p.strip() for p in parts]
    if vr == "IS":
        try:
            return [int(p) if p else None for p in parts]
        except ValueError:
            return None
    return [p or None for p in parts]


def resolve_field(f: Field, vr: str | None) -> Field:
    """Give a VR UN field the type ``vr``, which other files use for it.

    Fields that stay unknown and are large are reduced to length and hash.
    """
    if f.bulk:
        return f
    data = b"".join(f.value)
    if vr:
        values = _decode(data, vr) if data else []
        if values is not None:
            large = (
                len(data) > MAX_INLINE_BYTES
                if vr in BINARY_VRS
                else len(values) > MAX_INLINE_VALUES
            )
            if large:
                return f._replace(vr=vr, value=bulk_summary(data), bulk=True)
            if all(v is None for v in values):
                values = []
            return f._replace(vr=vr, value=values)
    if len(data) > MAX_INLINE_BYTES:
        return f._replace(value=bulk_summary(data), bulk=True)
    return f


def resolve_record(record: dict, known: dict, path: tuple = ()) -> None:
    """Resolve every VR UN field, in place. ``known`` maps column paths to VRs."""
    for name, f in record.items():
        if f.vr == "SQ":
            for item in f.value:
                resolve_record(item, known, (*path, name))
        elif f.vr == "UN":
            record[name] = resolve_field(f, known.get((*path, name)))


def read_file(path: Path, deny: frozenset[str]) -> FileResult:
    size = 0
    # pydicom's warnings can quote header values, which may be identifying.
    pydicom.config.settings.reading_validation_mode = pydicom.config.IGNORE
    logging.getLogger("pydicom").setLevel(logging.CRITICAL)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            size = path.stat().st_size
            ds = pydicom.dcmread(path, stop_before_pixels=True)
            record = walk(ds.file_meta, deny) | walk(ds, deny)
        except Exception as exc:
            return FileResult(str(path), size, None, f"{type(exc).__name__}: {exc}"[:300])
    return FileResult(str(path), size, record, None)


def _first_visit(path: str, walked: set) -> bool:
    real = os.path.realpath(path)
    if real in walked:
        return False
    walked.add(real)
    return True


def find_files(roots, exclude=()) -> list[Path]:
    """Every file under each root, root by root, each sorted by path.

    A file already found under an earlier root is not listed again, so that
    repeated or nested inputs do not duplicate rows. Symlinked directories are
    followed, but each real directory is walked once per root, so a link back to
    a parent cannot loop and two links to one directory do not repeat its files.
    """
    skip = {Path(p).resolve() for p in exclude}
    found = []
    for root in roots:
        here, targets = [], set()
        walked = {os.path.realpath(root)}
        for directory, subdirs, names in os.walk(root, followlinks=True):
            subdirs.sort()
            subdirs[:] = [
                d for d in subdirs if _first_visit(os.path.join(directory, d), walked)
            ]
            for name in names:
                path = Path(directory, name)
                target = path.resolve()
                if target not in skip:
                    here.append(path)
                    targets.add(target)
        found += sorted(here)
        # Added afterwards: two links to one file within a root are both kept.
        skip |= targets
    return found


def read_all(files, deny=frozenset()) -> list[FileResult]:
    """Read every file in this process and keep all the results."""
    deny = normalize_deny(deny)
    return [read_file(f, deny) for f in files]


def read_batches(files, deny=frozenset(), pool: Executor | None = None, batch_size=2000):
    """Yield lists of results in file order, holding about two batches at once."""
    read = partial(read_file, deny=normalize_deny(deny))

    def submit(start):
        chunk = files[start : start + batch_size]
        return pool.map(read, chunk, chunksize=8) if pool else map(read, chunk)

    pending = None
    for start in range(0, len(files), batch_size):
        current = pending or submit(start)
        following = start + batch_size
        # Read one batch ahead so the workers do not wait for the consumer.
        pending = submit(following) if following < len(files) else None
        yield list(current)
