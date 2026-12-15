"""Pure helpers: account resolution and matching receipts to existing board items."""

import re
from datetime import date
from itertools import combinations

from .config import ACCOUNTS, CARD_ALIASES, COL, MATCH_DATE_WINDOW_DAYS


def resolve_account(country: str, claude_account: str | None, card_last4: str | None) -> str | None:
    labels = ACCOUNTS[country]
    if claude_account in labels:
        return claude_account
    if card_last4 and len(card_last4) == 4:
        alias = CARD_ALIASES.get(country, {}).get(card_last4)
        if alias in labels:
            return alias
        hits = [label for label in labels if label.endswith(card_last4)]
        if len(hits) == 1:
            return hits[0]
    return None


def _parse_date(text: str) -> date | None:
    try:
        return date.fromisoformat(text[:10])
    except (TypeError, ValueError):
        return None


def _amount(text: str) -> float | None:
    try:
        return float(text.replace("$", "").replace(",", ""))
    except (AttributeError, ValueError):
        return None


def already_logged(items: list[dict], ref: str) -> dict | None:
    for item in items:
        cols = item["cols"]
        if cols.get(COL["statement_ref"], {}).get("text") == ref or f"({ref})" in cols.get(COL["notes"], {}).get("text", ""):
            return item
    return None


def file_logged(items: list[dict], base_ref: str, include_parts: bool = True) -> dict | None:
    """An item already logged from this Slack file in any form: the plain ref, a split line
    (base#1, base#2...) or a per-property part (base@<property id>). Used so a retry never logs a
    file twice just because it now gets split differently."""
    for item in items:
        cols = item["cols"]
        refs = {cols.get(COL["statement_ref"], {}).get("text", "")}
        notes = cols.get(COL["notes"], {}).get("text", "")
        refs |= {w.strip("()") for w in notes.split() if w.strip("()").startswith(base_ref)}
        if any(r == base_ref or r.startswith(base_ref + "#") or (include_parts and r.startswith(base_ref + "@"))
               for r in refs):
            return item
    return None


def split_logged(items: list[dict], base_ref: str, total: float) -> tuple[dict | None, str]:
    """For one file entered as several lines (base_ref, base_ref#1, ...): the line already logged
    with this amount, else None and the first free ref. Matching on amount keeps it right whatever
    order Claude returns the parts in."""
    used = set()
    for item in items:
        cols = item["cols"]
        refs = {cols.get(COL["statement_ref"], {}).get("text", "")}
        notes = cols.get(COL["notes"], {}).get("text", "")
        refs |= {w.strip("()") for w in notes.split() if w.strip("()").startswith(base_ref)}
        family = {x for x in refs if x == base_ref or x.startswith(base_ref + "#")}
        if not family:
            continue
        amount = _amount(cols.get(COL["amount"], {}).get("text", ""))
        if amount is not None and abs(amount - total) <= 0.01:
            return item, base_ref
        used |= family
    n = 0
    while (base_ref if n == 0 else f"{base_ref}#{n}") in used:
        n += 1
    return None, base_ref if n == 0 else f"{base_ref}#{n}"


def booking_month(receipt_date: date, paid_month: str | None) -> tuple[str, bool]:
    """Month whose board the receipt goes on, and whether a "paid in <month>" instruction moved it.

    Default is the receipt's own month. An explicit paid month from the Slack thread overrides it.
    """
    own = receipt_date.strftime("%Y-%m")
    if paid_month:
        try:
            month = date.fromisoformat(paid_month.strip()[:7] + "-01").strftime("%Y-%m")
        except ValueError:
            return own, False
        return month, month != own
    return own, False


def find_duplicate(items: list[dict], total: float, when: date, property_name: str | None,
                   post_ts: str | None = None) -> dict | None:
    """A receipt already logged from another Slack post for the same amount, date and property
    (e.g. the same bill posted twice). Items from the same post (post_ts) don't count: two invoices
    for the same amount in one post are two charges, and a post's own earlier entries are handled by
    file_logged."""
    for item in items:
        cols = item["cols"]
        if post_ts and cols.get(COL["statement_ref"], {}).get("text", "").startswith(f"slack:{post_ts}:"):
            continue
        if cols.get(COL["receipt_status"], {}).get("text") != "Uploaded":
            continue
        if not cols.get(COL["statement_ref"], {}).get("text", "").startswith("slack:"):
            continue
        amount = _amount(cols.get(COL["amount"], {}).get("text", ""))
        if amount is None or abs(amount - total) > 0.01:
            continue
        if _parse_date(cols.get(COL["date"], {}).get("text", "")) != when:
            continue
        item_prop = cols.get(COL["property"], {}).get("text", "")
        if property_name and item_prop and item_prop != property_name:
            continue
        return item
    return None


