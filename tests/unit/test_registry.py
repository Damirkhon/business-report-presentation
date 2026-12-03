import pytest

from reports import REPORTS, get_report


def test_registry_keys_match_report_keys() -> None:
    assert REPORTS, "at least one report type must be registered"
    for key, report_type in REPORTS.items():
        assert report_type.key == key


def test_unknown_report_type_lists_available() -> None:
    with pytest.raises(ValueError, match=r"Unknown report type 'nope'\. Available: mbr, ops"):
        get_report("nope")
