"""
tests/test_layout.py
--------------------
Unit tests for ocr/layout.py — coordinate-aware line reconstruction.

─── TEST STRATEGY ────────────────────────────────────────────────────────────

reconstruct_lines_from_annotation() takes a Google Cloud Vision
FullTextAnnotation object and returns a reconstructed text string.  Because
we do not want tests to depend on the real Vision API (slow, requires credentials,
non-deterministic), we build lightweight mock annotation objects using
SimpleNamespace.  The mocks mirror only the parts of the Vision proto that
layout.py actually reads:
    annotation.pages[*].blocks[*].paragraphs[*].words[*]
        .bounding_box.vertices  — list of Vertex(x, y)
        .symbols                — list of Symbol(text)

─── SCENARIO COVERAGE ────────────────────────────────────────────────────────

  1. Empty annotation (no pages)              → returns None
  2. Annotation with no word geometry         → returns None
  3. Single word                              → returns that word as one line
  4. Multiple words on the same Y level       → returns one line, X-sorted
  5. Words on clearly separate Y levels       → returns separate lines
  6. Column-split receipt scenario            → the key regression test:
       left-column:  "1,015"  "X"  "2,49"  at y ≈ 45
       right-column: "2,53"               at y ≈ 45 (same row, large X)
       next item:    "(A)"  "UVA ..."     at y ≈ 65
       Expected result: "1,015 X 2,49 2,53" on one line, "(A) UVA ..." on next.
  7. Geometric noise: words with zero-height bounding boxes are excluded from
     threshold computation but still placed on a line.
"""

from types import SimpleNamespace
from typing import Any

import pytest

from ocr.layout import reconstruct_lines_from_annotation


# ─────────────────────────────────────────────────────────────────────────────
# MOCK BUILDER HELPERS
#
# These helpers produce SimpleNamespace objects that structurally match the
# parts of the Vision API proto that reconstruct_lines_from_annotation reads.
# They are kept minimal: only the attributes accessed by the function under
# test are defined.
# ─────────────────────────────────────────────────────────────────────────────

def _vertex(x: int, y: int) -> SimpleNamespace:
    return SimpleNamespace(x=x, y=y)


def _word(text: str, x1: int, y1: int, x2: int, y2: int) -> SimpleNamespace:
    """
    Build a mock Vision Word with a rectangular bounding_box and per-character
    symbols.

    The bounding_box is a clockwise quad: top-left, top-right, bottom-right,
    bottom-left — matching the Vision API convention.
    """
    vertices = [
        _vertex(x1, y1),  # top-left
        _vertex(x2, y1),  # top-right
        _vertex(x2, y2),  # bottom-right
        _vertex(x1, y2),  # bottom-left
    ]
    symbols = [SimpleNamespace(text=ch) for ch in text]
    return SimpleNamespace(
        bounding_box=SimpleNamespace(vertices=vertices),
        symbols=symbols,
    )


def _word_no_geometry(text: str) -> SimpleNamespace:
    """Build a mock Word with all-zero vertices (missing bounding box data)."""
    return _word(text, 0, 0, 0, 0)


def _paragraph(words: list) -> SimpleNamespace:
    return SimpleNamespace(words=words)


def _block(paragraphs: list) -> SimpleNamespace:
    return SimpleNamespace(paragraphs=paragraphs)


def _page(blocks: list) -> SimpleNamespace:
    return SimpleNamespace(blocks=blocks)


def _annotation(pages: list) -> SimpleNamespace:
    return SimpleNamespace(pages=pages)


def _single_paragraph_annotation(*words) -> SimpleNamespace:
    """Convenience wrapper: pack all given words into one paragraph → block → page."""
    return _annotation([_page([_block([_paragraph(list(words))])])])


# ─────────────────────────────────────────────────────────────────────────────
# TESTS
# ─────────────────────────────────────────────────────────────────────────────

