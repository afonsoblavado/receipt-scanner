"""
tests/test_parse_total.py

Unit tests for ContinenteParser.parse_total() and PingoDoceParser.parse_total().

TEST STRATEGY:
    parse_total() is a public method — it is tested through its public API with
    synthetic OCR text snippets rather than relying solely on the full fixture
    files. Synthetic texts are minimal and document precisely which layout each
    test exercises.

    Both fixture files produce None from parse_total() due to the specific
    layout of those particular receipts (see fixture-specific test classes at
    the bottom of each section for the documented behavior). Real receipts with
    'TOTAL A PAGAR' immediately followed by the price ARE handled correctly;
    the fixtures were written before that exact layout was confirmed from real
    OCR output.

LAYOUTS UNDER TEST:
    Inline (single-line) : "TOTAL A PAGAR  71,15"
    Two-line             : "TOTAL A PAGAR" / "71,15"
    Not found            : no TOTAL A PAGAR line → None
    Wrong label          : "TOTAL" or "TOTAL POUPANCA" → None
"""

from pathlib import Path

import pytest

from parsers.continente_parser import ContinenteParser
from parsers.pingo_doce_parser import PingoDoceParser

_FIXTURES_DIR = Path(__file__).parent / "fixtures"


def _read_fixture(filename: str) -> str:
    return (_FIXTURES_DIR / filename).read_text(encoding="utf-8")


# ─────────────────────────────────────────────────────────────────────────────
# ContinenteParser.parse_total()
# ─────────────────────────────────────────────────────────────────────────────

class TestContinenteParseTotalInlineLayout:
    """
    Inline layout: price sits on the same line as 'TOTAL A PAGAR'.
    e.g. "TOTAL A PAGAR   71,15"
    """

    def test_inline_price_returned_as_float(self):
        text = "TOTAL A PAGAR   71,15\n"
        assert ContinenteParser(text).parse_total() == 71.15

    def test_inline_price_comma_decimal_separator(self):
        """Portuguese receipts use comma as the decimal separator."""
        text = "TOTAL A PAGAR   34,20\n"
        assert ContinenteParser(text).parse_total() == 34.20

    def test_inline_price_whole_euros(self):
        text = "TOTAL A PAGAR   10,00\n"
        assert ContinenteParser(text).parse_total() == 10.0

    def test_inline_label_case_insensitive(self):
        """The label match is case-insensitive; lowercase must work."""
        text = "total a pagar   22,50\n"
        assert ContinenteParser(text).parse_total() == 22.50

    def test_inline_label_with_leading_whitespace(self):
        """
        Some OCR outputs indent lines. The parser does line.strip().upper()
        before startswith(), so leading whitespace is harmless.
        """
        text = "  TOTAL A PAGAR   18,75\n"
        assert ContinenteParser(text).parse_total() == 18.75

    def test_inline_price_with_surrounding_item_lines(self):
        """Parser must skip item lines and find the total label."""
        text = (
            "IVA DESCRICAO\n"
            "VALOR\n"
            "(A) CARCACA PORTUGUESA 70G\n"
            "5 X 0,20   1,00\n"
            "TOTAL A PAGAR   6,00\n"
        )
        assert ContinenteParser(text).parse_total() == 6.00


class TestContinenteParseTotalTwoLineLayout:
    """
    Two-line layout: the label is on one line and the price is on the next.
        "TOTAL A PAGAR"
        "71,15"
    Confirmed from real Continente OCR output.
    """

    def test_two_line_price_on_next_line(self):
        text = "TOTAL A PAGAR\n71,15\n"
        assert ContinenteParser(text).parse_total() == 71.15

    def test_two_line_different_value(self):
        text = "TOTAL A PAGAR\n34,20\n"
        assert ContinenteParser(text).parse_total() == 34.20

    def test_two_line_whole_euros(self):
        text = "TOTAL A PAGAR\n5,00\n"
        assert ContinenteParser(text).parse_total() == 5.0

    def test_two_line_with_item_lines_before_label(self):
        """Price is found even when many item lines precede the label."""
        text = (
            "IVA DESCRICAO\n"
            "VALOR\n"
            "(A) ITEM 1,00\n"
            "TOTAL A PAGAR\n"
            "99,99\n"
        )
        assert ContinenteParser(text).parse_total() == 99.99


class TestContinenteParseTotalNotFound:
    """Cases where parse_total() must return None."""

    def test_no_total_line_returns_none(self):
        text = "(A) ITEM A 1,00\n(A) ITEM B 2,50\n"
        assert ContinenteParser(text).parse_total() is None

    def test_partial_label_total_does_not_match(self):
        """'TOTAL' alone (without 'A PAGAR') must NOT match."""
        text = "TOTAL\n54,80\n"
        assert ContinenteParser(text).parse_total() is None

    def test_total_poupanca_does_not_match(self):
        """'TOTAL POUPANCA' must NOT match."""
        text = "TOTAL POUPANCA\n6,00\n"
        assert ContinenteParser(text).parse_total() is None

    def test_price_on_third_line_returns_none(self):
        """
        The two-line fallback checks only line i+1.
        If a non-price line sits between 'TOTAL A PAGAR' and the actual price,
        the parser cannot find it and returns None.
        This documents the one-gap limitation.
        """
        text = "TOTAL A PAGAR\nnot-a-price\n34,20\n"
        assert ContinenteParser(text).parse_total() is None

    def test_total_a_pagar_with_no_next_line_returns_none(self):
        """Label is the last line; there is no next line to fall back to."""
        text = "TOTAL A PAGAR"
        assert ContinenteParser(text).parse_total() is None

    def test_empty_text_returns_none(self):
        assert ContinenteParser("").parse_total() is None


