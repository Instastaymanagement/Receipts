from datetime import date

from receipt_bot import diagnose as d
from receipt_bot.main import same_merchant


def line(name, amount, when=date(2026, 11, 20), id="1", status="Posted"):
    return {"id": id, "name": name, "amount": amount, "date": when, "bank_status": status}


def exp(name, amount, when=date(2026, 11, 19), id="e1", linked=()):
    return {"id": id, "name": name, "amount": amount, "date": when, "linked": list(linked)}


def run(ln, money_in=False, expenses=(), pending=(), purchases=()):
    return d.diagnose(ln, money_in, list(expenses), list(pending), same_merchant, list(purchases))


def test_names():
    assert run(line("Interest Charge on Purchases", 72.63))[0] == d.FEE
    assert run(line("FOREIGN TRANSACTION FEE", 0.62))[0] == d.FEE
    assert run(line("Monthly fee", 6))[0] == d.FEE
    assert run(line("COMMERCIAL TAXES GST-P 1982910", 7000))[0] == d.TAX
    assert run(line("Online Transfer / Payment: Debit to CHASE CREDIT CRD", 52))[0] == d.TRANSFER
    assert run(line("Misc Payment RBC CREDIT CARD", 2358.3))[0] == d.TRANSFER
    assert run(line("Wm Properties", 2000))[0] == d.TRANSFER
    assert run(line("Airbnb", 943.86), money_in=True)[0] == d.INCOME
    assert run(line("e-Transfer - Autodeposit KIM NGOC HUYNH", 1400), money_in=True)[0] == d.INCOME


def test_dropped():
    assert run(line("Home Depot", 10, status="Removed by bank"))[0] == d.DROPPED


def test_missing():
    label, detail = run(line("Online Transfer / Payment: Debit to COMCAST-XFINITY", 100.94))
    assert label == d.MISSING and "COMCAST-XFINITY" in detail and "$100.94" in detail


def test_in_slack():
    p = {"vendor": "Costco", "amounts": [419.90, 83.98, 335.92], "date": date(2026, 11, 26),
         "permalink": "https://slack/p1", "problem": "which property?"}
    label, detail = run(line("COSTCO WHOLESALE #123", 83.98, date(2026, 11, 26)), pending=[p])
    assert label == d.IN_SLACK and "https://slack/p1" in detail and "which property" in detail
    # different store: not this receipt
    assert run(line("WALMART", 83.98, date(2026, 11, 26)), pending=[p])[0] == d.MISSING


def test_check_and_duplicate():
    assert run(line("THE HOME DEPOT #1234", 50.00), expenses=[exp("Home Depot", 50.00)])[0] == d.CHECK
    label, detail = run(line("THE HOME DEPOT #1234", 50.00, id="2"), expenses=[exp("Home Depot", 50.00, linked=["1"])])
    assert label == d.DUPLICATE and "bank item 1" in detail
    # an expense already linked to this very line doesn't count
    assert run(line("THE HOME DEPOT", 50.00, id="1"), expenses=[exp("Home Depot", 50.00, linked=["1"])])[0] == d.MISSING
    # same amount, different store, close date
    assert run(line("LOWES #55", 50.00), expenses=[exp("Home Depot", 50.00)])[0] == d.CHECK


def test_amount_differs():
    label, detail = run(line("UBER EATS", 42.10), expenses=[exp("Uber Eats", 35.10)])
    assert label == d.AMOUNT_DIFFERS and "$7.00 less" in detail
    assert run(line("UBER EATS", 142.10), expenses=[exp("Uber Eats", 35.10)])[0] == d.MISSING
    # another month's bill, already matched to its own bank line, isn't "close"
    assert run(line("EVERSOURCE", 52.28), expenses=[exp("Eversource", 42.52, linked=["9"])])[0] == d.MISSING


def test_refund():
    purchases = [line("AMAZON.CA", 74.68, date(2026, 9, 1), id="p")]
    assert run(line("AMAZON.CA 866-216-1072", 74.68, date(2026, 9, 24)), True, purchases=purchases)[0] == d.REFUND
    assert run(line("AMAZON.CA", 74.68), True, expenses=[exp("Amazon.ca", -74.68)])[0] == d.CHECK
    assert run(line("DORIAN CLAY", 2100), True)[0] == d.INCOME


def test_notes_with_issue():
    n = d.notes_with_issue("Synced\nIssue (2026-12-01): Missing receipt. old", d.AMOUNT_DIFFERS, "new", date(2026, 12, 8))
    assert n == "Synced\nIssue (2026-12-08): Amount differs. new"
    assert d.same_issue(n, d.AMOUNT_DIFFERS, "new") and not d.same_issue(n, d.AMOUNT_DIFFERS, "x")
    assert d.notes_with_issue(n, None, "", date(2026, 12, 8)) == "Synced"


def test_pending_from_thread():
    text = ":warning: *Costco* ($238.97, Nov 26): Which property is 14 Bradley St for?\nReply in this thread"
    got = d.pending_from_thread(text, ["IMG_1.jpg"], date(2026, 11, 27), "L")
    assert got == [{"vendor": "Costco", "amounts": [238.97], "date": date(2026, 11, 26), "permalink": "L",
                    "problem": "Which property is 14 Bradley St for?"}]
    old = ":warning: *Costco*: Which property?"
    got = d.pending_from_thread(old, ["2026-11-26 Costco Invoice 1334421137 419.90 covers 83.98 335.92.pdf"],
                                date(2026, 11, 27), "L")
    assert got[0]["amounts"] == [419.90, 83.98, 335.92] and got[0]["vendor"] == "Costco"
    assert d.pending_from_thread(old, ["IMG_1.jpg"], date(2026, 11, 27), "L") == []


def test_is_warning_only():
    from receipt_bot.main import is_warning_only
    assert is_warning_only(":warning: *Costco*: Which property?\nReply in this thread with the fix")
    assert not is_warning_only(":white_check_mark: Logged to USA: X\n:warning: *Y*: no total")
    assert not is_warning_only(":white_check_mark: All receipts in this post are now logged.")