def find_statement_match(items: list[dict], total: float, when: date, account: str | None,
                         any_date: bool = False) -> dict | None:
    """An existing line (e.g. from a card statement import) for the same charge that has no receipt yet.

    any_date: the receipt was booked to the month it was paid in, so the statement line can be
    dated anywhere on that month's board rather than near the receipt date.
    """
    best, best_gap = None, None
    for item in items:
        cols = item["cols"]
        if cols.get(COL["receipt_status"], {}).get("text") == "Uploaded":
            continue
        amount = _amount(cols.get(COL["amount"], {}).get("text", ""))
        if amount is None or abs(amount - total) > 0.01:
            continue
        item_date = _parse_date(cols.get(COL["date"], {}).get("text", ""))
        if item_date is None:
            continue
        gap = abs((item_date - when).days)
        if gap > MATCH_DATE_WINDOW_DAYS and not any_date:
            continue
        item_account = cols.get(COL["account"], {}).get("text", "")
        if account and item_account and item_account != account:
            continue
        if best_gap is None or gap < best_gap:
            best, best_gap = item, gap
    return best


def resolve_property(valid_ids, message_id, label_id, address_id, label_text=None, address_text=None):
    """Decide the property from the three sources.

    Returns (property_id or None, how it was matched, problem or None, warning or None).
    Order: the Slack message wins; otherwise file name/PO and shipping address must agree
    if both match; an unlisted shipping address falls back to the file name/PO.
    """
    message_id = message_id if message_id in valid_ids else None
    label_id = label_id if label_id in valid_ids else None
    address_id = address_id if address_id in valid_ids else None
    label_desc = f"file name/PO '{label_text}'" if label_text else "file name/PO"
    addr_desc = f"shipping address '{address_text}'" if address_text else "shipping address"

    if message_id:
        others = [d for i, d in ((label_id, label_desc), (address_id, addr_desc)) if i and i != message_id]
        warning = f"{' and '.join(others)} point to a different property than the post" if others else None
        return message_id, "Slack post", None, warning
    if label_id and address_id:
        if label_id == address_id:
            return label_id, "file name/PO + shipping address", None, None
        return None, "", f"The {label_desc} and the {addr_desc} point to different properties. Reply with the right one.", None
    if label_id:
        note = f"{addr_desc} isn't a listed property" if address_text else None
        return label_id, "file name/PO", None, note
    if address_id:
        return address_id, "shipping address", None, None
    found = [d for t, d in ((label_text, label_desc), (address_text, addr_desc)) if t]
    detail = (" (" + " and ".join(found) + " didn't match a listed property)") if found else ""
    return None, "", f"No property in the post, file name/PO or shipping address{detail}. Reply with the property name.", None


def _merchant(name: str) -> str:
    """First word of a bank line's name, for grouping split charges ("Costco", "Amazon")."""
    words = "".join(c if c.isalnum() else " " for c in name.lower()).split()
    return words[0] if words else ""


_FEE_WORDS = ("fee", "conv", "kubra", "surcharge", "service charge", "paymentus", "paysimply", "plastiq")


def is_fee_line(name: str) -> bool:
    """A bank line that is a payment processor's fee (e.g. "KUBRAENBRIDGECONVFEE"), charged as its own line
    next to the bill it was paid with."""
    n = (name or "").lower()
    return any(w in n for w in _FEE_WORDS)