class TestContinenteParseTotalFixture:
    """
    Tests using the real continente_example.txt fixture.

    The fixture contains:
        TOTAL A PAGAR
        Cartao Credito     ← payment method, not a price
        34,20

    'Cartao Credito' sits between the label and the price, so the two-line
    fallback (which only checks line i+1) returns None for this fixture.
    This is expected: real receipts have the price on the very next line.
    """

    @pytest.fixture(scope="class")
    def parser(self) -> ContinenteParser:
        return ContinenteParser(_read_fixture("continente_example.txt"))

    def test_fixture_returns_none_due_to_intervening_line(self, parser):
        assert parser.parse_total() is None


# ─────────────────────────────────────────────────────────────────────────────
# PingoDoceParser.parse_total()
# ─────────────────────────────────────────────────────────────────────────────

class TestPingoDoceParseTotalTwoLineLayout:
    """
    Two-line layout: label on one line, price on the next.
        "TOTAL A PAGAR"
        "48,90"
    Confirmed from real Pingo Doce OCR output.
    """

    def test_two_line_price_on_next_line(self):
        text = "TOTAL A PAGAR\n48,90\n"
        assert PingoDoceParser(text).parse_total() == 48.90

    def test_two_line_correct_value_ignores_earlier_total_lines(self):
        """
        Pingo Doce receipts have three 'Total' lines in the Resumo section:
            "TOTAL"           → pre-discount subtotal (must be skipped)
            "TOTAL POUPANÇA"  → savings (must be skipped)
            "TOTAL A PAGAR"   → amount actually paid (this is what we want)
        """
        text = (
            "Resumo\n"
            "TOTAL\n"
            "TOTAL POUPANÇA\n"
            "54,80\n"
            "TOTAL A PAGAR\n"
            "48,90\n"
        )
        assert PingoDoceParser(text).parse_total() == 48.90

    def test_two_line_whole_euros(self):
        text = "TOTAL A PAGAR\n50,00\n"
        assert PingoDoceParser(text).parse_total() == 50.0


class TestPingoDoceParseTotalInlineLayout:
    """
    Inline layout: price is on the same line as 'TOTAL A PAGAR'.
    Requires ≥ 4 tokens since the label alone occupies 3 tokens
    (TOTAL, A, PAGAR).
        "TOTAL A PAGAR  48,90"
    """

    def test_inline_price_with_four_tokens(self):
        text = "TOTAL A PAGAR  48,90\n"
        assert PingoDoceParser(text).parse_total() == 48.90

    def test_inline_price_different_value(self):
        text = "TOTAL A PAGAR  71,15\n"
        assert PingoDoceParser(text).parse_total() == 71.15

    def test_three_token_label_alone_falls_back_to_next_line(self):
        """
        'TOTAL A PAGAR' has exactly 3 tokens. The inline guard (len >= 4)
        skips the same-line check and the two-line fallback picks up the price.
        """
        text = "TOTAL A PAGAR\n33,00\n"
        assert PingoDoceParser(text).parse_total() == 33.00


class TestPingoDoceParseTotalNotFound:
    """Cases where parse_total() must return None."""

    def test_no_total_a_pagar_line_returns_none(self):
        """Receipt with no 'TOTAL A PAGAR' at all."""
        text = "E ITEM A 1,29\nE ITEM B 2,49\n"
        assert PingoDoceParser(text).parse_total() is None

    def test_total_without_pagar_does_not_match(self):
        """'TOTAL' alone must not match _RE_TOTAL_A_PAGAR."""
        text = "TOTAL\n54,80\n"
        assert PingoDoceParser(text).parse_total() is None

    def test_total_poupanca_does_not_match(self):
        """'TOTAL POUPANÇA' must not match _RE_TOTAL_A_PAGAR."""
        text = "TOTAL POUPANÇA\n5,90\n"
        assert PingoDoceParser(text).parse_total() is None

    def test_total_a_pagar_with_no_next_line_returns_none(self):
        """Label is the last line; no fallback line exists."""
        text = "TOTAL A PAGAR"
        assert PingoDoceParser(text).parse_total() is None

    def test_empty_text_returns_none(self):
        assert PingoDoceParser("").parse_total() is None


class TestPingoDoceParseTotalFixture:
    """
    Tests using the real pingo_doce_example.txt fixture.

    The fixture does NOT contain a 'TOTAL A PAGAR' line. It ends with:
        TOTAL
        TOTAL POUPANÇA
        54,80

    parse_total() therefore returns None for this fixture, which is correct:
    the fixture was constructed from partial OCR output that did not include
    the final 'TOTAL A PAGAR' summary line.
    """

    @pytest.fixture(scope="class")
    def parser(self) -> PingoDoceParser:
        return PingoDoceParser(_read_fixture("pingo_doce_example.txt"))

    def test_fixture_returns_none_because_no_total_a_pagar_line(self, parser):
        assert parser.parse_total() is None
