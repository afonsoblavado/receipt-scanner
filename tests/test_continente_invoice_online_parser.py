"""
tests/test_continente_invoice_online_parser.py

Unit tests for ContinenteInvoiceOnlineParser.

─── TEST STRATEGY ────────────────────────────────────────────────────────────

The parser is tested exclusively through its public interface: parse_datetime(),
parse_total(), and parse_items(). Private helpers (_peek_discount_line, etc.)
are not called directly — their behaviour is fully covered by the items tests,
which is the same strategy used for ContinenteParser in test_parsers.py.

The fixture text (tests/fixtures/continente_invoice_online_example.txt)
represents what pdfplumber.extract_text() would produce from the Continente
"Fatura Recibo" invoice attached during the design session (order dated
10/05/2026, 17 line items producing 43 individual purchase rows).

Expected values were derived by manually tracing the parser logic against the
fixture text — NOT by running the parser and asserting its current output.
This ensures tests catch regressions rather than codifying bugs.

─── WHAT IS TESTED ───────────────────────────────────────────────────────────

  TestContinenteInvoiceOnlineParserDate     — parse_date() extracts correctly
  TestContinenteInvoiceOnlineParserTotal    — parse_total() extracts correctly
  TestContinenteInvoiceOnlineParserItems    — parse_items() count + spot-checks
  TestContinenteInvoiceOnlineParserDiscount — _RE_DESCONTO_POUPANCA_INVOICE regex

Each fixture value is documented inline so future readers can verify it
against the invoice without re-running the parser.
"""

from datetime import datetime
from pathlib import Path

import pytest

from parsers.continente_parser import ContinenteParser as ContinenteInvoiceOnlineParser

# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------

_FIXTURES_DIR = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="module")
def invoice_text() -> str:
    """
    Load the Continente online invoice fixture once per test module.

    scope="module" avoids re-reading the file on every test function, which
    matters when there are many spot-check tests hitting the same fixture.
    """
    return (_FIXTURES_DIR / "continente_invoice_online_example.txt").read_text(
        encoding="utf-8"
    )


# ---------------------------------------------------------------------------
# Date parsing
# ---------------------------------------------------------------------------

class TestContinenteInvoiceOnlineParserDate:
    """parse_datetime() must find DD/MM/YYYY HH:MM on the 'Nro:FR ...' invoice header line."""

    def test_parse_datetime_correct(self, invoice_text):
        # The fixture header contains: "Nro:FR AAB897/110208 10/05/2026 18:49"
        # Expected: 10 May 2026 at 18:49.
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        assert parser.parse_datetime() == datetime(2026, 5, 10, 18, 49)

    def test_parse_datetime_raises_on_missing(self):
        # A text with no date must raise ValueError, not return None.
        parser = ContinenteInvoiceOnlineParser("MODELO CONTINENTE HIPERMERCADOS\nIVA DESCRICAO\nTOTAL A PAGAR")
        with pytest.raises(ValueError):
            parser.parse_datetime()


# ---------------------------------------------------------------------------
# Total parsing
# ---------------------------------------------------------------------------

class TestContinenteInvoiceOnlineParserTotal:
    """parse_total() must extract the grand total from 'TOTAL A PAGAR 54,93'."""

    def test_parse_total_correct(self, invoice_text):
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        assert parser.parse_total() == pytest.approx(54.93)

    def test_parse_total_returns_none_when_missing(self):
        parser = ContinenteInvoiceOnlineParser("MODELO CONTINENTE\nIVA DESCRICAO\n")
        assert parser.parse_total() is None


# ---------------------------------------------------------------------------
# Item parsing — count and structural assertions
# ---------------------------------------------------------------------------