def find_bank_match(rows: list[dict], total: float, when: date, last4s: set[str] | None,
                    days_before: int, days_after: int, any_date: bool = False,
                    strict: bool = False, charges: list[float] | None = None) -> list[dict] | None:
    """The bank line(s) that paid a receipt, or None if there isn't exactly one answer.

    rows: open Money Out lines from the Bank Statements boards, each {id, name, date, amount, last4, ...}.
    last4s: the accounts the receipt could have been paid from (None = any synced account).
    A line counts when it's dated days_before before to days_after after the receipt (anywhere in
    the rows when any_date, i.e. the receipt was booked to the month it was paid). One line for the
    whole amount wins; otherwise 2-6 lines from the same merchant on the same account that add up to
    it (Costco/Amazon charge each shipment separately), or a bill plus the payment processor's fee line
    charged on the same account within a day of it (Enbridge $64.20 + KUBRA fee $1.12 = $65.32).
    strict: only a single line, and only if it's the only one for that amount (no closest-date pick, no splits).
    charges: the separate card charges printed on the receipt (Amazon's "Credit Card transactions"); when they add
    up to the total, each must be its own line on one account and merchant, with exactly one way to pick them.
    """
    def fits(row):
        if last4s is not None and row["last4"] not in last4s:
            return False
        gap = (row["date"] - when).days
        return any_date or -days_before <= gap <= days_after

    pool = [r for r in rows if fits(r)]
    single = [r for r in pool if abs(r["amount"] - total) <= 0.01]
    if strict:
        return single if len(single) == 1 else _one_of_identical(single)
    if single:
        gaps = sorted(abs((r["date"] - when).days) for r in single)
        if len(single) == 1 or gaps[0] < gaps[1]:
            return [min(single, key=lambda r: abs((r["date"] - when).days))]
        closest = [r for r in single if abs((r["date"] - when).days) == gaps[0]]
        # Two charges for the same amount on the same day, account and store (two identical orders) are
        # interchangeable: take one; the other stays open for its own receipt.
        return _one_of_identical(closest)  # otherwise equally close but different: let a person decide

    groups: dict[tuple, list[dict]] = {}
    for r in pool:
        if r["amount"] < total:
            groups.setdefault((r["last4"], _merchant(r["name"])), []).append(r)
    if charges and len(charges) > 1 and abs(sum(charges) - total) <= 0.01:
        picked = _pick_charges(groups, charges)
        if picked:
            return picked
    found, seen = [], set()
    for lines in groups.values():
        lines = sorted(lines, key=lambda r: (r["date"], r["id"]))[:12]  # keeps the search small
        for size in (2, 3, 4, 5, 6):
            for combo in combinations(lines, size):
                if abs(sum(r["amount"] for r in combo) - total) < 0.005:  # split parts add up to the cent
                    # Identical lines (same amount, day, account, store) are interchangeable: one answer, not a tie.
                    key = tuple(sorted((round(r["amount"], 2), r["date"], r["last4"], _merchant(r["name"])) for r in combo))
                    if key in seen:
                        continue
                    seen.add(key)
                    found.append(list(combo))
                    if len(found) > 1:
                        return None
    if not found:
        fees = [r for r in pool if is_fee_line(r["name"]) and r["amount"] < total]
        for fee in fees:
            for bill in pool:
                if (bill is not fee and not is_fee_line(bill["name"]) and bill["last4"] == fee["last4"]
                        and abs((bill["date"] - fee["date"]).days) <= 1
                        and abs(bill["amount"] + fee["amount"] - total) <= 0.01):
                    found.append([bill, fee])
                    if len(found) > 1:
                        return None
    return found[0] if found else None


def _one_of_identical(lines: list[dict]) -> list[dict] | None:
    """One line when every line is the same charge (amount, day, account, store), else None."""
    if not lines:
        return None
    keys = {(round(r["amount"], 2), r["date"], r["last4"], _merchant(r["name"])) for r in lines}
    return [min(lines, key=lambda r: str(r["id"]))] if len(keys) == 1 else None


# Short names banks print for some billers and stores (NGRID06 = National Grid, AMZN Mktp = Amazon).
MERCHANT_ALIASES = {"ngrid": "national grid", "amzn": "amazon", "wal-mart": "walmart", "wal mart": "walmart",
                    "wm supercenter": "walmart", "costco whse": "costco", "comcast": "comcast xfinity",
                    "xfinity": "xfinity comcast", "hd ": "home depot "}

ETRANSFER = re.compile(r"\b(interac|e-?transfer|etrnsfr)\b", re.I)


def etransfer_ref(name: str) -> str | None:
    """The reference code an Interac e-transfer line ends with ("...PA 20263431724CA5EC4" -> "CA5EC4")."""
    m = re.search(r"\d{6,}([A-Z0-9]{6})\s*$", name or "")
    return m.group(1) if m and ETRANSFER.search(name or "") else None


def same_merchant(vendor: str, merchant: str) -> bool:
    """Loose match between the receipt's vendor and a card statement's merchant text ("Bud Shawson" vs
    "BVD SHAWSON MISSISSAUGA", "Petro-Canada" vs "PETRO-CANADA 00409 LONDON"): a shared word of 4+ letters."""
    def words(t):
        t = (t or "").lower()
        for short, full in MERCHANT_ALIASES.items():
            t = re.sub(rf"\b{short}", f" {full} ", t)
        return {w for w in re.findall(r"[a-z]{4,}", t)
                if w not in {"store", "inc", "ltd", "the", "canada", "online", "payment", "transfer", "debit"}}
    v, m = words(vendor), words(merchant)
    return bool(v & m) or any(a in b or b in a for a in v for b in m if min(len(a), len(b)) >= 5)


