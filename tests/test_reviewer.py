"""
tests/test_reviewer.py

Unit tests for:
  - ParsedReceipt computed properties (computed_total, total_match_status,
    warned_items) — pure Python properties, no I/O.
  - review.reviewer._should_auto_confirm() — env-var + CLI flag + TTY logic.
  - review.reviewer.review_receipt() — auto-confirm paths and interactive paths.

TEST STRATEGY:
    ParsedReceipt properties are pure computed logic: create minimal instances
    directly and assert on the computed values.

    _should_auto_confirm() reads one env var and one sys.stdout attribute.
    We control the env var with monkeypatch and patch review.reviewer.sys
    (the sys module reference INSIDE reviewer.py) so each condition is
    tested in isolation regardless of how pytest rewires sys.stdout.

    review_receipt() is tested in two groups:
      Auto-confirm paths — no user input needed; verify the function returns
        True without calling display_receipt_table().
      Interactive paths  — patch sys.stdout.isatty → True so the TTY guard
        doesn't fire, patch display_receipt_table to avoid Rich rendering,
        and mock _console.input() to simulate typed user input.
"""

import sys
from datetime import date, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from batch.processor import ParsedReceipt
from models.schemas import ParsedItem, ReceiptCreate
import review.reviewer as reviewer_module
from review.reviewer import _should_auto_confirm, review_receipt


# ─────────────────────────────────────────────────────────────────────────────
# Test helpers
# ─────────────────────────────────────────────────────────────────────────────

def _make_item(
    raw_name: str = "TEST ITEM",
    total_price: float = 1.00,
    warnings: list | None = None,
) -> ParsedItem:
    """Minimal ParsedItem for use in ParsedReceipt factory."""
    return ParsedItem(
        raw_name=raw_name,
        total_price=total_price,
        warnings=warnings or [],
    )


def _make_receipt(
    items: list | None = None,
    receipt_total: float | None = None,
    store: str = "continente",
) -> ParsedReceipt:
    """
    Minimal ParsedReceipt factory.

    Uses a fixed fake image path and purchase date so tests stay focused on
    the property or behaviour under test, not on construction details.
    """
    if items is None:
        items = [_make_item()]
    return ParsedReceipt(
        image_path=Path("test_receipt.jpg"),
        store=store,
        purchased_at=datetime(2026, 3, 26, 19, 39),
        receipt_create=ReceiptCreate(
            store=store,
            purchased_at=datetime(2026, 3, 26, 19, 39),
            image_path="test_receipt.jpg",
            ocr_text=None,
        ),
        items=items,
        receipt_total=receipt_total,
    )


# ─────────────────────────────────────────────────────────────────────────────
# ParsedReceipt.computed_total
# ─────────────────────────────────────────────────────────────────────────────

class TestParsedReceiptComputedTotal:

    def test_single_item_equals_item_price(self):
        r = _make_receipt(items=[_make_item(total_price=2.50)])
        assert r.computed_total == 2.50

    def test_multiple_items_summed_correctly(self):
        items = [
            _make_item("A", 1.00),
            _make_item("B", 2.50),
            _make_item("C", 3.75),
        ]
        r = _make_receipt(items=items)
        assert r.computed_total == 7.25

    def test_empty_items_list_returns_zero(self):
        r = _make_receipt(items=[])
        assert r.computed_total == 0.0

    def test_rounds_floating_point_accumulation(self):
        """
        0.1 + 0.2 = 0.30000000000000004 in IEEE 754.
        The property rounds to 2 d.p., so the result is display-stable.
        """
        items = [_make_item(total_price=0.1), _make_item(total_price=0.2)]
        r = _make_receipt(items=items)
        assert r.computed_total == 0.30

    def test_result_is_rounded_to_two_decimal_places(self):
        """
        Three prices whose raw float sum has a trailing digit at the 3rd
        decimal place should be rounded to 2 d.p.
        """
        items = [_make_item(total_price=x) for x in [1.001, 2.002, 3.003]]
        r = _make_receipt(items=items)
        # 1.001 + 2.002 + 3.003 = 6.006 → round(6.006, 2) = 6.01
        assert r.computed_total == round(sum([1.001, 2.002, 3.003]), 2)

    def test_large_basket_sum(self):
        """Verify that summing 10 items produces the correct total."""
        items = [_make_item(total_price=i * 1.10) for i in range(1, 11)]
        expected = round(sum(i * 1.10 for i in range(1, 11)), 2)
        r = _make_receipt(items=items)
        assert r.computed_total == expected


