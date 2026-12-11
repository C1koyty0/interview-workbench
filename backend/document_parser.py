import io
import re


class DocumentParseError(ValueError):
    """The uploaded file cannot be converted into usable text."""


class DocumentContentError(ValueError):
    """The extracted document text is too short to analyze."""


def _pdf_sections(content: bytes) -> list[str]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(content))
    pages = [(page.extract_text() or "").strip() for page in reader.pages]
    pages = [page for page in pages if page]
    chapter_pattern = re.compile(r"^第\s*[一二三四五六七八九十百千万0-9]+\s*[章节篇部分]", re.MULTILINE)
    has_chapters = any(chapter_pattern.search(page) for page in pages)
    if not has_chapters:
        return pages
    sections: list[str] = []
    current: list[str] = []
    for page in pages:
        if current and chapter_pattern.search(page):
            sections.append("\n\n".join(current))
            current = []
        current.append(page)
    if current:
        sections.append("\n\n".join(current))
    return sections


def read_document_sections(filename: str, content: bytes) -> list[str]:
    suffix = filename.lower().rsplit(".", 1)[-1] if "." in filename else "txt"
    if suffix == "pdf":
        try:
            sections = _pdf_sections(content)
        except ImportError as exc:
            raise DocumentParseError("PDF 解析依赖未安装，请执行 pip install -r requirements.txt") from exc
        text = "\n\n".join(sections)
        if len(text.strip()) < 20:
            raise DocumentParseError("PDF 未提取到足够文本，可能是扫描版 PDF；请先进行 OCR")
        return sections
    if suffix in {"txt", "md", "markdown", "text"}:
        return [content.decode("utf-8-sig", errors="replace")]
    raise DocumentParseError("暂不支持该文件格式，请上传 PDF、TXT 或 Markdown 文件")


def read_document_bytes(filename: str, content: bytes) -> str:
    """Extract text from a local document before sending it to the model."""
    return "\n\n".join(read_document_sections(filename, content))
