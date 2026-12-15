"""Extract materials from named PDF streams, preserving bookmarks and source page numbers."""

import logging
import re
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import BinaryIO, TypedDict

from pypdf import PdfReader

from backend.digests import text_digest


class Material(TypedDict):
    id: str
    name: str
    domain: str
    summary: str
    content: str
    source: str
    page_start: int
    page_end: int


def _outline(reader, items, depth=0):
    for item in items:
        if isinstance(item, list):
            yield from _outline(reader, item, depth + 1)
        else:
            yield depth, item.title, reader.get_destination_page_number(item)


def _sections(pages, outline):
    if not outline:
        for page, text in enumerate(pages):
            for match in re.finditer(r"(?m)^[ \t]*「([^「」\n]{2,50})」[ \t]*$", text):
                yield page, match.start(), match.end(), match[1]
        return

    flat = all(depth == 0 for depth, _, _ in outline)
    previous, cursor = -1, 0
    skip = False
    for depth, title, page in outline:
        if depth > 1:
            continue
        if depth == 0:
            skip = title.startswith("第零节") or title.endswith("配套教程")
        if page != previous:
            previous, cursor = page, 0
        title = unicodedata.normalize("NFKC", title).strip()
        pattern = r"\s*".join(map(re.escape, "".join(title.split())))
        match = re.compile(pattern).search(pages[page], cursor)
        # Some PDFs map individual glyphs to unrelated characters in the text layer.
        number = re.match(r"^\d+\.", title)
        if not match and number:
            fallback = re.compile(r"(?m)^[ \t]*" + re.escape(number[0]) + r"(?!\d).+")
            match = fallback.search(pages[page], cursor)
        if not match:
            logging.getLogger(__name__).warning("未定位书签，第 %d 页", page + 1)
            continue
        cursor = match.end()
        name = re.sub(r"^\d+\.\s*", "", title) if (depth or flat) and not skip else None
        yield page, match.start(), cursor, name


def _points(source: str, texts: list[str], outline: list[tuple[int, str, int]]) -> Iterator[Material]:
    source = unicodedata.normalize("NFC", source)
    domain = re.sub(r"^面渣逆袭[- ]*|篇$|核心知识点.*$", "", Path(source).stem).strip()
    if "并发编程" in domain:
        domain = "Java 并发编程"
    pages = [unicodedata.normalize("NFKC", text) for text in texts]
    sections = list(_sections(pages, outline))
    sections.append((len(pages), 0, 0, None))
    for (start, _, offset, name), (end, stop, _, _) in zip(sections, sections[1:]):
        if not name:
            continue
        parts = pages[start:end]
        if end < len(pages):
            parts.append(pages[end][:stop])
        parts[0] = parts[0][offset:]
        while parts and not parts[-1].strip():
            parts.pop()
        if not parts:
            continue
        content = "\n".join(parts).strip()
        key = f"{source}\0{start}\0{offset}\0{name}"
        point_id = text_digest(key)[:16]
        summary = " ".join(content.split())[:64]
        yield Material(id=point_id, name=name, domain=domain, summary=summary, content=content,
                       source=source, page_start=start + 1, page_end=start + len(parts))


def parse_pdf(filename: str, stream: BinaryIO) -> list[Material]:
    """Read a seekable binary stream. The caller owns and closes it."""
    reader = PdfReader(stream)
    pages = [page.extract_text() for page in reader.pages]
    return list(_points(Path(filename).name, pages, list(_outline(reader, reader.outline))))


def import_pdfs(sources: Iterable[tuple[str, BinaryIO]], replace_all: Callable[[list[Material]], None]) -> int:
    """Call the supplied atomic replacement once, after the entire batch parses successfully."""
    rows = []
    for filename, stream in sources:
        points = parse_pdf(filename, stream)
        if not points:
            raise ValueError(f"没有可识别的知识点 {filename}")
        rows.extend(points)
    if not rows:
        raise ValueError("没有 PDF")
    replace_all(rows)
    return len(rows)
