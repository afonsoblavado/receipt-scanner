"""
parsers/pingo_doce_parser.py
-----------------------------
Parses receipt text from Pingo Doce supermarkets.

PINGO DOCE RECEIPT FORMAT (documented from real OCR samples):

  SECTION BOUNDARIES:
    START: the line containing "Artigos" (case-insensitive).
           We then scan forward to the first real item line (VAT-prefix line)
           to gracefully skip the category header that immediately follows.
    END:   the first line containing "Resumo" (case-insensitive).

  VAT PREFIX:
    Every item line starts with a single uppercase letter VAT code:
      E  → "Isento" (VAT exempt, e.g. bread, fresh fruit)
      C  → standard VAT rate
    The code is always followed by at least one space.
    OCR sometimes produces "C." instead of "C" — the trailing period is
    treated as noise and stripped along with the prefix.

  CATEGORY HEADERS:
    All-uppercase lines with no VAT prefix (e.g. "MERCEARIA + PET FOOD",
    "TALHO", "PADARIA/PASTELARIA"). Skipping non-prefixed lines handles all
    category headers, Poupança lines, discount value lines, and blank lines
    in one unified rule.

  ITEM FORMATS:
    Unlike Continente (where names and qty/price are always on separate
    lines), Pingo Doce can pack all information onto a single line.
    Four formats are observed:

    Format A — inline price only (most items):
        "E MOUSSE CHOC.PD 150G 1.29"
        → name (+ optional weight/NxWG/NU tokens) followed by the total price

    Format B — inline qty+price block (all three fields on one line):
        "C FRANGO PEITO ATP PD 0,746 X 6,59 4,92"  ← decimal weight × €/kg
        "C OVO M/L AR LIV PD 6U 3 X 2,09 6,27"    ← integer qty + NU multiplier

    Format C — price on the next line (OCR split across lines):
        "E CAPS BUONDI DESC.10U"   →  name with NU token
        "4,69"                     →  price on next line

    Format D — qty+price block on the next line (1 or 2 lines):
        "C MANGA MATURADA"  →  name only
        "1,005 X 2,99"      →  short qty line (decimal weight × €/kg)
        "3,00"              →  total on a third line

        "E SACO DE PAPEL O MEU"  →  name only
        "2 X 0,15 0,30"          →  full qty line (integer qty × unit price)

  SPECIAL TOKENS WITHIN NAMES:
    NxWG  — "4X170G" (or with *): N units, each weighing W grams.
             Emits N rows; strips the multiplier prefix (e.g. "4X") from raw_name,
             preserving the per-unit weight token (e.g. "170G").
             Note: the token can be glued to a brand suffix — "4X170GPD" —
             so the trailing word-boundary check is intentionally omitted
             from the NxWG regex in this parser.
    NU    — "10U", "6U": N units per pack (no weight given per unit).
             Emits N rows; strips the NU suffix from raw_name. Any preceding
             separator character (e.g. "." in "DESC.10U") is preserved.
             Combines with an integer qty line: "6U 3 X 2,09" → 3×6 = 18 rows.
    WEIGHT — "400G", "PD170G", "400 G" standalone weight token (not part of
              NxWG). Extracts weight; token is PRESERVED in raw_name so
              different package sizes (e.g. "400G" vs "800G") are distinct SKUs.

  PRICE FORMAT:
    Both comma ("1,29") and period ("1.29") decimal separators appear.
    Google Vision OCR sometimes misreads a comma as a period.

  DISCOUNTS:
    "Poupança Imediata (0,20)" or "Poupança Imediata" / "(0.20)" on next line.
    Both have no VAT prefix → automatically skipped by the prefix rule.
    Business decision: we track retail (pre-discount) prices.

DATE FORMAT:
    The receipt date appears on the line that contains the receipt timestamp:
        "C. Social: 33.808.115 EUR / Registo Produtor: 28/03/2026 20:12"
    We scan all lines for the first DD/MM/YYYY match (same approach as Continente).
"""

import re
import logging
from datetime import date, datetime
from typing import Optional

from parsers.base_parser import BaseParser
from models.schemas import ParsedItem

logger = logging.getLogger(__name__)


