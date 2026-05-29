"""
tests/test_parsers.py

Unit tests for all receipt parsers and BaseParser shared utilities.

─── TEST STRATEGY ────────────────────────────────────────────────────────────

Store-specific parsers (ContinenteParser, PingoDoceParser) are tested
exclusively through their two public methods — parse_date() and parse_items().
Private helpers are not called directly; their logic is covered implicitly by
the public API tests. This mirrors how the rest of the application uses parsers
and avoids coupling tests to implementation details that may change.

BaseParser shared utility methods (normalise_price, compute_price_unit, etc.)
are tested directly because they are the building blocks every parser relies on.
Testing them in isolation makes failures much easier to locate — a broken
normalise_price would cause dozens of item tests to fail without a direct test
pointing clearly at the root cause.

─── FIXTURE STRATEGY ─────────────────────────────────────────────────────────

Expected values were derived by running the real parsers against real OCR
output and observing the actual output — NOT by manual calculation that is then
assumed correct. This guards against a common test-writing mistake: matching a
calculation error in both the code and the test so that a wrong answer passes.

Fixture texts live in tests/fixtures/ as .txt files so that:
  - The same text can be reused across multiple test runs without disk access
    per test (loaded once, scope="module").
  - Adding more real OCR samples only requires adding a .txt file, not editing
    the test code.

─── ORGANISATION ─────────────────────────────────────────────────────────────

  TestBaseParserUtilities  — shared utility methods (base_parser.py)
  TestContinenteParser     — date + all item patterns (continente_parser.py)
  TestPingoDoceParser      — date + all item patterns (pingo_doce_parser.py)
"""

from datetime import date, datetime
from pathlib import Path

import pytest

from models.schemas import ParsedItem
from parsers.base_parser import BaseParser
from parsers.continente_parser import ContinenteParser
from parsers.pingo_doce_parser import PingoDoceParser


# ─────────────────────────────────────────────────────────────────────────────
# MINIMAL CONCRETE TEST DOUBLE FOR BaseParser
#
# BaseParser is abstract (ABC) and cannot be instantiated directly.
# This subclass provides the minimum required implementations so we can
# create instances in tests without importing any store-specific parser,
# keeping BaseParser utility tests independent of store-specific logic.
#
# It lives here (not in a separate module) because it is purely a testing aid
# with no value outside this file.
# ─────────────────────────────────────────────────────────────────────────────

class _MinimalParser(BaseParser):
    """
    Minimal concrete subclass of BaseParser used solely to exercise shared
    utility methods. parse_items() and parse_date() are intentional no-ops —
    they are never called by utility-level tests.
    """

    store = "_test"

    def parse_items(self) -> list[ParsedItem]:
        return []

    def parse_datetime(self) -> datetime:
        raise NotImplementedError("_MinimalParser.parse_datetime is not implemented")

    def parse_total(self) -> None:
        # No total line exists in synthetic test text; returning None is the
        # correct "not available" signal (see BaseParser.parse_total docstring).
        return None


# ─────────────────────────────────────────────────────────────────────────────
# FIXTURE HELPERS
# ─────────────────────────────────────────────────────────────────────────────

_FIXTURES_DIR = Path(__file__).parent / "fixtures"


def _read_fixture(filename: str) -> str:
    """
    Read a fixture file and return its text content.

    Centralising the path here means that if the fixtures directory moves,
    only this one line changes — not every test that loads a file.
    """
    return (_FIXTURES_DIR / filename).read_text(encoding="utf-8")


# scope="module" — parsers and their items are created once per test module
# and shared across all tests. Parsing is deterministic and read-only, so
# sharing is safe and avoids redundant I/O and parse overhead per test.

@pytest.fixture(scope="module")
def continente_parser() -> ContinenteParser:
    """ContinenteParser instance built from the real OCR fixture."""
    return ContinenteParser(_read_fixture("continente_example.txt"))


@pytest.fixture(scope="module")
def continente_items(continente_parser: ContinenteParser) -> list[ParsedItem]:
    """
    Parsed items from the Continente fixture, computed once for the module.
    All Continente item-level tests consume this fixture.
    """
    return continente_parser.parse_items()


@pytest.fixture(scope="module")
def pingo_doce_parser() -> PingoDoceParser:
    """PingoDoceParser instance built from the real OCR fixture."""
    return PingoDoceParser(_read_fixture("pingo_doce_example.txt"))


@pytest.fixture(scope="module")
def pingo_doce_items(pingo_doce_parser: PingoDoceParser) -> list[ParsedItem]:
    """
    Parsed items from the Pingo Doce fixture, computed once for the module.
    All Pingo Doce item-level tests consume this fixture.
    """
    return pingo_doce_parser.parse_items()


# ─────────────────────────────────────────────────────────────────────────────
# SHARED QUERY HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def _by_name(items: list[ParsedItem], raw_name: str) -> list[ParsedItem]:
    """
    Return all ParsedItems whose raw_name exactly matches the given string.

    WHY not use item indices (items[0], items[3]…):
        Index-based assertions couple tests to the parser's internal ordering.
        If the order of items in a fixture changes, index-based tests break
        spuriously. Filtering by raw_name keeps tests readable and resilient.
    """
    return [item for item in items if item.raw_name == raw_name]


def _unique_names(items: list[ParsedItem]) -> set[str]:
    """Return the set of distinct raw_name values in a list of ParsedItems."""
    return {item.raw_name for item in items}


# ─────────────────────────────────────────────────────────────────────────────
# TestBaseParserUtilities
# ─────────────────────────────────────────────────────────────────────────────

