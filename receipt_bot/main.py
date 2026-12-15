"""Nightly run: Slack receipts channel -> Claude -> monday.com expense boards."""

import os
import sys
import traceback
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .config import (
    BANK_DAYS_AFTER, BANK_DAYS_BEFORE, BOARDS, CATEGORIES, COL, PROPERTY_ALIASES, SUB_COL, COUNTRIES, DONE_REACTION, DRY_RUN, LOOKBACK_DAYS,
    BANK_SETTLED, MONDAY_ACCOUNT_URL, SWEEP_DAYS, TIMEZONE, WARN_REACTION, env,
)
from .bank import BankStatements, account_last4s, linked_bank_ids
from .diagnose import diagnose, notes_with_issue, pending_from_thread, same_issue
from .boards import BoardManager, next_month
import re

from .extractor import IMAGE_TYPES, MAX_IMAGE_BYTES, TEXT_TYPES, Extractor, Receipt
from .matching import (
    already_logged, booking_month, combine_receipts, is_fee_line, pair_identical, file_logged, split_by_property, split_logged, find_duplicate, find_statement_match,
    resolve_account, resolve_property, same_merchant, ETRANSFER, etransfer_ref, is_rounding_line,
)
from .monday_api import Monday
from .slack_api import Slack

TZ = ZoneInfo(TIMEZONE)
# Manual runs can re-check every ⚠️ post (e.g. after the matching rules change).
RETRY_WARNINGS = os.environ.get("RETRY_WARNINGS", "").lower() in ("1", "true", "yes")
# Manual runs can re-check specific ✅ posts (Slack message timestamps, comma separated).
# Receipts already on Monday are skipped, so only missing ones get added.
RECHECK = {t.strip() for t in os.environ.get("RECHECK_POSTS", "").split(",") if t.strip()}
# A thread reply that just says to skip the post: nothing gets logged and the post is closed.
# The post or a reply says it's a company cost, not a property's ("Instastay company expense", "overhead").
# Categories that are a company cost when the receipt names no property (software, travel, meals, office,
# professional fees): logged as Company / Overhead instead of asking which property.
COMPANY_CATEGORIES = {"Software & Subscriptions", "Travel & Vehicle", "Meals", "Office & Admin", "Professional Fees"}
OVERHEAD_TEXT = re.compile(r"\b(company|business|office|corporate)\s+(expense|cost|purchase)\b|\boverhead\b|\bnot (for )?a property\b"
                           r"|^\s*(for\s+)?(instastay|w\s*&\s*m)(\s+(holdings|ltd|inc|company))?\s*[.!]?\s*$", re.I | re.M)
COMPANY_REPLY = re.compile(r"^\s*(for\s+)?(instastay|w\s*&\s*m)(\s+(holdings|ltd|inc|company))?\s*[.!]?\s*$", re.I | re.M)
# Properties Master group holding the company itself (Instastay / W&M), which company costs are assigned to.
COMPANY_GROUP = "company"
COUNTRY_TEXT = {"USA": re.compile(r"\b(USA|U\.S\.A?|United States)\b"), "Canada": re.compile(r"\b(Canada|Canadian)\b", re.I)}
# Manual runs can tidy every thread in the lookback window: old warning replies are deleted (see tidy_thread).
CLEANUP_THREADS = os.environ.get("CLEANUP_THREADS", "").lower() in ("1", "true", "yes")
SKIP_REPLY = re.compile(r"^\s*(skip|ignore|don'?t log( this| it)?|do not log( this| it)?|not an expense|personal( expense| purchase)?)[.!]?\s*$", re.I)


@dataclass
class Stats:
    logged: dict = field(default_factory=lambda: {c: 0 for c in COUNTRIES})
    attached: int = 0
    cancelled: int = 0  # cancelled/returned transfers settled against the line they cancel
    rematched: int = 0  # bank lines put back to Matched, or newly matched to receipts already logged
    diagnosed: int = 0  # bank lines whose Issue was set or changed
    needs_attention: int = 0
    errors: int = 0


@dataclass
class SlackFile:
    name: str
    mimetype: str
    original: bytes          # what gets uploaded to monday
    for_claude: bytes | None  # what Claude reads (a JPEG preview for HEIC etc.)
    claude_mimetype: str | None


@dataclass
class SplitGroup:
    """One receipt split into one entry per property. The bank paid the whole total in one go, so the
    bank line is looked up once for the total and shared by every part."""
    total: float
    count: int
    searched: bool = False
    bank: object = None


class Duplicate(Exception):
    """The receipt is already on a board from another post: nothing to log, nothing for anyone to fix."""


class Problem(Exception):
    """Something the poster needs to fix. Shown in the Slack thread."""


def _amount_value(text: str) -> float | None:
    try:
        return float(str(text).replace(",", "").replace("$", ""))
    except ValueError:
        return None


def _date_value(text: str) -> date | None:
    try:
        return date.fromisoformat(str(text)[:10])
    except ValueError:
        return None


def _amount_text(item: dict) -> str:
    return item["cols"].get(COL["amount"], {}).get("text", "") or ""


def slack_plain(text: str) -> str:
    """Slack's stored message text without link markup (<url|label> -> label, <url> -> url) or entities."""
    text = re.sub(r"<([^<>|]+)\|([^<>]+)>", r"\2", text or "")
    text = re.sub(r"<([^<>]+)>", r"\1", text)
    return text.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")


def problem_body(problem: str) -> str:
    """A problem without its '*Vendor*: ' prefix (Claude names the vendor slightly differently each read)."""
    return slack_plain(re.sub(r"^\*[^*]*\*(\s*\([^)]*\))?:\s*", "", problem))


def receipt_label(r: Receipt) -> str:
    """ ($12.34, Nov 26) after the vendor in a warning, so the bank Issue check can find the post later."""
    if not r.total:
        return ""
    when = _date_value(r.receipt_date or "")
    return f" (${r.total:,.2f}" + (f", {when:%b} {when.day}" if when else "") + ")"


def is_warning_only(text: str) -> bool:
    """A bot reply that only raises problems (nothing logged in it), so it's clutter once superseded."""
    return ":warning:" in (text or "") and ":white_check_mark:" not in text


def item_url(board_id: int, item_id: str) -> str:
    return f"{MONDAY_ACCOUNT_URL}/boards/{board_id}/pulses/{item_id}"


