"""Split plain Telegram output without cutting ordinary words."""


def split_text(text: str, limit: int = 1800) -> list[str]:
    if limit < 1:
        raise ValueError("limit must be positive")
    chunks = []
    while len(text) > limit:
        cut = 0
        for separator in ("\n\n", "\n", " "):
            index = text.rfind(separator, 0, limit + 1 - len(separator))
            if index >= limit // 2 and index + len(separator) > 0:
                cut = index + len(separator)
                break
        cut = cut or limit
        chunks.append(text[:cut])
        text = text[cut:]
    if text:
        chunks.append(text)
    return chunks