class TestContinenteInvoiceOnlineParserItems:
    """parse_items() end-to-end coverage across all invoice item patterns."""

    # ------------------------------------------------------------------
    # Count
    # ------------------------------------------------------------------

    def test_total_item_count(self, invoice_text):
        # 17 distinct receipt lines produce 43 individual purchase rows:
        #   2  ATUM POSTA NATURAL (qty=2)
        #   2  GB PALMOL (qty=2)
        #   5  IOG LIQ +PROT (qty=5)
        #   4  IOG LIQ SKYR MOR (4X160G → 4 rows)
        #  12  BEB VEG SOJA (qty=12)
        #   1  PTN CHAMPO
        #   1  ESPARGUETE INTEGRAL
        #   1  FUSILLI INTEGRAL
        #   1  MANGA
        #   1  CLEMENTINA
        #   1  BANANA
        #   1  BATATA DOCE POLPA LARANJA
        #   1  PAO RUSTICO CENTEIO
        #   1  SOPA DE AGRIAO
        #   4  SEITAN BIOLOGICO (qty=4)
        #   4  SACOS RECICLADOS (qty=4)
        #   1  SERVICO DE ENTREGA
        # Total: 43
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        assert len(parser.parse_items()) == 43

    def test_store_is_continente(self, invoice_text):
        # Online invoices share the same store value as physical receipts so
        # the same products table covers both purchase channels.
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        assert parser.store == "continente"

    # ------------------------------------------------------------------
    # Pattern 1 — integer quantity × unit price, with discount
    # (ATUM POSTA NATURAL CNTEQ 85G: 2 × 0.89, Desconto/Poupanca 0.20)
    # gross_up: each unit's gross price = 0.89 + 0.20/2 = 0.99
    # ------------------------------------------------------------------

    def test_integer_qty_with_discount_count(self, invoice_text):
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        items = [i for i in parser.parse_items() if i.raw_name == "ATUM POSTA NATURAL CNTEQ 85G"]
        assert len(items) == 2

    def test_integer_qty_gross_price(self, invoice_text):
        # Gross price = net printed (0.89) + per-unit share of discount (0.10)
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        items = [i for i in parser.parse_items() if i.raw_name == "ATUM POSTA NATURAL CNTEQ 85G"]
        assert all(i.total_price == pytest.approx(0.99) for i in items)

    def test_integer_qty_per_unit_discount(self, invoice_text):
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        items = [i for i in parser.parse_items() if i.raw_name == "ATUM POSTA NATURAL CNTEQ 85G"]
        assert all(i.discount == pytest.approx(0.10) for i in items)

    def test_integer_qty_weight_from_name(self, invoice_text):
        # "85G" in the name → weight = 0.085 kg (extracted from the name token)
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        items = [i for i in parser.parse_items() if i.raw_name == "ATUM POSTA NATURAL CNTEQ 85G"]
        assert all(i.weight == pytest.approx(0.085) for i in items)
        assert all(i.weight_from_name for i in items)

    # ------------------------------------------------------------------
    # Pattern 1 — large quantity, no discount
    # (BEB VEG SOJA CNT EQ 1L: 12 × 0.79)
    # ------------------------------------------------------------------

    def test_large_qty_count(self, invoice_text):
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        items = [i for i in parser.parse_items() if i.raw_name == "BEB VEG SOJA CNT EQ 1L"]
        assert len(items) == 12

    def test_large_qty_price_and_weight(self, invoice_text):
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        items = [i for i in parser.parse_items() if i.raw_name == "BEB VEG SOJA CNT EQ 1L"]
        assert all(i.total_price == pytest.approx(0.79) for i in items)
        # "1L" in name → 1.0 kg
        assert all(i.weight == pytest.approx(1.0) for i in items)
        assert all(i.discount == pytest.approx(0.0) for i in items)

    # ------------------------------------------------------------------
    # Pattern 2 — decimal weight × €/kg, with discount
    # (MANGA: 0.535 kg × 2.60 €/kg = 1.39, Desconto/Poupanca 0.21)
    # gross_up: gross price = 1.39 + 0.21 = 1.60
    # ------------------------------------------------------------------

    def test_weight_pattern_count(self, invoice_text):
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        items = [i for i in parser.parse_items() if i.raw_name == "MANGA"]
        assert len(items) == 1

    def test_weight_pattern_gross_price(self, invoice_text):
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        items = [i for i in parser.parse_items() if i.raw_name == "MANGA"]
        assert items[0].total_price == pytest.approx(1.60)

    def test_weight_pattern_discount(self, invoice_text):
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        items = [i for i in parser.parse_items() if i.raw_name == "MANGA"]
        assert items[0].discount == pytest.approx(0.21)

    def test_weight_pattern_weight(self, invoice_text):
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        items = [i for i in parser.parse_items() if i.raw_name == "MANGA"]
        assert items[0].weight == pytest.approx(0.535)
        # weight came from the qty line (till measurement), not from the name
        assert not items[0].weight_from_name

    # ------------------------------------------------------------------
    # Pattern 2 — decimal weight, no discount (CLEMENTINA)
    # ------------------------------------------------------------------

    def test_weight_pattern_no_discount(self, invoice_text):
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        items = [i for i in parser.parse_items() if i.raw_name == "CLEMENTINA"]
        assert len(items) == 1
        assert items[0].total_price == pytest.approx(1.20)
        assert items[0].weight == pytest.approx(0.482)
        assert items[0].discount == pytest.approx(0.0)

    # ------------------------------------------------------------------
    # Pattern 3 — NxWG embedded in name, no discount
    # (IOG LIQ SKYR MOR 4X160G CNT EQ 2,09 → 4 rows, multiplier stripped)
    # ------------------------------------------------------------------

    def test_nxwg_in_name_count(self, invoice_text):
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        # After stripping the "4X" multiplier, "160G" is preserved in raw_name.
        items = [i for i in parser.parse_items() if "SKYR" in i.raw_name]
        assert len(items) == 4

    def test_nxwg_multiplier_stripped_weight_preserved(self, invoice_text):
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        items = [i for i in parser.parse_items() if "SKYR" in i.raw_name]
        # "4X" must be gone; "160G" must remain for distinct SKU identification.
        assert all("4X" not in i.raw_name for i in items)
        assert all("160G" in i.raw_name for i in items)

    def test_nxwg_per_unit_price(self, invoice_text):
        # 2.09 / 4 = 0.5225, rounded half-up to 4 d.p.
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        items = [i for i in parser.parse_items() if "SKYR" in i.raw_name]
        assert all(i.total_price == pytest.approx(0.5225) for i in items)
        assert all(i.discount == pytest.approx(0.0) for i in items)

    # ------------------------------------------------------------------
    # Single-unit inline price, no discount (ESPARGUETE — no weight unit)
    # ------------------------------------------------------------------

    def test_single_unit_no_weight(self, invoice_text):
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        items = [i for i in parser.parse_items() if "ESPARGUETE" in i.raw_name]
        assert len(items) == 1
        assert items[0].total_price == pytest.approx(1.09)
        assert items[0].weight is None
        assert items[0].price_unit is None

    # ------------------------------------------------------------------
    # Single-unit inline price with weight in name (FUSILLI 500G)
    # ------------------------------------------------------------------

    def test_single_unit_with_weight_in_name(self, invoice_text):
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        items = [i for i in parser.parse_items() if "FUSILLI" in i.raw_name]
        assert len(items) == 1
        assert items[0].total_price == pytest.approx(1.09)
        assert items[0].weight == pytest.approx(0.5)
        assert items[0].weight_from_name

    # ------------------------------------------------------------------
    # Delivery service: SERVICO DE ENTREGA
    # Net price = 0.00; full delivery cost comped as a 6.99 discount.
    # With gross_up=True: total_price = 6.99, discount = 6.99, effective = 0.00.
    # Business rule: save as a real purchase so spend history is complete.
    # ------------------------------------------------------------------

    def test_delivery_service_count(self, invoice_text):
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        items = [i for i in parser.parse_items() if i.raw_name == "SERVICO DE ENTREGA"]
        assert len(items) == 1

    def test_delivery_service_gross_total_price(self, invoice_text):
        # total_price stores the gross (shelf) price — the full delivery charge.
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        items = [i for i in parser.parse_items() if i.raw_name == "SERVICO DE ENTREGA"]
        assert items[0].total_price == pytest.approx(6.99)

    def test_delivery_service_discount(self, invoice_text):
        # The full delivery charge was discounted, so discount == total_price.
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        items = [i for i in parser.parse_items() if i.raw_name == "SERVICO DE ENTREGA"]
        assert items[0].discount == pytest.approx(6.99)

    def test_delivery_service_effective_price_is_zero(self, invoice_text):
        # effective_price = total_price - discount = 0.00 (free delivery)
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        items = [i for i in parser.parse_items() if i.raw_name == "SERVICO DE ENTREGA"]
        assert items[0].total_price - items[0].discount == pytest.approx(0.0, abs=0.01)

    # ------------------------------------------------------------------
    # Receipt-level total match
    # ------------------------------------------------------------------

    def test_effective_total_matches_receipt(self, invoice_text):
        # sum(total_price - discount) across all 43 rows must equal TOTAL A PAGAR.
        parser = ContinenteInvoiceOnlineParser(invoice_text)
        items = parser.parse_items()
        effective = round(sum(i.total_price - i.discount for i in items), 2)
        assert effective == pytest.approx(54.93, abs=0.02)