CANCELLED = re.compile(r"\b(cancel(l?ed)?|reversal|reversed|returned|reject(ed)?)\b", re.I)


def pair_cancelled(credits: list[dict], debits: list[dict], max_days: int = 5) -> list[tuple[dict, dict]]:
    """(credit, debit) pairs where the bank sent money and took it back: a Money In line saying the transfer was
    cancelled/returned ("INTERAC ETRNSFR CANCEL ...") for exactly the amount of an open Money Out line on the same
    account a few days earlier or later. Each line is used once; identical debits are interchangeable."""
    pairs, used = [], set()
    for c in sorted(credits, key=lambda r: (r["date"], str(r["id"]))):
        if not CANCELLED.search(c["name"] or ""):
            continue
        cands = [d for d in debits if d["id"] not in used and d["last4"] == c["last4"]
                 and abs(d["amount"] - c["amount"]) <= 0.005 and abs((c["date"] - d["date"]).days) <= max_days]
        if not cands:
            continue
        d = min(cands, key=lambda d: (abs((c["date"] - d["date"]).days), str(d["id"])))
        used.add(d["id"])
        pairs.append((c, d))
    return pairs


def _pick_charges(groups: dict[tuple, list[dict]], charges: list[float]) -> list[dict] | None:
    """One line per printed charge, all on one account and merchant. None unless exactly one group can supply
    them and, within it, every charge amount has exactly as many lines as the receipt lists (no ties to break)."""
    need: dict[float, int] = {}
    for c in charges:
        need[round(c, 2)] = need.get(round(c, 2), 0) + 1
    answers = []
    for lines in groups.values():
        chosen = []
        for amt, n in need.items():
            hits = sorted((r for r in lines if abs(r["amount"] - amt) <= 0.005), key=lambda r: (r["date"], r["id"]))
            # More lines than charges is fine only when the spares are identical (same amount and day): any of them will do.
            if len(hits) < n or (len(hits) > n and len({r["date"] for r in hits}) > 1):
                break
            chosen += hits[:n]
        else:
            answers.append(chosen)
    return sorted(answers[0], key=lambda r: r["date"]) if len(answers) == 1 else None


def find_refund_original(purchases: list[dict], credit: dict, max_days: int) -> dict | None:
    """The purchase a refund credit gives money back on: a Matched Money Out line from the same store on
    the same account, for at least the refund amount, dated up to max_days before the credit. Prefers
    the same amount, then the latest purchase."""
    cands = [p for p in purchases
             if p["reconciliation"] == "Matched" and p["last4"] == credit["last4"]
             and _merchant(p["name"]) == _merchant(credit["name"])
             and p["amount"] >= credit["amount"] - 0.01
             and 0 <= (credit["date"] - p["date"]).days <= max_days]
    if not cands:
        return None
    exact = [p for p in cands if abs(p["amount"] - credit["amount"]) <= 0.01]
    return max(exact or cands, key=lambda p: p["date"])


ROUNDING_LINE = re.compile(r"\b(rounding|round-?off|adjustment|penny)\b", re.I)


def is_rounding_line(name: str | None, price: float | None) -> bool:
    """A few-cents "Rounding adjustment" line on a statement, which belongs to no property."""
    return bool(price) and abs(price) <= 5 and bool(ROUNDING_LINE.search(name or ""))


