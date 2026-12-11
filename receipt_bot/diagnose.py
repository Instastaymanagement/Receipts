"""Say what's wrong with a bank line nobody has matched, instead of a bare "Needs Review".

Pure functions (no API calls) so the rules can be tested. The nightly run calls diagnose() for every open
posted bank line and writes the label to the bank board's Issue column, plus a one-line explanation in its notes.
"""

import re
from datetime import date, timedelta
from typing import Callable

MISSING = "Missing receipt"
IN_SLACK = "Receipt in Slack, not logged"
AMOUNT_DIFFERS = "Amount differs"
DUPLICATE = "Repeat charge, needs receipt"
CHECK = "Possible receipt, check"
REFUND = "Refund, no refund receipt"
FEE = "Bank fee / interest"
TRANSFER = "Card payment / transfer"
DROPPED = "Dropped by bank"
INCOME = "Income / deposit"
TAX = "Tax payment"
LABELS = [MISSING, IN_SLACK, AMOUNT_DIFFERS, DUPLICATE, CHECK, REFUND, FEE, TRANSFER, DROPPED, INCOME, TAX]

FEE_NAME = re.compile(
    r"\binterest\b|foreign transaction|\b(monthly|plan|annual|late|overdraft|nsf|service|cash advance|pay-file|"
    r"wire|atm|account|membership|returned payment)\s+(fee|fees|charge)s?\b|^\s*(monthly )?fee\s*$|service charge", re.I)
TAX_NAME = re.compile(r"\b(commercial taxes|federal tax|tax withholding|gst-?p|txbal|cra |irs |receiver general|"
                      r"canada revenue|ustreasury|us treasury)\b", re.I)
# Paying off a card, moving money between the company's own accounts.
TRANSFER_NAME = re.compile(
    r"debit to (amex|american express|chase|bank of a|boa|jpmorgan|citi|capital one|discover|wells fargo|rbc|td |bmo|"
    r"scotia|cibc)|credit card|\bautopay\b|automatic payment|payment thank you|payment - thank|online payment thank|"
    r"\bw ?& ?m property|\bwm properties\b|mercury\.com|transfer (to|from) (chk|sav|checking|savings)|"
    r"internal transfer|between accounts", re.I)
INCOME_NAME = re.compile(
    r"\bairbnb\b|\bvrbo\b|booking\.com|credit from (bookin|vrbo|airbnb|expedia)|\bsquare\b|cashback|cash rebate|"
    r"rebate|statement credit|dining credit|\bautodeposit\b|incoming transfer|penny test|acctverify|interest paid|"
    r"\bdeposit\b|stripe|hospitable|payout", re.I)
# Words that are about the payment method, not the merchant ("Online Transfer / Payment: Debit to COMCAST-X...").
PAYMENT_WORDS = re.compile(r"online transfer\s*/\s*payment:\s*(debit|credit) (to|from)\s*|^bill payment\s+|"
                           r"^misc payment\s+|^e-?transfer( sent)?\s+|^interac\s+etrnsfr\s+(sent\s+)?", re.I)

SLACK_DAYS_BEFORE = 45   # a receipt can be dated up to this long before the bank line...
SLACK_DAYS_AFTER = 10    # ...or a little after it (pre-authorised, shipped later)
CLOSE_DAYS = 10          # a same-store receipt for a different amount: within this many days
CLOSE_SHARE = 0.30       # ...and within 30% of the bank amount


def merchant(name: str) -> str:
    """The merchant part of a bank description."""
    return PAYMENT_WORDS.sub("", name or "").strip()


def by_name(name: str, money_in: bool) -> tuple[str, str] | None:
    """Lines whose description alone says what they are."""
    if TAX_NAME.search(name):
        return TAX, "Tax payment to the government, not a receipt expense. Set Reconciliation to Not an Expense (or log it with the tax filing)."
    if money_in and INCOME_NAME.search(name):
        return INCOME, "Money coming in (booking payout, cashback or deposit), not an expense. Set Reconciliation to Not an Expense."
    if TRANSFER_NAME.search(name):
        return TRANSFER, ("Card payment or transfer between the company's own accounts, not an expense: the purchases on "
                          "that card are matched on their own. Set Reconciliation to Not an Expense.")
    if not money_in and FEE_NAME.search(name):
        return FEE, "Bank fee or interest charged by the bank, so there's no receipt. Log it as a bank-charges expense or set Not an Expense."
    return None