class TestBaseParserUtilities:
    """
    Tests for the shared utility methods defined in BaseParser.

    Each test uses a _MinimalParser instance so these tests remain completely
    independent of any store-specific implementation. If a utility test fails,
    the root cause is in base_parser.py, not in a store parser.
    """

    @pytest.fixture(autouse=True)
    def _setup(self):
        """
        Create a fresh _MinimalParser before each test in this class.
        The ocr_text passed to __init__ is irrelevant for utility tests —
        self.lines is never read by the methods under test here.
        """
        self.p = _MinimalParser("dummy text for utility tests")

    # ── normalise_price ───────────────────────────────────────────────────────

    def test_normalise_price_comma_decimal(self):
        """
        Portuguese receipts use a comma as the decimal separator (e.g. '1,89').
        Python's float() does not accept commas, so the method must convert
        the comma to a dot before parsing.
        """
        assert self.p.normalise_price("1,89") == 1.89

    def test_normalise_price_period_decimal(self):
        """
        Google Vision OCR occasionally misreads a comma as a period.
        Both separators must be accepted (see Pingo Doce fixture: '1.29').
        """
        assert self.p.normalise_price("1.89") == 1.89

    def test_normalise_price_whole_euros(self):
        """Prices like '2,00' (whole euros) must parse to an exact float."""
        assert self.p.normalise_price("2,00") == 2.0

    def test_normalise_price_invalid_returns_none(self):
        """
        Non-numeric input must return None rather than raise.
        Returning None lets each caller decide whether a missing price is
        fatal (abort the item) or skippable (warn and continue).
        """
        assert self.p.normalise_price("abc") is None

    def test_normalise_price_empty_string_returns_none(self):
        assert self.p.normalise_price("") is None

    # ── normalise_weight ──────────────────────────────────────────────────────

    def test_normalise_weight_grams(self):
        """'400G' → 0.4 kg — the most common weight unit on Portuguese receipts."""
        assert self.p.normalise_weight("400G") == pytest.approx(0.4)

    def test_normalise_weight_kilograms(self):
        assert self.p.normalise_weight("1KG") == pytest.approx(1.0)

    def test_normalise_weight_comma_decimal_kg(self):
        """Comma-decimal notation also appears in weight strings."""
        assert self.p.normalise_weight("1,320KG") == pytest.approx(1.32)

    def test_normalise_weight_gr_abbreviation(self):
        """'GR' is an alternative abbreviation for grams seen on some receipts."""
        assert self.p.normalise_weight("800 GR") == pytest.approx(0.8)

    def test_normalise_weight_millilitres(self):
        """
        Millilitres are treated as kilograms (1 ml ≈ 1 g for water-based
        liquids). This is a documented approximation for price_unit calculation
        on liquid products.
        """
        assert self.p.normalise_weight("250ML") == pytest.approx(0.25)

    def test_normalise_weight_invalid_returns_none(self):
        assert self.p.normalise_weight("abc") is None

    # ── round_half_up ─────────────────────────────────────────────────────────

    def test_round_half_up_rounds_up_at_exactly_half(self):
        """
        The key difference from Python's built-in round():
            round(1.445, 2) = 1.44  (banker's rounding — rounds to even)
            round_half_up(1.445, 2) = 1.45  (conventional half-up)
        For monetary values on receipts, half-up is the expected behaviour.
        """
        assert self.p.round_half_up(1.445, 2) == pytest.approx(1.45)

    def test_round_half_up_rounds_down_below_half(self):
        assert self.p.round_half_up(1.454, 2) == pytest.approx(1.45)

    def test_round_half_up_rounds_up_above_half(self):
        assert self.p.round_half_up(1.456, 2) == pytest.approx(1.46)

    def test_round_half_up_four_decimal_places(self):
        """
        4 decimal places are used for per-unit prices when splitting a pack
        price across N units (e.g. 1.39 / 4 = 0.3475).
        Precision at 4dp must be preserved, not rounded away.
        """
        assert self.p.round_half_up(0.3475, 4) == pytest.approx(0.3475)

    # ── compute_price_unit ────────────────────────────────────────────────────

    def test_compute_price_unit_basic(self):
        """0.99 / 0.4 → 2.48 using exact Decimal arithmetic."""
        assert self.p.compute_price_unit(0.99, 0.4) == pytest.approx(2.48)

    def test_compute_price_unit_avoids_float_imprecision(self):
        """
        WHY this test exists — demonstrating the value of Decimal:
            0.99 / 0.4 in IEEE 754 float = 2.4749999999999996
            → plain round(result, 2) = 2.47  (wrong)

            Decimal("0.99") / Decimal("0.4") = 2.475 exactly
            → ROUND_HALF_UP to 2dp = 2.48  (correct)

        This test confirms that the Decimal approach produces the correct
        result that plain float arithmetic would get wrong.
        """
        wrong_float_result = round(0.99 / 0.4, 2)    # 2.47 — the wrong answer
        correct_result = self.p.compute_price_unit(0.99, 0.4)  # 2.48
        assert correct_result != wrong_float_result
        assert correct_result == pytest.approx(2.48)

    def test_compute_price_unit_verified_against_fixture(self):
        """
        Cross-check with a real Continente fixture value:
        PIMENTO VERDE CNT KG — total=0.94, weight=0.27 → price_unit=3.48.
        """
        assert self.p.compute_price_unit(0.94, 0.27) == pytest.approx(3.48)

    # ── extract_weight_from_name ──────────────────────────────────────────────

    def test_extract_weight_from_name_at_end(self):
        """Typical case: weight token at the end of a product name."""
        assert self.p.extract_weight_from_name("COGUMELOS CNT LAMINADOS 400G") == pytest.approx(0.4)

    def test_extract_weight_from_name_kg(self):
        assert self.p.extract_weight_from_name("ARROZ AGULHA 1KG") == pytest.approx(1.0)

    def test_extract_weight_from_name_spaced_unit(self):
        """'800 GR' with a space between number and unit — seen on Continente."""
        assert self.p.extract_weight_from_name("SOPA DE AGRIAO 800 GR CZ CNT") == pytest.approx(0.8)

    def test_extract_weight_from_name_no_token_returns_none(self):
        """A name with no weight token must return None, not 0 or raise."""
        assert self.p.extract_weight_from_name("DETERGENTE ROUPA") is None

    # ── _strip_weight_from_name ───────────────────────────────────────────────

    def test_strip_weight_removes_token_at_end(self):
        assert self.p._strip_weight_from_name("CARCACA PORTUGUESA 70G") == "CARCACA PORTUGUESA"

    def test_strip_weight_removes_token_mid_name(self):
        """Token mid-name must be removed and whitespace collapsed."""
        assert self.p._strip_weight_from_name("SOPA DE AGRIAO 800 GR CZ CNT") == "SOPA DE AGRIAO CZ CNT"

    def test_strip_weight_no_token_returns_original(self):
        assert self.p._strip_weight_from_name("MANGA") == "MANGA"

    # ── clean_product_name ────────────────────────────────────────────────────

    def test_clean_product_name_uppercases(self):
        """OCR can produce mixed-case names; must be normalised to uppercase."""
        assert self.p.clean_product_name("leite mimosa") == "LEITE MIMOSA"

    def test_clean_product_name_collapses_spaces(self):
        assert self.p.clean_product_name("LEITE   MIMOSA") == "LEITE MIMOSA"

    def test_clean_product_name_strips_trailing_parenthesis(self):
        """
        A stray '(' at the end is an OCR artefact — a price or code printed
        immediately after the product name is misread as part of it.
        """
        assert self.p.clean_product_name("SORTIDO HUNGARO 250G (") == "SORTIDO HUNGARO 250G"

    def test_clean_product_name_preserves_trailing_dot(self):
        """
        A trailing '.' from an abbreviated name segment (e.g. "DESC.") must
        be PRESERVED by clean_product_name.

        The trailing-dot strip was removed in the 2026-05-19 refactor because:
          - NU tokens are now explicitly stripped BEFORE clean_product_name is
            called, so there are no accidental trailing-dot OCR artefacts.
          - A dot that remains after NU stripping is semantically part of the
            abbreviation (e.g. "CAPS BUONDI DESC.10U" → strip '10U' → "CAPS
            BUONDI DESC.", where '.' belongs to 'DESC.', an abbreviation of
            DESCAFEINADO).

        This test confirms the new behaviour: clean_product_name leaves
        trailing dots intact.
        """
        assert self.p.clean_product_name("CAPS BUONDI DESC.") == "CAPS BUONDI DESC."