class PingoDoceParser(BaseParser):
    """
    Parses OCR text from a Pingo Doce supermarket receipt.

    Inherits shared utilities (price normalisation, weight extraction,
    name cleaning, round_half_up, compute_price_unit) and shared regex
    primitives (_RE_PRICE_ONLY, _RE_QTY_LINE_SHORT) from BaseParser.
    Only Pingo Doce-specific logic lives here.
    """

    store = "pingo_doce"

    # ------------------------------------------------------------------
    # Regex constants — compiled once at class level for performance.
    #
    # _RE_PRICE_ONLY and _RE_QTY_LINE_SHORT are inherited from BaseParser
    # (identical in all store parsers; centralised there to prevent silent
    # divergence).  All other constants below are Pingo Doce-specific.
    # ------------------------------------------------------------------

    # Matches the VAT prefix that Pingo Doce prepends to every item line.
    # The code is a single uppercase letter (E or C).
    # The optional "\." handles "C." OCR noise (period after the code).
    _RE_VAT_PREFIX = re.compile(r"^[EC]\.?\s+")

    # Matches a full qty+price block, anchored to the END of a string ($).
    # Used as .search() to find an inline qty block at the end of a name line,
    # and as .match() (Python auto-anchors to start) for standalone next lines.
    # Named groups:
    #   qty_or_weight : number before X (comma → decimal weight, no comma → integer)
    #   unit_price    : price per unit or price per kg
    #   total_price   : total charged for this line
    _RE_QTY_LINE_FULL = re.compile(
        r"(?P<qty_or_weight>[\d,\.]+)\s+[Xx]\s+(?P<unit_price>[\d,\.]+)\s+(?P<total_price>[\d,\.]+)$"
    )

    # NxWG — Pingo Doce-specific version WITHOUT a trailing word-boundary \b.
    # WHY: In Pingo Doce, brand suffixes are sometimes glued to weight tokens
    # with no space: "4X170GPD" where "PD" = Pingo Doce brand label.
    # The trailing \b would prevent matching "4X170G" when "PD" immediately
    # follows. Removing it lets the substitution strip just the qty+weight token
    # and leave "PD" in place — producing the correct raw_name "IG 00% MO&B PD".
    #
    # WHY (?<!\d) instead of the leading \b used in Continente:
    #   In Pingo Doce, the NxWG token is sometimes directly preceded by a
    #   letter with no space: "CU4X170G" ("CU" = brand abbreviation glued to "4X170G").
    #   \b requires a boundary between a \w (word char) and a non-\w. But both
    #   "U" (letter) and "4" (digit) are \w, so there is NO \b between them —
    #   the regex would silently fail to match. (?<!\d) only requires that the
    #   character BEFORE the token is not a digit, which is satisfied by a letter.
    #
    # Separators accepted: X (uppercase), x (lowercase), * (OCR for ×).
    _RE_NxWG_IN_NAME = re.compile(
        r"(?<!\d)(\d+)\s*[Xx\*]\s*(\d[\d,\.]*)\s*(KG|GRS?|G|ML|L)",
        re.IGNORECASE,
    )

    # NU — "10U", "6U": N individual units per pack, embedded in the product name.
    # WHY needed: a "10-pack of capsules" is sold as one line on the receipt but
    # represents 10 individual purchase units for per-unit price analysis.
    # Combined with an integer qty line ("6U 3 X 2,09") → total = 3×6 = 18 rows.
    _RE_NU_IN_NAME = re.compile(r"\b(\d+)U\b", re.IGNORECASE)

    # Matches a Poupança Imediata discount header line.
    # OCR spelling variants accepted (both observed in practice):
    #   "Poupança Imediata"  — correct, with cedilla
    #   "Poupanca Imediata"  — cedilla dropped by OCR
    # re.IGNORECASE handles all case variants; re.UNICODE ensures the cedilla
    # character class [çc] works correctly across code points.
    _RE_POUPANCA_IMEDIATA = re.compile(
        r"^Poupan[çc]a\s+Imediata",
        re.IGNORECASE | re.UNICODE,
    )

    # Matches a parenthesized discount amount — the second half of the
    # two-line Poupança layout, or the inline amount of the same-line layout.
    # Handles both compact "(1,50)" and spaced "( 1,50 )" variants because
    # the OCR sometimes introduces spaces inside the parentheses.
    # Both comma "," and period "." decimal separators are accepted.
    # No ^ anchor: .search() is used against the full Poupança header line
    # ("Poupança Imediata ( 1,50 )") so the amount can appear mid-line.
    # $ anchor is kept to reject trailing content after the closing ")".
    _RE_POUPANCA_AMOUNT = re.compile(
        r"\(\s*(?P<amount>[\d,\.]+)\s*\)$"
    )

    # Date pattern — two formats observed across receipts and OCR outputs:
    #   DD/MM/YYYY  e.g. "28/03/2026"  (printed on most receipt layouts)
    #   YYYY-MM-DD  e.g. "2026-03-22"  (ISO format; produced by Vision's
    #               coordinate reconstruction on some receipt images)
    # Each alternative is a named group so parse_date() knows which strptime
    # format string to apply without a second regex pass.
    _RE_DATE = re.compile(
        r"\b(?P<dmy>\d{2}/\d{2}/\d{4})|(?P<iso>\d{4}-\d{2}-\d{2})\b"
    )

    # Matches a 'Total' line in the Resumo section.
    # Two observed variants: "Total   34,72" and "TOTAL   34,72".
    # Anchored to the start of the stripped line via .match() so that
    # a product description containing the word 'total' is never confused
    # with the summary line.
    # WHY _RE_TOTAL_A_PAGAR instead of a broader ^Total\b match:
    #   Pingo Doce receipts contain several "Total" lines in the Resumo section:
    #       "TOTAL"           — pre-discount subtotal
    #       "TOTAL POUPANÇA"  — total savings
    #       "TOTAL A PAGAR"   — final amount the customer actually paid
    #   A broad match would pick up the pre-discount subtotal first.
    #   Targeting "TOTAL A PAGAR" directly gives us the correct value.
    _RE_TOTAL_A_PAGAR = re.compile(r"^TOTAL\s+A\s+PAGAR\b", re.IGNORECASE)

    # ------------------------------------------------------------------
    # Public interface (required by BaseParser ABC)
    # ------------------------------------------------------------------

    def parse_date(self) -> date:
        """
        Extract the purchase date from the Pingo Doce receipt text.

        Two date formats are recognised:
            DD/MM/YYYY  — printed on most receipt layouts
                          e.g. "C. Social: 33.808.115 EUR / Registo Produtor: 28/03/2026 20:12"
            YYYY-MM-DD  — ISO format produced by Vision's coordinate reconstruction
                          on some receipt images  e.g. "2026-03-22"

        We scan all lines for the first match of either format.

        Returns:
            A datetime.date object representing the purchase date.

        Raises:
            ValueError: If no date pattern is found anywhere in the text.
        """
        for line in self.lines:
            m = self._RE_DATE.search(line)
            if m:
                if m.group("dmy"):
                    return datetime.strptime(m.group("dmy"), "%d/%m/%Y").date()
                return datetime.strptime(m.group("iso"), "%Y-%m-%d").date()

        raise ValueError(
            f"[{self.store}] No date found in receipt text. "
            "Expected DD/MM/YYYY or YYYY-MM-DD somewhere in the text."
        )

    def parse_total(self) -> Optional[float]:
        """
        Extract the grand total from the 'TOTAL A PAGAR' line.

        Pingo Doce receipts have two observed OCR layouts for this line:
            Single-line : "TOTAL A PAGAR  48,90"
            Two-line    : "TOTAL A PAGAR"
                          "48,90"

        WHY TARGET 'TOTAL A PAGAR' SPECIFICALLY:
            The Resumo section contains multiple 'Total' lines:
                'TOTAL'          — pre-discount subtotal
                'TOTAL POUPANÇA' — total savings
                'TOTAL A PAGAR'  — final amount actually paid
            A broad ^Total match would return the pre-discount subtotal.
            'TOTAL A PAGAR' is the value the user sees on the payment terminal.

        Strategy: scan for the first line matching _RE_TOTAL_A_PAGAR.
        Try the last token on that line (single-line layout), then fall back
        to the first token of the next line (two-line layout).

        Returns:
            Grand total in euros as a float, or None if not found or neither
            token yields a parseable price.
        """
        for i, line in enumerate(self.lines):
            if self._RE_TOTAL_A_PAGAR.match(line.strip()):
                tokens = line.split()
                # Try same-line price (single-line layout).
                # The label alone has 3 tokens: TOTAL A PAGAR — a 4th would be the price.
                price = self.normalise_price(tokens[-1]) if len(tokens) >= 4 else None
                if price is not None:
                    return price
                # Same-line price not found — try the next line (two-line layout).
                if i + 1 < len(self.lines):
                    next_tokens = self.lines[i + 1].split()
                    if next_tokens:
                        price = self.normalise_price(next_tokens[0])
                        if price is not None:
                            return price
        return None

    def parse_items(self) -> list[ParsedItem]:
        """
        Parse all purchased items from the Pingo Doce receipt.

        ALGORITHM:
            1. Locate the items section (Artigos → Resumo) via _find_items_section().
            2. Iterate lines with an explicit index (i) to support multi-line look-ahead.
            3. For each line:
               a. Skip lines with no VAT prefix (category headers, discounts, blanks).
               b. Strip the VAT prefix to get the raw item content.
               c. Classify the line into one of three resolution paths:

               PATH 1 — Inline qty+price block:
                   The line ends with a "qty X unit total" block (detected via
                   _RE_QTY_LINE_FULL.search). Everything before the block is the name.
                   Example: "FRANGO PEITO ATP PD 0,746 X 6,59 4,92"

               PATH 2 — Inline price only (trailing price token):
                   The last token has a decimal separator → treat as total price.
                   The remaining tokens form the name (may contain NxWG or NU).
                   Example: "MOUSSE CHOC.PD 150G 1.29"

               PATH 3 — No inline price → peek at next 1 or 2 lines:
                   Peek at line i+1:
                     • Full qty match  → consume 2 lines (name + qty/price)
                     • Short qty match + price on i+2 → consume 3 lines
                     • Price-only match → consume 2 lines (name + price)
                     • Otherwise → log warning, skip 1 line
                   Example: "MANGA MATURADA" / "1,005 X 2,99" / "3,00"

        Returns:
            List of ParsedItem objects, one per individual unit purchased.
            Empty list if the items section cannot be located.
        """
        start, end = self._find_items_section()
        if start is None:
            logger.warning("[%s] Could not find items section in receipt text.", self.store)
            return []

        items: list[ParsedItem] = []
        section_lines = self.lines[start:end]
        n = len(section_lines)
        i = 0

        while i < n:
            line = section_lines[i].strip()

            # --- Skip non-item lines (no VAT prefix) ---
            # This single rule eliminates: category headers (ALL-CAPS, no prefix),
            # Poupança Imediata lines (mixed-case, no prefix), discount value lines
            # like "(1,50)" (no prefix), and blank lines.
            stripped = self._RE_VAT_PREFIX.sub("", line).strip()
            if stripped == line:
                i += 1
                continue

            name_raw = stripped

            # -------------------------------------------------------
            # PATH 1: Inline qty+price block at the end of the line.
            # -------------------------------------------------------
            inline_match = self._RE_QTY_LINE_FULL.search(name_raw)
            if inline_match:
                # Everything before the matched qty block is the product name.
                name_part = name_raw[: inline_match.start()].strip()
                parsed = self._parse_with_qty_match(name_part, inline_match, total_override=None)
                advance = 1
                if parsed:
                    discount, d_adv = self._peek_poupanca_imediata(section_lines, i + advance)
                    if discount is not None:
                        parsed = self._distribute_discount(parsed, discount)
                        advance += d_adv
                    items.extend(parsed)
                i += advance
                continue

            # -------------------------------------------------------
            # PATH 2: Trailing price token on the same line.
            # -------------------------------------------------------
            # A valid price MUST contain a decimal separator (comma or period).
            # Pure integers (e.g. "750" in "MANDARIN TANG 750") are NOT prices.
            tokens = name_raw.split()
            last_token = tokens[-1] if tokens else ""
            has_decimal = bool(self._RE_PRICE_ONLY.fullmatch(last_token))
            total_price = self.normalise_price(last_token) if has_decimal else None

            if total_price is not None:
                name_part = " ".join(tokens[:-1])
                parsed = self._parse_name_with_price(name_part, total_price)
                advance = 1
                if parsed:
                    discount, d_adv = self._peek_poupanca_imediata(section_lines, i + advance)
                    if discount is not None:
                        parsed = self._distribute_discount(parsed, discount)
                        advance += d_adv
                    items.extend(parsed)
                i += advance
                continue

            # -------------------------------------------------------
            # PATH 3: No inline price — peek at the next 1 or 2 lines.
            # -------------------------------------------------------
            next_line = section_lines[i + 1].strip() if (i + 1) < n else ""
            after_next = section_lines[i + 2].strip() if (i + 2) < n else ""

            full_match = self._RE_QTY_LINE_FULL.match(next_line)
            short_match = self._RE_QTY_LINE_SHORT.match(next_line)

            if full_match:
                # e.g. "SACO DE PAPEL O MEU" / "2 X 0,15 0,30"
                parsed = self._parse_with_qty_match(name_raw, full_match, total_override=None)
                advance = 2
            elif short_match and self._RE_PRICE_ONLY.match(after_next):
                # e.g. "MANGA MATURADA" / "1,005 X 2,99" / "3,00"
                parsed = self._parse_with_qty_match(name_raw, short_match, total_override=after_next)
                advance = 3
            elif self._RE_PRICE_ONLY.match(next_line):
                # e.g. "CAPS BUONDI DESC.10U" / "4,69"
                price = self.normalise_price(next_line)
                parsed = self._parse_name_with_price(name_raw, price) if price is not None else None
                advance = 2
            else:
                self.log_parse_warning(name_raw, "no price or qty pattern found")
                parsed = None
                advance = 1

            if parsed:
                # Check whether the first unconsumed line after this item is a
                # Poupança Imediata discount line. If so, distribute the discount
                # evenly across all emitted rows and consume the discount line(s).
                discount, d_adv = self._peek_poupanca_imediata(section_lines, i + advance)
                if discount is not None:
                    parsed = self._distribute_discount(parsed, discount)
                    advance += d_adv
                items.extend(parsed)

            i += advance

        return items

    # ------------------------------------------------------------------
    # Private helpers — Pingo Doce-specific
    # ------------------------------------------------------------------

    def _peek_poupanca_imediata(
        self, section_lines: list[str], idx: int
    ) -> tuple[Optional[float], int]:
        """
        Check whether section_lines[idx] is a Poupança Imediata discount line
        and extract the discount amount.

        Pingo Doce discount lines appear in two OCR layouts:
            Same-line : "Poupança Imediata ( 1,50 )"  or  "Poupança Imediata (1,50)"
            Two-line  : "Poupança Imediata"
                        "( 1,50 )"

        OCR spelling variants accepted:
            "Poupança Imediata"  (correct, cedilla present)
            "Poupanca Imediata"  (cedilla dropped by OCR)

        Strategy: match the header via _RE_POUPANCA_IMEDIATA first. Then search
        the same line for a parenthesized amount via _RE_POUPANCA_AMOUNT. If none
        is found inline, check the next line.

        Args:
            section_lines: The full list of lines in the items section.
            idx:           Index of the first unconsumed line after the item.

        Returns:
            (amount, lines_consumed) where:
                amount         is the discount in euros (positive float), or None
                               if this is not a discount line or no amount could
                               be parsed.
                lines_consumed is 0 (not a discount line), 1 (same-line amount
                               or header consumed without amount), or 2 (two-line
                               amount).
        """
        if idx >= len(section_lines):
            return None, 0

        line = section_lines[idx].strip()
        if not self._RE_POUPANCA_IMEDIATA.match(line):
            return None, 0

        # Try to find the parenthesized amount on the same line.
        # _RE_POUPANCA_AMOUNT matches the entire line, so use .search() here
        # to find the "(amount)" token within the Poupança header line.
        amount_match = self._RE_POUPANCA_AMOUNT.search(line)
        if amount_match:
            amount = self.normalise_price(amount_match.group("amount"))
            if amount is not None:
                return amount, 1

        # Fall back to the next line for the parenthesized amount.
        if idx + 1 < len(section_lines):
            next_line = section_lines[idx + 1].strip()
            amount_match = self._RE_POUPANCA_AMOUNT.match(next_line)
            if amount_match:
                amount = self.normalise_price(amount_match.group("amount"))
                if amount is not None:
                    return amount, 2

        # Poupança Imediata header found but no parseable amount — log and
        # consume the header line to prevent the main loop from stalling on it.
        self.log_parse_warning(
            line, "Poupança Imediata line found but no amount could be parsed"
        )
        return None, 1

    def _find_items_section(self) -> tuple[Optional[int], Optional[int]]:
        """
        Identify the start and end indices (into self.lines) of the items section.

        START ANCHOR: the line containing "Artigos" (case-insensitive).
            We then scan forward to find the first VAT-prefix line, which is the
            true start of item data. This skips any category header that appears
            between "Artigos" and the first item (e.g. "MERCEARIA + PET FOOD").

        END ANCHOR: the first line containing "Resumo" (case-insensitive).
            This summary line reliably follows the last item on all Pingo Doce
            receipts observed so far.

        Returns:
            (start_index, end_index) as indices into self.lines, or
            (None, None) if either anchor is not found.
        """
        start = None
        end = None

        for idx, line in enumerate(self.lines):
            upper = line.strip().upper()
            if start is None and "ARTIGOS" in upper:
                # Scan forward from here to the first real item line.
                for look in range(idx + 1, len(self.lines)):
                    if self._RE_VAT_PREFIX.match(self.lines[look].strip()):
                        start = look
                        break
            if start is not None and "RESUMO" in upper:
                end = idx
                break

        if start is None or end is None:
            return None, None

        return start, end

    def _parse_with_qty_match(
        self,
        name_raw: str,
        qty_match: re.Match,
        total_override: Optional[str],
    ) -> Optional[list[ParsedItem]]:
        """
        Build ParsedItem(s) from an item name and an associated qty+price match.

        Handles two sub-patterns:

        Pattern A — Decimal weight × €/kg (weight in kg before X):
            name: "FRANGO PEITO ATP PD"
            qty:  "0,746 X 6,59 4,92"
            → 1 row, weight=0.746 kg, total=4.92, price_unit computed from total/weight.

        Pattern B — Integer quantity × unit price:
            name: "SACO DE PAPEL O MEU"
            qty:  "2 X 0,15 0,30"
            → 2 rows, price=0.15 each, no weight.

            With NU multiplier in name (e.g. "OVO M/L AR LIV PD 6U"):
            qty:  "3 X 2,09 6,27"
            → 3 packs × 6 units = 18 rows, price = round(2.09/6, 4) each.

        DISTINGUISHING A FROM B:
            A comma in qty_or_weight signals a Portuguese decimal → weight (A).
            No comma → plain integer → quantity count (B).

        CAVEAT on Pattern B + NU:
            We use per_unit = unit_price / units_per_pack (exact Decimal
            arithmetic via round_half_up). The resulting per-unit price is
            stored at 4 decimal places to preserve precision.

        Args:
            name_raw:       Name string after VAT prefix stripped.
            qty_match:      re.Match from _RE_QTY_LINE_FULL or _RE_QTY_LINE_SHORT.
            total_override: Raw total string (for short-form qty lines where the
                            total is on a separate next line). None = read from match.

        Returns:
            List of ParsedItem objects, or None on parse failure.
        """
        qty_or_weight_str = qty_match.group("qty_or_weight")
        unit_price_str = qty_match.group("unit_price")

        # Resolve total: either from the match's own group or the override.
        if total_override is not None:
            total_price_str = total_override
        else:
            try:
                total_price_str = qty_match.group("total_price")
            except IndexError:
                self.log_parse_warning(qty_match.group(0), "no total_price in match and no override")
                return None

        unit_price = self.normalise_price(unit_price_str)
        total_price = self.normalise_price(total_price_str)

        if unit_price is None or total_price is None:
            self.log_parse_warning(qty_match.group(0), "could not parse prices from qty line")
            return None

        is_weight_pattern = "," in qty_or_weight_str

        if is_weight_pattern:
            # Pattern A: decimal weight in kg × €/kg rate.
            weight = self.normalise_price(qty_or_weight_str)  # comma→dot, then float
            clean_name = self.clean_product_name(name_raw)

            # Always compute price_unit from total/weight using exact Decimal arithmetic.
            # The receipt's stated rate (unit_price) is used only as a sanity check.
            item_warnings: list[str] = []
            price_unit: Optional[float] = None
            if weight:
                price_unit = self.compute_price_unit(total_price, weight)

                # If computed rate deviates >10% from stated rate, flag a possible OCR error.
                # flag_item_warning() logs the concern AND returns the message so it can
                # be attached to the ParsedItem for display in the review table.
                if abs(price_unit - unit_price) / unit_price > 0.10:
                    item_warnings.append(self.flag_item_warning(
                        qty_match.group(0),
                        f"computed €/kg {price_unit:.2f} differs >10% from "
                        f"receipt's stated rate {unit_price:.2f} — possible OCR error",
                    ))

            return [
                ParsedItem(
                    raw_name=clean_name,
                    total_price=total_price,
                    weight=weight,
                    price_unit=price_unit,
                    weight_from_name=False,  # weight is a till measurement (decimal kg from receipt line)
                    warnings=item_warnings,
                )
            ]

        else:
            # Pattern B: integer quantity (possibly multiplied by NU units-per-pack).
            try:
                qty_packs = int(qty_or_weight_str)
            except ValueError:
                self.log_parse_warning(
                    qty_match.group(0),
                    f"expected integer quantity, got '{qty_or_weight_str}'",
                )
                return None

            # Detect NU token in the name (e.g. "6U" → 6 units per pack).
            # If present: total rows = qty_packs × units_per_pack.
            # Per-unit price = unit_price (= price per pack) / units_per_pack.
            nu_match = self._RE_NU_IN_NAME.search(name_raw)
            units_per_pack = int(nu_match.group(1)) if nu_match else 1
            total_rows = qty_packs * units_per_pack

            # Strip the NU token from the name before cleaning.
            # Weight extraction: call on name_raw — the NU suffix ('U') does not
            # match the weight regex (KG|G|GR|GRS|ML|L), so NU never interferes.
            # Standalone weight tokens in the name are PRESERVED in raw_name
            # (only the NU token is stripped here).
            # See CONTEXT.md §raw_name policy for full rationale.
            #
            # ╔══════════════════════════════════════════════════════════════════╗
            # ║  ⚠  DORMANT ALTERNATIVE — preserve NU token in raw_name      ║
            # ║  (original 2026-05 design; rolled back 2026-05-19)            ║
            # ║  Decision may be revisited. To re-activate:                  ║
            # ║    Replace the four lines below with:                        ║
            # ║        weight     = self.extract_weight_from_name(name_raw)  ║
            # ║        clean_name = self.clean_product_name(name_raw)        ║
            # ╚══════════════════════════════════════════════════════════════════╝
            weight = self.extract_weight_from_name(name_raw)
            name_nu_stripped = self._RE_NU_IN_NAME.sub("", name_raw) if nu_match else name_raw
            clean_name = self.clean_product_name(name_nu_stripped)

            # Per-unit price: price_per_pack / units_per_pack (half-up, 4 dp).
            per_unit_price = self.round_half_up(unit_price / units_per_pack, decimals=4)

            price_unit: Optional[float] = None
            if weight:
                price_unit = self.compute_price_unit(per_unit_price, weight)

            return [
                ParsedItem(
                    raw_name=clean_name,
                    total_price=per_unit_price,
                    weight=weight,
                    price_unit=price_unit,
                    weight_from_name=weight is not None,  # weight extracted from product name token
                )
                for _ in range(total_rows)
            ]

    def _parse_name_with_price(
        self, name_part: str, total_price: float
    ) -> Optional[list[ParsedItem]]:
        """
        Build ParsedItem(s) from a name string and a pre-extracted total price.

        This handles items where all data is on one line (Path 2) or where the
        price was on the next line (Path 3 price-only branch).

        Three sub-cases, checked in priority order:

        Sub-case 1 — NxWG token in name (e.g. "IG 000% MAR CU4X170G"):
            Emit N rows. Weight = W per unit. Per-unit price = total / N.
            price_unit computed from per-unit price and weight.
            Note: uses Pingo Doce's modified NxWG regex (no trailing \b) to
            handle brand suffixes glued to the weight token ("4X170GPD").

        Sub-case 2 — NU token in name (e.g. "CAPS BUONDI DESC.10U"):
            Emit N rows. No weight. Per-unit price = total / N.
            NU and NxWG do not co-exist in the same product name — NxWG
            takes priority if both patterns somehow matched.

        Sub-case 3 — Standalone weight or no weight:
            Emit 1 row. Optionally compute weight from name token.
            price_unit computed if weight is available.

        Args:
            name_part:   Product name string, possibly containing NxWG or NU.
            total_price: Total price for the whole pack (float, already parsed).

        Returns:
            List of ParsedItem objects, or None if name_part is empty.
        """
        if not name_part.strip():
            return None

        # Sub-case 1: NxWG token (N units with per-unit weight).
        nxwg_match = self._RE_NxWG_IN_NAME.search(name_part)
        if nxwg_match:
            quantity = int(nxwg_match.group(1))
            weight = self.normalise_weight(nxwg_match.group(2) + nxwg_match.group(3))
            # Strip the NxWG multiplier (e.g. "4X"), preserving the per-unit
            # weight token (e.g. "170G") in raw_name.
            # See CONTEXT.md §raw_name policy for full rationale.
            #
            # ╔══════════════════════════════════════════════════════════════════╗
            # ║  ⚠  DORMANT ALTERNATIVE — preserve full NxWG token in raw_name  ║
            # ║  (original 2026-05 design; rolled back 2026-05-19)             ║
            # ║  Decision may be revisited. To re-activate:                   ║
            # ║    Replace the three lines below with:                        ║
            # ║        clean_name = self.clean_product_name(name_part)        ║
            # ╚══════════════════════════════════════════════════════════════════╝
            nxwg_weight_only = self._RE_NxWG_IN_NAME.sub(
                lambda m: m.group(2) + m.group(3), name_part
            )
            clean_name = self.clean_product_name(nxwg_weight_only)

            per_unit_price = self.round_half_up(total_price / quantity, decimals=4)

            price_unit: Optional[float] = None
            if weight:
                price_unit = self.compute_price_unit(per_unit_price, weight)

            return [
                ParsedItem(
                    raw_name=clean_name,
                    total_price=per_unit_price,
                    weight=weight,
                    price_unit=price_unit,
                    weight_from_name=weight is not None,  # weight from NxWG token in product name
                )
                for _ in range(quantity)
            ]

        # Sub-case 2: NU token (N units per pack, no individual weight).
        nu_match = self._RE_NU_IN_NAME.search(name_part)
        if nu_match:
            quantity = int(nu_match.group(1))
            # Strip the NU token. Any preceding separator (e.g. "." in
            # "DESC.10U") is retained — only the digit+U suffix is removed.
            # See CONTEXT.md §raw_name policy for full rationale.
            #
            # ╔══════════════════════════════════════════════════════════════════╗
            # ║  ⚠  DORMANT ALTERNATIVE — preserve NU token in raw_name      ║
            # ║  (original 2026-05 design; rolled back 2026-05-19)            ║
            # ║  Decision may be revisited. To re-activate:                  ║
            # ║    Replace the two lines below with:                         ║
            # ║        clean_name = self.clean_product_name(name_part)       ║
            # ╚══════════════════════════════════════════════════════════════════╝
            name_nu_stripped = self._RE_NU_IN_NAME.sub("", name_part)
            clean_name = self.clean_product_name(name_nu_stripped)

            per_unit_price = self.round_half_up(total_price / quantity, decimals=4)

            return [
                ParsedItem(
                    raw_name=clean_name,
                    total_price=per_unit_price,
                    weight=None,
                    price_unit=None,
                    weight_from_name=False,  # NU token gives quantity only, no weight
                )
                for _ in range(quantity)
            ]

        # Sub-case 3: Single unit (may have a weight token in the name).
        weight = self.extract_weight_from_name(name_part)

        # DESIGN DECISION: preserve the weight token in raw_name.
        # See the NxWG block above and CONTEXT.md §raw_name policy for full rationale.
        #
        # TO SWITCH BACK (strip weight token from raw_name):
        #   Replace the two lines below with:
        #       name_stripped = self._strip_weight_from_name(name_part)
        #       clean_name    = self.clean_product_name(name_stripped)
        clean_name = self.clean_product_name(name_part)

        price_unit: Optional[float] = None
        if weight:
            price_unit = self.compute_price_unit(total_price, weight)

        return [
            ParsedItem(
                raw_name=clean_name,
                total_price=total_price,
                weight=weight,
                price_unit=price_unit,
                weight_from_name=weight is not None,  # weight extracted from standalone token in product name
            )
        ]

    def is_section_header(self, line: str) -> bool:
        """
        Override BaseParser.is_section_header with Pingo Doce-specific keywords.

        Called at the whole-receipt level (outside the items section). The item
        parsing loop uses the VAT prefix check instead, which is more precise.

        Args:
            line: A single line from the OCR output.

        Returns:
            True if the line should be skipped.
        """
        if super().is_section_header(line):
            return True

        upper = line.strip().upper()
        header_keywords = (
            "PINGO DOCE",
            "NIF:",
            "ARTIGOS",
            "RESUMO",
            "TOTAL",
            "PAGAMENTOS",
            "MULTIBANCO",
            "REGISTO C.R.C.",
            "C. SOCIAL",
            "SEDE:",
            "TEL.:",
        )
        return any(upper.startswith(kw) for kw in header_keywords)