def load_files(slack: Slack, msg: dict, extra: list[dict] | None = None) -> list[SlackFile]:
    """The post's files, then any files people attached in thread replies (extra), e.g. a PDF posted
    because the bot couldn't open the original attachment."""
    files = []
    posted = [(f, "") for f in msg.get("files", [])] + [(f, "(posted in a thread reply) ") for r in (extra or []) for f in r.get("files", [])]
    for f, label in posted:
        f = {**f, "name": label + f.get("name", "receipt")}
        if f.get("mode") == "tombstone" or not f.get("url_private_download"):
            continue
        mimetype = f.get("mimetype", "")
        original = slack.download(f["url_private_download"])
        if mimetype in TEXT_TYPES or f.get("filetype") == "html":
            files.append(SlackFile(f.get("name", "receipt"), mimetype, original, original, "text/html"))
            continue
        if mimetype == "application/pdf" or (mimetype in IMAGE_TYPES and len(original) <= MAX_IMAGE_BYTES):
            files.append(SlackFile(f.get("name", "receipt"), mimetype, original, original, mimetype))
            continue
        # HEIC photos or very large images: Claude reads Slack's preview image instead.
        thumb = next((f[k] for k in ("thumb_1024", "thumb_960", "thumb_720", "thumb_480") if f.get(k)), None)
        if thumb:
            thumb_type = "image/png" if thumb.lower().endswith(".png") else "image/jpeg"
            files.append(SlackFile(f.get("name", "receipt"), mimetype, original, slack.download(thumb), thumb_type))
        else:
            files.append(SlackFile(f.get("name", "receipt"), mimetype, original, None, None))
    return files


def thread_text(slack: Slack, channel: str, msg: dict) -> tuple[str, bool, str, list[dict]]:
    """Post text plus human thread replies, whether there's a reply newer than the bot's last one,
    the bot's last reply text, and the human replies themselves (for attached files and "skip")."""
    text = msg.get("text", "")
    if not msg.get("reply_count"):
        return text, False, "", []
    replies = slack.replies(channel, msg["ts"])
    bot = [r for r in replies if r.get("user") == slack.bot_user_id or r.get("bot_id")]
    last_bot = max(bot, key=lambda r: float(r["ts"]), default=None)
    last_bot_ts = float(last_bot["ts"]) if last_bot else 0.0
    human = [r for r in replies if r.get("user") != slack.bot_user_id and not r.get("bot_id")]
    if human:
        text += "\n\nThread replies (newest last):\n" + "\n".join(f"- {r.get('text', '')}" for r in human)
    human = [r for r in human if r.get("ts") != msg.get("ts")]
    return text, any(float(r["ts"]) > last_bot_ts for r in human), (last_bot or {}).get("text", ""), human


