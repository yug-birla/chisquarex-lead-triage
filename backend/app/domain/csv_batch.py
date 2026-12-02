"""Parsing and validation of an uploaded lead CSV (plan §5.2).

Pure functions, no I/O. There are two kinds of failure:

* **File errors** (:class:`CsvFileError`) reject the whole upload before any job exists:
  bad encoding, missing or duplicate headers, an empty file, too many rows, oversized input.
* **Row errors** are recorded on that row only (:class:`ParsedRow` with ``error_code``); the
  other rows of the batch are unaffected.

Each row is validated with the same ``validate_intake`` the single-lead API uses, so a CSV row
and an API request are accepted or rejected by exactly the same rules.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from typing import Any

from app.domain.intake import (
    EXTERNAL_ID_MAX_CHARS,
    RAW_TEXT_MAX_CHARS,
    IntakeRequest,
    IntakeValidationError,
    validate_intake,
)

MAX_FILE_BYTES = 1024 * 1024
MAX_DATA_ROWS = 200
REQUIRED_HEADERS = ("source", "raw_text")
OPTIONAL_HEADERS = ("external_id",)
KNOWN_HEADERS = REQUIRED_HEADERS + OPTIONAL_HEADERS
MAX_FILENAME_CHARS = 255

_UTF16_32_BOMS = (b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff")
_UNSAFE_FILENAME = re.compile(r"[\x00-\x1f\x7f]")


class CsvFileError(Exception):
    """The upload as a whole is unusable."""

    def __init__(self, code: str, message: str, http_status: int = 400, details: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.details = details


@dataclass(frozen=True)
class ParsedRow:
    row_number: int  # 1-based among non-blank data rows
    line_number: int  # physical line where the record starts (header is line 1 or later)
    raw_record: dict[str, str | None]  # source, raw_text, external_id exactly as received
    request: IntakeRequest | None = None
    error_code: str | None = None
    error_message: str | None = None

    @property
    def valid(self) -> bool:
        return self.request is not None


@dataclass(frozen=True)
class ParsedCsv:
    headers: list[str]
    extra_columns: list[str]
    rows: list[ParsedRow] = field(default_factory=list)

    @property
    def valid_rows(self) -> list[ParsedRow]:
        return [r for r in self.rows if r.valid]

    @property
    def invalid_rows(self) -> list[ParsedRow]:
        return [r for r in self.rows if not r.valid]


def sanitize_filename(name: str | None) -> str | None:
    """Keep only the base name, drop control characters, cap the length."""
    if not name:
        return None
    base = re.split(r"[\\/]", name)[-1]
    base = _UNSAFE_FILENAME.sub("", base).strip()
    return base[:MAX_FILENAME_CHARS] or None


def decode_csv(data: bytes) -> str:
    if any(data.startswith(bom) for bom in _UTF16_32_BOMS):
        raise CsvFileError(
            "CSV_ENCODING_UNSUPPORTED", "The file must be UTF-8 encoded (UTF-16 was detected)."
        )
    if b"\x00" in data:
        raise CsvFileError("INVALID_CSV_FILE", "The file contains NUL bytes; it is not a text CSV.")
    try:
        return data.decode("utf-8-sig")  # strips a UTF-8 BOM if present
    except UnicodeDecodeError as exc:
        raise CsvFileError(
            "CSV_ENCODING_UNSUPPORTED",
            f"The file is not valid UTF-8 (first invalid byte at offset {exc.start}).",
        ) from exc


def _is_blank(record: list[str]) -> bool:
    return all(not cell.strip() for cell in record)


def _normalize_header(name: str) -> str:
    return name.replace("﻿", "").strip().lower()


def parse_batch_csv(data: bytes) -> ParsedCsv:
    if len(data) > MAX_FILE_BYTES:
        raise CsvFileError(
            "PAYLOAD_TOO_LARGE", f"The file is larger than {MAX_FILE_BYTES // 1024} KiB.", 413
        )
    text = decode_csv(data)
    if not text.strip():
        raise CsvFileError("CSV_EMPTY", "The file is empty.")

    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    records: list[tuple[int, list[str] | None, str | None]] = []  # (start line, cells, error)
    previous_end = 0
    while True:
        start = previous_end + 1
        try:
            record = next(reader)
        except StopIteration:
            break
        except csv.Error as exc:
            records.append((start, None, str(exc)))
            if reader.line_num == previous_end:  # no progress: stop rather than loop
                break
            previous_end = reader.line_num
            continue
        previous_end = reader.line_num
        if not _is_blank(record):
            records.append((start, record, None))

    if not records:
        raise CsvFileError("CSV_EMPTY", "The file is empty.")
    _, header_cells, header_error = records[0]
    if header_cells is None:
        raise CsvFileError(
            "INVALID_CSV_FILE", f"The header row could not be parsed: {header_error}."
        )

    headers = [_normalize_header(h) for h in header_cells]
    named = [h for h in headers if h]
    duplicates = sorted({h for h in named if named.count(h) > 1})
    if duplicates:
        raise CsvFileError(
            "CSV_DUPLICATE_HEADERS",
            f"Duplicate column headers: {', '.join(duplicates)}.",
            details={"duplicates": duplicates},
        )
    missing = [h for h in REQUIRED_HEADERS if h not in headers]
    if missing:
        raise CsvFileError(
            "CSV_MISSING_HEADERS",
            f"Missing required column(s): {', '.join(missing)}. "
            f"Required: {', '.join(REQUIRED_HEADERS)}; optional: {', '.join(OPTIONAL_HEADERS)}.",
            details={"missing": missing, "found": named},
        )
    data_records = records[1:]
    if not data_records:
        raise CsvFileError("CSV_EMPTY", "The file has a header row but no data rows.")
    if len(data_records) > MAX_DATA_ROWS:
        raise CsvFileError(
            "CSV_TOO_MANY_ROWS",
            f"The file has {len(data_records)} data rows; the limit is {MAX_DATA_ROWS}.",
            details={"rows": len(data_records), "limit": MAX_DATA_ROWS},
        )

    index = {h: i for i, h in enumerate(headers) if h in KNOWN_HEADERS}
    extra = [h for h in headers if h not in KNOWN_HEADERS]
    rows = [
        _parse_row(n, line, cells, error, headers, index)
        for n, (line, cells, error) in enumerate(data_records, start=1)
    ]
    return ParsedCsv(headers=headers, extra_columns=extra, rows=rows)


def _parse_row(
    row_number: int,
    line: int,
    cells: list[str] | None,
    parse_error: str | None,
    headers: list[str],
    index: dict[str, int],
) -> ParsedRow:
    if cells is None:
        return ParsedRow(row_number, line, {}, None, "MALFORMED_ROW",
                         f"The row could not be parsed as CSV: {parse_error}.")  # fmt: skip
    record = {name: (cells[i] if i < len(cells) else None) for name, i in index.items()}
    record.setdefault("external_id", None)
    if len(cells) != len(headers):
        return ParsedRow(
            row_number, line, record, None, "MALFORMED_ROW",
            f"The row has {len(cells)} column(s); the header has {len(headers)}.",
        )  # fmt: skip
    try:
        request = request_from_record(record)
    except IntakeValidationError as exc:
        return ParsedRow(row_number, line, record, None, exc.code, _row_message(exc.code, exc))
    return ParsedRow(row_number, line, record, request)


def request_from_record(record: dict[str, Any]) -> IntakeRequest:
    """Validate a stored ``raw_record`` exactly as the single-lead API validates a body.
    A blank ``external_id`` cell means "no external_id"."""
    payload: dict[str, Any] = {"source": record.get("source"), "raw_text": record.get("raw_text")}
    external_id = record.get("external_id")
    if isinstance(external_id, str) and external_id.strip():
        payload["external_id"] = external_id
    return validate_intake(payload)


def _row_message(code: str, exc: IntakeValidationError) -> str:
    return {
        "INVALID_RAW_TEXT": "raw_text is empty.",
        "RAW_TEXT_TOO_LONG": f"raw_text is longer than {RAW_TEXT_MAX_CHARS:,} characters.",
        "INVALID_EXTERNAL_ID": (
            f"external_id must be printable and at most {EXTERNAL_ID_MAX_CHARS} characters."
        ),
    }.get(code, exc.message)