def split_by_property(lines: list[tuple[str | None, float | None]], valid_ids, total: float,
                      tax: float | None, names: list[str] | None = None) -> list[tuple[str, float, float, list[int]]] | None:
    """Split one receipt into one part per property when its lines are each assigned to a property
    (e.g. a garbage-collection statement for 5 properties).

    lines: (property_id, price before tax) per receipt line.
    Returns [(property_id, amount incl. tax, tax, line indexes)] in first-seen order, or None when the
    lines don't cover at least two listed properties, a priced line has no property, or the line
    prices don't add up to the total (before or after tax). Tax is shared out by line value and the
    rounding left over goes on the last part, so the parts always add up to the total.
    """
    priced = [(i, pid, price) for i, (pid, price) in enumerate(lines) if price]
    # A rounding line with no property goes on the largest property's share.
    rounding = [(i, price) for i, pid, price in priced
                if pid not in valid_ids and names and i < len(names) and is_rounding_line(names[i], price)]
    priced = [(i, pid, price) for i, pid, price in priced if i not in {j for j, _ in rounding}]
    if not priced or any(pid not in valid_ids for _, pid, _ in priced):
        return None
    if rounding:
        biggest = max(priced, key=lambda t: t[2])[1]
        priced += [(i, biggest, price) for i, price in rounding]
    order: list[str] = []
    sums: dict[str, float] = {}
    idx: dict[str, list[int]] = {}
    for i, pid, price in priced:
        if pid not in sums:
            order.append(pid)
            sums[pid], idx[pid] = 0.0, []
        sums[pid] += price
        idx[pid].append(i)
    if len(order) < 2:
        return None
    subtotal = sum(sums.values())
    tax = tax or 0.0
    if abs(subtotal - (total - tax)) <= 0.02:
        pre_tax_lines = True
    elif abs(subtotal - total) <= 0.02:
        pre_tax_lines = False  # line prices already include tax
    else:
        return None
    parts, amount_left, tax_left = [], round(total, 2), round(tax, 2)
    for n, pid in enumerate(order):
        if n == len(order) - 1:
            amount, part_tax = amount_left, tax_left
        else:
            share = sums[pid] / subtotal
            part_tax = round(tax * share, 2)
            amount = round(sums[pid] + part_tax, 2) if pre_tax_lines else round(sums[pid], 2)
            amount_left, tax_left = round(amount_left - amount, 2), round(tax_left - part_tax, 2)
        parts.append((pid, amount, part_tax, idx[pid]))
    return parts


def _fits(receipt: dict, line: dict, days_before: int, days_after: int) -> bool:
    """A bank line could have paid this receipt: right account (if known) and dated in the window."""
    if receipt["last4s"] is not None and line["last4"] not in receipt["last4s"]:
        return False
    return -days_before <= (line["date"] - receipt["date"]).days <= days_after


def pair_identical(receipts: list[dict], lines: list[dict], merchant_ok, days_before: int,
                   days_after: int) -> list[tuple[dict, dict]]:
    """Same-amount receipts and bank lines that tie (two $1,900 rents paid the same day to the same landlord):
    when a group of k receipts from one merchant for the same amount has exactly k open bank lines that fit,
    pair them in date order. Which receipt goes with which line doesn't matter: they're interchangeable.

    receipts: [{id, amount, date, last4s, vendor}]; lines: open Money Out lines.
    merchant_ok(vendor, bank_name) says whether a line can be from the receipt's merchant."""
    groups: dict[float, list[dict]] = {}
    for r in receipts:
        groups.setdefault(round(r["amount"], 2), []).append(r)
    pairs = []
    for amount, group in groups.items():
        if len(group) < 2:
            continue
        cands = [ln for ln in lines if abs(ln["amount"] - amount) <= 0.01
                 and all(_fits(r, ln, days_before, days_after) and merchant_ok(r["vendor"], ln["name"]) for r in group)]
        if len(cands) != len(group):
            continue
        pairs += list(zip(sorted(group, key=lambda r: (r["date"], r["id"])), sorted(cands, key=lambda ln: (ln["date"], ln["id"]))))
    return pairs


def combine_receipts(receipts: list[dict], lines: list[dict], merchant_ok, days_before: int,
                     days_after: int) -> list[tuple[list[dict], dict]]:
    """One bank line that pays several receipts from the same merchant (three Booking.com invoices paid in one
    $486.38 payment): 2-4 receipts that add up to the line exactly. Only when that's the line's one answer and
    no receipt is claimed by two lines."""
    found = []
    for ln in lines:
        pool = [r for r in receipts if r["amount"] < ln["amount"] and _fits(r, ln, days_before, days_after)
                and merchant_ok(r["vendor"], ln["name"])]
        pool = sorted(pool, key=lambda r: r["date"])[:12]  # keeps the search small
        combos = [list(c) for size in (2, 3, 4) for c in combinations(pool, size)
                  if abs(sum(r["amount"] for r in c) - ln["amount"]) <= 0.01]
        if len(combos) == 1:
            found.append((combos[0], ln))
    claimed: dict[str, int] = {}
    for combo, _ in found:
        for r in combo:
            claimed[r["id"]] = claimed.get(r["id"], 0) + 1
    return [(combo, ln) for combo, ln in found if all(claimed[r["id"]] == 1 for r in combo)]
