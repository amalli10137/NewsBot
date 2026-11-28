"""Smart text chunking for clean multi-bubble iMessage delivery."""

from __future__ import annotations


def chunk_message(text: str, max_chars: int = 1500) -> list[str]:
    """Split a long brief cleanly at paragraph, line, or word boundaries."""
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]

    chunks: list[str] = []
    paragraphs = cleaned.split("\n\n")
    current = ""

    for para in paragraphs:
        para = para.strip()
        if not para:
            continue

        candidate = f"{current}\n\n{para}" if current else para
        if len(candidate) <= max_chars:
            current = candidate
            continue

        if current:
            chunks.append(current)
            current = ""

        if len(para) <= max_chars:
            current = para
            continue

        # Paragraph itself exceeds max_chars: split by lines then words
        for line in para.splitlines():
            line = line.strip()
            if not line:
                continue
            line_cand = f"{current}\n{line}" if current else line
            if len(line_cand) <= max_chars:
                current = line_cand
            else:
                if current:
                    chunks.append(current)
                    current = ""
                if len(line) <= max_chars:
                    current = line
                else:
                    words = line.split(" ")
                    for word in words:
                        w_cand = f"{current} {word}" if current else word
                        if len(w_cand) <= max_chars:
                            current = w_cand
                        else:
                            if current:
                                chunks.append(current)
                            current = word

    if current:
        chunks.append(current)

    return chunks
