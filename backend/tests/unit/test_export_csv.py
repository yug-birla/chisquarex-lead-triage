import pytest

from app.api.leads import csv_safe


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("=SUM(A1:A2)", "'=SUM(A1:A2)"),
        ("+1 555", "'+1 555"),
        ("-2+3", "'-2+3"),
        ("@cmd", "'@cmd"),
        ("\tTabbed", "'\tTabbed"),
        ("\rcarriage", "'\rcarriage"),
        ("Acme Logistics", "Acme Logistics"),
        ("a=b", "a=b"),
        (None, ""),
        (0.92, "0.92"),
        (True, "True"),
    ],
)
def test_csv_safe(value, expected):
    assert csv_safe(value) == expected