# ─────────────────────────────────────────────────────────────────────────────
# ParsedReceipt.total_match_status
# ─────────────────────────────────────────────────────────────────────────────

class TestParsedReceiptTotalMatchStatus:

    def test_none_when_receipt_total_is_none(self):
        """No printed total → comparison is impossible → None."""
        r = _make_receipt(items=[_make_item(total_price=5.00)], receipt_total=None)
        assert r.total_match_status is None

    def test_true_on_exact_match(self):
        r = _make_receipt(items=[_make_item(total_price=5.00)], receipt_total=5.00)
        assert r.total_match_status is True

    def test_true_within_positive_tolerance(self):
        """Computed 5.00, receipt 5.01 → difference 0.01 ≤ 0.02 → True."""
        r = _make_receipt(items=[_make_item(total_price=5.00)], receipt_total=5.01)
        assert r.total_match_status is True

    def test_true_within_negative_tolerance(self):
        """Computed 5.02, receipt 5.00 → difference 0.02 ≤ 0.02 → True."""
        r = _make_receipt(items=[_make_item(total_price=5.02)], receipt_total=5.00)
        assert r.total_match_status is True

    def test_true_at_exact_boundary(self):
        """Difference exactly 0.02 is at the boundary — still True (≤, not <)."""
        r = _make_receipt(items=[_make_item(total_price=5.00)], receipt_total=5.02)
        assert r.total_match_status is True

    def test_false_just_over_tolerance(self):
        """Difference 0.03 exceeds ±0.02 → False."""
        r = _make_receipt(items=[_make_item(total_price=5.00)], receipt_total=5.03)
        assert r.total_match_status is False

    def test_false_on_large_mismatch(self):
        """A missing item produces a large difference → False."""
        items = [_make_item("A", 3.00), _make_item("B", 4.00)]
        r = _make_receipt(items=items, receipt_total=10.00)
        assert r.total_match_status is False

    def test_false_when_computed_exceeds_receipt_total(self):
        """Reversed mismatch: computed is higher than the receipt total."""
        r = _make_receipt(items=[_make_item(total_price=10.00)], receipt_total=5.00)
        assert r.total_match_status is False



# ─────────────────────────────────────────────────────────────────────────────
# ParsedReceipt.warned_items
# ─────────────────────────────────────────────────────────────────────────────

