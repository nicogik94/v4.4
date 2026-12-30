"""Bounded parsers for operator-uploaded files.

These helpers keep raw binaries out of ProjectState. They extract a bounded,
safe representation that the upload layer can turn into knowledge items or
structured imports.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import csv
import io
from pathlib import Path

from config import UPLOAD_LAYER


SUPPORTED_EXTENSIONS = {".pdf", ".docx", ".txt", ".md", ".csv", ".xlsx"}
GENERIC_MEDIA_TYPES = {"", "application/octet-stream", "binary/octet-stream"}
ALLOWED_MEDIA_TYPES = {
    ".pdf": {"application/pdf"},
    ".docx": {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/msword",
    },
    ".txt": {"text/plain"},
    ".md": {"text/markdown", "text/plain"},
    ".csv": {"text/csv", "application/csv", "application/vnd.ms-excel"},
    ".xlsx": {"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
}


@dataclass
class ParsedChunk:
    title: str
    text: str
    source_ref: str


@dataclass
class ParsedTable:
    headers: list[str] = field(default_factory=list)
    rows: list[dict[str, str]] = field(default_factory=list)
    csv_text: str = ""
    sheet_name: str = ""
    sheet_count: int = 0


@dataclass
class ParsedUpload:
    parser_kind: str
    media_type: str
    file_kind: str
    chunks: list[ParsedChunk] = field(default_factory=list)
    table: ParsedTable | None = None
    page_count: int = 0
    row_count: int = 0
    sheet_count: int = 0
    sheet_name: str = ""
    read_issues: dict[str, list[int | str]] = field(default_factory=dict)


class UploadParseError(ValueError):
    """Raised when an uploaded file cannot be safely parsed."""

    def __init__(self, message, *, issues=None):
        self.read_issues = issues or {}
        super().__init__(message)


def validate_upload_type(filename: str, media_type: str) -> tuple[str, str]:
    extension = Path(filename or "").suffix.lower().strip()
    if extension not in SUPPORTED_EXTENSIONS:
        raise UploadParseError("Unsupported file type. Supported: PDF, DOCX, TXT, MD, CSV, XLSX.")
    normalized_media_type = (media_type or "").strip().lower()
    allowed_media_types = ALLOWED_MEDIA_TYPES.get(extension, set())
    if normalized_media_type and normalized_media_type not in GENERIC_MEDIA_TYPES and normalized_media_type not in allowed_media_types:
        raise UploadParseError(
            f"Unsupported media type for {extension or 'file'}: {normalized_media_type}"
        )
    if not normalized_media_type:
        normalized_media_type = next(iter(allowed_media_types or {"application/octet-stream"}))
    return extension, normalized_media_type


def parse_upload_bytes(
    filename: str,
    media_type: str,
    content: bytes,
    *,
    sheet_name: str = "",
    check_coverage: bool = False,
) -> ParsedUpload:
    extension, normalized_media_type = validate_upload_type(filename, media_type)
    if len(content) > UPLOAD_LAYER.max_file_bytes:
        raise UploadParseError(
            f"File exceeds the {UPLOAD_LAYER.max_file_bytes:,}-byte upload limit."
        )
    if extension == ".pdf":
        return _parse_pdf(filename, normalized_media_type, content, check_coverage=check_coverage)
    if extension == ".docx":
        return _parse_docx(filename, normalized_media_type, content, check_coverage=check_coverage)
    if check_coverage and extension in {".csv", ".txt", ".md"}:
        try:
            decoded = content.decode("utf-8-sig")
            if "\x00" in decoded:
                raise UploadParseError("Expected UTF-8 text without null bytes.")
        except UnicodeDecodeError as exc:
            raise UploadParseError("Expected UTF-8 text.") from exc
    if extension in {".txt", ".md"}:
        return _parse_text(filename, normalized_media_type, content, parser_kind=extension.lstrip("."))
    if extension == ".csv":
        return _parse_csv(filename, normalized_media_type, content)
    if extension == ".xlsx":
        return _parse_xlsx(
            filename, normalized_media_type, content, sheet_name=sheet_name, check_coverage=check_coverage,
        )
    raise UploadParseError(f"Unsupported extension: {extension}")


def _parse_pdf(
    filename: str, media_type: str, content: bytes, *, check_coverage: bool = False,
) -> ParsedUpload:
    try:
        from pypdf import PdfReader
    except Exception as exc:  # pragma: no cover - import availability validated in container
        raise UploadParseError("PDF parsing is unavailable because pypdf is not installed.") from exc

    try:
        reader = PdfReader(io.BytesIO(content))
        page_texts: list[str] = []
        issues: dict[str, list[int | str]] = {}
        for index, page in enumerate(reader.pages, 1):
            try:
                text = (page.extract_text() or "").strip()
            except Exception:
                if not check_coverage:
                    raise
                text = ""
            if check_coverage:
                if not text:
                    issues.setdefault("missing_pages", []).append(index)
                else:
                    try:
                        # Inspect image references without decoding image pixels.
                        if page.images.keys():
                            issues.setdefault("image_pages", []).append(index)
                    except Exception:
                        issues.setdefault("unchecked_images", []).append(index)
            if text:
                page_texts.append(text)
    except Exception as exc:
        raise UploadParseError(f"Malformed or unreadable PDF: {exc}") from exc

    if not page_texts and issues:
        raise UploadParseError("No readable PDF pages.", issues=issues)
    combined = "\n\n".join(page_texts).strip()
    chunks = _chunk_document_text(filename, combined)
    return ParsedUpload(
        parser_kind="pdf",
        media_type=media_type,
        file_kind="document",
        chunks=chunks,
        page_count=len(reader.pages),
        read_issues=issues,
    )


def _parse_docx(
    filename: str, media_type: str, content: bytes, *, check_coverage: bool = False,
) -> ParsedUpload:
    try:
        from docx import Document
    except Exception as exc:  # pragma: no cover - dependency exists in runtime image
        raise UploadParseError("DOCX parsing is unavailable because python-docx is not installed.") from exc

    try:
        document = Document(io.BytesIO(content))
        combined = "\n\n".join(_docx_block_text(document.element.body, document)).strip()
    except Exception as exc:
        raise UploadParseError(f"Malformed or unreadable DOCX: {exc}") from exc

    issues = {}
    if check_coverage:
        from docx.oxml.ns import qn

        tags = {element.tag for element in document.element.body.iter()}
        parts = {str(part.partname).split("/")[-1] for part in document.part.package.parts}
        omitted = []
        for label, names in (
            ("images", ("drawing", "pict", "object")),
            ("text_boxes", ("txbxContent",)),
            ("notes", ("footnoteReference", "endnoteReference", "commentReference")),
            ("changes", ("ins", "del", "moveTo", "moveFrom")),
            ("controls", ("sdt", "altChunk")),
        ):
            if any(qn("w:" + name) in tags for name in names):
                omitted.append(label)
        if any(name.startswith(("header", "footer")) for name in parts):
            omitted.append("margins")
        if omitted:
            issues["outside_body"] = omitted
        if not combined or not combined.replace("[Table]", "").replace("[/Table]", "").strip(" |\n"):
            raise UploadParseError("No readable Word text.", issues=issues)
    chunks = _chunk_document_text(filename, combined)
    return ParsedUpload(
        read_issues=issues,
        parser_kind="docx",
        media_type=media_type,
        file_kind="document",
        chunks=chunks,
    )


def _docx_block_text(element, parent) -> list[str]:
    """Read paragraphs and tables, including nested tables, in document order."""
    from docx.oxml.ns import qn
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    blocks: list[str] = []
    for child in element:
        if child.tag == qn("w:p"):
            text = Paragraph(child, parent).text.strip()
            if text:
                blocks.append(text)
        elif child.tag == qn("w:tbl"):
            table = Table(child, parent)
            rows: list[str] = []
            for row in table.rows:
                cells: list[str] = []
                seen = set()
                for cell in row.cells:
                    # A horizontally merged cell is exposed once per grid column.
                    if cell._tc in seen:
                        continue
                    seen.add(cell._tc)
                    cells.append(" / ".join(_docx_block_text(cell._tc, cell)))
                rows.append(" | ".join(cells))
            if rows:
                blocks.append("[Table]\n" + "\n".join(rows) + "\n[/Table]")
    return blocks


def _parse_text(filename: str, media_type: str, content: bytes, *, parser_kind: str) -> ParsedUpload:
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        text = content.decode("utf-8", errors="replace")
    chunks = _chunk_document_text(filename, text)
    return ParsedUpload(
        parser_kind=parser_kind,
        media_type=media_type,
        file_kind="document",
        chunks=chunks,
    )


def _parse_csv(filename: str, media_type: str, content: bytes) -> ParsedUpload:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("utf-8", errors="replace")
    table = _parse_csv_text(text, sheet_name="")
    return ParsedUpload(
        parser_kind="csv",
        media_type=media_type,
        file_kind="table",
        table=table,
        row_count=len(table.rows),
    )


def _parse_xlsx(
    filename: str, media_type: str, content: bytes, *, sheet_name: str = "", check_coverage: bool = False,
) -> ParsedUpload:
    try:
        from openpyxl import load_workbook
    except Exception as exc:  # pragma: no cover - import availability validated in container
        raise UploadParseError("XLSX parsing is unavailable because openpyxl is not installed.") from exc

    try:
        workbook = load_workbook(filename=io.BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:
        raise UploadParseError(f"Malformed or unreadable XLSX: {exc}") from exc

    visible_sheets = [worksheet for worksheet in workbook.worksheets if worksheet.sheet_state == "visible"]
    if not visible_sheets:
        raise UploadParseError("XLSX workbook has no visible sheets.")
    target_sheet = None
    normalized_sheet_name = (sheet_name or "").strip()
    if normalized_sheet_name:
        for worksheet in visible_sheets:
            if worksheet.title == normalized_sheet_name:
                target_sheet = worksheet
                break
        if target_sheet is None:
            raise UploadParseError(f"Sheet not found: {normalized_sheet_name}")
    else:
        target_sheet = visible_sheets[0]

    rows = iter(target_sheet.iter_rows(values_only=True))
    header_row = next(rows, None)
    if header_row is None:
        raise UploadParseError("XLSX sheet is empty.")
    headers = [_clean_header(cell, index) for index, cell in enumerate(header_row)]
    csv_buffer = io.StringIO()
    writer = csv.writer(csv_buffer)
    writer.writerow(headers)
    normalized_rows: list[dict[str, str]] = []
    for raw_row in rows:
        if len(normalized_rows) >= UPLOAD_LAYER.max_table_rows:
            break
        values = [_clean_cell(cell) for cell in raw_row[: len(headers)]]
        row_dict = {headers[index]: values[index] if index < len(values) else "" for index in range(len(headers))}
        if not any(str(value).strip() for value in row_dict.values()):
            continue
        normalized_rows.append(row_dict)
        writer.writerow([row_dict.get(header, "") for header in headers])
    table = ParsedTable(
        headers=headers,
        rows=normalized_rows,
        csv_text=csv_buffer.getvalue(),
        sheet_name=target_sheet.title,
        sheet_count=len(visible_sheets),
    )
    return ParsedUpload(
        read_issues=(
            {"other_sheets": [sheet.title for sheet in visible_sheets if sheet != target_sheet]}
            if check_coverage and len(visible_sheets) > 1 else {}
        ),
        parser_kind="xlsx",
        media_type=media_type,
        file_kind="table",
        table=table,
        row_count=len(table.rows),
        sheet_count=len(visible_sheets),
        sheet_name=target_sheet.title,
    )


def _parse_csv_text(text: str, *, sheet_name: str) -> ParsedTable:
    try:
        reader = csv.DictReader(io.StringIO(text))
    except csv.Error as exc:
        raise UploadParseError(f"Malformed CSV header: {exc}") from exc
    if not reader.fieldnames:
        raise UploadParseError("CSV header row is missing.")

    headers = [_clean_header(value, index) for index, value in enumerate(reader.fieldnames)]
    rows: list[dict[str, str]] = []
    try:
        for row in reader:
            if len(rows) >= UPLOAD_LAYER.max_table_rows:
                break
            normalized = {header: _truncate_cell(row.get(reader.fieldnames[index], "")) for index, header in enumerate(headers)}
            if not any(value.strip() for value in normalized.values()):
                continue
            rows.append(normalized)
    except csv.Error as exc:
        raise UploadParseError(f"Malformed CSV rows: {exc}") from exc
    return ParsedTable(
        headers=headers,
        rows=rows,
        csv_text=text,
        sheet_name=sheet_name,
        sheet_count=1,
    )


def _chunk_document_text(filename: str, text: str) -> list[ParsedChunk]:
    normalized = (text or "").replace("\r\n", "\n").strip()
    if not normalized:
        raise UploadParseError("No readable text could be extracted from the uploaded file.")
    if len(normalized) > UPLOAD_LAYER.max_document_chars:
        raise UploadParseError(
            f"Document has {len(normalized):,} text characters, exceeding "
            f"UPLOAD_MAX_DOCUMENT_CHARS={UPLOAD_LAYER.max_document_chars:,}. "
            "No partial document was accepted. Split the document or increase the limit."
        )
    paragraphs = [paragraph.strip() for paragraph in normalized.split("\n\n") if paragraph.strip()]
    chunks: list[ParsedChunk] = []
    buffer = ""
    limit = UPLOAD_LAYER.document_chunk_chars

    def flush(text: str) -> None:
        if len(chunks) >= UPLOAD_LAYER.max_document_chunks:
            raise UploadParseError(
                f"Document exceeds UPLOAD_MAX_DOCUMENT_CHUNKS={UPLOAD_LAYER.max_document_chunks}. "
                "No partial document was accepted. Split the document or increase the limit."
            )
        chunks.append(_make_chunk(filename, text, len(chunks) + 1))

    for paragraph in paragraphs:
        candidate = f"{buffer}\n\n{paragraph}" if buffer else paragraph
        if len(candidate) <= limit:
            buffer = candidate
            continue
        if buffer:
            flush(buffer)
            buffer = ""
        while len(paragraph) > limit:
            flush(paragraph[:limit])
            paragraph = paragraph[limit:]
        buffer = paragraph
    if buffer:
        flush(buffer)
    return chunks


def _make_chunk(filename: str, text: str, chunk_index: int) -> ParsedChunk:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    first_line = lines[0] if lines else Path(filename).stem
    title = f"{Path(filename).name} — {first_line[:80]}"
    return ParsedChunk(
        title=title,
        text=text[: UPLOAD_LAYER.document_chunk_chars],
        source_ref=f"{Path(filename).name}#chunk={chunk_index}",
    )


def _clean_header(value: object, index: int) -> str:
    candidate = str(value or "").strip()
    return candidate[:80] if candidate else f"column_{index + 1}"


def _clean_cell(value: object) -> str:
    if value is None:
        return ""
    return _truncate_cell(str(value))


def _truncate_cell(value: str) -> str:
    return str(value or "").strip()[: UPLOAD_LAYER.max_cell_chars]
