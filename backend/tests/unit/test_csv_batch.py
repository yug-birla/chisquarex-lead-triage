"""M10: CSV parsing and validation rules (plan §5.2). Pure, no database."""

import pytest

from app.domain.csv_batch import (
    MAX_DATA_ROWS,
    MAX_FILE_BYTES,
    CsvFileError,
    parse_batch_csv,
    sanitize_filename,
)

HEADER = "source,raw_text,external_id\n"


def file_error(data: bytes) -> CsvFileError:
    with pytest.raises(CsvFileError) as info:
        parse_batch_csv(data)
    return info.value


def test_ps_three_row_csv_is_fully_valid():
    data = (
        b"source,raw_text\n"
        b"email,\"Hi, I'm Priya from Northstar Robotics (priya@northstarrobotics.ai). "
        b'We want an AI agent for support triage. Budget ~$15k."\n'
        b"form,BUY CHEAP FOLLOWERS NOW CLICK HERE!!!\n"
        b'dm,"hey, our billing page is broken and we cannot invoice customers. pls help"\n'
    )
    parsed = parse_batch_csv(data)
    assert [r.row_number for r in parsed.rows] == [1, 2, 3]
    assert all(r.valid for r in parsed.rows)
    assert [r.request.source for r in parsed.rows] == ["email", "form", "dm"]
    assert parsed.rows[0].request.external_id is None


def test_utf8_bom_and_case_insensitive_trimmed_headers():
    data = "\ufeff Source ,RAW_TEXT , External_ID\nemail,héllo wörld,X-1\n".encode()
    parsed = parse_batch_csv(data)
    assert parsed.headers == ["source", "raw_text", "external_id"]
    assert parsed.rows[0].request.raw_text == "héllo wörld"
    assert parsed.rows[0].request.external_id == "X-1"


def test_quoted_multiline_value_keeps_newlines_and_line_numbers():
    data = (HEADER + 'email,"line one\nline two, with comma\n""quoted""",A\nform,next,B\n').encode()
    parsed = parse_batch_csv(data)
    assert parsed.rows[0].request.raw_text == 'line one\nline two, with comma\n"quoted"'
    assert [r.line_number for r in parsed.rows] == [2, 5]


def test_crlf_line_endings():
    parsed = parse_batch_csv(b"source,raw_text\r\nemail,a\r\nform,b\r\n")
    assert [r.request.raw_text for r in parsed.rows] == ["a", "b"]


def test_blank_lines_are_skipped_and_not_counted():
    parsed = parse_batch_csv((HEADER + "\nemail,a,\n\n   \n,,\nform,b,\n\n").encode())
    assert [r.row_number for r in parsed.rows] == [1, 2]
    assert len(parsed.rows) == 2


def test_extra_columns_are_ignored_and_recorded():
    parsed = parse_batch_csv(b"source,notes,raw_text,owner\nemail,ignore me,hello,bob\n")
    assert parsed.extra_columns == ["notes", "owner"]
    assert parsed.rows[0].request.raw_text == "hello"
    assert "notes" not in parsed.rows[0].raw_record


@pytest.mark.parametrize(
    ("data", "missing"),
    [
        (b"source,text\nemail,a\n", ["raw_text"]),
        (b"raw_text\nhello\n", ["source"]),
        (b"foo,bar\n1,2\n", ["source", "raw_text"]),
    ],
)
def test_missing_required_headers(data, missing):
    err = file_error(data)
    assert err.code == "CSV_MISSING_HEADERS"
    assert err.details["missing"] == missing


def test_duplicate_headers_after_normalization():
    err = file_error(b"source,raw_text,Source \nemail,a,b\n")
    assert err.code == "CSV_DUPLICATE_HEADERS"
    assert err.details["duplicates"] == ["source"]


@pytest.mark.parametrize(
    "data", [b"", b"   \n\n", b"\xef\xbb\xbf", b"source,raw_text\n", b"source,raw_text\n\n,\n"]
)
def test_empty_file_or_header_only(data):
    assert file_error(data).code == "CSV_EMPTY"


def test_oversized_file_is_413():
    data = HEADER.encode() + b"email," + b"a" * MAX_FILE_BYTES + b",\n"
    err = file_error(data)
    assert (err.code, err.http_status) == ("PAYLOAD_TOO_LARGE", 413)


def test_more_than_200_rows_is_rejected_whole():
    ok = parse_batch_csv((HEADER + "email,row,\n" * MAX_DATA_ROWS).encode())
    assert len(ok.rows) == MAX_DATA_ROWS
    err = file_error((HEADER + "email,row,\n" * (MAX_DATA_ROWS + 1)).encode())
    assert err.code == "CSV_TOO_MANY_ROWS"
    assert err.details == {"rows": 201, "limit": 200}


def test_encoding_errors():
    assert file_error("source,raw_text\nemail,café\n".encode("latin-1")).code == (
        "CSV_ENCODING_UNSUPPORTED"
    )
    assert file_error("source,raw_text\nemail,a\n".encode("utf-16")).code == (
        "CSV_ENCODING_UNSUPPORTED"
    )
    assert file_error(b"source,raw_text\nemail,a\x00b\n").code == "INVALID_CSV_FILE"


def test_row_errors_are_isolated():
    data = (
        HEADER
        + "email,good one,\n"
        + "fax,bad source,\n"
        + "email,   ,\n"
        + "email,too long "
        + "x" * 10_001
        + ",\n"
        + "email,bad id,"
        + "i" * 129
        + "\n"
        + "email,control id,a\tb\n"
        + "email,too,many,columns\n"
        + "email,too few\n"
        + 'email,"bad"quote,x\n'
        + "SMS,also bad source,\n"
        + "Transcript,mixed case source ok,T-1\n"
    ).encode()
    parsed = parse_batch_csv(data)
    codes = [r.error_code for r in parsed.rows]
    assert codes == [
        None, "INVALID_SOURCE", "INVALID_RAW_TEXT", "RAW_TEXT_TOO_LONG", "INVALID_EXTERNAL_ID",
        "INVALID_EXTERNAL_ID", "MALFORMED_ROW", "MALFORMED_ROW", "MALFORMED_ROW",
        "INVALID_SOURCE", None,
    ]  # fmt: skip
    assert parsed.rows[-1].request.source == "transcript"
    assert all(r.error_message for r in parsed.invalid_rows)
    assert len(parsed.valid_rows) == 2


def test_raw_text_at_exact_limit_is_valid():
    parsed = parse_batch_csv((HEADER + "email," + "y" * 10_000 + ",\n").encode())
    assert parsed.rows[0].valid


def test_formula_like_text_is_stored_verbatim():
    parsed = parse_batch_csv(b'source,raw_text\nemail,"=HYPERLINK(""http://x"",""y"")"\n')
    assert parsed.rows[0].request.raw_text == '=HYPERLINK("http://x","y")'


def test_unterminated_quote_isolated_to_last_row():
    parsed = parse_batch_csv(b'source,raw_text\nemail,fine\nemail,"never closed\nmore\n')
    assert parsed.rows[0].valid
    assert parsed.rows[1].error_code == "MALFORMED_ROW"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("leads.csv", "leads.csv"),
        ("C:\\Users\\x\\leads.csv", "leads.csv"),
        ("../../etc/passwd", "passwd"),
        ("bad\x00\nname.csv", "badname.csv"),
        ("", None),
        ("a" * 300 + ".csv", "a" * 255),
    ],
)
def test_sanitize_filename(name, expected):
    assert sanitize_filename(name) == expected