class TestParsedReceiptWarnedItems:

    def test_empty_when_no_items_have_warnings(self):
        items = [_make_item("A"), _make_item("B")]
        r = _make_receipt(items=items)
        assert r.warned_items == []

    def test_returns_single_warned_item_with_correct_1based_index(self):
        """The first item in the list has 1-based index 1, not 0."""
        item = _make_item("FLAGGED", warnings=["suspicious price"])
        r = _make_receipt(items=[item])
        assert len(r.warned_items) == 1
        idx, returned_item = r.warned_items[0]
        assert idx == 1
        assert returned_item is item

    def test_skips_items_without_warnings(self):
        """Only items that carry at least one warning appear in warned_items."""
        items = [
            _make_item("clean A"),
            _make_item("flagged", warnings=["price deviation"]),
            _make_item("clean B"),
        ]
        r = _make_receipt(items=items)
        assert len(r.warned_items) == 1
        idx, item = r.warned_items[0]
        assert idx == 2  # second item → 1-based index 2
        assert item.raw_name == "flagged"

    def test_1based_index_reflects_position_in_full_list(self):
        """
        Indices are based on position in the full items list, not in
        warned_items. Non-contiguous warned items must preserve their
        original list positions.
        """
        items = [
            _make_item("1 clean"),
            _make_item("2 clean"),
            _make_item("3 flagged", warnings=["w1"]),
            _make_item("4 clean"),
            _make_item("5 flagged", warnings=["w2"]),
        ]
        r = _make_receipt(items=items)
        assert len(r.warned_items) == 2
        assert r.warned_items[0][0] == 3
        assert r.warned_items[1][0] == 5

    def test_item_with_multiple_warnings_appears_once(self):
        """An item with two warnings appears in warned_items exactly once."""
        item = _make_item("multi-warn", warnings=["warn A", "warn B"])
        r = _make_receipt(items=[item])
        assert len(r.warned_items) == 1

    def test_all_items_warned_returns_all_with_correct_indices(self):
        items = [
            _make_item("X", warnings=["w"]),
            _make_item("Y", warnings=["w"]),
        ]
        r = _make_receipt(items=items)
        assert len(r.warned_items) == 2
        assert r.warned_items[0][0] == 1
        assert r.warned_items[1][0] == 2

    def test_returns_item_reference_not_copy(self):
        """warned_items must yield the exact ParsedItem object, not a copy."""
        item = _make_item("ITEM", warnings=["w"])
        r = _make_receipt(items=[item])
        _, returned = r.warned_items[0]
        assert returned is item


# ─────────────────────────────────────────────────────────────────────────────
# _should_auto_confirm()
# ─────────────────────────────────────────────────────────────────────────────

class TestShouldAutoConfirm:
    """
    Tests for the auto-confirm decision logic.

    Priority order (first True wins):
      1. RECEIPT_NO_REVIEW=1 env var
      2. cli_flag=True
      3. sys.stdout.isatty() returns False

    Each test controls exactly the conditions it exercises. The sys module
    reference inside reviewer.py is patched via 'review.reviewer.sys' to
    ensure the test controls the isatty() return value regardless of how
    pytest rewires sys.stdout.
    """

    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch):
        """Ensure RECEIPT_NO_REVIEW is absent before every test in this class."""
        monkeypatch.delenv("RECEIPT_NO_REVIEW", raising=False)

    @staticmethod
    def _tty_patch(is_tty: bool):
        """
        Return a context manager that patches sys.stdout.isatty() inside
        reviewer.py to return is_tty.
        """
        mock_sys = MagicMock()
        mock_sys.stdout.isatty.return_value = is_tty
        return patch("review.reviewer.sys", mock_sys)

    # ── env var condition ──────────────────────────────────────────────────

    def test_env_var_1_returns_true(self, monkeypatch):
        monkeypatch.setenv("RECEIPT_NO_REVIEW", "1")
        with self._tty_patch(True):  # TTY won't trigger; env var fires first
            assert _should_auto_confirm(False) is True

    def test_env_var_0_does_not_trigger(self, monkeypatch):
        """Only the string '1' is accepted; '0' must not trigger."""
        monkeypatch.setenv("RECEIPT_NO_REVIEW", "0")
        with self._tty_patch(True):
            assert _should_auto_confirm(False) is False

    def test_env_var_with_surrounding_whitespace_is_stripped(self, monkeypatch):
        """The implementation strips whitespace before comparing to '1'."""
        monkeypatch.setenv("RECEIPT_NO_REVIEW", " 1 ")
        with self._tty_patch(True):
            assert _should_auto_confirm(False) is True

    def test_env_var_absent_does_not_trigger(self):
        """No env var + no CLI flag + is TTY → must NOT auto-confirm."""
        with self._tty_patch(True):
            assert _should_auto_confirm(False) is False

    def test_env_var_empty_string_does_not_trigger(self, monkeypatch):
        monkeypatch.setenv("RECEIPT_NO_REVIEW", "")
        with self._tty_patch(True):
            assert _should_auto_confirm(False) is False

    # ── CLI flag condition ─────────────────────────────────────────────────

    def test_cli_flag_true_returns_true(self):
        with self._tty_patch(True):
            assert _should_auto_confirm(True) is True

    def test_cli_flag_false_alone_does_not_trigger(self):
        with self._tty_patch(True):
            assert _should_auto_confirm(False) is False

    # ── TTY condition ──────────────────────────────────────────────────────

    def test_stdout_not_tty_returns_true(self):
        """Non-TTY stdout (piped, CI, log redirect) triggers auto-confirm."""
        with self._tty_patch(False):
            assert _should_auto_confirm(False) is True

    def test_stdout_is_tty_does_not_trigger_alone(self):
        with self._tty_patch(True):
            assert _should_auto_confirm(False) is False

    # ── priority / combinations ────────────────────────────────────────────

    def test_env_var_takes_priority_over_cli_flag_and_tty(self, monkeypatch):
        """Env var set, TTY present, flag False → still auto-confirms."""
        monkeypatch.setenv("RECEIPT_NO_REVIEW", "1")
        with self._tty_patch(True):
            assert _should_auto_confirm(False) is True

    def test_all_three_conditions_true_returns_true(self, monkeypatch):
        monkeypatch.setenv("RECEIPT_NO_REVIEW", "1")
        with self._tty_patch(False):
            assert _should_auto_confirm(True) is True

    def test_only_tty_condition_active(self):
        """No env var, no flag, but stdout is NOT a TTY → True."""
        with self._tty_patch(False):
            assert _should_auto_confirm(False) is True


