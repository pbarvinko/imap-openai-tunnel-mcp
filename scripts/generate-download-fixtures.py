"""Generate deterministic synthetic PDFs and independent reference hashes."""

from hashlib import sha256
from io import BytesIO
from pathlib import Path

from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject


def make_pdf(size: int) -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(200, 200)
    stream = DecodedStreamObject()
    stream.set_data(b"0.1 0.4 0.7 rg 40 40 120 120 re f\n")
    page.replace_contents(stream)
    output = BytesIO()
    writer.write(output)
    original = output.getvalue()
    # PDF comments can fill the gap before startxref without moving any objects.
    start = original.rindex(b"startxref")
    lines, tail = divmod(size - len(original), 128)
    padding = (b"%" + b"x" * 126 + b"\n") * lines + b"\n" * tail
    data = original[:start] + padding + original[start:]
    pdf = PdfReader(BytesIO(data), strict=True)
    if (
        len(data) != size
        or len(pdf.pages) != 1
        or pdf.pages[0].get_contents().get_data() != stream.get_data()
    ):
        raise ValueError("Invalid fixture")
    return data


def main() -> None:
    directory = Path("build/original-attachments")
    directory.mkdir(parents=True, exist_ok=True)
    hashes = []
    for kib in (10, 100, 500, 1024, 2048, 5120, 5121):
        name = f"original-{kib}KiB.pdf"
        data = make_pdf(kib * 1024)
        (directory / name).write_bytes(data)
        hashes.append(f"{sha256(data).hexdigest()}  {name}\n")
    (directory / "SHA256SUMS").write_text("".join(hashes), encoding="ascii")


if __name__ == "__main__":
    main()
