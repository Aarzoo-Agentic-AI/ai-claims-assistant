"""PDF text extraction that keeps the structure needed for section chunking.

Headings are recognised by font (bold, larger size) rather than by regex
alone, so numbered list items ("1.", "2.") are never mistaken for sections.
Page headers/footers (small font) and bullet glyphs are dropped.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf

# Font sizes used by the policy PDFs (points). Tuned for this document set;
# a production pipeline would use a layout model instead (see README).
_TITLE_MIN = 17.0
_SECTION_MIN = 13.5
_SUBSECTION_MIN = 11.4
_FURNITURE_MAX = 9.0  # running header/footer, page numbers
_HEADER_TABLE_SIZE = (9.3, 9.7)  # "Document ID / Plan ID ..." table on page 1

_HEADING_RE = re.compile(r"^(\d+(?:\.\d+)?)\.?\s+(\S.*)$")
_BULLET_ONLY = re.compile(r"^(?:[•●▪–\-*]|\d+\.)$")
_HEADER_LABELS = {
    "Document ID", "Document type", "Plan ID", "Plan IDs", "Plan", "Metal tier",
    "Product type", "Effective date", "End date", "Version", "Title", "Last reviewed",
}


@dataclass
class Line:
    page: int
    text: str
    kind: str  # "section" | "subsection" | "body" | "table"
    number: str | None = None
    title: str | None = None


@dataclass
class ExtractedDoc:
    source_file: str
    source_sha256: str
    page_count: int
    title: str
    header: dict[str, str] = field(default_factory=dict)
    lines: list[Line] = field(default_factory=list)

    def full_text(self) -> str:
        return "\n".join([self.title, *(f"{k}: {v}" for k, v in self.header.items()), *(l.text for l in self.lines)])


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(65536), b""):
            h.update(block)
    return h.hexdigest()


def _clean(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    return re.sub(r"\s+", " ", text).strip()


def extract_pdf(path: str | Path) -> ExtractedDoc:
    path = Path(path)
    doc = pymupdf.open(path)
    title_parts: list[str] = []
    header: dict[str, str] = {}
    lines: list[Line] = []
    pending_label: str | None = None

    for page_index, page in enumerate(doc, start=1):
        tables = [(pymupdf.Rect(t.bbox), _table_markdown(_table_rows(page, t))) for t in page.find_tables().tables]
        emitted: set[int] = set()
        for block in page.get_text("dict")["blocks"]:
            for raw in block.get("lines", []):
                spans = raw["spans"]
                text = _clean("".join(s["text"] for s in spans))
                if not text:
                    continue
                # Lines inside a table are replaced by the table as Markdown,
                # emitted once at the position of its first line.
                box = pymupdf.Rect(raw["bbox"])
                center = pymupdf.Point((box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2)
                table_index = next((i for i, (rect, _) in enumerate(tables) if center in rect), None)
                if table_index is not None:
                    if table_index not in emitted:
                        emitted.add(table_index)
                        lines.append(Line(page_index, tables[table_index][1], "table"))
                    continue
                size = max(s["size"] for s in spans)
                bold = any(s["flags"] & 16 for s in spans)

                if size <= _FURNITURE_MAX or _BULLET_ONLY.match(text):
                    continue
                if size >= _TITLE_MIN:
                    title_parts.append(text)
                    continue
                if page_index == 1 and _HEADER_TABLE_SIZE[0] <= size <= _HEADER_TABLE_SIZE[1]:
                    if text in _HEADER_LABELS and pending_label is None:
                        pending_label = text
                    elif pending_label is not None:
                        header[pending_label] = text
                        pending_label = None
                    continue
                if bold and size >= _SUBSECTION_MIN and (m := _HEADING_RE.match(text)):
                    kind = "section" if size >= _SECTION_MIN else "subsection"
                    lines.append(Line(page_index, text, kind, m.group(1), m.group(2).strip()))
                    continue
                if not lines and not bold and size > 12:  # company banner
                    continue
                lines.append(Line(page_index, text, "body"))

    return ExtractedDoc(
        source_file=path.name,
        source_sha256=sha256_file(path),
        page_count=doc.page_count,
        title=" ".join(title_parts),
        header=header,
        lines=lines,
    )


def _table_rows(page: "pymupdf.Page", table) -> list[list[str]]:
    """Cell text via the normal text extractor (table.extract() mangles the
    'fi' ligature in these PDFs)."""
    return [
        [_clean(page.get_textbox(cell)) if cell else "" for cell in row.cells]
        for row in table.rows
    ]


def _is_continuation(row: list[str], previous: list[str]) -> bool:
    """Text that wrapped inside a cell shows up as an extra row: some cells
    are empty, or a cell starts mid-sentence (lower case) right below a cell
    that stops mid-phrase (not after a code, number, '.', ')' or '%')."""
    if any(c == "" for c in row):
        return True
    return any(
        cell[:1].islower() and above and not re.search(r"[\d.)%]$", above)
        for cell, above in zip(row, previous)
    )


def _table_markdown(rows: list[list[str]]) -> str:
    """Rows -> Markdown table, with wrapped rows merged into the row above."""
    cleaned = [row for row in rows if any(row)]
    if not cleaned:
        return ""
    header, body = cleaned[0], []
    for row in cleaned[1:]:
        if body and _is_continuation(row, body[-1]):
            body[-1] = [f"{a} {b}".strip() for a, b in zip(body[-1], row)]
        else:
            body.append(row)
    out = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    out += ["| " + " | ".join(r) + " |" for r in body]
    return "\n".join(out)


def parse_plan_ids(header: dict[str, str]) -> list[str]:
    raw = header.get("Plan IDs") or header.get("Plan ID") or ""
    return [p.strip() for p in raw.strip("[]").split(",") if p.strip()]