class Runner:
    def __init__(self):
        self.channel = env("SLACK_CHANNEL_ID")
        self.slack = Slack(env("SLACK_BOT_TOKEN"), dry_run=DRY_RUN)
        self.monday = Monday(env("MONDAY_API_TOKEN"), dry_run=DRY_RUN)
        self.properties = []
        for country in COUNTRIES:
            self.properties += self.monday.properties(country, BOARDS[country]["properties_board"])
        for p in self.properties:
            p["aliases"] += PROPERTY_ALIASES.get(p["country"], {}).get(p["name"], [])
        self.props_by_id = {p["id"]: p for p in self.properties}
        # The company itself (Instastay in Canada, W&M in the USA) sits in a "Company" group on Properties Master.
        # Company costs (overhead, fuel, donations) are assigned to it; it's never matched from a receipt's address.
        self.company = {p["country"]: p for p in self.properties if p["area"].strip().lower() == COMPANY_GROUP}
        self.properties = [p for p in self.properties if p["area"].strip().lower() != COMPANY_GROUP]
        self.extractor = Extractor(env("ANTHROPIC_API_KEY"), self.properties)
        self.boards = BoardManager(self.monday, dry_run=DRY_RUN)
        self.bank = BankStatements(self.monday)
        self.board_items: dict[int, list[dict]] = {}
        self.stats = Stats()
        self.pending: list[dict] = []  # receipts posted in Slack but not logged yet (for the bank Issue column)

    def items(self, board_id: int) -> list[dict]:
        if board_id not in self.board_items:
            self.board_items[board_id] = self.monday.expense_items(board_id)
            for it in self.board_items[board_id]:
                it["_board"] = board_id
        return self.board_items[board_id]

    def run(self) -> None:
        try:
            self.boards.ensure_upcoming(datetime.now(TZ).date())
        except Exception:
            self.stats.errors += 1
            print("Error creating monthly boards:", file=sys.stderr)
            traceback.print_exc()
        oldest = (datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)).timestamp()
        if CLEANUP_THREADS:
            self.cleanup_threads(oldest)
        for msg in self.slack.history(self.channel, oldest):
            if msg.get("bot_id") or msg.get("user") == self.slack.bot_user_id or not msg.get("files"):
                continue
            reacted = {r["name"]: r.get("users", []) for r in msg.get("reactions", [])}
            if self.slack.bot_user_id in reacted.get(DONE_REACTION, []) and msg["ts"] not in RECHECK:
                continue
            warned = self.slack.bot_user_id in reacted.get(WARN_REACTION, [])
            try:
                text, has_new_reply, last_bot_text, human = thread_text(self.slack, self.channel, msg)
                if warned and not has_new_reply and not RETRY_WARNINGS:
                    self.note_pending(msg, last_bot_text, human)
                    continue  # waiting for someone to reply with the fix
                last_word = human[-1].get("text", "") if human else msg.get("text", "")
                if SKIP_REPLY.match(last_word):
                    self.slack.reply(self.channel, msg["ts"], ":white_check_mark: Skipped as asked; nothing logged from this post.")
                    self.slack.react(self.channel, msg["ts"], DONE_REACTION)
                    if warned:
                        self.slack.unreact(self.channel, msg["ts"], WARN_REACTION)
                    self.tidy_thread(msg["ts"], resolved=True)
                    continue
                self.process(msg, text, warned, has_new_reply, last_bot_text, human)
            except Exception:
                # Bot/API failure, not the poster's fault: no reaction, so it retries next run.
                self.stats.errors += 1
                print(f"Error on message {msg.get('ts')}:", file=sys.stderr)
                traceback.print_exc()
        self.sweep_bank()
        self.diagnose_bank()
        self.post_summary()

    def recheck_bank(self, country: str, board_id: int, item: dict) -> bool:
        """A receipt already on an expense board: make sure the bank line(s) that paid it say Matched.

        The bank feed can knock a matched line back to Needs Review, and a line the bot couldn't pair when it
        logged the receipt (e.g. a bill plus a separate KUBRA fee line) may be matchable now.
        Returns False for a receipt that still has no bank line (the sweep then tries ties and sums)."""
        try:
            cols = item["cols"]
            amount = _amount_value(cols.get(COL["amount"], {}).get("text", ""))
            when = _date_value(cols.get(COL["date"], {}).get("text", ""))
            if amount is None or amount == 0 or when is None:
                return True  # undated lines are left to a person
            notes = cols.get(COL["notes"], {}).get("text", "")
            vendor = item.get("name") or "Receipt"
            today = datetime.now(TZ).date()
            fixed = self.bank.rematch(country, notes, when, board_id, item["id"], vendor, today)
            if fixed is not None:
                if fixed:
                    self.stats.rematched += len(fixed)
                    print(f"Bank line(s) {', '.join(r['id'] for r in fixed)} matched again to item {item['id']}")
                return True
            account = cols.get(COL["account"], {}).get("text", "") or None
            # Only lines near the receipt date from the same merchant (or its processor's fee line): this runs
            # over every receipt, so a same-amount line from another store or a later month must not count.
            if amount < 0:
                # A refund: the store's credit line for exactly this amount.
                bank = self.bank.find_refund(country, -amount, when, account, vendor=vendor)
                if not bank:
                    return True  # left to a person (diagnose labels the credit)
                self.link_bank(country, board_id, item, bank)
                return True
            bank = self.bank.find(country, amount, when, account, late=False, vendor=vendor)
            # An e-transfer line names the recipient's handle, not the vendor: it counts when the post quotes its
            # reference code, or the receipt's account is known (find already kept to that account).
            etransfer_ok = lambda r: ETRANSFER.search(r["name"]) and (
                (etransfer_ref(r["name"]) or "~") in notes or bool(account_last4s(country, account)))
            if not bank or not all(same_merchant(vendor, r["name"]) or is_fee_line(r["name"]) or etransfer_ok(r)
                                   for r in bank.rows):
                return False
            self.link_bank(country, board_id, item, bank)
            return True
        except Exception:
            print(f"Couldn't re-check the bank for item {item.get('id')}:", file=sys.stderr)
            traceback.print_exc()
            return True

    def link_bank(self, country: str, board_id: int, item: dict, bank, why: str = "") -> None:
        """Mark the bank line(s) Matched to an expense already on a board and note the line on the expense."""
        cols = item["cols"]
        vendor = item.get("name") or "Receipt"
        today = datetime.now(TZ).date()
        account = cols.get(COL["account"], {}).get("text", "") or None
        self.bank.claim(bank, country, board_id, item["id"], vendor, today)
        notes = cols.get(COL["notes"], {}).get("text", "")
        text = (notes + f"\nBank: paid from {bank.describe()}{why}. (Matched {today:%Y-%m-%d} by the receipt bot.)").strip()
        update = {COL["notes"]: {"text": text}}
        if not account and bank.account:
            update[COL["account"]] = {"label": bank.account}
        self.monday.update_item(board_id, item["id"], update)
        cols.setdefault(COL["notes"], {})["text"] = text
        self.stats.rematched += len(bank.rows)
        print(f"Matched item {item['id']} to bank line(s) {', '.join(r['id'] for r in bank.rows)}{why}")

    def pair_leftovers(self, country: str, leftovers: list[tuple[int, dict]]) -> None:
        """Receipts the one-by-one check couldn't pair: same-amount ties (two identical rents paid the same day)
        and one payment covering several receipts from the same merchant."""
        receipts = []
        for board_id, item in leftovers:
            cols = item["cols"]
            receipts.append({
                "id": item["id"], "board_id": board_id, "item": item, "vendor": item.get("name") or "",
                "amount": _amount_value(cols.get(COL["amount"], {}).get("text", "")),
                "date": _date_value(cols.get(COL["date"], {}).get("text", "")),
                "last4s": account_last4s(country, cols.get(COL["account"], {}).get("text", "") or None),
            })
        receipts = [r for r in receipts if r["amount"] and r["date"] and r["last4s"] != set()]
        if not receipts:
            return
        start = min(r["date"] for r in receipts) - timedelta(days=BANK_DAYS_BEFORE)
        end = max(r["date"] for r in receipts) + timedelta(days=BANK_DAYS_AFTER)
        try:
            lines = self.bank.open_lines(country, start, end)
            paired = set()
            for r, line in pair_identical(receipts, lines, same_merchant, BANK_DAYS_BEFORE, BANK_DAYS_AFTER):
                if line["id"] in self.bank.used:
                    continue
                self.link_bank(country, r["board_id"], r["item"], self.bank.match_for(country, line),
                               f" (one of several identical ${line['amount']:,.2f} payments, paired in date order)")
                paired.add(r["id"])
            rest = [r for r in receipts if r["id"] not in paired]
            lines = [ln for ln in lines if ln["id"] not in self.bank.used]
            for combo, line in combine_receipts(rest, lines, same_merchant, BANK_DAYS_BEFORE, BANK_DAYS_AFTER):
                parts = " + ".join(f"${r['amount']:,.2f}" for r in combo)
                for r in combo:
                    self.link_bank(country, r["board_id"], r["item"], self.bank.match_for(country, line),
                                   f" (one payment for {len(combo)} receipts: {parts})")
        except Exception:
            print(f"Couldn't pair leftover receipts for {country}:", file=sys.stderr)
            traceback.print_exc()

    def sweep_bank(self) -> None:
        """Every night: receipts logged in the last SWEEP_DAYS whose bank line isn't Matched (knocked off by
        the bank feed, or never paired) get re-checked, so the bank boards don't show Needs Review for
        charges that already have a receipt."""
        today = datetime.now(TZ).date()
        cutoff = today - timedelta(days=SWEEP_DAYS)
        for country in COUNTRIES:
            try:
                self.stats.cancelled += self.bank.settle_cancelled(country, cutoff, today, today)
            except Exception:
                traceback.print_exc()
            leftovers: list[tuple[int, dict]] = []
            try:
                boards = self.boards.known(country)
            except Exception:
                traceback.print_exc()
                continue
            for board_id in boards:
                try:
                    items = self.items(board_id)
                except Exception:
                    print(f"Couldn't read expense board {board_id}:", file=sys.stderr)
                    traceback.print_exc()
                    continue
                # Oldest first, so each monthly bill claims its own payment before the next month's bill looks.
                items = sorted(items, key=lambda it: _date_value(it["cols"].get(COL["date"], {}).get("text", "")) or date.max)
                for item in items:
                    cols = item["cols"]
                    when = _date_value(cols.get(COL["date"], {}).get("text", ""))
                    if (when and when >= cutoff and cols.get(COL["receipt_status"], {}).get("text") == "Uploaded"):
                        if not self.recheck_bank(country, board_id, item):
                            leftovers.append((board_id, item))
            self.pair_leftovers(country, leftovers)

    def note_pending(self, msg: dict, bot_text: str, human: list[dict] | None = None) -> None:
        """Remember the receipts a warned post is waiting on, so their bank lines say "Receipt in Slack"."""
        try:
            names = [f.get("name") or f.get("title") or "" for m in [msg] + (human or []) for f in m.get("files", [])]
            posted = datetime.fromtimestamp(float(msg["ts"]), TZ).date()
            found = pending_from_thread(slack_plain(bot_text), names, posted, "")
            if found:
                link = self.slack.permalink(self.channel, msg["ts"])
                for p in found:
                    p["permalink"] = link
                self.pending += found
        except Exception:
            traceback.print_exc()

    def diagnose_bank(self) -> None:
        """Every open, posted bank line from the last SWEEP_DAYS gets an Issue label (missing receipt, receipt in
        Slack, amount differs, duplicate, refund, fee, transfer...) and a one-line explanation in its notes.
        Lines that are Matched or Not an Expense get the Issue cleared."""
        today = datetime.now(TZ).date()
        cutoff = today - timedelta(days=SWEEP_DAYS)
        for country in COUNTRIES:
            try:
                expenses = []
                for board_id in self.boards.known(country):
                    for item in self.items(board_id):
                        cols = item["cols"]
                        amount = _amount_value(cols.get(COL["amount"], {}).get("text", ""))
                        when = _date_value(cols.get(COL["date"], {}).get("text", ""))
                        if amount is None or when is None or when < cutoff - timedelta(days=60):
                            continue
                        expenses.append({"id": item["id"], "name": item.get("name") or "", "amount": amount,
                                         "date": when, "linked": linked_bank_ids(cols.get(COL["notes"], {}).get("text", ""))})
                out, ins = self.bank.all_lines(country, cutoff, today)
            except Exception:
                print(f"Couldn't load data to diagnose {country} bank lines:", file=sys.stderr)
                traceback.print_exc()
                continue
            for money_in, lines in ((False, out), (True, ins)):
                for line in lines:
                    try:
                        self.diagnose_line(country, line, money_in, expenses, out, today)
                    except Exception:
                        print(f"Couldn't diagnose bank line {line['id']}:", file=sys.stderr)
                        traceback.print_exc()

    def diagnose_line(self, country: str, line: dict, money_in: bool, expenses: list[dict], purchases: list[dict],
                      today: date) -> None:
        if line["reconciliation"] in BANK_SETTLED or not line["posted"]:
            if line["issue"]:
                self.bank.set_issue(country, line, None, notes_with_issue(line["notes"], None, "", today))
            return
        label, detail = diagnose(line, money_in, expenses, self.pending, same_merchant, purchases)
        if line["issue"] == label and same_issue(line["notes"], label, detail):
            return
        self.bank.set_issue(country, line, label, notes_with_issue(line["notes"], label, detail, today))
        self.stats.diagnosed += 1

    def process(self, msg: dict, text: str, warned: bool, has_new_reply: bool, last_bot_text: str = "",
                human: list[dict] | None = None) -> None:
        ts = msg["ts"]
        posted = datetime.fromtimestamp(float(ts), TZ)
        poster = self.slack.user_name(msg.get("user", ""))
        files = load_files(self.slack, msg, human)
        readable = [(i, f) for i, f in enumerate(files) if f.for_claude]

        lines, problems, dups = [], [], []
        if not readable:
            problems.append("I couldn't open the attachment. Please post a photo (JPG/PNG) or a PDF of the receipt.")
        else:
            extraction = self.extractor.extract(
                f"Posted by {poster} on {posted:%Y-%m-%d}.\n{text}",
                [(f.for_claude, f.claude_mimetype, f.name) for _, f in readable],
            )
            if not extraction.receipts:
                problems.append("I couldn't find a receipt in the attachment.")
            permalink = self.slack.permalink(self.channel, ts)
            # Map Claude's indexes (into the readable list) back to the post's files.
            indexes = [[readable[i][0] for i in r.file_indexes if 0 <= i < len(readable)] or [i for i, _ in readable]
                       for r in extraction.receipts]
            entries = []
            for receipt, idx in zip(extraction.receipts, indexes):
                ref = f"slack:{ts}:{'-'.join(map(str, idx))}"
                parts = self.split_parts(receipt)
                if parts:
                    group = SplitGroup(receipt.total, len(parts))
                    # Own ref per property, so each part is logged once however often the post is re-read.
                    entries += [(part, idx, f"{ref}@{part.message_property_id}", group) for part in parts]
                else:
                    entries.append((receipt, idx, ref, None))
            refs = [ref for _, _, ref, _ in entries]
            for receipt, idx, ref, group in entries:
                try:
                    # split: one file entered as several lines (e.g. a bill shared by two properties).
                    lines.append(self.log_receipt(receipt, [files[i] for i in idx], ref,
                                                  posted.date(), poster, text, permalink, split=refs.count(ref) > 1,
                                                  group=group))
                except Duplicate as d:
                    dups.append(f"*{receipt.vendor or 'Receipt'}* ({d})")
                except Problem as p:
                    problems.append(f"*{receipt.vendor or 'Receipt'}*{receipt_label(receipt)}: {p}")

        lines = [line for line in lines if line]  # None = logged on an earlier run
        problems = list(dict.fromkeys(problems))  # split parts can hit the same problem
        logged = bool(lines)
        if dups:
            # Already on a board from another post (e.g. the same receipt posted twice): say where, don't nag.
            lines.append(":white_check_mark: Already logged from another post, so not added again: " + "; ".join(dups)
                         + "\nIf one of these is a separate charge, reply \"not a duplicate\".")
        if problems:
            self.stats.needs_attention += 1
            told = slack_plain(last_bot_text)
            fresh = "\n".join(f":warning: {p}" for p in problems)
            # An older warning without the receipt's amount is said again once with it, so the bank Issue check can
            # point the bank line at this thread on later nights.
            has_amounts = all(not re.search(r"\(\$[\d,]+\.\d\d", p) or re.search(r"\(\$[\d,]+\.\d\d", told)
                              for p in problems)
            if warned and not has_new_reply and not logged and has_amounts and all(problem_body(p) in told for p in problems):
                print(f"Still needs attention, already told the thread: {ts}")
                self.note_pending(msg, fresh, human)
                return  # retry run with nothing new: don't repeat the same warning
            reply = "\n".join(lines + [f":warning: {p}" for p in problems])
            reply += "\nReply in this thread with the fix and I'll pick it up on the next nightly run."
            self.note_pending(msg, reply, human)
            self.slack.reply(self.channel, ts, reply)
            self.slack.react(self.channel, ts, WARN_REACTION)
            self.tidy_thread(ts, resolved=False)
        else:
            if not lines and ts in RECHECK and not warned:
                print(f"Re-checked, nothing missing: {ts}")
                return
            self.slack.reply(self.channel, ts, "\n".join(lines) or ":white_check_mark: All receipts in this post are now logged.")
            self.slack.react(self.channel, ts, DONE_REACTION)
            if warned:
                self.slack.unreact(self.channel, ts, WARN_REACTION)
            self.tidy_thread(ts, resolved=True)

    def tidy_thread(self, ts: str, resolved: bool) -> None:
        """Delete the bot's superseded warning replies in a post's thread: all of them once the post is done
        (the "Logged" replies stay), otherwise every one but the newest. People's replies are never touched."""
        try:
            mine = [r for r in self.slack.replies(self.channel, ts)
                    if r.get("user") == self.slack.bot_user_id and is_warning_only(r.get("text", ""))]
            mine.sort(key=lambda r: float(r["ts"]))
            for r in (mine if resolved else mine[:-1]):
                self.slack.delete(self.channel, r["ts"])
        except Exception:
            print(f"Couldn't tidy thread {ts}:", file=sys.stderr)
            traceback.print_exc()

    def cleanup_threads(self, oldest: float) -> None:
        """One-off tidy of every receipt post in the lookback window (CLEANUP_THREADS)."""
        for msg in self.slack.history(self.channel, oldest):
            if not msg.get("reply_count") or msg.get("bot_id") or msg.get("user") == self.slack.bot_user_id:
                continue
            reacted = {r["name"]: r.get("users", []) for r in msg.get("reactions", [])}
            done = self.slack.bot_user_id in reacted.get(DONE_REACTION, [])
            warned = self.slack.bot_user_id in reacted.get(WARN_REACTION, [])
            if done or warned:
                self.tidy_thread(msg["ts"], resolved=done and not warned)

    def split_parts(self, r: Receipt) -> list[Receipt] | None:
        """A statement whose lines are each for a property (e.g. garbage collection for 5 properties),
        as one Receipt per property, or None. Only when the post doesn't name a single property."""
        if not r.readable or r.total is None or r.is_refund or r.is_fuel or r.category == "Donations":
            return None
        if r.message_property_id in self.props_by_id:
            return None
        split = split_by_property([(li.property_id, li.price) for li in r.line_items],
                                  self.props_by_id, r.total, r.tax, names=[li.name for li in r.line_items])
        if not split or len({self.props_by_id[pid]["country"] for pid, *_ in split}) != 1:
            return None
        names = ", ".join(self.props_by_id[pid]["name"] for pid, *_ in split)
        return [r.model_copy(update={
            "message_property_id": pid, "label_property_id": None, "address_property_id": None,
            "label_text": None, "receipt_address": None, "is_overhead": False,
            "total": amount, "tax": part_tax if r.tax is not None else None,
            "line_items": [r.line_items[i] for i in line_idx],
            "description": f"{r.description} ({self.props_by_id[pid]['name']} share of a ${r.total:,.2f} statement covering {names})",
        }) for pid, amount, part_tax, line_idx in split]

    def split_problem(self, r: Receipt) -> str:
        """Why a statement covering several properties couldn't be split, in words the poster can act on."""
        print(f"Split failed for {r.vendor} (total {r.total}, tax {r.tax}): "
              + "; ".join(f"{li.name[:50]} = {li.price} [{self.props_by_id.get(li.property_id or '', {}).get('name', li.property_id)}]"
                          for li in r.line_items))
        unmatched = [li.name for li in r.line_items if li.price and li.property_id not in self.props_by_id
                     and not is_rounding_line(li.name, li.price)]
        if unmatched:
            shown = "; ".join(f"'{n[:60]}'" for n in unmatched[:5]) + (" ..." if len(unmatched) > 5 else "")
            return (f"This statement covers several properties, but {len(unmatched)} line(s) don't name a listed "
                    f"property: {shown}. Reply with the property for those lines (e.g. \"Spruce Lower = 306 Spruce Main\").")
        lines_total = sum(li.price for li in r.line_items if li.price)
        return (f"This statement covers several properties, but its lines add up to ${lines_total:,.2f} and the total "
                f"is ${r.total:,.2f}{f' (tax ${r.tax:,.2f})' if r.tax else ''}. Reply with the amount for each property.")

    def logged_anywhere(self, country: str, ref: str) -> dict | None:
        """This Slack file already logged on any of the country's expense boards (it may have been booked
        to the month the bank paid it). For a per-property part (ref@property), other parts of the same
        file don't count, but an entry logged before splitting existed (plain ref or ref#n) does."""
        base = ref.split("@")[0].split("#")[0]
        for board_id in self.boards.known(country):
            items = self.items(board_id)
            found = already_logged(items, ref) or file_logged(items, base, include_parts="@" not in ref)
            if found:
                return found
        return None

    def logged_whole(self, ref: str, total: float | None) -> dict | None:
        """This file logged as one whole entry (exactly this ref, for the receipt's full total) on any expense
        board. Older runs logged single lines of a statement under the plain ref, so an entry for less than the
        total doesn't count: a statement only partly logged still needs attention."""
        if total is None:
            return None
        for country in COUNTRIES:
            for board_id in self.boards.known(country):
                found = already_logged(self.items(board_id), ref)
                if found and abs(abs(float(_amount_text(found).replace(",", "") or 0)) - abs(total)) <= 0.02:
                    return found
        return None

    def attach_to_archive(self, country: str, month: str, when: date, amount: float,
                          files: list[SlackFile], r: Receipt) -> str | None:
        """Attach the receipt to its charge on the archive board for a month before first_month: the row with
        the same amount dated within a few days of the receipt that has no receipt yet. None if there's no
        archive board or no single matching row."""
        cols = BOARDS["archive_columns"]
        candidates = []
        for m in dict.fromkeys([month, next_month(month)]):
            board_id = BOARDS[country].get("archive_boards", {}).get(m)
            if not board_id:
                continue
            if board_id not in self.board_items:
                self.board_items[board_id] = self.monday.board_items(board_id, list(cols.values()))
            for row in self.board_items[board_id]:
                c = row["cols"]
                row_amount = _amount_value(c.get(cols["amount"], {}).get("text", ""))
                row_date = _date_value(c.get(cols["date"], {}).get("text", ""))
                if row_amount is None or row_date is None or abs(abs(row_amount) - abs(amount)) > 0.01:
                    continue
                if not -3 <= (row_date - when).days <= 10 or c.get(cols["receipt_status"], {}).get("text") == "Uploaded":
                    continue
                if not same_merchant(r.vendor or "", (c.get(cols["merchant"], {}).get("text") or "") + " " + row.get("name", "")):
                    continue  # same amount by coincidence (e.g. a different store, or the other country's card)
                candidates.append((abs((row_date - when).days), board_id, row, row_date))
        if not candidates:
            return None
        candidates.sort(key=lambda x: x[0])
        if len(candidates) > 1 and candidates[0][0] == candidates[1][0]:
            return None  # two equally good rows: let a person pick
        _, board_id, row, row_date = candidates[0]
        for f in files:
            self.monday.upload_file(row["id"], f.name, f.original, f.mimetype, cols["receipt"])
        self.monday.update_item(board_id, row["id"], {cols["receipt_status"]: {"label": "Uploaded"}})
        self.stats.logged[country] += 1
        merchant = row["cols"].get(cols["merchant"], {}).get("text") or row.get("name")
        return (f":white_check_mark: Attached to the {date.fromisoformat(month + '-01'):%B} archive board ({country}): "
                f"{merchant} · ${abs(amount):,.2f} · {row_date:%b %d}\n{item_url(board_id, row['id'])}")

    def log_receipt(self, r: Receipt, files: list[SlackFile], ref: str, posted: date,
                    poster: str, text: str, permalink: str, split: bool = False,
                    group: SplitGroup | None = None) -> str | None:
        if not split and not group and self.logged_whole(ref, r.total):
            return None  # logged on an earlier run; don't re-raise problems the first run already got past
        if not r.readable or r.total is None:
            raise Problem(r.problem or "I couldn't read the total on this receipt. Please post a clearer photo.")

        prop_id, matched_by, prop_problem, prop_note = resolve_property(
            self.props_by_id, r.message_property_id, r.label_property_id, r.address_property_id,
            r.label_text, r.receipt_address)
        line_props = {li.property_id for li in r.line_items if li.property_id in self.props_by_id}
        if group:
            matched_by = f"property column on the statement (split into {group.count} lines)"
        elif not prop_id and len(line_props) == 1 and all(li.property_id in line_props for li in r.line_items if li.price):
            # A statement whose lines all name the same property (e.g. a one-line contractor payment statement).
            prop_id, matched_by, prop_problem = line_props.pop(), "property column on the statement", None
        elif not prop_id and len(line_props) > 1:
            prop_problem = self.split_problem(r)
        prop = self.props_by_id.get(prop_id or "")
        # Country when there's no property: Claude's reading, the receipt's currency, the card it was paid
        # with, or the post/thread naming the country.
        country_hint = r.country or {"CAD": "Canada", "USD": "USA"}.get(r.currency or "")
        if not country_hint:
            by_card = [c for c in COUNTRIES if resolve_account(c, r.account, r.card_last4)]
            by_text = [c for c, rx in COUNTRY_TEXT.items() if rx.search(text)]
            country_hint = (by_card if len(by_card) == 1 else by_text if len(by_text) == 1 else [None])[0]
        if not country_hint and not prop_id and r.receipt_date:
            # Last resort: the country whose bank statements show this charge (and only one does).
            try:
                paid = date.fromisoformat(r.receipt_date)
                by_bank = [c for c in COUNTRIES if self.bank.find(c, r.total, paid, None)]
            except ValueError:
                by_bank = []
            if len(by_bank) == 1:
                country_hint = by_bank[0]
        if not prop_id and not group:
            # A reply naming the company ("W&M", "Instastay") also says which country it is.
            named = COMPANY_REPLY.search(text)
            if named:
                country_hint = "USA" if "&" in named.group(0) else "Canada"
        overhead = r.is_overhead or (not prop_id and not group and bool(OVERHEAD_TEXT.search(text)))
        by_category = not overhead and not prop_id and not group and r.category in COMPANY_CATEGORIES
        overhead = overhead or by_category
        if r.category == "Donations":
            # Donations are company charity: no property, whatever the post or receipt says.
            if not country_hint:
                raise Problem("Is this donation from Canada or the USA? Reply with the country and I'll log it as charity.")
            prop, country, matched_by = None, country_hint, "donation (charity, no property)"
        elif r.is_fuel:
            # Gas-station fuel is an InstaStay company expense: no property.
            if not country_hint:
                raise Problem("Is this fuel purchase from Canada or the USA? Reply with the country and I'll log it as a company expense.")
            prop, country, matched_by = None, country_hint, "fuel (InstaStay company expense, no property)"
        elif prop:
            country = prop["country"]
        elif overhead and country_hint:
            country, matched_by = country_hint, (f"category {r.category} (company expense, no property named)"
                                                 if by_category else "Slack post (company expense)")
        elif overhead:
            raise Problem("Got it, a company expense. Is it for Canada or the USA? Reply with the country and I'll log it.")
        else:
            raise Problem(prop_problem)
        if not prop and country in self.company:
            # Company costs go to the company's own entry (Instastay for Canada, W&M for the USA).
            prop = self.company[country]
        # Refunds are logged as negative amounts, so they reduce the month's expenses.
        amount = -r.total if r.is_refund else r.total

        when, date_note = posted, " (no date on receipt, used post date)"
        if r.receipt_date:
            try:
                when, date_note = date.fromisoformat(r.receipt_date), ""
            except ValueError:
                pass

        # Default: the receipt's own month. "Paid in <month>" in the thread moves it to that month's board.
        month, moved = booking_month(when, r.paid_month)

        account = resolve_account(country, r.account, r.card_last4)
        category = r.category if r.category in CATEGORIES[country] else None
        if r.is_fuel:
            category = "Travel & Vehicle"
        expected_currency = "USD" if country == "USA" else "CAD"
        # What the bank says: the line(s) that paid this receipt, so the account if the receipt doesn't show it,
        # and the month it was actually paid in (bills are often paid the month after).
        bank = None
        if r.currency in (None, expected_currency):
            try:
                if r.is_refund:
                    # The refund's credit line: the only open credit for this amount from the same store.
                    bank = self.bank.find_refund(country, r.total, when, account, vendor=r.vendor)
                elif group and group.searched:
                    bank = group.bank  # the whole statement's bank line, found for an earlier part
                else:
                    bank = self.bank.find(country, group.total if group else r.total, when, account,
                                          month if moved else None, charges=None if group else r.card_charges,
                                          vendor=r.vendor)
                    if group:
                        group.searched, group.bank = True, bank
            except Exception:
                print(f"Couldn't check the bank statements for {ref}:", file=sys.stderr)
                traceback.print_exc()
        if bank and not account and bank.account:
            account = bank.account
        bank_moved = False
        if bank and not moved and not r.is_refund and bank.paid.strftime("%Y-%m") != month:
            month, bank_moved = bank.paid.strftime("%Y-%m"), True

        month_label = f"{date.fromisoformat(month + '-01'):%B %Y}"
        board_id = self.boards.board_for(country, month)
        if not board_id and self.logged_anywhere(country, ref):
            return None  # logged on an earlier run (e.g. booked to the month the bank paid it)
        if not board_id and month < BOARDS["first_month"]:
            # Before the monthly boards: the charge is already a row on the old archive board; attach the receipt.
            archived = self.attach_to_archive(country, month, when, amount, files, r)
            if archived:
                return archived
        if not board_id and BOARDS[country].get("archive_boards", {}).get(month):
            raise Problem(f"This is from {month_label}, before the monthly boards, and I couldn't find a {country} card or bank "
                          f"charge for ${abs(amount):,.2f} around {when:%b %d} on the {date.fromisoformat(month + '-01'):%B} "
                          f"archive board. Please attach the receipt to the right row there, or reply with the date it was charged.")
        if not board_id:
            if moved:
                raise Problem(f"You said this was paid in {month_label}, but there's no {country} expense board for that month "
                              f"(boards are only kept from {BOARDS['first_month']} on). Reply with the right month.")
            raise Problem(f"The date reads {when:%b %d, %Y}, and there's no {country} expense board for that month "
                          f"(boards are only kept from {BOARDS['first_month']} on). If the date is wrong, reply with the "
                          f"correct one, or if it was paid in a later month, reply e.g. \"paid in October\".")
        if moved:
            date_note += f" (paid in {month_label} per Slack thread)"
        elif bank_moved:
            date_note += f" (paid {bank.paid:%b %d} per bank)"

        items = self.items(board_id)
        # A receipt moved to its bank month may already be on its own month's board from an earlier run.
        own_board = self.boards.board_for(country, when.strftime("%Y-%m")) if bank_moved else None
        if split:
            done, ref = split_logged(items, ref, amount)
        elif group:
            # A per-property part. If an older version of the bot logged part of this file in another shape
            # (plain ref or ref#n), don't guess which parts are missing: ask a person to finish it.
            done = self.logged_anywhere(country, ref)
            done_ref = done["cols"].get(COL["statement_ref"], {}).get("text", "") if done else ""
            if done and "@" not in done_ref:
                raise Problem(f"Part of this statement was logged on an earlier run (${_amount_text(done)}): "
                              f"{item_url(done.get("_board", board_id), done['id'])}\n"
                              f"Please check which properties are still missing and log those by hand.")
        else:
            done = already_logged(items, ref) or (own_board and already_logged(self.items(own_board), ref))
        if done:
            self.recheck_bank(country, done.get("_board", board_id), done)
            return None

        warnings = []
        if r.is_refund:
            warnings.append("refund: logged as a negative amount and flagged Needs Review")
        if r.currency and r.currency != expected_currency:
            warnings.append(f"currency on receipt is {r.currency}, board is {expected_currency}")
        if not account:
            warnings.append("account not identified")
        if r.problem:
            warnings.append(r.problem)
        if prop_note and matched_by == "Slack post":
            warnings.append(prop_note)

        note = (
            f"From Slack ({ref}) by {poster} on {posted:%Y-%m-%d}: {text.strip() or '(no message)'}\n{permalink}\n"
            f"Read by Claude: {r.description}. Confidence: {r.confidence}."
            + f"\nProperty matched by: {matched_by}."
            + (f" File name/PO: {r.label_text}." if r.label_text else "")
            + (f" Shipped to: {r.receipt_address}." if r.receipt_address else "")
            + (f" ({prop_note}.)" if prop_note and matched_by != "Slack post" else "")
            + (f"\nBooked to {month_label}: receipt dated {when:%Y-%m-%d}, paid in {month_label} per Slack thread." if moved else "")
            + (f"\nBooked to {month_label}: receipt dated {when:%Y-%m-%d}, paid {bank.paid:%Y-%m-%d} per the bank statement." if bank_moved else "")
            + (f"\nBank: {'credited to' if r.is_refund else 'paid from'} {bank.describe()}." if bank else "")
            + (f"\nCheck: {'; '.join(w.rstrip('. ') for w in warnings)}." if warnings else "")
        )
        prop_label = prop["name"] if prop else (
            "Charity" if category == "Donations" else "InstaStay (company)" if r.is_fuel else "Company / Overhead")
        if prop and matched_by != "Slack post":
            prop_label += f" (matched by {matched_by})"
        summary = (
            f"{r.vendor} · {'refund ' if r.is_refund else ''}${amount:,.2f}" + (f" (tax ${r.tax:,.2f})" if r.tax else "")
            + f" · {when:%b %d}{date_note} · {prop_label} · {category or 'no category'} · {account or 'account unknown'}"
            + (f" (bank: {bank.rows[0]['date']:%b %d}" + (f", {len(bank.rows)} charges" if len(bank.rows) > 1 else "") + ")" if bank else "")
        )

        match = find_statement_match(items, amount, when, account, any_date=moved or bank_moved)
        if not match and not r.not_duplicate:
            # Any of the country's boards: the other post may have been booked to the month the bank paid it.
            dup, dup_board = None, board_id
            for b_id in dict.fromkeys([board_id] + self.boards.known(country)):
                dup = find_duplicate(self.items(b_id) if b_id != board_id else items, amount, when,
                                     prop["name"] if prop else None, ref.split(":")[1])
                if dup:
                    dup_board = b_id
                    break
            if dup:
                self.recheck_bank(country, dup_board, dup)
                raise Duplicate(f"{when:%b %d}, ${r.total:,.2f}: {item_url(dup_board, dup['id'])}")
        if match:
            cols = match["cols"]
            update = {
                COL["receipt_status"]: {"label": "Uploaded"},
                COL["notes"]: {"text": (cols.get(COL["notes"], {}).get("text", "") + "\n\n" + note).strip()},
            }
            existing_prop = cols.get(COL["property"], {})
            if prop and not (existing_prop.get("text") or existing_prop.get("value")):
                update[COL["property"]] = {"item_ids": [int(prop["id"])]}
            if category and not cols.get(COL["category"], {}).get("text"):
                update[COL["category"]] = {"labels": [category]}
            if account and not cols.get(COL["account"], {}).get("text"):
                update[COL["account"]] = {"label": account}
            if r.is_refund:
                update[COL["review_status"]] = {"label": "Needs Review"}
            self.monday.update_item(board_id, match["id"], update)
            item_id = match["id"]
            cols.setdefault(COL["notes"], {})["text"] = update[COL["notes"]]["text"]
            cols[COL["receipt_status"]] = {"text": "Uploaded", "value": None}
            self.stats.attached += 1
            verb = "Attached to existing line"
        else:
            values = {
                COL["date"]: {"date": when.isoformat()},
                COL["amount"]: f"{amount:.2f}",
                COL["billable"]: {"label": "Unsure"},
                COL["report_month"]: {"labels": [month_label]},
                COL["receipt_status"]: {"label": "Uploaded"},
                COL["review_status"]: {"label": "Needs Review" if r.is_refund else "New"},
                COL["statement_ref"]: ref,
                COL["notes"]: {"text": note},
            }
            if r.tax is not None:
                values[COL["tax"]] = f"{-r.tax if r.is_refund else r.tax:.2f}"
            if account:
                values[COL["account"]] = {"label": account}
            if prop:
                values[COL["property"]] = {"item_ids": [int(prop["id"])]}
            if category:
                values[COL["category"]] = {"labels": [category]}
            item_id = self.monday.create_item(board_id, r.vendor or "Receipt", values)
            items.append({"id": item_id, "name": r.vendor, "cols": {
                COL["statement_ref"]: {"text": ref}, COL["notes"]: {"text": note},
                COL["receipt_status"]: {"text": "Uploaded"}, COL["amount"]: {"text": f"{amount:.2f}"},
                COL["date"]: {"text": when.isoformat()}, COL["property"]: {"text": prop["name"] if prop else ""},
            }})
            self.stats.logged[country] += 1
            verb = f"Logged to {country}"

        if bank:
            try:
                self.bank.claim(bank, country, board_id, item_id, r.vendor or "Receipt", datetime.now(TZ).date())
            except Exception:
                print(f"Couldn't mark bank line(s) matched for {ref}:", file=sys.stderr)
                traceback.print_exc()
        for f in files:
            self.monday.upload_file(item_id, f.name, f.original, f.mimetype)
        for li in r.line_items:
            sub = {}
            if li.quantity is not None:
                sub[SUB_COL["qty"]] = f"{li.quantity:g}"
            if li.price is not None:
                sub[SUB_COL["price"]] = f"{li.price:.2f}"
            self.monday.create_subitem(item_id, li.name[:250], sub)

        line = f":white_check_mark: {verb}: {summary}\n{item_url(board_id, item_id)}"
        if r.line_items:
            line += "\n" + "\n".join(
                f"   • {li.name}" + (f" ×{li.quantity:g}" if li.quantity and li.quantity != 1 else "")
                + (f" ${li.price:,.2f}" if li.price is not None else "")
                for li in r.line_items
            )
        if warnings:
            line += f"\n_Please check in Monday: {'; '.join(w.rstrip('. ') for w in warnings)}._"
        return line

    def post_summary(self) -> None:
        s = self.stats
        total = sum(s.logged.values()) + s.attached
        print(f"Bank Issue column: {s.diagnosed} line(s) labelled or updated; {len(self.pending)} receipt(s) waiting in Slack; "
              f"{s.cancelled} cancelled transfer(s) settled")
        if self.boards.created:
            self.slack.post(self.channel, "Created new expense board(s) on Monday: " + ", ".join(self.boards.created))
        if not (total or s.rematched or s.needs_attention or s.errors):
            print("No new receipts.")
            return
        parts = [f"*Receipts run {datetime.now(TZ):%b %d}:* {total} logged"]
        parts.append(f"({', '.join(f'{c} {n}' for c, n in s.logged.items())}, {s.attached} matched to existing statement lines)")
        if s.rematched:
            parts.append(f"· {s.rematched} bank line(s) matched to receipts already logged")
        if s.needs_attention:
            parts.append(f"· :warning: {s.needs_attention} post(s) need attention")
        if s.errors:
            parts.append(f"· {s.errors} failed on the bot side and will retry tomorrow")
        message = " ".join(parts)
        print(message)
        self.slack.post(self.channel, message)


def main() -> None:
    runner = Runner()
    runner.run()
    if runner.stats.errors:
        sys.exit(1)  # mark the GitHub run red so failures get noticed


if __name__ == "__main__":
    main()