# ─────────────────────────────────────────────────────────────────────────────
# review_receipt() — auto-confirm paths
# ─────────────────────────────────────────────────────────────────────────────

class TestReviewReceiptAutoConfirmPaths:
    """
    Tests where review_receipt() should return True immediately — WITHOUT
    displaying the table or waiting for user input.
    """

    def test_auto_confirm_flag_returns_true_and_skips_display(self):
        """
        auto_confirm=True triggers _should_auto_confirm() → True.
        display_receipt_table() must NOT be called.
        """
        parsed = _make_receipt()
        with (
            patch("review.reviewer.display_receipt_table") as mock_display,
            patch("review.reviewer.sys") as mock_sys,
        ):
            mock_sys.stdout.isatty.return_value = True
            result = review_receipt(parsed, auto_confirm=True)
        assert result is True
        mock_display.assert_not_called()

    def test_env_var_auto_confirm_returns_true_and_skips_display(self, monkeypatch):
        """RECEIPT_NO_REVIEW=1 auto-confirms before any display."""
        monkeypatch.setenv("RECEIPT_NO_REVIEW", "1")
        parsed = _make_receipt()
        with patch("review.reviewer.display_receipt_table") as mock_display:
            result = review_receipt(parsed, auto_confirm=False)
        assert result is True
        mock_display.assert_not_called()

    def test_non_tty_auto_confirm_returns_true_and_skips_display(self, monkeypatch):
        """Non-TTY stdout auto-confirms before any display."""
        monkeypatch.delenv("RECEIPT_NO_REVIEW", raising=False)
        parsed = _make_receipt()
        with (
            patch("review.reviewer.display_receipt_table") as mock_display,
            patch("review.reviewer.sys") as mock_sys,
        ):
            mock_sys.stdout.isatty.return_value = False
            result = review_receipt(parsed, auto_confirm=False)
        assert result is True
        mock_display.assert_not_called()


# ─────────────────────────────────────────────────────────────────────────────
# review_receipt() — interactive paths
# ─────────────────────────────────────────────────────────────────────────────

