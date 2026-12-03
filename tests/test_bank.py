from datetime import date

from receipt_bot.bank import BankStatements, account_last4s, board_month, last4, months_around
from receipt_bot.config import BANK
from receipt_bot.matching import find_bank_match


def row(id, amount, when, last4="9906", name="Costco", **kw):
    return {"id": id, "board_id": 1, "name": name, "date": date.fromisoformat(when), "amount": amount,
            "last4": last4, "account_text": f"Account ••{last4}", "reconciliation": "Unmatched",
            "posted": True, "notes": "", **kw}


def match(rows, total, when, last4s=None, any_date=False):
    found = find_bank_match(rows, total, date.fromisoformat(when), last4s, 2, 7, any_date)
    return [r["id"] for r in found] if found else None


def test_single_line_within_window():
    rows = [row("a", 53.38, "2026-10-21"), row("b", 53.38, "2026-11-15")]
    assert match(rows, 53.38, "2026-10-19") == ["a"]
    assert match(rows, 53.38, "2026-10-01") is None  # bank date too far from the receipt


def test_account_filter():
    rows = [row("a", 50.0, "2026-10-05", last4="1001"), row("b", 50.0, "2026-10-05", last4="9640")]
    assert match(rows, 50.0, "2026-10-04", {"9640"}) == ["b"]
    assert match(rows, 50.0, "2026-10-04") is None  # two accounts, same day: ambiguous


def test_closest_of_two_wins_ties_dont():
    rows = [row("a", 53.09, "2026-10-09"), row("b", 53.09, "2026-10-14")]
    assert match(rows, 53.09, "2026-10-12") == ["b"]
    rows = [row("a", 20.0, "2026-10-10"), row("b", 20.0, "2026-10-14")]
    assert match(rows, 20.0, "2026-10-12") is None


def test_split_charges_same_merchant():
    rows = [row("a", 37.28, "2026-10-15"), row("b", 76.82, "2026-10-15"), row("c", 116.61, "2026-10-09"),
            row("d", 12.00, "2026-10-15", name="Smash")]
    assert sorted(match(rows, 114.10, "2026-10-13")) == ["a", "b"]
    rows = [row("a", 116.61, "2026-10-09"), row("b", 194.40, "2026-10-09"), row("c", 105.06, "2026-10-09"),
            row("d", 53.09, "2026-10-09")]
    assert sorted(match(rows, 469.16, "2026-10-07")) == ["a", "b", "c", "d"]


def test_split_never_mixes_merchants_or_accounts():
    rows = [row("a", 37.28, "2026-10-15"), row("b", 76.82, "2026-10-15", name="Walmart")]
    assert match(rows, 114.10, "2026-10-13") is None
    rows = [row("a", 37.28, "2026-10-15"), row("b", 76.82, "2026-10-15", last4="1001")]
    assert match(rows, 114.10, "2026-10-13") is None


def test_paid_month_looks_anywhere():
    rows = [row("a", 146.90, "2026-11-02", last4="9640", name="INTERAC ETRNSFR SENT PRIYANK")]
    assert match(rows, 146.90, "2026-10-20") is None
    assert match(rows, 146.90, "2026-10-20", any_date=True) == ["a"]


def test_helpers():
    assert board_month("November", "Bank transactions posted in November 2026, filed here.") == "2026-11"
    assert board_month("Bank Statements · October 2026", None) == "2026-10"
    assert board_month("October", None) is None
    assert last4("RBC Business Mastercard ••9906") == "9906"
    assert last4("Unrecognized account") == ""
    assert months_around(date(2026, 10, 10)) == ["2026-10"]
    assert months_around(date(2026, 12, 29)) == ["2026-12", "2027-01"]
    assert months_around(date(2026, 9, 20), 45) == ["2026-09", "2026-10", "2026-11"]
    assert account_last4s("Canada", None) is None
    assert account_last4s("Canada", "BMO Chequing 9640") == {"9640"}
    assert account_last4s("Canada", "Cash") == set()
    assert account_last4s("USA", "Mercury") == {"2611", "8864", "3334", "0000"}
    assert account_last4s("USA", "Amex 1002") == {"1002"}  # US Amex/Chase are synced since Oct 2026
    assert account_last4s("USA", "Cash") == set()


class FakeMonday:
    def __init__(self):
        self.updates = []

    def workspace_boards_with_columns(self, ws, cols):
        return [
            {"id": "11", "name": "November", "description": "Bank transactions posted in November 2026.",
             "column_ids": {BANK["Canada"]["plaid_id"]}},
            {"id": "12", "name": "November", "description": "Expenses", "column_ids": set()},
        ]

    def board_items(self, board_id, cols):
        c = BANK["Canada"]

        def item(id, name, when, out, account, recon="Unmatched", status="Posted"):
            return {"id": id, "name": name, "group": {"title": account}, "cols": {
                c["date"]: {"text": when}, c["account"]: {"text": account}, c["money_out"]: {"text": out},
                c["reconciliation"]: {"text": recon}, c["bank_status"]: {"text": status}, c["notes"]: {"text": ""}}}
        return [
            item("p1", "INTERAC ETRNSFR SENT PRIYANK", "2026-11-02", "146.9", "BMO Chequing ••9640"),
            item("p2", "Walmart", "2026-11-02", "93.32", "Amex Business Platinum ••1001", status="Pending"),
            item("p3", "Costco", "2026-11-03", "40", "RBC Business Mastercard ••9906", recon="Matched"),
            item("p4", "Deposit", "2026-11-03", "", "RBC Chequing ••3290"),
        ]

    def update_item(self, board_id, item_id, values):
        self.updates.append((board_id, item_id, values))


