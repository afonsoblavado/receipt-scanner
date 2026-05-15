"""
ocr/layout.py
-------------
Coordinate-aware line reconstruction for Google Cloud Vision OCR output.

WHY THIS MODULE EXISTS:
    Google Cloud Vision DOCUMENT_TEXT_DETECTION returns a full_text_annotation
    object that includes two representations of the recognised text:

      1. full_text_annotation.text — a pre-merged string with '\n' separating
         "lines" as Vision decided them.  Vision's auto-merge is optimised for
         continuous prose; it can fail on receipts, where the physical layout is
         a two-column grid (item name left, price right).  When this happens,
         Vision places a right-column total on the NEXT text line instead of the
         current one, producing an orphan price that the parsers cannot associate
         with the correct item.

      2. Word-level bounding boxes — every word in the annotation carries a
         bounding_box (BoundingPoly) with four pixel-coordinate vertices.
         These encode the PHYSICAL position of each word on the receipt image.

    This module uses the physical bounding boxes to reconstruct lines that
    respect the receipt's two-column geometry:

        - Collect every word with its Y midpoint and leftmost X coordinate.
        - Group words by Y proximity: words within the threshold belong to the
          same receipt line regardless of what text line Vision placed them on.
        - Sort words within each group by X (left to right), so right-column
          prices land next to their left-column quantity expressions.
        - Join and return as a plain '\n'-separated string — the same contract
          as full_text_annotation.text, so every downstream parser is unaffected.

WHY THE FIX BELONGS HERE (NOT IN THE PARSERS):
    The line reconstruction failure is an OCR-layer concern: it occurs because
    Vision's auto-merge algorithm is imperfect for two-column receipt layouts.
    It is not a store-specific receipt format concern.  Fixing it here means
    every current and future parser benefits automatically, and the parsers
    remain focused on store-specific business rules — which is their sole
    responsibility.

FALLBACK STRATEGY:
    If the Vision response contains no word-level geometry (rare, but possible
    with very low-quality images where Vision skips bounding box computation),
    the function returns None.  The caller (vision_client.py) falls back to
    full_text_annotation.text and logs a WARNING, so no silent data loss occurs
    and the broken-layout case is at least surfaced in the logs.

Y-PROXIMITY THRESHOLD:
    We derive the grouping threshold dynamically from the median word height on
    the page, using a factor of 0.6.  This makes the algorithm scale-invariant:
    a high-resolution photo and a small thumbnail of the same receipt have
    different pixel heights but the same relative proportions, and the 0.6
    multiplier places the threshold comfortably below the midpoint of any
    inter-line gap (receipts typically have a line spacing of ~1.2–1.5×
    character height) while well above the sub-pixel noise within a single line.
    A fixed pixel threshold would need to be recalibrated for every camera /
    zoom level; the dynamic approach requires no per-device tuning.
"""

import logging
from typing import Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# The fraction of the median word height used as the Y-proximity grouping
# threshold.  Words on the same printed row have Y-midpoint deltas well below
# this value; words on adjacent rows have deltas well above it.
# ---------------------------------------------------------------------------
_Y_THRESHOLD_FACTOR: float = 0.2