# ─────────────────────────────────────────────────────────────────────────────
# TestContinenteParser
# ─────────────────────────────────────────────────────────────────────────────

class TestContinenteParser:
    """
    Tests for ContinenteParser using the real OCR fixture
    (tests/fixtures/continente_example.txt).

    All expected values were confirmed by running the parser against the
    fixture and recording the actual output — not derived by hand.

    Patterns covered by the fixture:
        Pattern 3  — NxWG embedded in name with '*' separator (PIPOCAS 3*90G)
        Single     — price on next line, weight in name (MANTG AMEND 1KG)
        Single     — inline price, weight in name (MIST PAN 50G)
        Single     — inline price, no weight (SNACK BAT)
        Pattern 2  — decimal weight × €/kg, full 3-field form (PIMENTO VERDE)
        Pattern 2  — decimal weight × €/kg, short form + total on 3rd line
                     (CLEMENTINA)
        Discount skipping  — POUPANCA line not in output
        Category header skipping — 'Mercearia Salgada:' etc. not in output
    """

    # ── Date extraction ───────────────────────────────────────────────────────

    def test_parse_datetime_returns_correct_datetime(self, continente_parser):
        """
        Datetime is on the invoice line:
        'Nro:FS AAI303/101892 26/03/2026 19:39'
        Expected: 26 March 2026 at 19:39.
        """
        assert continente_parser.parse_datetime() == datetime(2026, 3, 26, 19, 39)

    def test_parse_datetime_raises_value_error_when_no_date_found(self):
        """
        If no date/datetime pattern exists in the receipt text, parse_datetime()
        must raise ValueError so processor.py can handle it as a named
        failure mode rather than silently storing a wrong date.
        """
        parser = ContinenteParser("CONTINENTE\nSEM DATA AQUI\nTOTAL A PAGAR")
        with pytest.raises(ValueError):
            parser.parse_datetime()

    # ── Item count ────────────────────────────────────────────────────────────

    def test_parse_items_total_count(self, continente_items):
        """
        The fixture yields 8 individual units across 6 distinct products:
            3 × PIPOCAS P/MICRO.SALG. CNT 90G  (NxWG: multiplier '3*' stripped, '90G' preserved)
            1 × MIST PAN MONODOSE WAYUP 50G     (weight token preserved in raw_name)
            1 × MANTG AMEND CRE WAYUP 1KG       (weight token preserved in raw_name)
            1 × SNACK BAT OND C/SAL FORNO LAY S (no weight)
            1 × PIMENTO VERDE CNT KG            (till weight — raw_name unchanged)
            1 × CLEMENTINA ORRI KG              (till weight — raw_name unchanged)
        """
        assert len(continente_items) == 8

    # ── Pattern 3: NxWG token in name with '*' separator ─────────────────────

    def test_pattern3_nxwg_star_separator_emits_correct_row_count(self, continente_items):
        """
        '(C) PIPOCAS P/MICRO.SALG. CNT 3*90G 1,35'
        NxWG token '3*90G' → emit 3 rows (one per individual unit).
        '*' is a documented OCR variant of the '×' multiplication symbol.
        The NxWG multiplier '3*' is stripped; weight '90G' is PRESERVED in raw_name:
        'PIPOCAS P/MICRO.SALG. CNT 90G'.
        """
        rows = _by_name(continente_items, "PIPOCAS P/MICRO.SALG. CNT 90G")
        assert len(rows) == 3

    def test_pattern3_nxwg_per_unit_price(self, continente_items):
        """Per-unit price = total / N = 1.35 / 3 = 0.45."""
        rows = _by_name(continente_items, "PIPOCAS P/MICRO.SALG. CNT 90G")
        assert all(item.total_price == pytest.approx(0.45) for item in rows)

    def test_pattern3_nxwg_weight_from_token(self, continente_items):
        """Weight from the NxWG token: 90G → 0.09 kg per unit."""
        rows = _by_name(continente_items, "PIPOCAS P/MICRO.SALG. CNT 90G")
        assert all(item.weight == pytest.approx(0.09) for item in rows)

    def test_pattern3_nxwg_price_unit_computed(self, continente_items):
        """price_unit = per_unit_price / weight = 0.45 / 0.09 = 5.0."""
        rows = _by_name(continente_items, "PIPOCAS P/MICRO.SALG. CNT 90G")
        assert all(item.price_unit == pytest.approx(5.0) for item in rows)

    def test_pattern3_nxwg_multiplier_stripped_weight_preserved(self, continente_items):
        """
        The NxWG multiplier '3*' must be stripped from raw_name.
        The per-unit weight token '90G' must be PRESERVED: 'PIPOCAS P/MICRO.SALG. CNT 90G'.
        A hypothetical '3*120G' variant correctly becomes a separate products row
        because '120G' ≠ '90G'.
        """
        names = _unique_names(continente_items)
        assert "PIPOCAS P/MICRO.SALG. CNT 90G" in names
        assert not any("3*" in name for name in names)

    # ── Single unit: inline price, weight extracted from name ─────────────────

    def test_single_unit_inline_price_weight_extracted(self, continente_items):
        """
        '(C) MIST PAN MONODOSE WAYUP 50G 0,99'
        Weight token '50G' → 0.05 kg; price_unit = 0.99 / 0.05 = 19.8.
        The token is PRESERVED in raw_name: 'MIST PAN MONODOSE WAYUP 50G'.
        """
        rows = _by_name(continente_items, "MIST PAN MONODOSE WAYUP 50G")
        assert len(rows) == 1
        assert rows[0].total_price == pytest.approx(0.99)
        assert rows[0].weight == pytest.approx(0.05)
        assert rows[0].price_unit == pytest.approx(19.8)

    def test_single_unit_weight_token_preserved_in_raw_name(self, continente_items):
        """
        The weight token '50G' must be PRESERVED in raw_name.
        A future '100G' variant of the same product would be a separate products row.
        """
        names = _unique_names(continente_items)
        assert "MIST PAN MONODOSE WAYUP 50G" in names

    # ── Single unit: price on next line ───────────────────────────────────────

    def test_single_unit_price_on_next_line(self, continente_items):
        """
        '(A) MANTG AMEND CRE WAYUP 1KG' / '4,99'
        Price is on the following OCR line; weight token '1KG' is PRESERVED
        in raw_name: 'MANTG AMEND CRE WAYUP 1KG'.
        price_unit = 4.99 / 1.0 = 4.99.
        """
        rows = _by_name(continente_items, "MANTG AMEND CRE WAYUP 1KG")
        assert len(rows) == 1
        assert rows[0].total_price == pytest.approx(4.99)
        assert rows[0].weight == pytest.approx(1.0)
        assert rows[0].price_unit == pytest.approx(4.99)

    # ── Single unit: no weight ────────────────────────────────────────────────

    def test_single_unit_no_weight(self, continente_items):
        """
        '(C) SNACK BAT OND C/SAL FORNO LAY S 1,69' / 'POUPANCA' / '0,70'
        No weight token; weight and price_unit must both be None.
        The POUPANCA discount (0,70) is now applied with gross_up=True:
          total_price = 1.69 + 0.70 = 2.39 (shelf/gross price)
          discount    = 0.70
          effective price charged = 2.39 - 0.70 = 1.69 (matches receipt)
        """
        rows = _by_name(continente_items, "SNACK BAT OND C/SAL FORNO LAY S")
        assert len(rows) == 1
        assert rows[0].total_price == pytest.approx(2.39)
        assert rows[0].discount == pytest.approx(0.70)
        assert rows[0].weight is None
        assert rows[0].price_unit is None

    # ── Discount line skipping ────────────────────────────────────────────────

    def test_poupanca_line_not_in_output(self, continente_items):
        """
        The fixture contains a 'POUPANCA' / '0,70' discount block.
        POUPANCA is consumed as a discount look-ahead (gross_up=True) and
        must not appear as a ParsedItem in the output.
        """
        names = _unique_names(continente_items)
        assert not any("POUPANCA" in name for name in names)

    # ── Category header skipping ──────────────────────────────────────────────

    def test_category_headers_ending_in_colon_skipped(self, continente_items):
        """
        Headers like 'Mercearia Salgada:' and 'Frutas e Legumes:' end with ':'
        and have no VAT prefix — they are layout labels, not items.
        """
        names = _unique_names(continente_items)
        assert not any(name.endswith(":") for name in names)

    # ── Pattern 2: decimal weight × €/kg, full 3-field form ──────────────────

    def test_pattern2_weight_kg_full_form(self, continente_items):
        """
        '(A) PIMENTO VERDE CNT KG' / '0,270 X 3,49 0,94'
        Full 3-field qty line: weight=0.270 kg, stated_rate=3.49, total=0.94.
        price_unit is computed from total/weight (not the receipt's stated rate)
        for consistency: compute_price_unit(0.94, 0.27) = 3.48.
        """
        rows = _by_name(continente_items, "PIMENTO VERDE CNT KG")
        assert len(rows) == 1
        assert rows[0].total_price == pytest.approx(0.94)
        assert rows[0].weight == pytest.approx(0.27)
        assert rows[0].price_unit == pytest.approx(3.48)

    # ── Pattern 2: decimal weight × €/kg, short form + 3rd line total ────────

    def test_pattern2_weight_kg_short_form_with_third_line_total(self, continente_items):
        """
        '(A) CLEMENTINA ORRI KG' / '0,550 X 2,49' / '1,37'
        Short 2-field qty line: total is on a separate third OCR line.
        price_unit = compute_price_unit(1.37, 0.55) = 2.49.
        """
        rows = _by_name(continente_items, "CLEMENTINA ORRI KG")
        assert len(rows) == 1
        assert rows[0].total_price == pytest.approx(1.37)
        assert rows[0].weight == pytest.approx(0.55)
        assert rows[0].price_unit == pytest.approx(2.49)

    # ── General guarantees ────────────────────────────────────────────────────

    def test_all_raw_names_are_uppercase(self, continente_items):
        """
        raw_name must always be uppercase. The unique product key is
        (raw_name, store) — mixed case would create duplicate product rows.
        """
        assert all(item.raw_name == item.raw_name.upper() for item in continente_items)

    def test_parse_items_returns_empty_list_when_no_items_section(self):
        """
        If the OCR text lacks 'IVA DESCRICAO' or 'TOTAL A PAGAR', the parser
        cannot delimit the items section and must return [] rather than crash.
        Returning [] lets processor.py handle it as a recoverable failure.
        """
        parser = ContinenteParser("CONTINENTE\nSEM SECAO DE ARTIGOS")
        assert parser.parse_items() == []


