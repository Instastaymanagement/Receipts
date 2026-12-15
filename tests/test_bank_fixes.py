from datetime import date

from receipt_bot.matching import find_bank_match, pair_cancelled, same_merchant


def row(i, amount, day, last4="1002", name="Amazon", **kw):
    return {"id": str(i), "amount": amount, "date": day, "last4": last4, "name": name,
            "reconciliation": "Needs Review", "posted": True, **kw}


def test_identical_charges_take_one():
    rows = [row(2, 33.99, date(2026, 12, 5)), row(1, 33.99, date(2026, 12, 5))]
    assert [r["id"] for r in find_bank_match(rows, 33.99, date(2026, 12, 4), {"1002"}, 2, 7)] == ["1"]


def test_identical_charges_strict_take_one():
    rows = [row(1, 12.74, date(2026, 12, 3)), row(2, 12.74, date(2026, 12, 3))]
    assert find_bank_match(rows, 12.74, date(2026, 12, 1), {"1002"}, 2, 7, strict=True)


def test_equally_close_but_different_charges_still_tie():
    rows = [row(1, 50.0, date(2026, 12, 3), name="Amazon"), row(2, 50.0, date(2026, 12, 3), name="Walmart")]
    assert find_bank_match(rows, 50.0, date(2026, 12, 3), None, 2, 7) is None


def test_cancelled_etransfer_pairs_with_one_sent_line():
    d1 = row(1, 3816.18, date(2026, 12, 9), "9640", "INTERAC ETRNSFR SENT THISTLEDOWN AN")
    d2 = row(2, 3816.18, date(2026, 12, 9), "9640", "INTERAC ETRNSFR SENT THISTLEDOWN AN")
    c = row(3, 3816.18, date(2026, 12, 9), "9640", "INTERAC ETRNSFR CANCEL THISTLEDOWN AN")
    pairs = pair_cancelled([c], [d1, d2])
    assert len(pairs) == 1 and pairs[0][0]["id"] == "3" and pairs[0][1]["id"] == "1"


def test_deposit_is_not_a_cancellation():
    d = row(1, 100.0, date(2026, 12, 9), "9640", "e-Transfer sent Bob")
    c = row(2, 100.0, date(2026, 12, 9), "9640", "e-Transfer received Bob")
    assert pair_cancelled([c], [d]) == []


def test_same_merchant_reads_bill_payment_names():
    assert same_merchant("Xfinity (Comcast)", "Online Transfer / Payment: Debit to COMCAST-XFINITY - Mohamed")
    assert same_merchant("Xfinity Mobile", "XFINITY MOBILE 888-936-4968 PA")
    assert not same_merchant("Eversource", "Online Transfer / Payment: Debit to COMCAST-XFINITY")


from receipt_bot.bank import BankStatements


class _Monday:
    dry_run = True

    def __init__(self):
        self.updates = []

    def update_item(self, board_id, item_id, values):
        self.updates.append((item_id, values))


def _bank(out=(), credits=()):
    b = BankStatements(_Monday())
    b._boards = {"USA": {"2026-11": 1, "2026-12": 2}, "Canada": {"2026-11": 3, "2026-12": 4}}
    for board in (1, 2, 3, 4):
        b._rows[board], b._credits[board] = [], []
    for r in out:
        b._rows[r.pop("board")].append(r)
    for r in credits:
        b._credits[r.pop("board")].append(r)
    return b


def test_payout_booked_to_previous_month_still_finds_its_december_line():
    line = row(9, 3000.95, date(2026, 12, 9), "9640", "INTERAC ETRNSFR SENT THISTLEDOWN", board=4, board_id=4)
    b = _bank(out=[line])
    found = b.find("Canada", 3000.95, date(2026, 12, 9), None, paid_month="2026-11")
    assert found and found.rows[0]["id"] == "9"


def test_refund_matches_store_credit_without_matched_original():
    credit = row(5, 287.53, date(2026, 11, 25), "1002", "XFINITY MOBILE 888-936-4968 PA", board=1, board_id=1)
    b = _bank(credits=[credit])
    assert b.find_refund("USA", 287.53, date(2026, 11, 25), None, vendor="Xfinity Mobile")
    assert not _bank(credits=[dict(credit, board=1)]).find_refund("USA", 287.53, date(2026, 11, 25), None, vendor="Walmart")


def test_monthly_bill_takes_first_payment_after_bill_date():
    name = "Online Transfer / Payment: Debit to COMCAST-XFINITY - Mohamed"
    lines = [row(1, 60.94, date(2026, 11, 9), "2416", name, board=1, board_id=1),
             row(2, 60.94, date(2026, 11, 30), "2416", name, board=1, board_id=1)]
    b = _bank(out=lines)
    found = b.find("USA", 60.94, date(2026, 10, 25), None, late=False, vendor="Xfinity (Comcast)")
    assert found and found.rows[0]["id"] == "1"


def test_cancelled_transfer_settles_both_lines():
    sent = [row(i, 3816.18, date(2026, 12, 9), "9640", "INTERAC ETRNSFR SENT THISTLEDOWN", board=4, board_id=4,
                notes="", issue="") for i in (1, 2)]
    cancel = row(3, 3816.18, date(2026, 12, 9), "9640", "INTERAC ETRNSFR CANCEL THISTLEDOWN", board=4, board_id=4,
                 notes="", issue="")
    b = _bank(out=sent, credits=[cancel])
    assert b.settle_cancelled("Canada", date(2026, 12, 1), date(2026, 12, 10), date(2026, 12, 11)) == 1
    assert {i for i, _ in b.monday.updates} == {"1", "3"}
    left = b.find("Canada", 3816.18, date(2026, 12, 9), None)
    assert left and left.rows[0]["id"] == "2"


def test_store_purchase_does_not_grab_a_later_same_amount_charge():
    b = _bank(out=[row(1, 42.18, date(2026, 12, 20), "1001", "Amazon", board=4, board_id=4)])
    assert b.find("Canada", 42.18, date(2026, 11, 22), None, late=False, vendor="Amazon.ca") is None


from receipt_bot.matching import etransfer_ref


def test_bank_abbreviations():
    assert same_merchant("National Grid", "Online Transfer / Payment: Debit to NGRID06 - WALEED ABDULELAH")
    assert same_merchant("Amazon", "AMZN Mktp CA*AB12")


def test_etransfer_reference():
    assert etransfer_ref("INTERAC ETRNSFR SENT THISTLEDOWN AND EVANS PA 20263431724CA5EC4") == "CA5EC4"
    assert etransfer_ref("Amazon 20263431724CA5EC4") is None


from receipt_bot.matching import split_by_property


def test_rounding_line_goes_to_largest_share():
    lines = [("a", 8000.0), ("b", 5115.99), (None, 0.01)]
    parts = split_by_property(lines, {"a", "b"}, 13116.0, None, names=["Unit A", "Unit B", "Rounding adjustment"])
    assert parts and round(sum(p[1] for p in parts), 2) == 13116.0
    assert dict((p[0], p[1]) for p in parts)["a"] == 8000.01


def test_unnamed_line_still_blocks_split():
    assert split_by_property([("a", 50.0), ("b", 40.0), (None, 10.0)], {"a", "b"}, 100.0, None,
                             names=["x", "y", "Amount owed by Waleed"]) is None
