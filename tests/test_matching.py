from datetime import date

from receipt_bot.matching import already_logged, find_statement_match, resolve_account, split_by_property


def item(id, amount, when, account="", receipt="Missing", ref="", notes=""):
    return {"id": id, "cols": {
        "amount": {"text": amount}, "exp_date": {"text": when}, "account": {"text": account},
        "receipt_status": {"text": receipt}, "statement_ref": {"text": ref}, "notes": {"text": notes},
    }}


def test_resolve_account():
    assert resolve_account("USA", "Amex 1007", None) == "Amex 1007"
    assert resolve_account("USA", "RBC Chequing 3290", None) is None  # Canada label on a US receipt
    assert resolve_account("Canada", None, "3290") == "RBC Chequing 3290"
    assert resolve_account("Canada", None, "9640") == "BMO Chequing 9640"
    assert resolve_account("Canada", None, "0000") is None
    assert resolve_account("Canada", None, "6827") == "Mastercard 9906"  # second card on the RBC ••9906 account
    assert resolve_account("USA", None, "6827") is None
    assert resolve_account("Canada", None, "0430") == "Amex 1001"  # Amex Canada card on the ••1001 account


def test_statement_match_picks_closest_unreceipted_line():
    items = [
        item("a", "84.12", "2026-11-01"),
        item("b", "84.12", "2026-11-04"),
        item("c", "84.12", "2026-11-03", receipt="Uploaded"),
        item("d", "84.10", "2026-11-03"),
    ]
    assert find_statement_match(items, 84.12, date(2026, 11, 3), None)["id"] == "b"


def test_statement_match_respects_account_and_window():
    items = [item("a", "50", "2026-11-03", account="Amex 1002"), item("b", "50", "2026-11-10")]
    assert find_statement_match(items, 50.0, date(2026, 11, 3), "Amex 1007") is None


def test_already_logged_by_ref_or_note():
    items = [item("a", "1", "2026-11-01", ref="slack:1.2:0"), item("b", "1", "2026-11-01", notes="From Slack (slack:3.4:0)")]
    assert already_logged(items, "slack:1.2:0")["id"] == "a"
    assert already_logged(items, "slack:3.4:0")["id"] == "b"
    assert already_logged(items, "slack:5.6:0") is None


from receipt_bot.matching import resolve_property

IDS = {"thistle": {}, "sarnia": {}, "crab": {}}


def test_post_wins_and_flags_disagreement():
    pid, how, problem, warn = resolve_property(IDS, "crab", "thistle", None, "Thistledown")
    assert (pid, how, problem) == ("crab", "Slack post", None)
    assert "different property" in warn


def test_label_and_address_agree_is_green():
    assert resolve_property(IDS, None, "thistle", "thistle")[:3] == ("thistle", "file name/PO + shipping address", None)


def test_unlisted_address_falls_back_to_label():
    pid, how, problem, note = resolve_property(IDS, None, "thistle", None, "Thistledown", "24 Ranchwood Crescent")
    assert (pid, how, problem) == ("thistle", "file name/PO", None)
    assert "24 Ranchwood" in note


def test_address_only():
    assert resolve_property(IDS, None, None, "sarnia")[:3] == ("sarnia", "shipping address", None)


def test_label_and_address_conflict():
    pid, _, problem, _ = resolve_property(IDS, None, "thistle", "sarnia", "Thistledown", "600 Sarnia Rd")
    assert pid is None and "different properties" in problem


def test_nothing_matches_tells_slack():
    pid, _, problem, _ = resolve_property(IDS, None, None, None, "Ranchwood", "290 Ashland Ave Apt 316")
    assert pid is None and "290 Ashland" in problem and "Ranchwood" in problem


def test_unknown_ids_ignored():
    assert resolve_property(IDS, "bogus", None, "sarnia")[0] == "sarnia"


from receipt_bot.matching import booking_month


def test_booking_month_defaults_to_receipt_month():
    assert booking_month(date(2026, 8, 14), None) == ("2026-08", False)


def test_booking_month_paid_in_override():
    assert booking_month(date(2026, 8, 14), "2026-10") == ("2026-10", True)
    assert booking_month(date(2026, 10, 2), "2026-10") == ("2026-10", False)
    assert booking_month(date(2026, 8, 14), "October") == ("2026-08", False)  # unparseable: ignore


