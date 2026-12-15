from agent_coder.telegram.text_chunks import split_text


def test_split_preserves_text_and_words():
    text = "alpha beta gamma\n\ndelta epsilon\n" * 100
    chunks = split_text(text, 80)
    assert "".join(chunks) == text
    assert all(len(chunk) <= 80 for chunk in chunks)
    assert all(chunk[-1].isspace() for chunk in chunks[:-1])


def test_long_unbroken_line():
    assert split_text("x" * 11, 5) == ["xxxxx", "xxxxx", "x"]


def test_empty():
    assert split_text("") == []
