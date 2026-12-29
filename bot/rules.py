"""Expense Management & Budget Rules from claude.md, as code.

Keep this in sync with claude.md by hand: whenever the rules section of
claude.md changes, this file should change with it in the same commit.
"""
import json
import os
import re
from datetime import datetime, timedelta

CATEGORY_OVERRIDES_PATH = os.path.join(os.path.dirname(__file__), "category_overrides.json")

NEEDS_CATEGORIES = {
    "Rent/Mortgage", "Utilities/Bills", "Groceries", "Insurance/Financial",
    "Loans", "Health", "Transportation", "Home Improvement", "Education",
    "Childcare", "Taxes", "Credit Card",
}
WANTS_CATEGORIES = {
    "Food/Drink", "Shopping", "Entertainment", "Personal Care", "Travel",
    "Pets", "Business/Office", "Charitable Giving",
}
# "Other Expenses" is split by keyword rather than a flat bucket assignment.
OTHER_EXPENSES_NEEDS_KEYWORDS = ("USPS", "PASSPORT", "DMV", " IRS ", "TAX")

INCOME_CATEGORIES = {"Paycheck/Salary/Wages", "Other Income", "Deposits"}
IGNORED_CATEGORIES = {"Investment Income", ""}  # "" = blank-category investment trades
TRANSFER_CATEGORIES = {"Transfer", "CreditCardPaymentSent", "CreditCardPaymentReceived"}

NEAR_DATE_WINDOW_DAYS = 3

# Known recurring card payoffs that show up mislabeled under a normal
# expense category instead of being tagged as a transfer. Matched by
# description substring alone (case-insensitive) -- kept in addition to the
# generalized amount+nearby-date match in classify() because the paired
# CreditCardPaymentReceived record on the target card's own account isn't
# always present (e.g. an account whose Truthifi history doesn't go back
# far enough to have synced that side yet).
KNOWN_MISLABELED_PAYOFF_DESCRIPTIONS = (
    "SAMS CLUB PAYMENT",  # Sam's Club Mastercard payoff, shows up as Shopping
    "ONLINE SCHEDULED PAYMENT TO ACCT# 7298",  # BofA Travel Rewards Visa payoff, shows up as Loans
)

# Truthifi reports a not-yet-posted transaction with this type. Once it posts
# it comes back as a second record with a real type, often a later date and a
# differently worded description, so sync's exact-match dedup keeps both.
PENDING_TRANSACTION_TYPE = "memo"
PENDING_TO_POSTED_MAX_DAYS = 5

# ACH pulls reach the brokerage up to about a week after leaving the bank.
BROKERAGE_DEPOSIT_WINDOW_DAYS = 7

# Bank boilerplate that says nothing about who the counterparty is.
_GENERIC_DESCRIPTION_WORDS = {
    "CO", "THE", "WEB", "PPD", "ID", "IND", "NAME", "ORIG", "ENTRY", "DESCR",
    "SEC", "PURCHASE", "PAYMENT", "PAYPAL", "PAYPALSI", "TST", "ONLINE", "COM",
}


def _parse_date(s):
    return datetime.strptime(s, "%Y-%m-%d")


def _amounts_match(a, b, eps=0.01):
    try:
        return abs(float(a) - float(b)) < eps
    except (TypeError, ValueError):
        return False


def _near(date_a, date_b, days=NEAR_DATE_WINDOW_DAYS):
    try:
        return abs((_parse_date(date_a) - _parse_date(date_b)).days) <= days
    except (TypeError, ValueError):
        return False


def _description_words(description):
    # Amazon's pending rows say MKTPLACE where the posted ones say MKTPL*<id>.
    text = description.upper().replace("MKTPLACE", "MKTPL")
    return set(re.findall(r"[^\W\d_]{2,}", text)) - _GENERIC_DESCRIPTION_WORDS


def _reference_ids(description):
    """Bank reference numbers in a description: long tokens, mostly digits."""
    return {
        tok for tok in re.findall(r"[A-Z0-9]{8,}", description.upper())
        if sum(c.isdigit() for c in tok) >= 4
    }


def _is_posted_copy(pending, posted):
    """True when `posted` looks like the settled version of `pending`. The
    caller has already checked account, amount and date."""
    flows = {pending.get("Flow Direction"), posted.get("Flow Direction")}
    if flows == {"inflow", "outflow"}:
        return False  # a charge and its refund, not two copies of one charge
    a, b = pending.get("Description") or "", posted.get("Description") or ""
    refs_a, refs_b = _reference_ids(a), _reference_ids(b)
    if refs_a and refs_b:
        return bool(refs_a & refs_b)
    return bool(_description_words(a) & _description_words(b))