class TestReconstructLinesEdgeCases:
    """
    Tests for degenerate inputs that should produce a None return without
    raising an exception.  These guard the fallback path in vision_client.py.
    """

    def test_empty_annotation_returns_none(self):
        """
        An annotation with no pages has no words and therefore no geometry.
        The function must return None so the caller can fall back to
        full_text_annotation.text.
        """
        annotation = _annotation(pages=[])
        assert reconstruct_lines_from_annotation(annotation) is None

    def test_annotation_with_no_words_returns_none(self):
        """An annotation whose paragraphs have empty word lists has no geometry."""
        annotation = _single_paragraph_annotation()  # zero words
        assert reconstruct_lines_from_annotation(annotation) is None

    def test_all_zero_geometry_returns_none(self):
        """
        Words whose bounding_box vertices are all (0, 0) indicate missing
        geometry data.  The function must detect this (via the all-zero check
        and zero-height filter) and return None.
        """
        annotation = _single_paragraph_annotation(
            _word_no_geometry("CONTINENTE"),
            _word_no_geometry("NIF"),
        )
        assert reconstruct_lines_from_annotation(annotation) is None


class TestReconstructLinesSingleLine:
    """Tests for receipts or fragments that produce exactly one output line."""

    def test_single_word_returns_that_word(self):
        """A receipt with one word produces a one-word, one-line result."""
        annotation = _single_paragraph_annotation(
            _word("CONTINENTE", x1=10, y1=5, x2=200, y2=25),
        )
        result = reconstruct_lines_from_annotation(annotation)
        assert result == "CONTINENTE"

    def test_multiple_words_same_y_returns_one_line(self):
        """
        Three words at the same Y level must be joined into a single line
        and ordered by X coordinate (left to right).
        """
        annotation = _single_paragraph_annotation(
            _word("CONTINENTE", x1=10, y1=5, x2=200, y2=25),
            _word("NIF:", x1=210, y1=6, x2=270, y2=24),
            _word("500762515", x1=280, y1=5, x2=400, y2=25),
        )
        result = reconstruct_lines_from_annotation(annotation)
        assert result == "CONTINENTE NIF: 500762515"

    def test_x_ordering_is_left_to_right(self):
        """
        Words given in reverse X order must be sorted into left-to-right order
        in the output.  This verifies that the X-sort step is applied even when
        the words arrive in an arbitrary order from the annotation tree.
        """
        annotation = _single_paragraph_annotation(
            _word("THIRD",  x1=200, y1=5, x2=280, y2=25),
            _word("FIRST",  x1=10,  y1=5, x2=90,  y2=25),
            _word("SECOND", x1=100, y1=5, x2=190, y2=25),
        )
        result = reconstruct_lines_from_annotation(annotation)
        assert result == "FIRST SECOND THIRD"


class TestReconstructLinesMultipleLines:
    """Tests for inputs that should produce multiple output lines."""

    def test_two_distinct_y_levels_produce_two_lines(self):
        """
        Words separated by a clear Y gap (greater than median_height × 0.6)
        must end up on different lines.
        """
        annotation = _single_paragraph_annotation(
            _word("LINHA1", x1=10, y1=5,  x2=100, y2=25),   # height=20, y_mid=15
            _word("LINHA2", x1=10, y1=55, x2=100, y2=75),   # height=20, y_mid=65
        )
        result = reconstruct_lines_from_annotation(annotation)
        assert result == "LINHA1\nLINHA2"

    def test_top_to_bottom_line_ordering(self):
        """Lines are emitted in top-to-bottom (ascending Y) order."""
        annotation = _single_paragraph_annotation(
            _word("BOTTOM", x1=10, y1=55, x2=100, y2=75),
            _word("TOP",    x1=10, y1=5,  x2=80,  y2=25),
            _word("MIDDLE", x1=10, y1=30, x2=100, y2=50),
        )
        result = reconstruct_lines_from_annotation(annotation)
        assert result == "TOP\nMIDDLE\nBOTTOM"


