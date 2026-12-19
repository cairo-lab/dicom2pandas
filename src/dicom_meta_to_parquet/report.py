"""Warnings about sensitive content. Only names and counts, never values."""

from collections import Counter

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