def test_bank_statements_find_and_claim():
    fake = FakeMonday()
    bank = BankStatements(fake)
    m = bank.find("Canada", 146.90, date(2026, 10, 29), None, paid_month="2026-11")
    assert m.account == "BMO Chequing 9640" and [r["id"] for r in m.rows] == ["p1"]
    bank.claim(m, "Canada", 500, "900", "Priyank Mistri", date(2026, 11, 3))
    board, item, values = fake.updates[0]
    assert (board, item) == (11, "p1")
    assert values[BANK["Canada"]["reconciliation"]] == {"label": "Matched"}
    assert "item 900" in values[BANK["Canada"]["notes"]]["text"]
    # Claimed lines aren't offered again in the same run.
    assert bank.find("Canada", 146.90, date(2026, 10, 29), None, paid_month="2026-11") is None

    # A pending line gives the account but isn't marked Matched yet.
    m = bank.find("Canada", 93.32, date(2026, 11, 2), None)
    assert m.account == "Amex 1001"
    bank.claim(m, "Canada", 500, "901", "Walmart", date(2026, 11, 3))
    assert len(fake.updates) == 1

    # Settled lines are ignored, and accounts the bank doesn't cover are skipped.
    assert bank.find("Canada", 40.0, date(2026, 11, 3), None) is None
    assert bank.find("Canada", 146.90, date(2026, 11, 2), "Cash") is None


class LateMonday(FakeMonday):
    def workspace_boards_with_columns(self, ws, cols):
        p = BANK["Canada"]["plaid_id"]
        return [{"id": "21", "name": "September", "description": "September 2026", "column_ids": {p}},
                {"id": "22", "name": "October", "description": "October 2026", "column_ids": {p}}]

    def board_items(self, board_id, cols):
        c = BANK["Canada"]
        if board_id != 22:
            return []

        def item(id, name, when, out, account):
            return {"id": id, "name": name, "group": {"title": account}, "cols": {
                c["date"]: {"text": when}, c["account"]: {"text": account}, c["money_out"]: {"text": out},
                c["reconciliation"]: {"text": "Unmatched"}, c["bank_status"]: {"text": "Posted"}, c["notes"]: {"text": ""}}}
        return [item("h1", "London Hydro Inc.", "2026-10-19", "346.78", "RBC Business Mastercard ••9906"),
                item("a1", "Amazon", "2026-10-01", "85.87", "Amex Business Platinum ••1001"),
                item("x1", "Costco", "2026-10-20", "50", "RBC Business Mastercard ••9906"),
                item("x2", "Walmart", "2026-10-22", "50", "Amex Business Platinum ••1001")]


def test_bill_paid_next_month_is_found_and_dated_by_the_bank():
    bank = BankStatements(LateMonday())
    m = bank.find("Canada", 346.78, date(2026, 9, 28), None)      # paid 21 days later
    assert [r["id"] for r in m.rows] == ["h1"] and m.paid == date(2026, 10, 19)
    m = bank.find("Canada", 85.87, date(2026, 9, 30), None)       # charged the next day, next month
    assert m.paid == date(2026, 10, 1) and m.account == "Amex 1001"
    assert bank.find("Canada", 50.0, date(2026, 9, 25), None) is None  # two late lines: not a guess
    assert bank.find("Canada", 346.78, date(2026, 8, 1), None) is None  # too late to be this bill


class RefundMonday(FakeMonday):
    def workspace_boards_with_columns(self, ws, cols):
        p = BANK["Canada"]["plaid_id"]
        return [{"id": "31", "name": "October", "description": "October 2026", "column_ids": {p}},
                {"id": "32", "name": "November", "description": "November 2026", "column_ids": {p}}]

    def board_items(self, board_id, cols):
        c = BANK["Canada"]

        def item(id, name, when, out, money_in, recon, account="Amex Business Platinum ••1001"):
            return {"id": id, "name": name, "group": {"title": account}, "cols": {
                c["date"]: {"text": when}, c["account"]: {"text": account}, c["money_out"]: {"text": out},
                c["money_in"]: {"text": money_in}, c["reconciliation"]: {"text": recon},
                c["bank_status"]: {"text": "Posted"}, c["notes"]: {"text": ""}}}
        if board_id == 31:
            return [item("buy", "Amazon", "2026-10-27", "16.92", "", "Matched"),
                    item("buy2", "Amazon", "2026-10-10", "74.68", "", "Needs Review")]
        return [item("ref", "AMAZON.CA 866-216-1072", "2026-11-04", "", "16.92", "Needs Review"),
                item("ref2", "AMAZON.CA", "2026-11-05", "", "74.68", "Needs Review")]


