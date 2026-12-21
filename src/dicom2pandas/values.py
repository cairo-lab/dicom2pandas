# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Parsing and range checks for single DICOM values."""

import datetime as dt
import math
import re
import struct
from decimal import Decimal, InvalidOperation

INT_RANGES = {
    f"{prefix}int{bits}": (
        (0, 2**bits - 1) if prefix else (-(2 ** (bits - 1)), 2 ** (bits - 1) - 1)
    )
    for prefix in ("", "u")
    for bits in (8, 16, 32, 64)
}


def to_number(value) -> int | Decimal | float | None:
    """Exact numeric value of an int, float or numeric string, else None."""
    if isinstance(value, (int, float)):
        return value
    if not isinstance(value, str):
        return None
    try:
        number = Decimal(value.strip())
    except InvalidOperation:
        return None
    return number if number.is_finite() else float(number)


TRUE_WORDS = {"YES", "Y", "TRUE", "T", "1"}
FALSE_WORDS = {"NO", "N", "FALSE", "F", "0"}


def parse_bool(value) -> bool | None:
    """True or False for YES/NO, Y/N, TRUE/FALSE, T/F and 1/0 in any case, else None."""
    if isinstance(value, (bytes, bytearray)):
        return None
    word = str(value).strip().upper()
    if word in TRUE_WORDS or (isinstance(value, (int, float)) and value == 1):
        return True
    if word in FALSE_WORDS or (isinstance(value, (int, float)) and value == 0):
        return False
    return None


def to_int(value) -> int | None:
    number = to_number(value)
    if number is None:
        return None
    if isinstance(number, float) and not math.isfinite(number):
        return None
    return int(number) if number == int(number) else None


def fits_float32(value) -> bool:
    """True if float32 reproduces the value at the precision it was written."""
    number = to_number(value)
    if number is None:
        return False
    try:
        single = struct.unpack("f", struct.pack("f", float(number)))[0]
    except OverflowError:
        return False
    if isinstance(value, str) and isinstance(number, Decimal):
        digits = max(len(number.normalize().as_tuple().digits), 1)
        return Decimal(f"{single:.{digits}g}") == number
    return single == number or math.isnan(single)


def parse_date(text: str) -> dt.date | None:
    match = re.fullmatch(r"(\d{4})\.?(\d\d)\.?(\d\d)", text.strip())
    if not match:
        return None
    try:
        return dt.date(*map(int, match.groups()))
    except ValueError:
        return None


def parse_time(text: str) -> dt.time | None:
    match = re.fullmatch(r"(\d\d)(?::?(\d\d)(?::?(\d\d)(?:\.(\d{1,6}))?)?)?", text.strip())
    if not match:
        return None
    hour, minute, second, fraction = match.groups()
    try:
        return dt.time(
            int(hour),
            int(minute or 0),
            int(second or 0),
            int((fraction or "").ljust(6, "0")),
        )
    except ValueError:
        return None


def parse_datetime(text: str) -> dt.datetime | None:
    """A full date with optional time and UTC offset. Offsets convert to UTC."""
    match = re.fullmatch(r"(\d{8})([\d.]*)([+-]\d{4})?", text.strip())
    if not match:
        return None
    date_text, time_text, offset = match.groups()
    date = parse_date(date_text)
    time = parse_time(time_text) if time_text else dt.time()
    if date is None or time is None:
        return None
    result = dt.datetime.combine(date, time)
    if offset:
        delta = dt.timedelta(hours=int(offset[1:3]), minutes=int(offset[3:]))
        try:
            result -= delta if offset[0] == "+" else -delta
        except OverflowError:
            return None
    return result
