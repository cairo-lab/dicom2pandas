# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Choose a type for every column from the DICOM dictionary and the data."""

from collections import Counter
from dataclasses import dataclass, field

from .config import Config
from .read import BINARY_VRS, Field, resolve_field
from .values import INT_RANGES, fits_float32, to_int, to_number

INT_VRS = {"US", "SS", "UL", "SL", "IS", "SV", "UV"}
NUMBER_VRS = INT_VRS | {"DS", "FL", "FD"}
TIME_VRS = {"DA": "date32", "TM": "time64", "DT": "timestamp"}
FREE_TEXT_VRS = {"LT", "ST", "UT", "PN"}
# The widest type each VR can hold, used where stability matters more than size.
VR_DOMAIN = {
    "US": "uint16",
    "SS": "int16",
    "UL": "uint32",
    "SL": "int32",
    "IS": "int32",
    "SV": "int64",
    "UV": "uint64",
    "DS": "float64",
    "FL": "float32",
    "FD": "float64",
}
# Numbers that only label a variant and are never used in arithmetic. Their
# values are tiny, so they get a fixed type smaller than their VR (US).
MARKERS = {"HighBit", "PixelRepresentation", "PlanarConfiguration"}
RENDERING = {
    "Rows",
    "Columns",
    "SamplesPerPixel",
    "NumberOfFrames",
    "BitsAllocated",
    "BitsStored",
    "PixelSpacing",
    "ImagerPixelSpacing",
    "PixelAspectRatio",
    "PixelPaddingValue",
    "PixelPaddingRangeLimit",
    "RescaleIntercept",
    "RescaleSlope",
    "WindowCenter",
    "WindowWidth",
    "PixelIntensityRelationshipSign",
    "LUTDescriptor",
    "OverlayRows",
    "OverlayColumns",
    "OverlayOrigin",
    "OverlayBitsAllocated",
    "OverlayBitPosition",
    "NumberOfFramesInOverlay",
    "ImageFrameOrigin",
}


@dataclass
class Stats:
    """A running summary of one column. It does not keep the values."""

    tag: int = 0
    keyword: str = ""
    dict_vr: str = ""
    dict_vm: str = ""
    vrs: set = field(default_factory=set)
    seen: Counter = field(default_factory=Counter)  # VRs as found in the files
    vr_counts: Counter = field(default_factory=Counter)  # known VRs only
    unknown: Counter = field(default_factory=Counter)  # raw VR UN values
    count: int = 0  # non-null values
    unique: set = field(default_factory=set)  # hashes of distinct values
    numeric: bool = True  # every value of a numeric VR parses
    integral: bool = True
    low: int | None = None
    high: int | None = None
    float32: bool = True  # every value of a numeric VR survives float32
    all_bytes: bool = True
    max_vm: int = 0
    bulk: bool = False
    sequence: bool = False
    plain: bool = False  # seen with a non-sequence value
    children: dict = field(default_factory=dict)

    def add(self, f: Field, times: int = 1) -> None:
        """Include one non-sequence field."""
        self.vrs.add(f.vr)
        self.plain = True
        if f.bulk:
            self.bulk = True
            return
        self.max_vm = max(self.max_vm, len(f.value))
        for value in f.value:
            if value is None:
                continue
            self.count += times
            self.unique.add(hash(str(value)))
            self.all_bytes = self.all_bytes and isinstance(value, bytes)
            if f.vr in NUMBER_VRS:
                self._add_number(value)

    def _add_number(self, value) -> None:
        if to_number(value) is None:
            self.numeric = False
            return
        self.float32 = self.float32 and fits_float32(value)
        integer = to_int(value)
        if integer is None:
            self.integral = False
        else:
            self.low = integer if self.low is None else min(self.low, integer)
            self.high = integer if self.high is None else max(self.high, integer)


def collect(records, stats: dict | None = None) -> dict:
    """Add records to per-column statistics, recursing into sequences."""
    stats = {} if stats is None else stats
    for record in records:
        for name, f in record.items():
            s = stats.get(name)
            if s is None:
                s = stats[name] = Stats(f.tag, f.keyword, f.dict_vr, f.dict_vm)
            if f.vr == "SQ":
                s.vrs.add(f.vr)
                s.sequence = True
                collect(f.value, s.children)
                continue
            s.seen[f.vr] += 1
            if f.vr == "UN" and not f.bulk:
                # Typed by finish(), once every file has been seen.
                s.plain = True
                s.unknown[b"".join(f.value)] += 1
            else:
                if f.vr != "UN":
                    s.vr_counts[f.vr] += 1
                s.add(f)
    return stats