# ─────────────────────────────────────────────────────────────────────────────
# TestPingoDoceParser
# ─────────────────────────────────────────────────────────────────────────────

class TestPingoDoceParser:
    """
    Tests for PingoDoceParser using the real OCR fixture
    (tests/fixtures/pingo_doce_example.txt).

    All expected values were confirmed by running the parser against the
    fixture and recording the actual output — not derived by hand.

    Patterns covered by the fixture:
        Format B  — inline price, weight token (MOUSSE CHOC.PD 150G)
        Format B  — inline price, no weight (MANDARIN TANG 750)
        Format B  — inline price, weight glued to brand code (MIST VEG SALT PD400G)
        Format C  — price on next line + NU token (CAPS BUONDI DESC.10U)
        Format C  — price on next line, no weight (MED PESC CAB IGL0500)
        Format C  — price on next line + weight in name (IG LQ MA ME/L PD170G)
        Format A  — inline qty+price block, weight pattern (FRANGO PEITO)
        Format D  — short qty line + total on 3rd line (MANGA MATURADA)
        NxWG      — no trailing word boundary needed (IG 00% MO&B 4X170GPD)
        NU × qty  — NU units-per-pack combined with integer qty line
                    (OVO M/L AR LIV PD 6U 2 X 2,09 → 12 rows)
        VAT prefix 'C.' — period after letter is OCR noise; handled correctly
        Discount lines skipped (Poupança Imediata, parenthesised amounts)
        Category headers skipped (MERCEARIA + PET FOOD, TALHO, FRUTA, etc.)
    """

    # ── Date extraction ───────────────────────────────────────────────────────

    def test_parse_datetime_returns_correct_datetime(self, pingo_doce_parser):
        """
        Datetime is on the store header line:
        'C. Social: 33.808.115 EUR / Registo Produtor: 28/03/2026 20:12'
        Expected: 28 March 2026 at 20:12.
        """
        assert pingo_doce_parser.parse_datetime() == datetime(2026, 3, 28, 20, 12)

    def test_parse_datetime_iso_format_with_time(self):
        """
        ISO format YYYY-MM-DD HH:MM produced by Vision coordinate reconstruction.
        Both date and time must be captured.
        """
        parser = PingoDoceParser(
            "Pingo Doce\nC. Social: 33.808.115 EUR 2026-03-22 14:05\n"
            "Artigos\nE PRODUTO 1,00\nResumo"
        )
        assert parser.parse_datetime() == datetime(2026, 3, 22, 14, 5)

    def test_parse_datetime_iso_format_date_only(self):
        """
        ISO format YYYY-MM-DD with no time component — should default to 00:00.
        """
        parser = PingoDoceParser(
            "Pingo Doce\nC. Social: 33.808.115 EUR 2026-03-22\n"
            "Artigos\nE PRODUTO 1,00\nResumo"
        )
        assert parser.parse_datetime() == datetime(2026, 3, 22, 0, 0)

    def test_parse_datetime_raises_value_error_when_no_date_found(self):
        """
        If no date pattern (DD/MM/YYYY or YYYY-MM-DD) is found, parse_datetime()
        must raise ValueError so the caller handles it as a named failure,
        not a silent wrong date.
        """
        parser = PingoDoceParser("Pingo Doce\nArtigos\nE PRODUTO 1,00\nResumo")
        with pytest.raises(ValueError):
            parser.parse_datetime()

    # ── Item count ────────────────────────────────────────────────────────────

    def test_parse_items_total_count(self, pingo_doce_items):
        """
        The fixture yields 33 individual units across 10 distinct products.
        NxWG multipliers and NU tokens are STRIPPED from raw_name;
        standalone weight tokens are PRESERVED:
             1 × MOUSSE CHOC.PD 150G             (standalone weight preserved)
            10 × CAPS BUONDI DESC.               (NU stripped; preceding '.' kept)
             1 × FRANGO PEITO ATP PD             (till weight — raw_name unchanged)
             1 × MANDARIN TANG 750               (plain integer, not a weight)
             1 × MANGA MATURADA                  (till weight — raw_name unchanged)
             1 × MED PESC CAB IGL0500            (no weight)
             1 × MIST VEG SALT PD400G            (standalone weight preserved, glued)
             4 × IG 00% MO&B 170GPD             (NxWG multiplier '4X' stripped, '170G' preserved)
             1 × IG LQ MA ME/L PD170G            (standalone weight preserved, glued)
            12 × OVO M/L AR LIV PD              (NU '6U' stripped, qty=2)
        """
        assert len(pingo_doce_items) == 33

    # ── Format B: inline price, standalone weight token ───────────────────────

    def test_format_b_inline_price_with_weight(self, pingo_doce_items):
        """
        'E MOUSSE CHOC.PD 150G 1.29'
        Last token '1.29' uses a period decimal (OCR misread variant).
        '150G' is a standalone weight token → 0.15 kg.
        The token is PRESERVED in raw_name: 'MOUSSE CHOC.PD 150G'.
        price_unit = compute_price_unit(1.29, 0.15) = 8.6.
        """
        rows = _by_name(pingo_doce_items, "MOUSSE CHOC.PD 150G")
        assert len(rows) == 1
        assert rows[0].total_price == pytest.approx(1.29)
        assert rows[0].weight == pytest.approx(0.15)
        assert rows[0].price_unit == pytest.approx(8.6)

    # ── Format B: inline price, no weight ────────────────────────────────────

    def test_format_b_inline_price_pure_integer_in_name_not_a_weight(self, pingo_doce_items):
        """
        'C MANDARIN TANG 750 1,99'
        '750' is a plain integer with no unit suffix — not a weight.
        weight and price_unit must be None; '750' stays in raw_name.
        """
        rows = _by_name(pingo_doce_items, "MANDARIN TANG 750")
        assert len(rows) == 1
        assert rows[0].total_price == pytest.approx(1.99)
        assert rows[0].weight is None
        assert rows[0].price_unit is None

    # ── Format B: inline price, weight token glued to brand code ─────────────

    def test_format_b_weight_token_glued_to_brand_suffix(self, pingo_doce_items):
        """
        'C MIST VEG SALT PD400G 1,29'
        '400G' is glued to 'PD' (brand suffix) with no space.
        extract_weight_from_name must still find '400G' → 0.4 kg, and the
        full token is PRESERVED in raw_name: 'MIST VEG SALT PD400G'.
        price_unit = compute_price_unit(1.29, 0.4) = 3.23.
        """
        rows = _by_name(pingo_doce_items, "MIST VEG SALT PD400G")
        assert len(rows) == 1
        assert rows[0].weight == pytest.approx(0.4)
        assert rows[0].price_unit == pytest.approx(3.23)

    # ── Format C: price on next line + NU token ───────────────────────────────

    def test_format_c_nu_token_emits_correct_row_count(self, pingo_doce_items):
        """
        'E CAPS BUONDI DESC.10U' / '4,69'
        NU token '10U' → 10 individual rows (one per capsule unit).
        The NU suffix is STRIPPED from raw_name; the preceding '.' is preserved:
        'CAPS BUONDI DESC.'.
        """
        rows = _by_name(pingo_doce_items, "CAPS BUONDI DESC.")
        assert len(rows) == 10

    def test_format_c_nu_per_unit_price(self, pingo_doce_items):
        """Per-unit price = total / N = 4.69 / 10 = 0.469."""
        rows = _by_name(pingo_doce_items, "CAPS BUONDI DESC.")
        assert all(item.total_price == pytest.approx(0.469) for item in rows)

    def test_format_c_nu_token_stripped_from_raw_name(self, pingo_doce_items):
        """
        '10U' must be STRIPPED from raw_name. The preceding '.' is preserved,
        giving 'CAPS BUONDI DESC.' as the final raw_name.
        This distinguishes 'CAPS BUONDI DESC.' from a hypothetical name with
        no NU token at all, while still grouping all 10-capsule purchases.
        """
        names = _unique_names(pingo_doce_items)
        assert "CAPS BUONDI DESC." in names
        assert not any(name.endswith("10U") for name in names)

    # ── Format A: inline qty+price block, weight (decimal) pattern ───────────

    def test_format_a_inline_qty_block_weight_pattern(self, pingo_doce_items):
        """
        'C FRANGO PEITO ATP PD 0,746 X 6,59 4,92'
        Full qty+price block at the end of the line.
        qty_or_weight='0,746' contains a comma → decimal weight (kg).
        price_unit = compute_price_unit(4.92, 0.746) = 6.60.
        """
        rows = _by_name(pingo_doce_items, "FRANGO PEITO ATP PD")
        assert len(rows) == 1
        assert rows[0].total_price == pytest.approx(4.92)
        assert rows[0].weight == pytest.approx(0.746)
        assert rows[0].price_unit == pytest.approx(6.60)

    # ── Format D: short qty line + total on 3rd line ─────────────────────────

    def test_format_d_short_qty_with_third_line_total(self, pingo_doce_items):
        """
        'C MANGA MATURADA' / '1,005 X 2,99' / '3,00'
        Short 2-field qty line followed by total on a third line.
        weight=1.005 kg; price_unit = compute_price_unit(3.00, 1.005) = 2.99.
        """
        rows = _by_name(pingo_doce_items, "MANGA MATURADA")
        assert len(rows) == 1
        assert rows[0].total_price == pytest.approx(3.00)
        assert rows[0].weight == pytest.approx(1.005)
        assert rows[0].price_unit == pytest.approx(2.99)

    # ── Format C: price on next line, no weight ───────────────────────────────

    def test_format_c_price_on_next_line_no_weight(self, pingo_doce_items):
        """
        'C MED PESC CAB IGL0500' / '10,69'
        'IGL0500' ends in a number but has no weight unit (G, KG, etc.) —
        must not be treated as a weight. weight and price_unit must be None.
        """
        rows = _by_name(pingo_doce_items, "MED PESC CAB IGL0500")
        assert len(rows) == 1
        assert rows[0].total_price == pytest.approx(10.69)
        assert rows[0].weight is None
        assert rows[0].price_unit is None

    # ── NxWG without trailing word boundary ──────────────────────────────────

    def test_nxwg_glued_brand_suffix_no_trailing_boundary(self, pingo_doce_items):
        """
        'C. IG 00% MO&B 4X170GPD 1,39'
        The VAT prefix 'C.' (with OCR noise period) is stripped correctly.
        NxWG token '4X170G' is immediately followed by 'PD' (no space).
        The Pingo Doce NxWG regex has no trailing \\b so it still matches.
        The multiplier '4X' is stripped; weight '170G' and brand suffix 'PD'
        are preserved in raw_name: 'IG 00% MO&B 170GPD'.
        Emits 4 rows; weight=0.17 kg per unit.
        """
        rows = _by_name(pingo_doce_items, "IG 00% MO&B 170GPD")
        assert len(rows) == 4
        assert all(item.total_price == pytest.approx(0.3475) for item in rows)
        assert all(item.weight == pytest.approx(0.17) for item in rows)
        assert all(item.price_unit == pytest.approx(2.04) for item in rows)

    def test_nxwg_multiplier_stripped_weight_preserved(self, pingo_doce_items):
        """
        The NxWG multiplier '4X' must be STRIPPED from raw_name.
        The per-unit weight token '170G' must remain: 'IG 00% MO&B 170GPD'.
        A hypothetical '6X170GPD' pack correctly becomes a separate row because
        the pack count changes, but the weight-per-unit stays the same.
        """
        names = _unique_names(pingo_doce_items)
        assert "IG 00% MO&B 170GPD" in names
        assert not any("4X" in name for name in names)

    # ── Format C: price on next line + standalone weight in name ─────────────

    def test_format_c_price_on_next_line_with_weight_in_name(self, pingo_doce_items):
        """
        'C IG LQ MA ME/L PD170G' / '0,37'
        '170G' is a standalone weight token (not NxWG — no X).
        weight=0.17 kg; price_unit = compute_price_unit(0.37, 0.17) = 2.18.
        The token is PRESERVED in raw_name: 'IG LQ MA ME/L PD170G'.
        """
        rows = _by_name(pingo_doce_items, "IG LQ MA ME/L PD170G")
        assert len(rows) == 1
        assert rows[0].total_price == pytest.approx(0.37)
        assert rows[0].weight == pytest.approx(0.17)
        assert rows[0].price_unit == pytest.approx(2.18)

    # ── NU × integer qty ──────────────────────────────────────────────────────

    def test_nu_multiplied_by_integer_qty(self, pingo_doce_items):
        """
        'C OVO M/L AR LIV PD 6U 2 X 2,09 6,27'
        Inline qty block: qty_packs=2, units_per_pack=6 (from '6U').
        Total rows = 2 × 6 = 12.
        Per-unit price = round_half_up(2.09 / 6, 4) = 0.3483.
        The NU token '6U' is STRIPPED from raw_name: 'OVO M/L AR LIV PD'.
        """
        rows = _by_name(pingo_doce_items, "OVO M/L AR LIV PD")
        assert len(rows) == 12
        assert all(item.total_price == pytest.approx(0.3483) for item in rows)

    def test_nu_token_stripped_from_ovo_raw_name(self, pingo_doce_items):
        """
        '6U' must be STRIPPED from raw_name: 'OVO M/L AR LIV PD'.
        The NU token encodes pack size; its removal is the same design
        decision as treating multiple-unit buys as N separate rows.
        """
        names = _unique_names(pingo_doce_items)
        assert "OVO M/L AR LIV PD" in names
        assert not any(name.endswith("6U") for name in names)

    # ── Discount and category line skipping ───────────────────────────────────

    def test_poupanca_discount_lines_not_in_output(self, pingo_doce_items):
        """
        The fixture has several 'Poupança Imediata' lines and parenthesised
        amounts like '(1,50)'. They have no VAT prefix and are automatically
        skipped — retail prices are stored as printed, discounts not tracked.
        """
        names = _unique_names(pingo_doce_items)
        assert not any("POUPAN" in name.upper() for name in names)

    def test_category_headers_not_in_output(self, pingo_doce_items):
        """
        Category headers (MERCEARIA + PET FOOD, TALHO, FRUTA, CONGELADOS,
        PRODUTOS LACTEOS, OVOS) have no VAT prefix — they are skipped by the
        single VAT-prefix rule that governs the entire item parsing loop.
        """
        names = _unique_names(pingo_doce_items)
        for header in ("TALHO", "FRUTA", "CONGELADOS", "OVOS"):
            assert header not in names

    # ── General guarantees ────────────────────────────────────────────────────

    def test_all_raw_names_are_uppercase(self, pingo_doce_items):
        """raw_names must be uppercase for consistent (raw_name, store) lookups."""
        assert all(item.raw_name == item.raw_name.upper() for item in pingo_doce_items)

    def test_parse_items_returns_empty_list_when_no_items_section(self):
        """
        If 'Artigos' or 'Resumo' anchors are absent, the parser cannot find
        the items section and must return [] rather than crash.
        """
        parser = PingoDoceParser("Pingo Doce\nSEM ARTIGOS NEM RESUMO")
        assert parser.parse_items() == []