# ---------------------------------------------------------------------------
# Discount regex — unit tests for _RE_DESCONTO_POUPANCA_INVOICE
# ---------------------------------------------------------------------------

class TestContinenteInvoiceOnlineParserDiscount:
    """
    Unit-test the invoice discount regex in isolation.

    WHY TEST THE REGEX DIRECTLY:
        The regex is the only piece of new logic added by this class.
        Direct regex tests make it immediately obvious if a character-encoding
        variant (ç vs c) or spacing difference breaks the match, without having
        to construct a full fixture line for each variant.
    """

    # Use any fixture text — we only need an instance to access the class regex.
    @pytest.fixture
    def parser(self):
        return ContinenteInvoiceOnlineParser("")

    def test_matches_standard_cedilla(self, parser):
        m = parser._RE_DESCONTO_POUPANCA_INVOICE.match("Desconto/Poupança 2,40")
        assert m is not None
        assert m.group("amount") == "2,40"

    def test_matches_ascii_c_fallback(self, parser):
        # pdfplumber may normalise "ç" to "c" depending on font encoding.
        m = parser._RE_DESCONTO_POUPANCA_INVOICE.match("Desconto/Poupanca 2,40")
        assert m is not None
        assert m.group("amount") == "2,40"

    def test_matches_uppercase(self, parser):
        # re.IGNORECASE must handle full-uppercase extraction.
        m = parser._RE_DESCONTO_POUPANCA_INVOICE.match("DESCONTO/POUPANCA 6,99")
        assert m is not None
        assert m.group("amount") == "6,99"

    def test_matches_decimal_dot(self, parser):
        # OCR occasionally produces "." instead of "," as decimal separator.
        m = parser._RE_DESCONTO_POUPANCA_INVOICE.match("Desconto/Poupanca 0.21")
        assert m is not None
        assert m.group("amount") == "0.21"

    def test_does_not_match_poupanca_without_prefix(self, parser):
        # The inherited _RE_POUPANCA handles bare "POUPANCA"; this regex must
        # not — otherwise it would match physical receipt lines too.
        m = parser._RE_DESCONTO_POUPANCA_INVOICE.match("POUPANCA 2,50")
        assert m is None

    def test_does_not_match_product_line(self, parser):
        m = parser._RE_DESCONTO_POUPANCA_INVOICE.match("(A) FUSILLI INTEGRAL CNTEQ 500G 1,09")
        assert m is None

    def test_does_not_match_category_header(self, parser):
        m = parser._RE_DESCONTO_POUPANCA_INVOICE.match("Laticinios/Beb. Veg.:")
        assert m is None