def _money(x: float) -> str:
    return f"${abs(x):,.2f}"


def _when(d: date) -> str:
    return f"{d:%b} {d.day}"


def _within(d: date | None, line_date: date, before: int, after: int) -> bool:
    return d is not None and line_date - timedelta(days=before) <= d <= line_date + timedelta(days=after)


def _expense_ref(e: dict) -> str:
    return f"'{e['name']}' ({_money(e['amount'])}, {_when(e['date'])}, item {e['id']})"


def diagnose(line: dict, money_in: bool, expenses: list[dict], pending: list[dict],
             merchant_ok: Callable[[str, str], bool], purchases: list[dict] | None = None) -> tuple[str, str]:
    """(Issue label, one-sentence explanation) for an open bank line.

    line: {id, name, date, amount, bank_status}. expenses: receipts on the expense boards, each
    {id, name, amount (negative for refunds), date, linked (bank item ids its notes name)}. pending: receipts
    posted in Slack that the bot hasn't logged yet, each {vendor, amounts, date, permalink, problem}.
    purchases: Money Out bank lines (any status), used to recognise a refund of an earlier purchase."""
    name, amount, when = line["name"], line["amount"], line["date"]
    shop = merchant(name)
    if (line.get("bank_status") or "") == "Removed by bank":
        return DROPPED, ("The bank feed no longer lists this transaction (cancelled, or re-sent under a new ID). "
                         "If a matching line exists, set this one to Not an Expense.")
    named = by_name(name, money_in)
    if named:
        return named
    same = lambda a: abs(abs(a) - amount) < 0.005

    for p in pending:
        if any(same(a) for a in p["amounts"]) and _within(p.get("date"), when, SLACK_DAYS_BEFORE, SLACK_DAYS_AFTER) \
                and (not p.get("vendor") or merchant_ok(p["vendor"], shop)):
            why = f": {p['problem']}" if p.get("problem") else ""
            return IN_SLACK, (f"The receipt was posted in #expense-receipts but isn't logged yet{why}. "
                              f"Answer the bot in the thread: {p['permalink']}")

    sign_ok = (lambda e: e["amount"] < 0) if money_in else (lambda e: e["amount"] > 0)
    candidates = [e for e in expenses if sign_ok(e) and line["id"] not in e["linked"]]
    near = [e for e in candidates if _within(e["date"], when, SLACK_DAYS_BEFORE, SLACK_DAYS_AFTER)]
    exact = [e for e in near if same(e["amount"])]
    exact_shop = [e for e in exact if merchant_ok(e["name"], shop)]
    loose = [e for e in exact_shop if not e["linked"]]
    if loose:
        return CHECK, (f"Receipt {_expense_ref(loose[0])} looks like this charge, but the bot couldn't pair them "
                       f"automatically (account or date doesn't line up). If it's the same purchase, set this line to Matched.")
    if exact_shop:
        e = exact_shop[0]
        return DUPLICATE, (f"Another {_money(amount)} charge from this store; its receipt {_expense_ref(e)} is already matched "
                           f"to bank item {', '.join(e['linked'])}. This is a separate charge (next month's bill, a repeat "
                           f"order or another installment), so it needs its own receipt. Only if it's really the same "
                           f"purchase charged twice, ask the store for a refund.")
    other = [e for e in exact if not e["linked"] and _within(e["date"], when, 7, 7)]
    if other:
        return CHECK, (f"Receipt {_expense_ref(other[0])} has the same amount but a different store name. If it's this "
                       f"charge, set Matched; otherwise the receipt for this charge is missing.")
    if not money_in:
        close = [e for e in candidates if not e["linked"] and _within(e["date"], when, CLOSE_DAYS, CLOSE_DAYS) and merchant_ok(e["name"], shop)
                 and abs(e["amount"] - amount) <= CLOSE_SHARE * amount]
        if close:
            close.sort(key=lambda e: abs(e["amount"] - amount))
            e = close[0]
            diff = amount - e["amount"]
            return AMOUNT_DIFFERS, (f"Closest receipt from this store is {_expense_ref(e)}, which is {_money(diff)} "
                                    f"{'less' if diff > 0 else 'more'} than the bank charge (tip, tax, currency, or the wrong "
                                    f"receipt). Post the right receipt, or fix the expense amount.")
        return MISSING, (f"No receipt on the expense boards for {_money(amount)} from {shop or name} around {_when(when)}. "
                         f"Post it in #expense-receipts, or set Not an Expense if it isn't a business cost.")

    bought = [p for p in (purchases or []) if p["date"] <= when and merchant_ok(shop, merchant(p["name"]))
              and (when - p["date"]).days <= 120]
    bought += [e for e in expenses if e["amount"] > 0 and e["date"] <= when and merchant_ok(e["name"], shop)
               and (when - e["date"]).days <= 120]
    if bought:
        return REFUND, (f"Money back from {shop or name} ({_money(amount)}), likely a refund of an earlier purchase, but "
                        f"there's no refund receipt. Post the refund confirmation in #expense-receipts.")
    return INCOME, (f"Money in from {shop or name} ({_money(amount)}) with no matching purchase, so most likely income "
                    f"or a transfer. Set Not an Expense; if it's a refund, post the refund confirmation in #expense-receipts.")