def drop_pending_duplicates(rows):
    """Remove each pending row whose posted copy is also in `rows`.

    Returns (kept_rows, dropped_rows). Each posted row cancels at most one
    pending row, closest date first, so two real purchases of the same amount
    are not collapsed into one. A pending row with no posted copy is kept: it
    is the only record of that transaction. Runs at analysis time, so it also
    corrects what is already archived without rewriting any CSV.
    """
    def key(row):
        try:
            cents = round(float(row.get("Amount")) * 100)
        except (TypeError, ValueError):
            return None
        return (row.get("Account Name"), row.get("Last4"), cents)

    posted_by_key = {}
    for i, row in enumerate(rows):
        if row.get("Category") and row.get("Transaction Type") != PENDING_TRANSACTION_TYPE:
            posted_by_key.setdefault(key(row), []).append(i)

    pairs = []
    for i, row in enumerate(rows):
        if not row.get("Category") or row.get("Transaction Type") != PENDING_TRANSACTION_TYPE:
            continue
        if key(row) is None:
            continue
        for j in posted_by_key.get(key(row), []):
            try:
                gap = (_parse_date(rows[j]["Date"]) - _parse_date(row["Date"])).days
            except (KeyError, TypeError, ValueError):
                continue
            if 0 <= gap <= PENDING_TO_POSTED_MAX_DAYS and _is_posted_copy(row, rows[j]):
                pairs.append((gap, i, j))

    dropped, used = set(), set()
    for _, i, j in sorted(pairs):
        if i not in dropped and j not in used:
            dropped.add(i)
            used.add(j)
    return (
        [r for i, r in enumerate(rows) if i not in dropped],
        [r for i, r in enumerate(rows) if i in dropped],
    )


def drop_country_suffix_duplicates(rows):
    """Remove the second copy of a posted row that Truthifi re-sent with only
    a trailing " US" added to (or taken off) the description, on the same
    account and date for the same amount. Returns (kept_rows, dropped_rows).

    Rows with identical descriptions are left alone: two equal transit fares
    or coffees on one day are real. Pairing is one to one.
    """
    def key(row, description):
        return (row.get("Date"), row.get("Account Name"), row.get("Last4"),
                row.get("Transaction Type"), row.get("Flow Direction"),
                str(row.get("Amount")), description)

    plain = {}
    for i, row in enumerate(rows):
        plain.setdefault(key(row, (row.get("Description") or "").upper()), []).append(i)

    dropped = set()
    for i, row in enumerate(rows):
        desc = (row.get("Description") or "").upper()
        if not row.get("Category") or not desc.endswith(" US"):
            continue
        twins = plain.get(key(row, desc[:-len(" US")].rstrip()))
        if twins:
            twins.pop()
            dropped.add(i)
    return (
        [r for i, r in enumerate(rows) if i not in dropped],
        [r for i, r in enumerate(rows) if i in dropped],
    )


def transfer_direction(row):
    """"inflow", "outflow" or None (unknown) for a transfer row.

    Truthifi labels every transfer's flow "transfer", never inflow/outflow,
    so the direction has to come from the transaction type. A pending row's
    type does not say either, which leaves its description.
    """
    flow = row.get("Flow Direction")
    if flow in ("inflow", "outflow"):
        return flow
    kind = row.get("Transaction Type")
    if kind in ("cash_deposit", "refund", "credit_card_payment_or_credit"):
        return "inflow"
    if kind in ("payment_from_account", "cash_withdrawal"):
        return "outflow"
    desc = (row.get("Description") or "").lower()
    if re.search(r"\b(transfer|payment) from\b|\bcredit\b|\bdeposit\b", desc):
        return "inflow"
    if re.search(r"\b(transfer|payment) to\b|\bwithdrawal\b", desc):
        return "outflow"
    return None


def other_expenses_bucket(description):
    desc_upper = f" {description.upper()} "
    if any(kw in desc_upper for kw in OTHER_EXPENSES_NEEDS_KEYWORDS):
        return "Needs"
    return "Wants"


def load_category_overrides():
    """User-maintained merchant -> category corrections (see
    category_overrides.json), for cases where Truthifi's own category tag
    is wrong or inconsistent across months (e.g. a school meals payment
    tagged Education in some months and Charitable Giving in others).
    Each entry: {"pattern": <case-insensitive substring of Description>,
    "category": <category to force it to>}.
    """
    if not os.path.exists(CATEGORY_OVERRIDES_PATH):
        return []
    with open(CATEGORY_OVERRIDES_PATH) as f:
        return json.load(f)


def apply_category_overrides(rows, overrides=None):
    """Returns a new list of rows with Category replaced wherever the
    Description matches an override pattern. Applied at analysis (read)
    time rather than at sync (write) time, so it retroactively corrects
    everything already archived in Drive without needing to rewrite those
    CSVs, and a future override edit applies immediately on the next run."""
    overrides = load_category_overrides() if overrides is None else overrides
    if not overrides:
        return rows
    out = []
    for row in rows:
        desc_upper = (row.get("Description") or "").upper()
        match = next(
            (o for o in overrides if o["pattern"].upper() in desc_upper), None
        )
        if match:
            row = dict(row)
            row["Category"] = match["category"]
        out.append(row)
    return out


