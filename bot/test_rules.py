"""Tests for classify(): pending copies and what counts as savings.

Rows are shaped like the archive's: every transfer has Flow Direction
"transfer", and a pending transaction has type "memo".
"""
from bot.rules import classify, drop_pending_duplicates

CHECKING = ("TOTAL CHECKING", "Chase", "Banking (checking)", "0001")
SAVINGS = ("CHASE SAVINGS", "Chase", "Banking (savings)", "0002")
CARD = ("Robinhood Credit Card", "Robinhood", "Credit", "0003")
BROKERAGE = ("Robinhood individual", "Robinhood", "Investing", "0004")


def _row(date, account, description, kind, category, amount, flow="transfer"):
    return {
        "Date": date, "Account Name": account[0], "Institution": account[1],
        "Account Type": account[2], "Last4": account[3],
        "Description": description, "Transaction Type": kind,
        "Category": category, "Flow Direction": flow, "Amount": str(amount),
        "Quantity": "", "Price": "", "Fees": "", "Security": "",
    }


def _charge(date, description, amount, kind="credit_card_charge", flow="outflow",
            account=CARD, category="Shopping"):
    return _row(date, account, description, kind, category, amount, flow)


# -- pending copies --

def test_pending_copy_is_dropped_once_the_posted_row_exists():
    rows = [
        _row("2026-11-28", CHECKING,
             "ORIG CO NAME:EMPLOYER CO ENTRY DESCR:PAYROLL SEC:PPD ORIG ID:0259999999",
             "memo", "Paycheck/Salary/Wages", 1000.5, "inflow"),
        _row("2026-11-30", CHECKING, "EMPLOYER PAYROLL PPD ID: 0259999999",
             "cash_deposit", "Paycheck/Salary/Wages", 1000.5, "inflow"),
    ]
    result = classify(rows)
    assert result["income_total"] == 1000.5
    assert result["pending_duplicates"] == [rows[0]]


def test_pending_row_without_a_posted_copy_still_counts():
    result = classify([_charge("2026-11-03", "YMCA", 91, kind="memo")])
    assert len(result["wants"]) == 1


def test_amazon_wording_change_is_recognized():
    rows = [_charge("2026-11-12", "AMAZON MKTPLACE PMTS", 58.63, kind="memo"),
            _charge("2026-11-13", "AMAZON MKTPL*ZE28D2WP3", 58.63)]
    assert drop_pending_duplicates(rows) == ([rows[1]], [rows[0]])


def test_one_posted_row_cancels_only_one_pending_row():
    rows = [_charge("2026-12-05", "Dunkin' Donuts", 25, kind="memo"),
            _charge("2026-12-06", "Dunkin' Donuts", 25, kind="memo"),
            _charge("2026-12-07", "Dunkin' Donuts", 25)]
    assert drop_pending_duplicates(rows) == ([rows[0], rows[2]], [rows[1]])


def test_unrelated_rows_of_the_same_amount_are_kept():
    pending = _charge("2026-11-03", "ORIG CO NAME:PAYPAL SEC:WEB IND ID:HULU",
                      23.45, kind="memo")
    for other in (
        _charge("2026-11-03", "Spotify", 23.45),                       # merchant
        _charge("2026-11-02", "PAYPAL PURCHASE HULU", 23.45),          # earlier
        _charge("2026-11-09", "PAYPAL PURCHASE HULU", 23.45),          # too late
        _charge("2026-11-04", "PAYPAL PURCHASE HULU", 23.46),          # amount
        _charge("2026-11-04", "PAYPAL PURCHASE HULU", 23.45, account=CHECKING),
        _charge("2026-11-04", "HULU REFUND", 23.45, kind="refund", flow="inflow"),
    ):
        assert drop_pending_duplicates([pending, other])[1] == []


def test_different_reference_numbers_are_different_transactions():
    rows = [
        _row("2026-10-13", CHECKING, "Online Transfer to a XX65 transaction#:31000464963",
             "memo", "Transfer", 300),
        _row("2026-10-13", CHECKING, "Online Transfer 31000429445 to b ##65",
             "payment_from_account", "Transfer", 300),
    ]
    assert drop_pending_duplicates(rows)[1] == []


def test_posted_row_resent_with_a_country_suffix_counts_once():
    rows = [_charge("2026-09-16", "PRIMO BRANDS/WATERSERV US", 104.89),
            _charge("2026-09-16", "PRIMO BRANDS/WATERSERV", 104.89)]
    result = classify(rows)
    assert len(result["wants"]) == 1
    assert result["resent_duplicates"] == [rows[0]]


def test_real_same_day_repeats_are_kept():
    rows = [_charge("2026-09-11", "PATH TAPP PAYGO CP", 3),
            _charge("2026-09-11", "PATH TAPP PAYGO CP", 3),
            _charge("2026-09-12", "PATH TAPP PAYGO CP US", 3)]
    assert len(classify(rows)["wants"]) == 3


# -- savings --

def _robinhood(date, amount, kind="payment_from_account"):
    return _row(date, CHECKING, "Robinhood", kind, "Transfer", amount)


def test_deposit_from_robinhood_is_not_savings():
    result = classify([_robinhood("2026-09-09", 15000, kind="cash_deposit")])
    assert result["savings_total"] == 0
    assert result["income_total"] == 0
    assert len(result["excluded"]) == 1


def test_transfer_to_savings_counts_once_despite_a_same_day_lookalike():
    rows = [
        _row("2026-09-18", CHECKING, "Online Transfer to SAV ...0002 transaction#: 30456050619",
             "payment_from_account", "Transfer", 500),
        _row("2026-09-18", SAVINGS, "Online Transfer from CHK ...0001 transaction#: 30456050619",
             "cash_deposit", "Transfer", 500),
        _row("2026-09-18", CHECKING, "Zelle payment to self", "payment_from_account",
             "Transfer", 500),
    ]
    assert classify(rows)["savings_total"] == 500


def test_withdrawal_from_savings_is_not_savings():
    rows = [_row("2026-09-18", SAVINGS, "Online Transfer to CHK ...0001",
                 "payment_from_account", "Transfer", 500)]
    assert classify(rows)["savings_total"] == 0


def test_robinhood_payment_matching_the_card_is_a_payoff():
    rows = [_robinhood("2026-05-04", 862),
            _row("2026-05-03", CARD, "Payment", "credit_card_payment_or_credit",
                 "CreditCardPaymentSent", 862)]
    result = classify(rows)
    assert result["savings_total"] == 0
    assert result["assumed_card_payoffs"] == []


def test_robinhood_payment_matching_a_brokerage_deposit_is_savings():
    rows = [_robinhood("2026-08-14", 2000.25),
            _row("2026-08-19", BROKERAGE, "ACH deposit of $2000.25 into Robinhood",
                 "cash_deposit", "", 2000.25, "inflow")]
    assert classify(rows)["savings_total"] == 2000.25


def test_unmatched_robinhood_payment_falls_back_to_whole_dollars():
    payoff = _robinhood("2026-03-03", 542.28)
    result = classify([payoff, _robinhood("2026-02-03", 27000)])
    assert result["savings_total"] == 27000
    assert result["assumed_card_payoffs"] == [payoff]
