"""A list download holds text as text: a spreadsheet opens it without running it."""
import csv
import datetime
import io
from decimal import Decimal

from testit import helpers as th


@th.django_unit_test("CSV: text that a spreadsheet would run gets an apostrophe, everything else is as before")
def test_text_cells(opts):
    from mojo.serializers.formats.csv import CsvFormatter
    cell = CsvFormatter()._format_csv_value
    for value in ("=1+1", "+1+1", "-1+1", "@SUM(A1)", "\t=1", "\r=1", "\n=1", " =1", "-A1", "-(1)*2",
                  "=HYPERLINK(\"https://example.com\")"):
        assert cell(value) == f"'{value}", f"{value!r} must be text in a spreadsheet, got {cell(value)!r}"
    assert cell(["=1+1", "b"]) == "'=1+1; b", f"a list is one text: {cell(['=1+1', 'b'])!r}"
    assert cell([-122.4, 37.8]) == "-122.4; 37.8", f"a list of numbers has no formula: {cell([-122.4, 37.8])!r}"
    for value in ("", "Acme Ltd", "a=b", "a-b", "'quoted", "+15551234567", "+1 (555) 123-4567", "+49 30 123456",
                  "-5", "-5.00", "-1,234.50", "-$5.00", "-12.5%", "-"):
        assert cell(value) == value, f"{value!r} must stay as it is, got {cell(value)!r}"
    for value, expected in ((-5, "-5"), (-5.5, "-5.5"), (Decimal("-5.50"), "-5.5"), (None, ""), (True, "True"),
                            (datetime.date(2026, 1, 2), "2026-01-02")):
        assert cell(value) == expected, f"{value!r} must stay {expected!r}, got {cell(value)!r}"


@th.django_unit_test("CSV: every kind of download holds text as text")
def test_every_output(opts):
    from mojo.serializers.formats.csv import CsvFormatter
    rows = [{"name": "=1+1", "meta": {"note": "@x"}, "phone": "+15551234567"}]
    fields = ["name", "meta.note", ("phone", "Phone")]
    response = CsvFormatter().serialize_data(rows, fields=fields)
    got = list(csv.reader(io.StringIO(response.content.decode())))
    assert got[1:] == [["'=1+1", "'@x", "+15551234567"]], f"the plain download: {got}"