def test_refund_matched_only_when_its_purchase_is():
    fake = RefundMonday()
    bank = BankStatements(fake)
    m = bank.find_refund("Canada", 16.92, date(2026, 10, 29), None)
    assert [r["id"] for r in m.rows] == ["ref"] and m.original["id"] == "buy" and m.account == "Amex 1001"
    bank.claim(m, "Canada", 500, "700", "Amazon.ca", date(2026, 11, 5))
    board, item, values = fake.updates[0]
    assert (board, item) == (32, "ref") and values[BANK["Canada"]["reconciliation"]] == {"label": "Matched"}
    assert "refunds the purchase on bank item buy" in values[BANK["Canada"]["notes"]]["text"]
    # Its purchase isn't matched yet: the credit is left for review.
    assert bank.find_refund("Canada", 74.68, date(2026, 11, 2), None) is None


def test_bill_plus_processor_fee_line():
    rows = [row("e", 64.20, "2026-11-23", name="Enbridge Gas"), row("k", 1.12, "2026-11-23", name="KUBRAENBRIDGECONVFEE"),
            row("x", 1.12, "2026-11-10", name="KUBRAENBRIDGECONVFEE")]
    assert sorted(match(rows, 65.32, "2026-11-20")) == ["e", "k"]
    # The fee has to be on the same account and within a day of the bill.
    rows = [row("e", 64.20, "2026-11-23", name="Enbridge Gas"), row("k", 1.12, "2026-11-23", last4="1001", name="KUBRA FEE")]
    assert match(rows, 65.32, "2026-11-20") is None
    rows = [row("e", 64.20, "2026-11-23", name="Enbridge Gas"), row("k", 1.12, "2026-11-27", name="KUBRA FEE")]
    assert match(rows, 65.32, "2026-11-20") is None
    # Two different bills that could each take the fee: ambiguous, left for a person.
    rows = [row("e", 64.20, "2026-11-23", name="Enbridge Gas"), row("h", 64.20, "2026-11-23", name="London Hydro"),
            row("k", 1.12, "2026-11-23", name="KUBRA FEE")]
    assert match(rows, 65.32, "2026-11-20") is None


def test_linked_bank_ids():
    from receipt_bot.bank import linked_bank_ids
    notes = ("Bank: paid from RBC ••9906: 'Monteagudo.ivy' $931.44 on Nov 16 (bank item 13571296051).\n"
             "Bank: split charge 64.20 + 1.12 = $65.32 (bank items 13633697433, 13633712764)")
    assert linked_bank_ids(notes) == ["13571296051", "13633697433", "13633712764"]
    assert linked_bank_ids("no bank line") == []


class DroppedMonday(FakeMonday):
    """A Matched line the bank feed knocked back to Needs Review."""
    def workspace_boards_with_columns(self, ws, cols):
        p = BANK["Canada"]["plaid_id"]
        return [{"id": "31", "name": "November", "description": "November 2026", "column_ids": {p}}]

    def board_items(self, board_id, cols):
        c = BANK["Canada"]
        if board_id != 31:
            return []

        def item(id, name, when, out, status):
            return {"id": id, "name": name, "group": {"title": "RBC Business Mastercard ••9906"}, "cols": {
                c["date"]: {"text": when}, c["account"]: {"text": "RBC Business Mastercard ••9906"},
                c["money_out"]: {"text": out}, c["reconciliation"]: {"text": status},
                c["bank_status"]: {"text": "Posted"}, c["notes"]: {"text": "old note"}}}
        return [item("13571296051", "Monteagudo.ivy", "2026-11-16", "931.44", "Needs Review"),
                item("13452497197", "Monteagudo.ivy", "2026-11-02", "1034.33", "Matched")]


def test_rematch_puts_linked_line_back_to_matched():
    fake = DroppedMonday()
    bank = BankStatements(fake)
    notes = "Bank: paid from RBC: 'Monteagudo.ivy' $931.44 on Nov 16 (bank item 13571296051)."
    fixed = bank.rematch("Canada", notes, date(2026, 11, 16), 500, "900", "Ivy Monteagudo", date(2026, 12, 3))
    assert [r["id"] for r in fixed] == ["13571296051"]
    board, item, values = fake.updates[0]
    assert (board, item) == (31, "13571296051")
    assert values[BANK["Canada"]["reconciliation"]] == {"label": "Matched"}
    assert values[BANK["Canada"]["notes"]]["text"].startswith("old note\nExpense: Ivy Monteagudo")
    # Already Matched lines are left alone; notes without a bank line give None.
    bank2 = BankStatements(DroppedMonday())
    assert bank2.rematch("Canada", "(bank item 13452497197)", date(2026, 11, 2), 500, "901", "Ivy", date(2026, 12, 3)) == []
    assert bank2.rematch("Canada", "nothing here", date(2026, 11, 2), 500, "901", "Ivy", date(2026, 12, 3)) is None
