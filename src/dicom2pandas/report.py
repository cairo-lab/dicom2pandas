# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Warnings about sensitive content. Only names and counts, never values."""

from collections import Counter
from typing import NamedTuple

from .read import BINARY_VRS

SENSITIVE_KEYWORDS = {
    "AccessionNumber",
    "AdditionalPatientHistory",
    "AdmittingDiagnosesDescription",
    "CurrentPatientLocation",
    "DeviceSerialNumber",
    "EthnicGroup",
    "InstitutionAddress",
    "InstitutionName",
    "InstitutionalDepartmentName",
    "IssuerOfPatientID",
    "MedicalAlerts",
    "Occupation",
    "OtherPatientIDs",
    "PatientAddress",
    "PatientAge",
    "PatientBirthDate",
    "PatientBirthTime",
    "PatientID",
    "PatientState",
    "PatientTelephoneNumbers",
    "ReasonForRequestedProcedure",
    "ReasonForStudy",
    "RequestingService",
    "StationName",
    "StudyID",
}
SENSITIVE_VRS = {"PN", "LT", "ST", "UT"}
# VRs of one kind can be mixed without changing what the data is.
VR_KINDS = {
    "number": {"US", "SS", "UL", "SL", "IS", "DS", "FL", "FD", "SV", "UV"},
    "text": {"AE", "AS", "CS", "LO", "SH", "UI", "UR", "UC", "PN", "LT", "ST", "UT"},
    "binary": BINARY_VRS - {"UN"},
}


class MixedVR(NamedTuple):
    column: str  # dotted path inside sequences
    vrs: list  # (VR, occurrences), most common first
    stored_as: str
    changes_kind: bool


def _type_name(spec) -> str:
    if isinstance(spec, str):
        return spec
    if "list" in spec:
        return f"list<{_type_name(spec['list'])}>"
    return "struct"


def _kind(vr: str) -> str:
    return next((kind for kind, vrs in VR_KINDS.items() if vr in vrs), vr)


def mixed_vrs(stats: dict, columns: dict, prefix: str = "") -> list[MixedVR]:
    """Columns found with more than one VR. Call after ``infer.finish``."""
    found = []
    for name, s in stats.items():
        spec = columns.get(name)
        if s.sequence:
            try:
                children = spec["list"]["struct"]
            except (KeyError, TypeError):  # a pinned schema may differ
                children = {}
            found += mixed_vrs(s.children, children, f"{prefix}{name}.")
        if len(s.seen) < 2:
            continue
        stored = "" if spec is None else _type_name(spec)
        known = s.seen.keys() - {"UN"}
        # A bulk column holds length and hash whatever the VR was. UN that is
        # still there after finish() could not be read as the other VR.
        changes = "bulk" not in stored and (
            len({_kind(vr) for vr in known}) > 1 or ("UN" in s.vrs and bool(known))
        )
        found.append(MixedVR(prefix + name, s.seen.most_common(), stored, changes))
    return found


def _sensitive(record: dict, prefix: str, found: set) -> None:
    for name, f in record.items():
        if f.vr == "SQ":
            for item in f.value:
                _sensitive(item, f"{prefix}{name}.", found)
        elif f.value and (
            f.keyword in SENSITIVE_KEYWORDS
            or f.vr in SENSITIVE_VRS
            or f.keyword.endswith("Comments")
        ):
            found.add(prefix + name)


class Report:
    """Collects warnings one record at a time."""

    def __init__(self):
        self.fields, self.uids = Counter(), Counter()
        self.burned = 0

    def add(self, record: dict) -> None:
        found = set()
        _sensitive(record, "", found)
        self.fields.update(found)
        if (f := record.get("SOPInstanceUID")) and f.value:
            self.uids[f.value[0]] += 1
        if (f := record.get("BurnedInAnnotation")) and f.value == ["YES"]:
            self.burned += 1

    def messages(self) -> list[str]:
        messages = [
            f"possible PHI in {name} ({count} files); add to `deny` to drop it"
            for name, count in sorted(self.fields.items())
        ]
        if self.burned:
            messages.append(
                f"{self.burned} files have BurnedInAnnotation=YES (text in the pixels)"
            )
        shared = [count for count in self.uids.values() if count > 1]
        if shared:
            messages.append(
                f"duplicate SOPInstanceUID: {sum(shared)} files share {len(shared)} "
                "UIDs; all rows are kept"
            )
        return messages