class TestReviewReceiptInteractivePaths:
    """
    Tests for the interactive (TTY) path: display is shown and the user is
    prompted for confirmation.

    Every test in this class:
      - Has RECEIPT_NO_REVIEW unset (autouse fixture).
      - Patches sys.stdout.isatty → True so the TTY guard doesn't auto-confirm.
      - Patches display_receipt_table to skip Rich rendering.
      - Patches _console.input to simulate a typed user answer.
      - Patches _console.print to suppress Rich output in test runs.
    """

    @pytest.fixture(autouse=True)
    def _unset_env(self, monkeypatch):
        monkeypatch.delenv("RECEIPT_NO_REVIEW", raising=False)

    def _run(self, user_input=None, side_effect=None, parsed=None):
        """
        Run review_receipt() under full mock control.

        user_input  : string returned by _console.input() on a normal call.
        side_effect : exception instance raised by _console.input() instead
                      of returning a value (for EOFError / KeyboardInterrupt).
        parsed      : ParsedReceipt to review (defaults to a minimal receipt).
        """
        if parsed is None:
            parsed = _make_receipt()

        mock_input = MagicMock(
            return_value=user_input,
            side_effect=side_effect,
        )
        mock_sys = MagicMock()
        mock_sys.stdout.isatty.return_value = True  # must be True to reach prompt

        with (
            patch("review.reviewer.sys", mock_sys),
            patch("review.reviewer.display_receipt_table"),
            patch.object(reviewer_module._console, "input", mock_input),
            patch.object(reviewer_module._console, "print"),
        ):
            return review_receipt(parsed, auto_confirm=False)

    # ── confirm / abort ────────────────────────────────────────────────────

    def test_lowercase_y_returns_true(self):
        assert self._run("y") is True

    def test_uppercase_Y_returns_true(self):
        """
        The implementation does .strip().lower() so 'Y' normalises to 'y'.
        Uppercase Y must be accepted as confirmation.
        """
        assert self._run("Y") is True

    def test_n_returns_false(self):
        assert self._run("n") is False

    def test_empty_input_returns_false(self):
        """Pressing Enter without typing → '' → not 'y' → False."""
        assert self._run("") is False

    def test_yes_full_word_returns_false(self):
        """Only the single letter 'y' confirms; 'yes' must not."""
        assert self._run("yes") is False

    def test_any_non_y_string_returns_false(self):
        assert self._run("no") is False
        assert self._run("1") is False
        assert self._run(" ") is False

    def test_y_with_surrounding_whitespace_returns_true(self):
        """The implementation strips whitespace, so '  y  ' normalises to 'y'."""
        assert self._run("  y  ") is True

    # ── exception handling ─────────────────────────────────────────────────

    def test_eof_error_returns_false(self):
        """
        EOFError (stdin closed / disconnected pseudo-terminal) must be
        caught and return False without crashing.
        """
        assert self._run(side_effect=EOFError()) is False

    def test_keyboard_interrupt_returns_false(self):
        """
        Ctrl+C during the prompt must be caught and return False
        without crashing or propagating the exception.
        """
        assert self._run(side_effect=KeyboardInterrupt()) is False

    # ── display integration ────────────────────────────────────────────────

    def test_display_table_called_once_before_prompt(self):
        """
        display_receipt_table() must be called exactly once on the
        interactive path, before the confirmation prompt is shown.
        """
        parsed = _make_receipt()
        mock_sys = MagicMock()
        mock_sys.stdout.isatty.return_value = True

        with (
            patch("review.reviewer.sys", mock_sys),
            patch("review.reviewer.display_receipt_table") as mock_display,
            patch.object(reviewer_module._console, "input", return_value="n"),
            patch.object(reviewer_module._console, "print"),
        ):
            review_receipt(parsed, auto_confirm=False)

        mock_display.assert_called_once_with(parsed)

    def test_display_table_not_called_on_auto_confirm(self):
        """
        On the auto-confirm path, display_receipt_table() must be skipped
        entirely regardless of what the receipt contains.
        """
        parsed = _make_receipt()
        mock_sys = MagicMock()
        mock_sys.stdout.isatty.return_value = True

        with (
            patch("review.reviewer.sys", mock_sys),
            patch("review.reviewer.display_receipt_table") as mock_display,
        ):
            review_receipt(parsed, auto_confirm=True)

        mock_display.assert_not_called()