def test_paid_month_match_ignores_date_window():
    items = [item("a", "120.00", "2026-10-20")]
    assert find_statement_match(items, 120.0, date(2026, 8, 14), None) is None
    assert find_statement_match(items, 120.0, date(2026, 8, 14), None, any_date=True)["id"] == "a"


from receipt_bot.matching import find_duplicate


def dup_item(id, amount, when, prop="", ref="slack:1.2:0"):
    it = item(id, amount, when, receipt="Uploaded", ref=ref)
    it["cols"]["property"] = {"text": prop}
    return it


def test_duplicate_same_bill_posted_twice():
    items = [dup_item("a", "84.12", "2026-09-22", "Nottinghill")]
    assert find_duplicate(items, 84.12, date(2026, 9, 22), "Nottinghill")["id"] == "a"
    assert find_duplicate(items, 84.12, date(2026, 9, 22), "Walsh") is None
    assert find_duplicate(items, 84.12, date(2026, 9, 23), "Nottinghill") is None
    assert find_duplicate([dup_item("b", "84.12", "2026-09-22", ref="")], 84.12, date(2026, 9, 22), None) is None


from receipt_bot.matching import split_logged


def test_split_bill_logs_each_part_once_in_any_order():
    items = [item("a", "62.15", "2026-10-10", ref="slack:9.9:0")]
    # The Walsh part is missing: it gets its own ref, whichever order the parts come back in.
    assert split_logged(items, "slack:9.9:0", 50.85) == (None, "slack:9.9:0#1")
    assert split_logged(items, "slack:9.9:0", 62.15)[0]["id"] == "a"
    items.append(item("b", "50.85", "2026-10-10", ref="slack:9.9:0#1"))
    assert split_logged(items, "slack:9.9:0", 50.85)[0]["id"] == "b"
    assert split_logged(items, "slack:9.9:00", 1.0) == (None, "slack:9.9:00")


def test_split_found_through_notes_when_attached_to_statement_line():
    items = [item("a", "62.15", "2026-10-10", ref="AMEX-123", notes="From Slack (slack:9.9:0) by Ivy")]
    assert split_logged(items, "slack:9.9:0", 62.15)[0]["id"] == "a"
    assert split_logged(items, "slack:9.9:0", 50.85) == (None, "slack:9.9:0#1")


def test_split_by_property_garbage_statement():
    # Mike's garbage-collection statement: 5 properties, $325 total, no tax.
    ids = {"princess", "evans", "spruce", "crabtree", "commissioners"}
    lines = [("princess", 45.0), ("evans", 45.0), ("spruce", 45.0), ("crabtree", 45.0), ("commissioners", 145.0)]
    parts = split_by_property(lines, ids, 325.0, 0.0)
    assert [(p, a) for p, a, _, _ in parts] == [
        ("princess", 45.0), ("evans", 45.0), ("spruce", 45.0), ("crabtree", 45.0), ("commissioners", 145.0)]
    assert sum(a for _, a, _, _ in parts) == 325.0


def test_split_by_property_groups_lines_and_shares_tax():
    ids = {"a", "b"}
    # Two cleanings at A, one at B, pre-tax lines, 13% HST on the total.
    parts = split_by_property([("a", 80.0), ("b", 130.0), ("a", 80.0)], ids, 327.70, 37.70)
    assert parts[0][0] == "a" and parts[0][3] == [0, 2]
    assert round(sum(a for _, a, _, _ in parts), 2) == 327.70
    assert round(sum(t for _, _, t, _ in parts), 2) == 37.70
    assert parts[0][1] == 180.80 and parts[0][2] == 20.80


def test_split_by_property_refuses_when_unclear():
    ids = {"a", "b"}
    assert split_by_property([("a", 10.0), ("a", 5.0)], ids, 15.0, 0) is None          # one property only
    assert split_by_property([("a", 10.0), (None, 5.0)], ids, 15.0, 0) is None         # a line has no property
    assert split_by_property([("a", 10.0), ("x", 5.0)], ids, 15.0, 0) is None          # unlisted property
    assert split_by_property([("a", 10.0), ("b", 5.0)], ids, 20.0, 0) is None          # doesn't add up
    assert split_by_property([("a", 10.0), ("b", 5.0), ("b", None)], ids, 15.0, 0)     # unpriced line ignored


