"""Convert one untrusted attachment in a short-lived, resource-limited process."""

import io
import resource
import sys
from statistics import median

MAX_OUTPUT_BYTES = 100_000


def _table_markdown(rows: list[list[str | None]]) -> str:
    lines = []
    for row in rows:
        cells = [" ".join((cell or "").split()).replace("|", r"\|") for cell in row]
        lines.append("| " + " | ".join(cells) + " |")
        if len(lines) == 1:
            lines.append("| " + " | ".join(["---"] * len(row)) + " |")
    return "\n".join(lines)


def _page_markdown(page) -> str:
    # Preserve vertical ordering and avoid repeating table text as prose.
    blocks = []
    boxes = []
    for table in page.find_tables():
        rows = table.extract()
        if len(rows) >= 2 and len(rows[0]) >= 2:
            boxes.append(table.bbox)
            blocks.append(
                (table.bbox[1], table.bbox[0], "\n" + _table_markdown(rows) + "\n")
            )

    def outside_tables(obj):
        x = (obj["x0"] + obj["x1"]) / 2
        y = (obj["top"] + obj["bottom"]) / 2
        return not any(
            left <= x <= right and top <= y <= bottom
            for left, top, right, bottom in boxes
        )

    prose = page.filter(outside_tables) if boxes else page
    sizes = [char["size"] for char in prose.chars if char["text"].strip()]
    normal = median(sizes) if sizes else 0
    for line in prose.extract_text_lines():
        text = line["text"]
        if normal and median(char["size"] for char in line["chars"]) >= 1.3 * normal:
            text = "\n## " + text + "\n"
        blocks.append((line["top"], line["x0"], text))
    return "\n".join(text for _, _, text in sorted(blocks)).strip()


def _pdf_markdown(data: bytes) -> bytes:
    import pdfplumber

    output = bytearray()
    with pdfplumber.open(io.BytesIO(data)) as document:
        for page in document.pages:
            text = _page_markdown(page)
            page.close()
            if text:
                if output:
                    output.extend(b"\n\n")
                output.extend(text.encode())
                if len(output) > MAX_OUTPUT_BYTES:
                    break
    return bytes(output[: MAX_OUTPUT_BYTES + 1])


def main() -> None:
    resource.setrlimit(resource.RLIMIT_CPU, (5, 5))
    if sys.platform.startswith("linux"):
        memory = 512 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))

    data = sys.stdin.buffer.read()
    if sys.argv[1] == "application/pdf":
        sys.stdout.buffer.write(_pdf_markdown(data))
    else:
        from markdownify import markdownify

        text = markdownify(data.decode(), heading_style="ATX", strip=["img"])
        sys.stdout.buffer.write(text.encode()[: MAX_OUTPUT_BYTES + 1])


if __name__ == "__main__":
    main()
