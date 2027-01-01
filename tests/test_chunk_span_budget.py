import pytest

from core.chunker import chunk_spans, normalize


@pytest.mark.parametrize("separator", [" " * 5000, "\n" * 5000, "\t" * 5000])
def test_large_sentence_gap_cannot_create_unbounded_chunk(separator):
    text = normalize("left." + separator + "right.")
    spans = chunk_spans(text)
    assert spans == [(0, 5), (len(text) - 6, len(text))]
    assert [text[start:end] for start, end in spans] == ["left.", "right."]


def test_overlap_does_not_make_overlarge_source_span():
    text = "a" * 999 + ". " + "b" * 1198 + "."
    spans = chunk_spans(text)
    assert all(end - start <= 1200 for start, end in spans)
    assert {i for start, end in spans for i in range(start, end) if not text[i].isspace()} == {
        i for i, char in enumerate(text) if not char.isspace()
    }



def test_normal_sentence_and_overlap_boundaries_remain_exact():
    from core.index_content import chunk_text

    text = " ".join(["word."] * 500)
    content = chunk_text(text, 1200, 200)
    assert content.spans == [(0, 1199), (1002, 2201), (2004, 2999)]
    assert content.chunks == [text[start:end] for start, end in content.spans]