def classify(rows):
    """Apply de-duplication + 50/30/20 categorization to a list of CSV row
    dicts (see csv_io.HEADER). Returns a dict:
      {
        "needs": [rows...], "wants": [rows...],
        "savings_total": float,
        "income_total": float,
        "excluded": [rows...],   # de-duplicated internal transfers/payoffs
        "pending_duplicates": [rows...],    # pending copies of posted rows
        "resent_duplicates": [rows...],     # posted rows sent twice, reworded
        "assumed_card_payoffs": [rows...],  # subset of excluded: Robinhood
                                 # payments taken to be card payoffs with no
                                 # matching payment line on the card
      }
    Each row in needs/wants gets a "_signed_amount" field: positive for a
    normal charge, negative for a refund/credit against that category (so
    totals net out correctly).
    """
    rows, resent_duplicates = drop_country_suffix_duplicates(rows)
    rows, pending_duplicates = drop_pending_duplicates(rows)
    rows = apply_category_overrides(rows)

    cc_received = [
        r for r in rows if r.get("Category") == "CreditCardPaymentReceived"
    ]
    brokerage_deposits = [
        r for r in rows
        if r.get("Transaction Type") == "cash_deposit"
        and (r.get("Account Type") or "").lower() == "investing"
        and "robinhood" in (r.get("Institution") or "").lower()
        # not a move between two Robinhood accounts
        and "transfer from" not in (r.get("Description") or "").lower()
    ]
    rh_card_payments = [
        r for r in rows
        if r.get("Category") == "CreditCardPaymentSent"
        and "robinhood" in (r.get("Account Name") or "").lower()
    ]

    needs, wants, excluded, assumed_card_payoffs = [], [], [], []
    savings_total = 0.0
    income_total = 0.0

    for row in rows:
        category = row.get("Category", "")
        flow = row.get("Flow Direction", "")
        amount = row.get("Amount", 0)
        description = row.get("Description", "")

        if category in IGNORED_CATEGORIES:
            continue

        if category in ("CreditCardPaymentSent", "CreditCardPaymentReceived"):
            excluded.append(row)
            continue

        if category == "Transfer":
            direction = transfer_direction(row)
            is_robinhood = "robinhood" in description.lower()
            is_savings_account = "saving" in (row.get("Account Type") or "").lower()
            if is_savings_account and direction == "inflow" and not is_robinhood:
                # Counted on the savings account's side only. The checking
                # side is excluded below, so it can't be counted twice or
                # confused with another same-day transfer of the same amount.
                savings_total += float(amount)
            elif is_robinhood and direction != "inflow":
                if any(
                    _amounts_match(amount, p["Amount"]) and _near(row["Date"], p["Date"])
                    for p in rh_card_payments
                ):
                    excluded.append(row)
                elif any(
                    _amounts_match(amount, d["Amount"])
                    and _near(row["Date"], d["Date"], BROKERAGE_DEPOSIT_WINDOW_DAYS)
                    for d in brokerage_deposits
                ) or (direction == "outflow" and float(amount).is_integer()):
                    savings_total += float(amount)
                else:
                    # Neither side is archived (the card's history starts
                    # 2026-04, the brokerage's 2025-08). Brokerage funding is
                    # made in whole dollars and card balances are not.
                    excluded.append(row)
                    assumed_card_payoffs.append(row)
            else:
                # Money coming back from Robinhood, the other side of a
                # transfer, an ATM withdrawal, Zelle-to-self, a check, etc.
                excluded.append(row)
            continue

        # Mislabeled card payoff hiding under a normal category: matches a
        # CreditCardPaymentReceived line by amount + nearby date, or matches
        # one of the known recurring patterns by description alone.
        desc_upper = description.upper()
        is_known_payoff_pattern = any(
            pat in desc_upper for pat in KNOWN_MISLABELED_PAYOFF_DESCRIPTIONS
        )
        is_mislabeled_payoff = is_known_payoff_pattern or any(
            _amounts_match(amount, c["Amount"]) and _near(row["Date"], c["Date"])
            for c in cc_received
        )
        if is_mislabeled_payoff:
            excluded.append(row)
            continue

        if category in INCOME_CATEGORIES:
            if flow == "inflow":
                income_total += float(amount)
            continue

        bucket = None
        if category in NEEDS_CATEGORIES:
            bucket = "needs"
        elif category in WANTS_CATEGORIES:
            bucket = "wants"
        elif category == "Other Expenses":
            bucket = "needs" if other_expenses_bucket(description) == "Needs" else "wants"

        if bucket is None:
            continue

        signed = float(amount) if flow == "outflow" else -float(amount)
        row = dict(row)
        row["_signed_amount"] = signed
        (needs if bucket == "needs" else wants).append(row)

    return {
        "needs": needs,
        "wants": wants,
        "savings_total": savings_total,
        "income_total": income_total,
        "excluded": excluded,
        "pending_duplicates": pending_duplicates,
        "resent_duplicates": resent_duplicates,
        "assumed_card_payoffs": assumed_card_payoffs,
    }