# ─────────────────────────────────────────────────────────────────────────────
# TestContinenteColumnLayout
#
# This test class verifies that ContinenteParser correctly handles OCR text
# that has been repaired by ocr/layout.py.
#
# PROBLEM REPRODUCED:
#   On Continente receipts with a two-column layout, Google Vision's auto-merge
#   occasionally places a right-column total on the NEXT text line instead of
#   on the same line as its quantity expression:
#
#     BROKEN Vision output:
#       (A) CLEMENTINA
#       1,015 X 2,49          ← no total here (total slipped to wrong line)
#       (A) UVA ROS/PR S/GR SWEET VALE ROSA
#       2,53                  ← orphan total; parser cannot associate it
#       3,29
#
#     FIXED by layout.py (coordinate reconstruction):
#       (A) CLEMENTINA
#       1,015 X 2,49 2,53     ← total now on the same line as qty expression
#       (A) UVA ROS/PR S/GR SWEET VALE ROSA
#       3,29
#
#   The fixture tests/fixtures/continente_column_layout.txt contains the FIXED
#   (reconstructed) form — what the parser receives after layout.py has run.
#   These tests verify that the parser handles it correctly.
#
# WHY TEST THE FIXED FORM (NOT THE BROKEN FORM):
#   The parser tests are unit tests of parser logic.  Testing the broken form
#   would be testing a failure mode of the OCR layer, not the parser.
#   The OCR layer's reconstruction is covered by tests/test_layout.py.
#   Testing the fixed form here closes the integration gap: layout.py produces
#   the right text → parser handles it correctly.
# ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def column_layout_parser() -> ContinenteParser:
    """ContinenteParser instance built from the column-layout fixture."""
    return ContinenteParser(_read_fixture("continente_column_layout.txt"))