ISSUE_LINE = re.compile(r"^Issue \(\d{4}-\d{2}-\d{2}\): .*$\n?", re.M)


def notes_with_issue(notes: str, label: str | None, detail: str, today: date) -> str:
    """The notes with the previous "Issue (...)" line replaced (or removed when label is None)."""
    base = ISSUE_LINE.sub("", notes or "").strip()
    if not label:
        return base
    return (base + "\n" + f"Issue ({today:%Y-%m-%d}): {label}. {detail}").strip()


def same_issue(notes: str, label: str, detail: str) -> bool:
    m = ISSUE_LINE.search(notes or "")
    return bool(m) and m.group(0).strip().split(": ", 1)[1] == f"{label}. {detail}"


AMOUNT_TEXT = re.compile(r"(?<![\d.])\d{1,3}(?:,\d{3})*\.\d{2}(?![\d])")
WARNING = re.compile(r":warning:\s*\*([^*]+)\*\s*(?:\((\$[\d,]+\.\d\d)(?:,\s*([A-Z][a-z]{2} \d{1,2}))?\))?:?\s*(.+)")


def pending_from_thread(bot_text: str, file_names: list[str], posted: date, permalink: str) -> list[dict]:
    """Receipts a warned Slack post is waiting on, read from the bot's last reply ("*Vendor* ($12.34, Nov 26): problem")
    and the post's file names (amounts in names like "Costco Invoice 419.90 covers 83.98 335.92.pdf")."""
    out = []
    for vendor, amt, day, problem in WARNING.findall(bot_text or ""):
        amounts = [float(amt.strip("$").replace(",", ""))] if amt else []
        when = posted
        if day:
            try:
                d = date(posted.year, *_month_day(day))
                when = d if d <= posted else date(posted.year - 1, d.month, d.day)
            except ValueError:
                pass
        out.append({"vendor": vendor.strip(), "amounts": amounts, "date": when, "permalink": permalink,
                    "problem": re.sub(r"\s+", " ", problem).strip().rstrip(".")[:200]})
    named = [float(a.replace(",", "")) for n in file_names for a in AMOUNT_TEXT.findall(n)]
    first_problem = out[0]["problem"] if out else ""
    if named:
        if out and len(out) == 1 and not out[0]["amounts"]:
            out[0]["amounts"] = named
        elif not any(o["amounts"] for o in out):
            out.append({"vendor": "", "amounts": named, "date": posted, "permalink": permalink, "problem": first_problem})
    return [o for o in out if o["amounts"]]


def _month_day(text: str) -> tuple[int, int]:
    mon, day = text.split()
    return ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"].index(mon) + 1, int(day)