def _item(ref, amount=10.0, when="2026-11-30", prop="", notes=""):
    from receipt_bot.config import COL
    return {"id": "1", "name": "x", "cols": {
        COL["statement_ref"]: {"text": ref}, COL["amount"]: {"text": str(amount)},
        COL["date"]: {"text": when}, COL["property"]: {"text": prop}, COL["notes"]: {"text": notes},
        COL["receipt_status"]: {"text": "Uploaded"}}}


def test_file_logged_matches_any_shape():
    from receipt_bot.matching import file_logged
    base = "slack:1793814015.1:0"
    assert file_logged([_item(base + "#2")], base)
    assert file_logged([_item(base + "@123")], base)
    assert not file_logged([_item(base + "@123")], base, include_parts=False)
    assert file_logged([_item(base + "#1")], base, include_parts=False)
    assert file_logged([_item(base)], base)
    assert file_logged([_item("other", notes=f"also ({base}@9)")], base)
    assert not file_logged([_item("slack:1793814015.1:1")], base)


def test_find_duplicate_ignores_same_post():
    from datetime import date
    from receipt_bot.matching import find_duplicate
    items = [_item("slack:1794618510.5:0", 199.0, "2026-10-05")]
    assert find_duplicate(items, 199.0, date(2026, 10, 5), None, "1794618510.5") is None
    assert find_duplicate(items, 199.0, date(2026, 10, 5), None, "1799999999.0") is not None


def test_skip_reply():
    from receipt_bot.main import SKIP_REPLY
    for t in ["Skip.", "skip", "Ignore", "don't log this", "Not an expense", "Personal "]:
        assert SKIP_REPLY.match(t), t
    for t in ["skip the second one, log the first", "Company expense"]:
        assert not SKIP_REPLY.match(t), t


def test_overhead_and_country_text():
    from receipt_bot.main import COUNTRY_TEXT, OVERHEAD_TEXT
    for t in ["Instastay Company expense", "company cost", "Overhead", "business expense"]:
        assert OVERHEAD_TEXT.search(t), t
    for t in ["for 306 Spruce", "Company: Home Depot"]:
        assert not OVERHEAD_TEXT.search(t), t
    assert COUNTRY_TEXT["USA"].search("Bill to Instastay USA")
    assert COUNTRY_TEXT["Canada"].search("canada company expense")
    assert not COUNTRY_TEXT["USA"].search("Instastay Company expense")


def test_slack_plain_and_problem_body():
    from receipt_bot.main import problem_body, slack_plain
    told = slack_plain("x <https://a.monday.com/boards/1/pulses/2> and <http://Amazon.ca|Amazon.ca> &amp; y")
    assert "https://a.monday.com/boards/1/pulses/2" in told and "Amazon.ca & y" in told
    assert problem_body("*Orphan Sponsorship (charity not named)*: Is this donation from Canada?") == "Is this donation from Canada?"


def test_same_merchant():
    from receipt_bot.main import same_merchant
    assert same_merchant("Bud Shawson", "BVD SHAWSON BVD SHAWSON MISSISSAUGA")
    assert same_merchant("Petro-Canada", "PETRO-CANADA 00409      LONDON")
    assert same_merchant("Costco Gas", "COSTCO GAS W1234 LONDON")
    assert not same_merchant("Walmart", "AplPay THE HOME DEPOWATERTOWN           MA")


from datetime import date as _d
from receipt_bot.matching import combine_receipts, pair_identical


def _same(vendor, name):
    v, n = vendor.lower().split()[0][:5], name.lower()
    return v in n


def _r(id, amount, when, vendor, last4s=None):
    return {"id": id, "amount": amount, "date": _d.fromisoformat(when), "vendor": vendor, "last4s": last4s}


def _ln(id, amount, when, name, last4="2416"):
    return {"id": id, "amount": amount, "date": _d.fromisoformat(when), "name": name, "last4": last4}