@pytest.fixture(scope="module")
def column_layout_items(column_layout_parser: ContinenteParser) -> list[ParsedItem]:
    """Parsed items from the column-layout fixture, computed once for the module."""
    return column_layout_parser.parse_items()


class TestContinenteColumnLayout:
    """
    Tests for ContinenteParser using the column-layout fixture
    (tests/fixtures/continente_column_layout.txt).

    This fixture represents the FIXED (post-reconstruction) OCR text for the
    specific Continente column-split failure case described in the project docs.

    Items in the fixture:
        MANGA            — single item, price on next line, no weight
        CLEMENTINA       — Pattern 2: full qty line (weight × €/kg × total on one line)
        UVA ROS/PR ...   — single item, price on next line, no weight
        DESCONTO DIRETO  — skipped (discount line)
        0,45             — skipped (discount amount, no VAT prefix)
    """

    def test_correct_item_count(self, column_layout_items):
        """
        The fixture produces exactly 3 items: MANGA, CLEMENTINA, and UVA.
        DESCONTO DIRETO and its amount (0,45) are consumed as a discount
        look-ahead for MANGA and do not become ParsedItems.
        """
        assert len(column_layout_items) == 3

    def test_manga_parsed_correctly(self, column_layout_items):
        """
        MANGA has no weight token and no quantity line — just a price on the
        next OCR line (2,21), followed by 'DESCONTO DIRETO' / '0,45'.
        The discount is applied with gross_up=True:
          total_price = 2.21 + 0.45 = 2.66 (shelf/gross price)
          discount    = 0.45
          effective price charged = 2.66 - 0.45 = 2.21 (matches receipt)
        """
        rows = _by_name(column_layout_items, "MANGA")
        assert len(rows) == 1
        assert rows[0].total_price == pytest.approx(2.66)
        assert rows[0].discount == pytest.approx(0.45)
        assert rows[0].weight is None
        assert rows[0].price_unit is None

    def test_clementina_full_qty_line_parsed_correctly(self, column_layout_items):
        """
        The key test: '1,015 X 2,49 2,53' is a full 3-field qty line produced
        by layout.py joining the left-column expression with the right-column
        total.  The parser must match it via _RE_QTY_LINE_FULL and return:
            weight=1.015, price_unit=2.49, total_price=2.53.
        """
        rows = _by_name(column_layout_items, "CLEMENTINA")
        assert len(rows) == 1
        assert rows[0].total_price == pytest.approx(2.53)
        assert rows[0].weight == pytest.approx(1.015)
        assert rows[0].price_unit == pytest.approx(2.49)

    def test_uva_parsed_correctly(self, column_layout_items):
        """
        UVA ROS/PR S/GR SWEET VALE ROSA has its price on the next line (3,29).
        Must be parsed as a single item, no weight.
        """
        rows = _by_name(column_layout_items, "UVA ROS/PR S/GR SWEET VALE ROSA")
        assert len(rows) == 1
        assert rows[0].total_price == pytest.approx(3.29)
        assert rows[0].weight is None
        assert rows[0].price_unit is None

    def test_desconto_direto_not_in_output(self, column_layout_items):
        """DESCONTO DIRETO is a discount marker — it must be skipped entirely."""
        names = _unique_names(column_layout_items)
        assert not any("DESCONTO" in name for name in names)

    def test_all_raw_names_are_uppercase(self, column_layout_items):
        """All raw_names must be uppercase for consistent product table lookups."""
        assert all(item.raw_name == item.raw_name.upper() for item in column_layout_items)