class TestReconstructLinesColumnSplit:
    """
    Tests for the specific receipt column-reconstruction failure that motivated
    this module.

    Continente receipt two-column layout (physical):

        (A) CLEMENTINA                (y ≈ 25–45)
        1,015  X  2,49          2,53  (y ≈ 50–70, total is right-column)
        (A) UVA ROS/PR S/GR ...       (y ≈ 75–95)
                                3,29  (y ≈ 75–95, right-column)

    Vision's auto-merge would produce (broken):
        "(A) CLEMENTINA\n1,015 X 2,49\n(A) UVA ROS/PR ...\n2,53\n3,29"

    Coordinate reconstruction must produce:
        "(A) CLEMENTINA\n1,015 X 2,49 2,53\n(A) UVA ROS/PR ... 3,29"

    The second form is what ContinenteParser's _RE_QTY_LINE_FULL already handles
    without any parser changes.
    """

    @pytest.fixture
    def column_split_annotation(self) -> SimpleNamespace:
        """
        Synthetic annotation mimicking the column-split receipt scenario.

        Y coordinates use 20-pixel word height and 25-pixel inter-line gap,
        giving a median_height of 20 and a threshold of 20 × 0.6 = 12 px.
        Words on the same receipt row share overlapping Y ranges (delta < 12);
        words on adjacent rows have Y deltas of ≈ 25 px (well above 12).
        """
        return _single_paragraph_annotation(
            # Row 0: item name "(A) CLEMENTINA"  y: 25–45  (y_mid ≈ 35)
            _word("(A)",        x1=5,   y1=25, x2=40,  y2=45),
            _word("CLEMENTINA", x1=50,  y1=25, x2=200, y2=45),

            # Row 1: left-column qty expression      y: 50–70  (y_mid ≈ 60)
            _word("1,015",      x1=5,   y1=50, x2=60,  y2=70),
            _word("X",          x1=70,  y1=52, x2=85,  y2=68),
            _word("2,49",       x1=95,  y1=50, x2=145, y2=70),
            # Row 1: RIGHT-COLUMN total — same physical row, large X  (y_mid ≈ 62)
            _word("2,53",       x1=400, y1=52, x2=450, y2=72),

            # Row 2: next item name                  y: 80–100  (y_mid ≈ 90)
            _word("(A)",         x1=5,   y1=80, x2=40,  y2=100),
            _word("UVA",         x1=50,  y1=80, x2=100, y2=100),
            _word("ROS/PR",      x1=110, y1=80, x2=185, y2=100),
            # Row 2: RIGHT-COLUMN price for UVA       (y_mid ≈ 91)
            _word("3,29",        x1=400, y1=81, x2=450, y2=101),
        )

    def test_column_split_total_lands_on_qty_line(self, column_split_annotation):
        """
        The right-column total (2,53) must appear on the SAME reconstructed
        line as the qty expression (1,015 X 2,49), not on a line by itself.

        This is the core regression test for the column reconstruction feature.
        """
        result = reconstruct_lines_from_annotation(column_split_annotation)
        lines = result.splitlines()
        qty_line = next((l for l in lines if "1,015" in l), None)
        assert qty_line is not None, "Expected a line containing '1,015'"
        assert "2,53" in qty_line, (
            f"Expected total '2,53' to be on the same line as '1,015 X 2,49', "
            f"but got line: {qty_line!r}"
        )

    def test_column_split_orphan_price_not_on_its_own_line(self, column_split_annotation):
        """
        After reconstruction, '2,53' must NOT appear as a standalone line.
        A standalone price line would be the broken-Vision-output symptom.
        """
        result = reconstruct_lines_from_annotation(column_split_annotation)
        lines = result.splitlines()
        assert "2,53" not in lines, (
            "'2,53' appears as a standalone line — column reconstruction failed."
        )

    def test_column_split_uva_price_on_same_line_as_name(self, column_split_annotation):
        """
        The right-column price for UVA (3,29) must land on the same line as
        the item name, mirroring the correct two-column layout.
        """
        result = reconstruct_lines_from_annotation(column_split_annotation)
        lines = result.splitlines()
        uva_line = next((l for l in lines if "UVA" in l), None)
        assert uva_line is not None, "Expected a line containing 'UVA'"
        assert "3,29" in uva_line, (
            f"Expected price '3,29' to be on the same line as 'UVA', "
            f"but got: {uva_line!r}"
        )

    def test_column_split_clementina_on_its_own_line(self, column_split_annotation):
        """
        The item name '(A) CLEMENTINA' is on a separate receipt row and must
        remain on its own reconstructed line — the reconstruction must not
        accidentally merge it with the qty line below it.
        """
        result = reconstruct_lines_from_annotation(column_split_annotation)
        lines = result.splitlines()
        clementina_line = next((l for l in lines if "CLEMENTINA" in l), None)
        assert clementina_line is not None
        assert "1,015" not in clementina_line, (
            "CLEMENTINA's name line must not include the qty expression from the next row."
        )

    def test_column_split_produces_correct_line_count(self, column_split_annotation):
        """
        The annotation contains 3 physical receipt rows, so reconstruction
        must produce exactly 3 output lines.
        """
        result = reconstruct_lines_from_annotation(column_split_annotation)
        assert result.count("\n") == 2, (
            f"Expected 3 lines (2 newlines), got: {result!r}"
        )