def finish(stats: dict, path: tuple = ()) -> dict:
    """Type the VR UN values. Returns the VR to use for each column path."""
    known = {}
    for name, s in stats.items():
        here = (*path, name)
        vr = s.vr_counts.most_common(1)[0][0] if s.vr_counts else None
        if vr:
            known[here] = vr
        for data, times in s.unknown.items():
            raw = Field(s.tag, "UN", s.keyword, s.dict_vr, s.dict_vm, [data] if data else [])
            s.add(resolve_field(raw, vr), times)
        s.unknown.clear()
        known |= finish(s.children, here)
    return known


def is_rendering(keyword: str, extra) -> bool:
    return (
        keyword in RENDERING
        or keyword in extra
        or keyword.startswith("FieldOfView")
        or "Shutter" in keyword
    )


def _narrowest_int(low: int, high: int, unsigned: bool) -> str | None:
    prefix = "u" if unsigned and low >= 0 else ""
    candidates = [f"{prefix}int{bits}" for bits in (8, 16, 32)]
    # uint32 before int64 for large non-negative values of signed VRs.
    candidates += ["uint32", "int64", "uint64"]
    for name in candidates:
        lowest, highest = INT_RANGES[name]
        if lowest <= low and high <= highest:
            return name
    return None


def _number_type(s: Stats, config: Config) -> str | None:
    """Numeric type for a column, or None if some value is not numeric."""
    if not s.numeric:
        return None
    vrs = s.vrs
    if "UV" in vrs:
        return "uint64" if vrs == {"UV"} else None
    if "SV" in vrs:
        return "int64"

    if is_rendering(s.keyword, config.rendering):
        if " or " in s.dict_vr:  # US or SS, depending on PixelRepresentation
            return "int32"
        if len(vrs) == 1:
            return VR_DOMAIN[next(iter(vrs))]
        if vrs & {"DS", "FD", "FL"}:
            return "float64"
        return "int32" if vrs <= {"US", "SS"} else "int64"

    if not s.count:
        return VR_DOMAIN[sorted(vrs)[0]]
    if vrs & {"FL", "FD"}:
        return "float32" if s.float32 else "float64"
    if s.integral:
        return _narrowest_int(s.low, s.high, vrs <= {"US", "UL"}) or "float64"
    if vrs & INT_VRS - {"IS"}:
        return "float64"
    return "float32" if s.float32 else "float64"


def _scalar_type(s: Stats, config: Config) -> str:
    if s.vrs <= NUMBER_VRS:
        name = _number_type(s, config)
        if name:
            return name
    elif len(s.vrs) == 1 and next(iter(s.vrs)) in TIME_VRS:
        return TIME_VRS[next(iter(s.vrs))]
    if s.count and s.all_bytes:
        return "binary"
    if not s.count or s.vrs <= FREE_TEXT_VRS:
        return "string"
    return "category" if len(s.unique) / s.count <= config.categorical_ratio else "string"


def _is_list(s: Stats) -> bool:
    if s.max_vm > 1:
        return True
    # OB, OW and friends hold one blob whatever the dictionary says.
    return s.dict_vm not in ("", "1") and not s.vrs <= BINARY_VRS


def infer(stats: dict, config: Config, prefix: str = "") -> dict:
    """Build specs for the columns in ``stats``, in tag order."""
    columns = {}
    for name, s in sorted(stats.items(), key=lambda item: (item[1].tag, item[0])):
        path = prefix + name
        override = config.override(path, name, s.keyword)
        if s.sequence:
            if s.plain:
                raise ValueError(
                    f"{path} is a sequence in some files and not in others; "
                    "add it to the deny-list"
                )
            columns[name] = {"list": {"struct": infer(s.children, config, path + ".")}}
            continue
        if override:
            spec = override
        elif s.bulk:
            columns[name] = "bulk"
            continue
        else:
            spec = "uint8" if s.keyword in MARKERS else _scalar_type(s, config)
        columns[name] = {"list": spec} if _is_list(s) else spec
    return columns