# ─────────────────────────────────────────────────────────────────────────────
# TestWeightFromName
#
# Verifies that ParsedItem.weight_from_name is set correctly across all item
# patterns in both parsers.
#
# Business rule:
#   weight_from_name=True  → weight was extracted from a token embedded in
#                            the product name (e.g. "400G", "1KG", NxWG "4X160G").
#                            These are canonical per-unit package weights — fixed
#                            per product, not per purchase. The repository uses
#                            this flag to auto-populate products.weight at receipt
#                            processing time so that --enrich can later derive
#                            purchase.price_unit for items where the weight was
#                            absent at parse time.
#
#   weight_from_name=False → weight came from a till measurement on the receipt
#                            qty/price line (e.g. CLEMENTINA 1,015 × 2,49 — the
#                            actual weighed amount at the till, variable per purchase),
#                            from a NU-only token (quantity, no weight), or the item
#                            had no weight information at all.
#
# WHY A SEPARATE TEST CLASS:
#   weight_from_name is a cross-cutting invariant across both parsers and all
#   item patterns. A dedicated class makes the contract immediately visible and
#   easy to extend when new store parsers or item formats are added.
# ─────────────────────────────────────────────────────────────────────────────

class TestWeightFromName:
    """
    Tests that ParsedItem.weight_from_name is True exactly when weight was
    extracted from a token in the product name, and False in all other cases.
    """

    # ── Continente: weight_from_name = True ──────────────────────────────────

    def test_continente_nxwg_weight_is_from_name(self, continente_items):
        """
        PIPOCAS P/MICRO.SALG. CNT 90G — NxWG token '3*90G' in name; multiplier
        stripped, weight token '90G' preserved in raw_name → canonical.
        All 3 rows must have weight_from_name=True.
        """
        rows = _by_name(continente_items, "PIPOCAS P/MICRO.SALG. CNT 90G")
        assert all(item.weight_from_name is True for item in rows)

    def test_continente_standalone_weight_in_name_is_from_name(self, continente_items):
        """
        MIST PAN MONODOSE WAYUP 50G — standalone '50G' token in name → canonical.
        """
        rows = _by_name(continente_items, "MIST PAN MONODOSE WAYUP 50G")
        assert len(rows) == 1
        assert rows[0].weight_from_name is True

    def test_continente_price_on_next_line_weight_in_name_is_from_name(self, continente_items):
        """
        MANTG AMEND CRE WAYUP 1KG — '1KG' token in name, price on next OCR line → canonical.
        """
        rows = _by_name(continente_items, "MANTG AMEND CRE WAYUP 1KG")
        assert len(rows) == 1
        assert rows[0].weight_from_name is True

    # ── Continente: weight_from_name = False (till measurement) ──────────────

    def test_continente_till_weight_full_form_is_not_from_name(self, continente_items):
        """
        PIMENTO VERDE CNT KG — decimal weight from qty line ('0,270 X 3,49 0,94').
        The 0.270 kg is the actual weighed amount at the till.
        weight_from_name must be False.
        """
        rows = _by_name(continente_items, "PIMENTO VERDE CNT KG")
        assert len(rows) == 1
        assert rows[0].weight_from_name is False

    def test_continente_till_weight_short_form_is_not_from_name(self, continente_items):
        """
        CLEMENTINA ORRI KG — decimal weight from a short qty line + 3rd-line total.
        Till measurement; weight_from_name must be False.
        """
        rows = _by_name(continente_items, "CLEMENTINA ORRI KG")
        assert len(rows) == 1
        assert rows[0].weight_from_name is False

    # ── Continente: weight_from_name = False (no weight) ─────────────────────

    def test_continente_no_weight_item_is_not_from_name(self, continente_items):
        """
        SNACK BAT OND C/SAL FORNO LAY S — no weight token anywhere.
        weight is None; weight_from_name must be False.
        """
        rows = _by_name(continente_items, "SNACK BAT OND C/SAL FORNO LAY S")
        assert len(rows) == 1
        assert rows[0].weight is None
        assert rows[0].weight_from_name is False

    # ── Pingo Doce: weight_from_name = True ──────────────────────────────────

    def test_pingo_doce_standalone_weight_in_name_is_from_name(self, pingo_doce_items):
        """
        MOUSSE CHOC.PD 150G — standalone '150G' token in name → canonical.
        """
        rows = _by_name(pingo_doce_items, "MOUSSE CHOC.PD 150G")
        assert len(rows) == 1
        assert rows[0].weight_from_name is True

    def test_pingo_doce_weight_glued_to_brand_suffix_is_from_name(self, pingo_doce_items):
        """
        MIST VEG SALT PD400G — weight token '400G' glued to brand code in name → canonical.
        """
        rows = _by_name(pingo_doce_items, "MIST VEG SALT PD400G")
        assert len(rows) == 1
        assert rows[0].weight_from_name is True

    def test_pingo_doce_nxwg_weight_is_from_name(self, pingo_doce_items):
        """
        IG 00% MO&B 170GPD — NxWG token '4X170GPD' in name; multiplier
        stripped, weight token '170G' preserved in raw_name → canonical.
        All 4 rows must have weight_from_name=True.
        """
        rows = _by_name(pingo_doce_items, "IG 00% MO&B 170GPD")
        assert all(item.weight_from_name is True for item in rows)

    def test_pingo_doce_standalone_weight_with_next_line_price_is_from_name(self, pingo_doce_items):
        """
        IG LQ MA ME/L PD170G — standalone '170G' token in name (not NxWG), price on next line → canonical.
        """
        rows = _by_name(pingo_doce_items, "IG LQ MA ME/L PD170G")
        assert len(rows) == 1
        assert rows[0].weight_from_name is True

    # ── Pingo Doce: weight_from_name = False (till measurement) ──────────────

    def test_pingo_doce_inline_till_weight_is_not_from_name(self, pingo_doce_items):
        """
        FRANGO PEITO ATP PD — decimal weight from inline qty block ('0,746 X 6,59 4,92').
        Actual weighed amount at the till; weight_from_name must be False.
        """
        rows = _by_name(pingo_doce_items, "FRANGO PEITO ATP PD")
        assert len(rows) == 1
        assert rows[0].weight_from_name is False

    def test_pingo_doce_short_qty_till_weight_is_not_from_name(self, pingo_doce_items):
        """
        MANGA MATURADA — decimal weight from short qty line + 3rd-line total.
        Till measurement; weight_from_name must be False.
        """
        rows = _by_name(pingo_doce_items, "MANGA MATURADA")
        assert len(rows) == 1
        assert rows[0].weight_from_name is False

    # ── Pingo Doce: weight_from_name = False (NU only or no weight) ──────────

    def test_pingo_doce_nu_only_item_is_not_from_name(self, pingo_doce_items):
        """
        CAPS BUONDI DESC. — NU token '10U' stripped; preceding '.' kept.
        weight is None; weight_from_name must be False.
        """
        rows = _by_name(pingo_doce_items, "CAPS BUONDI DESC.")
        assert rows[0].weight is None
        assert rows[0].weight_from_name is False

    def test_pingo_doce_no_weight_item_is_not_from_name(self, pingo_doce_items):
        """
        MANDARIN TANG 750 — '750' has no unit suffix, not a weight token.
        weight is None; weight_from_name must be False.
        """
        rows = _by_name(pingo_doce_items, "MANDARIN TANG 750")
        assert len(rows) == 1
        assert rows[0].weight is None
        assert rows[0].weight_from_name is False

    def test_pingo_doce_nu_with_qty_is_not_from_name(self, pingo_doce_items):
        """
        OVO M/L AR LIV PD — NU '6U' stripped; no weight token in name.
        weight is None; weight_from_name must be False.
        """
        rows = _by_name(pingo_doce_items, "OVO M/L AR LIV PD")
        assert rows[0].weight is None
        assert rows[0].weight_from_name is False