def test_pair_identical_rents_paid_the_same_day():
    receipts = [_r("e1", 1900, "2026-11-29", "Alpha Management"), _r("e2", 1900, "2026-11-29", "Alpha Management")]
    lines = [_ln("b1", 1900, "2026-12-01", "Debit to ALPHA MANAGEMENT"), _ln("b2", 1900, "2026-12-01", "Debit to ALPHA MANAGEMENT")]
    assert sorted((r["id"], ln["id"]) for r, ln in pair_identical(receipts, lines, _same, 2, 7)) == [("e1", "b1"), ("e2", "b2")]
    # Three lines for two receipts: can't tell which one is extra, so nothing.
    lines.append(_ln("b3", 1900, "2026-12-02", "Debit to ALPHA MANAGEMENT"))
    assert pair_identical(receipts, lines, _same, 2, 7) == []
    # A single receipt is never paired here (the normal check handles it).
    assert pair_identical(receipts[:1], lines[:1], _same, 2, 7) == []


def test_combine_receipts_one_payment_for_several_invoices():
    receipts = [_r("a", 48.71, "2026-11-12", "Booking.com"), _r("b", 251.03, "2026-11-12", "Booking.com"),
                _r("c", 186.64, "2026-11-12", "Booking.com"), _r("d", 99.00, "2026-11-12", "Expedia")]
    lines = [_ln("x", 486.38, "2026-11-19", "Debit to BOOKING.COM")]
    found = combine_receipts(receipts, lines, _same, 2, 7)
    assert [(sorted(r["id"] for r in combo), ln["id"]) for combo, ln in found] == [(["a", "b", "c"], "x")]
    # Outside the window: nothing.
    assert combine_receipts(receipts, [_ln("x", 486.38, "2026-12-10", "Debit to BOOKING.COM")], _same, 2, 7) == []


def _amz(id, amount, day=23, last4="1001"):
    from datetime import date
    return {"id": id, "name": "AMAZON.CA", "date": date(2026, 11, day), "amount": amount, "last4": last4}


def test_six_way_amazon_split():
    from datetime import date
    from receipt_bot.matching import find_bank_match
    amounts = [19.20, 19.08, 13.44, 9.01, 5.99, 5.43]
    rows = [_amz(str(i), a) for i, a in enumerate(amounts)] + [_amz("x", 33.88, 21), _amz("y", 9.03, 21)]
    got = find_bank_match(rows, 72.15, date(2026, 11, 22), {"1001"}, 2, 7)
    assert sorted(r["id"] for r in got) == ["0", "1", "2", "3", "4", "5"]


def test_printed_card_charges():
    from datetime import date
    from receipt_bot.matching import find_bank_match
    charges = [13.44, 5.99, 19.08, 5.43, 19.20, 9.01]
    rows = [_amz(str(i), a) for i, a in enumerate(charges)] + [_amz("dup", 5.99, 24)]
    # an extra $5.99 line makes the printed charges ambiguous: no guess
    assert find_bank_match(rows, 72.15, date(2026, 11, 22), {"1001"}, 2, 7, charges=charges) is None or \
        "dup" not in [r["id"] for r in find_bank_match(rows, 72.15, date(2026, 11, 22), {"1001"}, 2, 7, charges=charges)]
    got = find_bank_match(rows[:-1], 72.15, date(2026, 11, 22), {"1001"}, 2, 7, charges=charges)
    assert sorted(r["id"] for r in got) == ["0", "1", "2", "3", "4", "5"]


def test_identical_lines_are_interchangeable():
    from datetime import date
    from receipt_bot.matching import find_bank_match
    rows = [_amz("a", 33.88, 12), _amz("b", 33.88, 12), _amz("c", 9.03, 12)]
    got = find_bank_match(rows, 42.91, date(2026, 11, 11), {"1001"}, 2, 7)
    assert sorted(r["id"] for r in got) == ["a", "c"]
    got = find_bank_match(rows, 42.91, date(2026, 11, 11), {"1001"}, 2, 7, charges=[9.03, 33.88])
    assert sorted(r["id"] for r in got) == ["a", "c"]
    # same amount on different days is a real choice: no guess
    rows = [_amz("a", 33.88, 11), _amz("b", 33.88, 13), _amz("c", 9.03, 12)]
    assert find_bank_match(rows, 42.91, date(2026, 11, 11), {"1001"}, 2, 7) is None
