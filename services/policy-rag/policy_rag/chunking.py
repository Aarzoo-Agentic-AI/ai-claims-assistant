"""Section-aware chunking.

1. ``build_sections`` turns extracted lines into sections (structure only).
2. The ingest guard runs on each section (see guard.py).
3. ``chunk_sections`` splits guarded sections into chunks for embedding.

Each subsection ("7.4 Prior Authorization") becomes one chunk, so citations
point to a real section. Long sections are split on paragraph boundaries with
a small overlap.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from .extract import Line


@dataclass
class Section:
    number: str          # "7.4", or "6" for a section's intro text
    title: str
    parent_number: str   # "7"
    parent_title: str    # "Claim Submission Rules"
    text: str
    page_start: int
    page_end: int


@dataclass
class Chunk:
    section: Section
    index: int           # position within the section (0 for most)
    text: str


def _join_lines(texts: list[str]) -> str:
    """Rebuild paragraphs: wrapped lines are joined, sentence ends keep a break."""
    out = ""
    for t in texts:
        if not out:
            out = t
        elif t.startswith("|") or out.endswith("|"):
            out = out + "\n" + t  # tables stay on their own lines
        elif out.endswith("-") and not out.endswith(" -"):
            out = out + t  # hyphenated wrap: "in-" + "network"
        elif re.search(r"[.:;)]$", out):
            out = out + "\n" + t
        else:
            out = out + " " + t
    return out


def build_sections(lines: list[Line]) -> list[Section]:
    sections: list[Section] = []
    parent_number, parent_title = "", ""
    current: dict | None = None

    def flush() -> None:
        if current and current["texts"]:
            sections.append(
                Section(
                    number=current["number"],
                    title=current["title"],
                    parent_number=current["parent_number"],
                    parent_title=current["parent_title"],
                    text=_join_lines(current["texts"]),
                    page_start=current["page_start"],
                    page_end=current["page_end"],
                )
            )

    for line in lines:
        if line.kind in ("section", "subsection"):
            flush()
            if line.kind == "section":
                parent_number, parent_title = line.number or "", line.title or ""
            current = {
                "number": line.number or "",
                "title": line.title or "",
                "parent_number": parent_number,
                "parent_title": parent_title,
                "texts": [],
                "page_start": line.page,
                "page_end": line.page,
            }
        elif current is not None:  # body text before the first heading is the disclaimer banner
            current["texts"].append(line.text)
            current["page_end"] = line.page
    flush()
    return sections


def chunk_sections(sections: list[Section], *, max_chars: int = 1500, overlap_chars: int = 200) -> list[Chunk]:
    chunks: list[Chunk] = []
    for section in sections:
        if len(section.text) <= max_chars:
            chunks.append(Chunk(section, 0, section.text))
            continue
        paragraphs = section.text.split("\n")
        buf: list[str] = []
        index = 0
        for para in paragraphs:
            if buf and len("\n".join(buf + [para])) > max_chars:
                text = "\n".join(buf)
                chunks.append(Chunk(section, index, text))
                index += 1
                tail = text[-overlap_chars:]
                buf = [tail[tail.find(" ") + 1 :]] if overlap_chars else []
            buf.append(para)
        if buf:
            chunks.append(Chunk(section, index, "\n".join(buf)))
    return chunks


def with_text(section: Section, text: str) -> Section:
    return replace(section, text=text)
