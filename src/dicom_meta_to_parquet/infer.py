"""Choose a type for every column from the DICOM dictionary and the data."""

from dataclasses import dataclass, field

from .config import Config
from .read import BINARY_VRS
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
RENDERING = {
    "Rows",
    "Columns",
    "SamplesPerPixel",
    "PlanarConfiguration",
    "NumberOfFrames",
    "BitsAllocated",
    "BitsStored",
    "HighBit",
    "PixelRepresentation",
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
    tag: int = 0
    keyword: str = ""
    dict_vr: str = ""
    dict_vm: str = ""
    vrs: set = field(default_factory=set)
    values: list = field(default_factory=list)
    max_vm: int = 0
    bulk: bool = False
    sequence: bool = False
    plain: bool = False  # seen with a non-sequence value
    children: dict = field(default_factory=dict)


def collect(records, stats: dict | None = None) -> dict:
    """Merge per-column statistics, recursing into sequences."""
    stats = {} if stats is None else stats
    for record in records:
        for name, f in record.items():
            s = stats.get(name)
            if s is None:
                s = stats[name] = Stats(f.tag, f.keyword, f.dict_vr, f.dict_vm)
            s.vrs.add(f.vr)
            if f.vr == "SQ":
                s.sequence = True
                collect(f.value, s.children)
            elif f.bulk:
                s.bulk = s.plain = True
            else:
                s.plain = True
                s.max_vm = max(s.max_vm, len(f.value))
                s.values.extend(v for v in f.value if v is not None)
    return stats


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
    if any(to_number(v) is None for v in s.values):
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

    if not s.values:
        return VR_DOMAIN[sorted(vrs)[0]]
    if vrs & {"FL", "FD"}:
        return "float32" if all(map(fits_float32, s.values)) else "float64"
    integers = [to_int(v) for v in s.values]
    if all(i is not None for i in integers):
        name = _narrowest_int(min(integers), max(integers), vrs <= {"US", "UL"})
        return name or "float64"
    if vrs & INT_VRS - {"IS"}:
        return "float64"
    return "float32" if all(map(fits_float32, s.values)) else "float64"


def _scalar_type(s: Stats, config: Config) -> str:
    if s.vrs <= NUMBER_VRS:
        name = _number_type(s, config)
        if name:
            return name
    elif len(s.vrs) == 1 and next(iter(s.vrs)) in TIME_VRS:
        return TIME_VRS[next(iter(s.vrs))]
    if s.values and all(isinstance(v, bytes) for v in s.values):
        return "binary"
    if not s.values or s.vrs <= FREE_TEXT_VRS:
        return "string"
    unique = len({str(v) for v in s.values})
    return "category" if unique / len(s.values) <= config.categorical_ratio else "string"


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
            spec = _scalar_type(s, config)
        columns[name] = {"list": spec} if _is_list(s) else spec
    return columns