def reconstruct_lines_from_annotation(annotation) -> Optional[str]:
    """
    Re-group Vision API word bounding boxes by Y proximity to reconstruct
    receipt lines that respect the physical two-column layout.

    Returns a plain-text string with the same '\\n'-separated line contract as
    full_text_annotation.text, but with right-column values correctly placed on
    the same line as their left-column counterparts.

    Args:
        annotation: A google.cloud.vision.FullTextAnnotation object.
                    The traversal path used is:
                        pages[*].blocks[*].paragraphs[*].words[*]
                    Each word must have:
                        - bounding_box.vertices: list of Vertex(x, y) in pixels
                        - symbols: list of Symbol(text) giving the word's characters

    Returns:
        Reconstructed text string on success, or None if no word geometry was
        found (caller should fall back to full_text_annotation.text).

    Example:
        Given a receipt where Vision produced:

            "(A) CLEMENTINA\\n1,015 X 2,49\\n(A) UVA ROS/PR ...\\n2,53\\n3,29"

        (the total 2,53 was incorrectly placed two lines below its qty expression
        because Vision's column merge treated the right-column price as a new line)

        reconstruct_lines_from_annotation returns:

            "(A) CLEMENTINA\\n1,015 X 2,49 2,53\\n(A) UVA ROS/PR ...\\n3,29"

        The total 2,53 is now on the same line as its quantity expression, and
        the existing _RE_QTY_LINE_FULL regex in ContinenteParser handles it
        correctly without any parser changes.
    """
    # ------------------------------------------------------------------
    # Step 1: Walk the annotation tree and collect every word with its
    # Y midpoint, leftmost X coordinate, line height, and text content.
    #
    # WHY Y midpoint and not Y top or Y bottom:
    #     Words on the same printed row may have slightly different top/bottom
    #     pixels due to descenders (g, p, y) and ascenders (h, l, t).
    #     The midpoint is more stable across the character set and better
    #     represents the optical centre of a word on its baseline.
    #
    # WHY leftmost X (min of vertices):
    #     We sort by X to restore left-to-right reading order within each line.
    #     Using the left edge is more robust than the centre because wide
    #     characters can push the centre rightward unexpectedly.
    # ------------------------------------------------------------------
    # (y_mid, x_left, height, word_text)
    words: list[tuple[float, int, float, str]] = []

    for page in annotation.pages:
        for block in page.blocks:
            for paragraph in block.paragraphs:
                for word in paragraph.words:
                    vertices = word.bounding_box.vertices
                    if not vertices:
                        continue

                    xs = [v.x for v in vertices]
                    ys = [v.y for v in vertices]

                    # Skip words whose geometry is all-zero (missing data).
                    if not any(ys) and not any(xs):
                        continue

                    y_mid = sum(ys) / len(ys)
                    x_left = min(xs)
                    height = float(max(ys) - min(ys))

                    word_text = "".join(symbol.text for symbol in word.symbols)
                    if word_text:
                        words.append((y_mid, x_left, height, word_text))

    if not words:
        logger.warning(
            "reconstruct_lines_from_annotation: no word-level geometry found "
            "in annotation. Caller should fall back to full_text_annotation.text."
        )
        return None

    # ------------------------------------------------------------------
    # Step 2: Compute the dynamic Y-proximity threshold from the median
    # word height on this page.
    #
    # WHY median and not mean:
    #     A few very tall characters (e.g. store logo in a large font) would
    #     skew the mean upward and produce a threshold too large, causing
    #     adjacent receipt rows to be merged.  The median is resistant to
    #     these outliers.
    # ------------------------------------------------------------------
    heights = sorted(w[2] for w in words if w[2] > 0)
    if not heights:
        logger.warning(
            "reconstruct_lines_from_annotation: all word heights are zero; "
            "cannot compute a reliable grouping threshold."
        )
        return None

    median_height = heights[len(heights) // 2]
    threshold = median_height * _Y_THRESHOLD_FACTOR

    # ------------------------------------------------------------------
    # Step 3: Sort all words by Y midpoint (primary) then X (secondary).
    # Processing top-to-bottom ensures that each new word is compared
    # against the most-recently-started line, which is always above it.
    # ------------------------------------------------------------------
    words.sort(key=lambda w: (w[0], w[1]))

    # ------------------------------------------------------------------
    # Step 4: Group words into lines by Y proximity.
    # A word joins the current line if its Y midpoint is within `threshold`
    # of the previous word's Y midpoint.  Otherwise it starts a new line.
    #
    # WHY compare against the previous word's Y (not the line's Y mean):
    #     Comparing against the running last word is O(n) and avoids
    #     recomputing a mean on every insertion.  Receipt lines are at
    #     most a few words wide, so drift within a line is negligible.
    # ------------------------------------------------------------------
    lines: list[list[tuple[float, int, float, str]]] = []
    current_line: list[tuple[float, int, float, str]] = [words[0]]

    for word in words[1:]:
        prev_y = current_line[-1][0]
        if abs(word[0] - prev_y) <= threshold:
            current_line.append(word)
        else:
            # Close the current line: sort by X (left → right) before saving.
            current_line.sort(key=lambda w: w[1])
            lines.append(current_line)
            current_line = [word]

    # Flush the final in-progress line.
    current_line.sort(key=lambda w: w[1])
    lines.append(current_line)

    # ------------------------------------------------------------------
    # Step 5: Serialise back to plain text.
    #
    # Single-space word joining is intentional: parsers use .split()
    # (whitespace-agnostic), so preserving receipt column spacing adds no
    # parsing value and would bloat the stored raw_text_reconstructed field.
    # ------------------------------------------------------------------
    return "\n".join(" ".join(w[3] for w in line) for line in lines)
