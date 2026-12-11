import pytest

from app.rag.parser import ParseError, chunk_markdown, parse_document, split_paragraphs
from app.rag.retriever import Retriever, rrf
from app.rag.tokenizer_vi import term_frequencies, tokenize


def test_tokenizer_keeps_codes_and_segments_vietnamese():
    tokens = tokenize("Quy trình kiểm kê phiếu PN-2025/001, lô NVL250422-10!")
    assert "pn-2025/001" in tokens
    assert "nvl250422-10" in tokens
    assert "kiểm_kê" in tokens
    assert "," not in tokens and "!" not in tokens


def test_tokenizer_normalizes_unicode():
    composed = "kiểm kê"
    decomposed = "kiểm kê"
    assert tokenize(composed) == tokenize(decomposed)


def test_tokenizer_empty_input():
    assert tokenize("  ?!  ") == []
    assert term_frequencies("kho kho")["kho"] == 2


def test_chunking_keeps_heading_path_and_drops_heading_only():
    markdown = "# Receiving\n\n## Inspection\n\nCheck the quantity.\n\n## Empty\n"
    chunks = chunk_markdown(markdown)
    assert [(c.ordinal, c.heading_path, c.content) for c in chunks] == [
        (0, "Receiving › Inspection", "Check the quantity.")
    ]


def test_chunking_splits_long_sections():
    body = " ".join(f"Sentence {i} describes a goods inspection step." for i in range(200))
    chunks = chunk_markdown(f"# Long\n\n{body}")
    assert len(chunks) > 1
    assert all(c.heading_path == "Long" for c in chunks)
    assert [c.ordinal for c in chunks] == list(range(len(chunks)))


@pytest.mark.parametrize("filename, data", [("a.txt", b"x"), ("a.md", b"  \n"), ("a.md", b"# T")])
def test_parse_document_rejects(filename, data):
    with pytest.raises(ParseError):
        parse_document(filename, data)


def test_split_paragraphs():
    assert split_paragraphs("a\n\n\nb\n  \nc") == ["a", "b", "c"]


def test_rrf_rewards_items_found_by_both():
    assert rrf([[1, 2, 3], [3, 4]]) == [3, 1, 2, 4]


async def test_rerank_failure_falls_back_to_rrf(settings):
    class BrokenVoyage:
        async def rerank(self, *args, **kwargs):
            raise RuntimeError("down")

    class Stub(Retriever):
        async def vector_search(self, query):
            return list(range(10))

        async def bm25_search(self, query):
            return []

        async def load(self, ids):
            from app.rag.retriever import Chunk

            return [Chunk(i, None, i, "t", "h", "c") for i in ids]

    result = await Stub(None, BrokenVoyage(), settings).retrieve("q")
    assert [c.id for c in result] == [0, 1, 2, 3, 4, 5]
