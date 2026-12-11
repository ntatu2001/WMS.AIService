"""Chuyển tài liệu sang Markdown và chia chunk."""

import io
import re
from dataclasses import dataclass
from pathlib import Path

from llama_index.core.node_parser import MarkdownNodeParser, SentenceSplitter
from llama_index.core.schema import Document
from markitdown import MarkItDown, StreamInfo

ALLOWED_EXTENSIONS = {".md", ".pdf", ".docx"}
CHUNK_SIZE = 500
CHUNK_OVERLAP = 80
_PATH_SEPARATOR = "\x1f"
_HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*#*\s*$")


class ParseError(Exception):
    pass


@dataclass(frozen=True)
class ParsedChunk:
    ordinal: int
    heading_path: str
    content: str


def to_markdown(filename: str, data: bytes) -> str:
    extension = Path(filename).suffix.lower()
    if extension not in ALLOWED_EXTENSIONS:
        raise ParseError(f"Không hỗ trợ định dạng {extension or '(không có đuôi)'}.")
    try:
        if extension == ".md":
            text = data.decode("utf-8-sig")
        else:
            result = MarkItDown().convert_stream(
                io.BytesIO(data), stream_info=StreamInfo(extension=extension)
            )
            text = result.markdown
    except Exception as exc:
        raise ParseError(f"Không đọc được file: {type(exc).__name__}") from exc
    if not text.strip():
        raise ParseError("Không trích được chữ từ file (có thể là PDF scan).")
    # PostgreSQL không lưu được ký tự NUL
    return text.replace("\x00", "")


def chunk_markdown(markdown: str) -> list[ParsedChunk]:
    parser = MarkdownNodeParser(header_path_separator=_PATH_SEPARATOR)
    splitter = SentenceSplitter(chunk_size=CHUNK_SIZE, chunk_overlap=CHUNK_OVERLAP)
    chunks: list[ParsedChunk] = []
    for node in parser.get_nodes_from_documents([Document(text=markdown)]):
        text = node.get_content().strip()
        path = [p for p in node.metadata.get("header_path", "").split(_PATH_SEPARATOR) if p]
        first_line, _, rest = text.partition("\n")
        if match := _HEADING.match(first_line):
            path.append(match.group(1))
            text = rest.strip()
        if not text:
            continue
        heading_path = " › ".join(path)
        for piece in splitter.split_text(text):
            if piece.strip():
                chunks.append(ParsedChunk(len(chunks), heading_path, piece.strip()))
    return chunks


def parse_document(filename: str, data: bytes) -> list[ParsedChunk]:
    chunks = chunk_markdown(to_markdown(filename, data))
    if not chunks:
        raise ParseError("Tài liệu không có nội dung ngoài tiêu đề.")
    return chunks


def split_paragraphs(content: str) -> list[str]:
    """Đơn vị trích dẫn: Claude trích nguyên block, nên tách theo đoạn văn."""
    return [p.strip() for p in re.split(r"\n\s*\n", content) if p.strip()]
