"""A single-page PDF writer, in about as little code as the format allows.

This exists so that generating an outgoing invoice costs no dependency. The
alternatives are `reportlab` (~10 MB with Pillow) and `fpdf2` (which pulls
`fonttools`, ~5 MB), and the consumer package already carries 16 MB of pinned
boto3 for the `invoicing` model. An invoice is text, a few rules and no images,
so the whole of what those libraries do for us is: lay out strings and emit a
content stream.

**The base-14 fonts are why this is short.** Helvetica and Helvetica-Bold are
built into every PDF reader, so nothing has to be embedded or subset — the file
references them by name and is a few kilobytes. `WinAnsiEncoding` then covers
Latin-1 plus the euro sign, which is the whole character set an Estonian invoice
in EUR or USD needs: `õ`, `ü` and `€` all encode.

Two things the format makes fiddly and this module hides:

- **The cross-reference table holds byte offsets**, so objects have to be
  serialised before the table naming them can be written. `_build()` assembles
  the body first and measures as it goes.
- **Text is positioned from the bottom left**, with y increasing upwards, which
  inverts every layout instinct. `Page` takes ordinary top-down coordinates in
  millimetres and does the flip once, in `_point()`.
"""

# A4 in PostScript points, which is the only unit PDF has.
PAGE_WIDTH = 595.28
PAGE_HEIGHT = 841.89
MM = 72.0 / 25.4

REGULAR = "F1"
BOLD = "F2"

# Helvetica advance widths in 1/1000 em, from the font's own metrics. Two things
# need them: right-aligning a column of amounts, and knowing where to break a
# paragraph. Helvetica-Bold is wider, so a bold line measured with these comes
# out slightly narrow — harmless, because nothing bold here is wrapped, and the
# money column is right-aligned at a generous margin.
_WIDTHS = {
    " ": 278, "!": 278, '"': 355, "#": 556, "$": 556, "%": 889, "&": 667, "'": 191,
    "(": 333, ")": 333, "*": 389, "+": 584, ",": 278, "-": 333, ".": 278, "/": 278,
    ":": 278, ";": 278, "<": 584, "=": 584, ">": 584, "?": 556, "@": 1015,
    "A": 667, "B": 667, "C": 722, "D": 722, "E": 667, "F": 611, "G": 778, "H": 722,
    "I": 278, "J": 500, "K": 667, "L": 556, "M": 833, "N": 722, "O": 778, "P": 667,
    "Q": 778, "R": 722, "S": 667, "T": 611, "U": 722, "V": 667, "W": 944, "X": 667,
    "Y": 667, "Z": 611,
    "[": 278, "\\": 278, "]": 278, "^": 469, "_": 556, "`": 333,
    "a": 556, "b": 556, "c": 500, "d": 556, "e": 556, "f": 278, "g": 556, "h": 556,
    "i": 222, "j": 222, "k": 500, "l": 222, "m": 833, "n": 556, "o": 556, "p": 556,
    "q": 556, "r": 333, "s": 500, "t": 278, "u": 556, "v": 500, "w": 722, "x": 500,
    "y": 500, "z": 500,
    "{": 334, "|": 260, "}": 334, "~": 584,
    "€": 556, "£": 556, "Õ": 778, "õ": 556, "Ü": 722, "ü": 556,
}
# Digits are all 556 in Helvetica, which is what makes a money column line up.
_WIDTHS.update({str(digit): 556 for digit in range(10)})
_DEFAULT_WIDTH = 556


def text_width(text, size):
    """Width of `text` at `size` points, in points."""
    total = sum(_WIDTHS.get(char, _DEFAULT_WIDTH) for char in text)
    return total * size / 1000.0


def wrap(text, width_mm, size):
    """Break `text` into lines that fit `width_mm`, on word boundaries.

    A word longer than the line is left overlong rather than split: hyphenating
    an invoice number or a legal reference would make it unreadable, and nothing
    in these documents is both unbreakable and wide.
    """
    limit = width_mm * MM
    lines, current = [], ""
    for word in str(text).split():
        candidate = f"{current} {word}".strip()
        if current and text_width(candidate, size) > limit:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


def _escape(text):
    """PDF string literals escape exactly three characters."""
    return text.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")


def _encode(text):
    """Down to the single-byte encoding the base-14 fonts are declared with.

    `WinAnsiEncoding` is cp1252, so `õ`, `ü` and `€` all survive. Anything
    outside it is replaced rather than raising: a mangled character on an invoice
    is a blemish, and an exception here would cost the whole notification.
    """
    return _escape(text).encode("cp1252", "replace")


class Page:
    """One page, addressed in millimetres from its top-left corner."""

    def __init__(self):
        self._parts = []

    def _point(self, x_mm, y_mm):
        """Millimetres from the top left to points from the bottom left."""
        return x_mm * MM, PAGE_HEIGHT - y_mm * MM

    def text(self, x_mm, y_mm, content, size=10, font=REGULAR):
        if not content:
            return
        x, y = self._point(x_mm, y_mm)
        self._parts.append(
            b"BT /%s %.2f Tf %.2f %.2f Td (%s) Tj ET"
            % (font.encode("ascii"), size, x, y, _encode(str(content)))
        )

    def text_right(self, right_mm, y_mm, content, size=10, font=REGULAR):
        """Right-aligned at `right_mm`, for a column of amounts."""
        if not content:
            return
        content = str(content)
        offset = text_width(content, size) / MM
        self.text(right_mm - offset, y_mm, content, size=size, font=font)

    def paragraph(self, x_mm, y_mm, content, width_mm, size=10, leading=4.4, font=REGULAR):
        """Wrapped text. Returns the y the next line would start at."""
        for line in wrap(content, width_mm, size):
            self.text(x_mm, y_mm, line, size=size, font=font)
            y_mm += leading
        return y_mm

    def rule(self, x1_mm, y_mm, x2_mm, width=0.5):
        x1, y = self._point(x1_mm, y_mm)
        x2, _ = self._point(x2_mm, y_mm)
        self._parts.append(b"%.2f w %.2f %.2f m %.2f %.2f l S" % (width, x1, y, x2, y))

    def stream(self):
        return b"\n".join(self._parts)


def _obj(number, body):
    return b"%d 0 obj\n%s\nendobj\n" % (number, body)


def render(page):
    """`Page` -> the bytes of a one-page PDF."""
    content = page.stream()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %.2f %.2f] "
        b"/Resources << /Font << /F1 5 0 R /F2 6 0 R >> >> /Contents 4 0 R >>"
        % (PAGE_WIDTH, PAGE_HEIGHT),
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>",
    ]

    out = bytearray(b"%PDF-1.4\n")
    # The xref table stores each object's byte offset, so the body has to be
    # written before the table describing it can be.
    offsets = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += _obj(index, body)

    start = len(out)
    out += b"xref\n0 %d\n" % (len(objects) + 1)
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        start,
    )
    return bytes(out)
