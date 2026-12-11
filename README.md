# Receipts bot

Every night at **9 pm Toronto time** (with a midnight backup run in case GitHub drops the first), this reads new receipts posted in the Slack receipts channel and enters them on the monthly expense board in the **USA** or **Canada** folder of **Instastay Automated** on Monday.com.

```
Slack #expense-receipts ──► GitHub Actions (nightly) ──► Claude reads each receipt
                                                        ──► picks USA or Canada from the property
                                                        ──► monday.com expense board for that month
                                                        ──► ✅ / ⚠️ reply in the Slack thread
```

## How the team posts

Post the receipt photo or PDF in the channel, ideally with the property name in the same message:

> Property: 46 Cortland
> Paid: Amex 1007 *(optional)*
> Note: smoke detector replacement *(optional)*

- **No property name?** The bot checks the attachment's **file name** and any **PO / reference** on the receipt (e.g. "Thistledown.pdf", PO "Sarnia"), and the **shipping address**:
  - File name/PO and address match the same property: logged.
  - Address isn't a listed property (e.g. shipped to someone's home): it uses the file name/PO.
  - Only the address matches: it uses the address.
  - Neither matches, or they point to different properties: ⚠️ in Slack.
- The address it reads is the one printed on the receipt (Amazon "Ship to", utility "Service address", contractor job site) and matches it against the addresses in Properties Master. It never uses the store's own address. Several units share one street address (e.g. 16 Alton, 33 Oakland, 5211 Wilkins, 10 Wait, 187 Winthrop, 7902 Tysons One Pl, 306 Spruce, 948 Princess). For those it needs the unit, from the receipt or the message, or it asks.
- To re-check ⚠️ posts without replying to each one, run the workflow manually with **Retry ⚠️ posts** ticked.
- **Nicknames:** add the team's own names for a property (e.g. "Princess" = 948 Princess) to `property_aliases.json`. The bot then treats them as a definite match.
- Several photos of the same receipt in one post are fine. So are several different receipts in one post.
- **Statements covering several properties** (e.g. a garbage-collection or cleaning statement with a property on each line): if the post doesn't name one property, the bot logs one expense line per property, with that property's amount (tax shared by line value). They share one bank match for the statement's total. If the lines don't add up to the total or a line has no property, it asks in Slack instead.
- For costs that aren't tied to one property, write `Property: Overhead USA` or `Property: Overhead Canada`, or just reply `W&M` (USA company) or `Instastay` (Canada company).
- **Donations** (mosques, charities, sponsorships) are logged as company charity: category *Donations*, no property. No need to name one. If the receipt doesn't show the currency, the bot asks whether it's Canada or USA.
- **Refunds** (Amazon returns, credit notes) are logged as negative amounts, so they reduce the month's expenses, and get Review Status *Needs Review* so someone checks them. The refund's credit line on the bank statement (the only open credit for that amount within 30 days, from the same store, or refunding an already-*Matched* purchase) is marked *Matched* too, both when the refund is logged and in the nightly sweep.
- **Fuel** (Costco Gas, Petro-Canada, Esso, Shell...) is an InstaStay company expense: category *Travel & Vehicle*, no property. No need to name one. Natural gas bills (Enbridge) still go to their property.
- After the nightly run, the bot replies in the thread:
  - **✅** The receipt was logged. The reply links to the Monday item.
  - **⚠️** Something needs fixing, such as an unknown property or an unreadable photo. **Reply in the thread** with the fix (e.g. "Property: 750 Walker"), and the next nightly run tries again.

## What it writes to Monday

| Column | Value |
|---|---|
| Name | Vendor |
| Date | Receipt date (or the post date if the receipt has none) |
| Amount / Sales Tax (USA) / HST Paid (Canada) | Read from the receipt |
| Account | From the post, or the card's last 4 digits (a second card on an account, e.g. Mastercard 6827 → Mastercard 9906, Amex 0430 → Amex 1001, is listed in `CARD_ALIASES` in `config.py`). Left blank if unknown |
| Property | Linked from Properties Master (USA/Canada) |
| Category | Best match from the board's categories |
| Billable to Owner | `Unsure` |
| Owner Report Month | Month of the receipt, or the month it was paid in if the thread says so |
| Receipt / Receipt Status | File uploaded / `Uploaded` |
| Review Status | `New` (`Needs Review` for refunds) |
| Statement Ref | `slack:<message ts>:<file #>` (prevents double entry) |
| Notes | Poster, message, Slack link, Claude's description, and anything to double-check |

**Checking the bank statements:** before logging, the bot looks on the *Bank Statements* boards (filled from the banks by the bank sync) for the line that paid the receipt: same amount, dated from 2 days before to 7 days after the receipt, on the receipt's account if it's known. When a receipt was booked to the month it was paid in, it looks anywhere in that month. Costco and Amazon often charge one order as several lines, so 2–6 lines from the same store on the same account that add up to the total also count. When the receipt prints the separate card charges (Amazon's "Credit Card transactions" list), the bot looks for exactly those amounts. If nothing fits that window, one line for the full amount up to 45 days later still counts, as long as it's the only one (bills and invoices are often paid the next month); for a monthly bill with the same amount every month (Xfinity, utilities), the first payment to that biller on or after the bill date counts. Two identical charges (same amount, day, account and store) are interchangeable, so the receipt takes one and the other stays open for its own receipt. A payout booked to an earlier month ("November payout" sent Dec 9) is still looked for on its send date. When exactly one answer fits:
- **the receipt is booked to the month the bank paid it**, e.g. a bill dated Sep 28 and paid Oct 19 goes on the October board with Owner Report Month = October. The receipt's own date stays in the Date column, and the Notes say it was moved. Nobody needs to reply "paid in October" for these. An explicit "paid in <month>" reply still wins,
- the Account is filled in from the bank line if the receipt didn't show it (e.g. an e-Transfer from BMO Chequing 9640),
- the Notes say which bank line paid it, and
- the bank line is set to *Matched* with a link to the expense (lines still *Pending* are left for the daily reconciliation).

A bill paid through a payment processor shows up as two bank lines: the bill and the processor's fee (e.g. Enbridge $64.20 + `KUBRAENBRIDGECONVFEE` $1.12 for a $65.32 receipt). The bot pairs the two when they're on the same account within a day of each other and add up to the receipt.

**Keeping bank lines matched.** Every run, after the Slack posts, the bot re-checks receipts dated in the last `SWEEP_DAYS` (75) days. It does the same for a receipt that's posted again or already logged:
- if the expense's notes name a bank line that is no longer *Matched* (e.g. the bank feed dropped a posted charge and it went back to *Needs Review*), that line is set back to *Matched* with a note;
- if the expense has no bank line yet, the bot looks for one again and links it.

After that it tries two cases the one-by-one check can't settle:
- **identical payments:** several receipts from one merchant for the same amount (e.g. two $1,900 rents to the same landlord paid the same day) and exactly as many open bank lines for that amount are paired in date order;
- **one payment, several receipts:** a bank line that equals 2–4 receipts from the same merchant (e.g. three Booking.com invoices paid in one $486.38 payment) is matched to all of them.

The nightly summary counts these as "bank line(s) matched to receipts already logged".

**Why a bank line isn't matched.** Last, the bot gives every posted bank line from the last `SWEEP_DAYS` days that isn't *Matched* or *Not an Expense* a label in the bank board's **Issue** column, and one line in its notes starting `Issue (date):` that says what to do. The labels, checked in this order:

| Issue | Meaning |
|---|---|
| Dropped by bank | the bank feed removed the transaction |
| Tax payment | GST/HST, federal tax and similar payments |
| Income / deposit | money in: booking payouts, cashback, deposits |
| Card payment / transfer | paying a card or moving money between the company's own accounts |
| Bank fee / interest | interest, monthly/plan/foreign-transaction fees |
| Receipt in Slack, not logged | a post in #expense-receipts has this amount but is waiting on an answer (the note links the thread and says the question) |
| Possible receipt, check | an expense with this amount exists but the bot couldn't pair it (account/date/store off) |
| Repeat charge, needs receipt | another charge for the same amount from the same store (next month's bill, a repeat order, an installment); its receipt is already matched to the earlier line, so this one needs its own |
| Amount differs | a receipt from the same store within 10 days is within 30% of the charge (tip, tax, wrong receipt) |
| *(no label, Not an Expense)* | a cancelled or returned e-transfer: the money out and the cancellation credit are settled against each other automatically |
| Refund, no refund receipt | money back from a store with no refund receipt logged |
| Missing receipt | nothing on the expense boards or in Slack for this charge |

The label is rewritten only when it changes, and cleared once the line is *Matched* or *Not an Expense*. Slack warnings now show the receipt's amount and date (`*Costco* ($238.97, Nov 26): …`) so the check can link a bank line to the post. A post warned before this change gets its warning repeated once with the amount, the next time it's re-checked.

**Company expenses.** A receipt with no property in the post, file name or shipping address is logged as *Company / Overhead* when its category is a company cost (Software & Subscriptions, Travel & Vehicle, Meals, Office & Admin, Professional Fees), instead of asking which property. Company costs (overhead, fuel, donations) are assigned to the company's own entry in the *Company* group on Properties Master: **W&M** for the USA and **Instastay** for Canada. That entry is never matched from a shipping address. Supplies, repairs, furnishings and the like still ask.

Accounts the bank sync doesn't cover (Cash, Falis, and Amex 1007 on Canada receipts) aren't checked. `BANK_ACCOUNTS` in `config.py` maps each synced account to its Account label.

**Matching statement lines:** if the board already has a line with the same amount, a date within ±3 days, a matching (or blank) account, and no receipt yet, the bot attaches the receipt to that line instead of creating a duplicate.

**Tidy threads.** When the bot replies to a post again, it deletes its own earlier replies that only raised problems: once the post is done, all of them go (the "Logged" replies stay); while it still needs attention, only the newest warning stays. People's replies are never touched. A manual run with `cleanup_threads` does this for every post in the lookback window.

## One-time setup

### 1. Slack app
1. Go to https://api.slack.com/apps → **Create New App** → **From scratch** → name it "Receipt Bot".
2. Under **OAuth & Permissions → Bot Token Scopes**, add `channels:history`, `groups:history`, `files:read`, `chat:write`, `reactions:read`, `reactions:write` and `users:read`.
3. Click **Install to Workspace** and copy the **Bot User OAuth Token** (`xoxb-…`).
4. Create the channel (e.g. `#expense-receipts`), then run `/invite @Receipt Bot` in it.
5. Get the channel ID: open the channel's details, and the ID (`C0…`) is at the bottom.

### 2. API keys
- **monday.com:** Avatar → **Developers** → **My access tokens**. The token's owner needs access to both workspaces.
- **Anthropic:** https://console.anthropic.com → API keys.

### 3. GitHub settings for this repo (Settings → Secrets and variables → Actions)
| Type | Name | Value |
|---|---|---|
| Secret | `SLACK_BOT_TOKEN` | `xoxb-…` |
| Secret | `MONDAY_API_TOKEN` | monday token |
| Secret | `ANTHROPIC_API_KEY` | `sk-ant-…` |
| Variable | `SLACK_CHANNEL_ID` | `C0…` |
| Variable | `RECEIPTS_ENABLED` | `true` *(set this last, once testing passes)* |

### 4. Test
In **Actions → Nightly receipts → Run workflow**, keep **Dry run** ticked. The log shows what would be written, and nothing changes in Monday or Slack. Untick it to do a real run on demand.

## Monthly boards (automatic)

Nobody needs to create boards or edit IDs.

- **Every run** checks that this month's expense board exists in each country's expenses folder. **From the 25th** it also checks next month's.
- **If a board is missing**, the bot copies the country's template board (the November 2026 board), structure only. That includes the subitem Qty/Price columns. It names the copy `Expenses YYYY-MM · Month`, renames its group to `Month YYYY`, and posts a note in Slack.
- **Each receipt goes to the board for its month.** The bot finds it by that name, creating it if needed. Boards are only created from `first_month` (October 2026) up to next month, so a misread date can't create a board for a random year.
- **"Paid in" override.** If the post or a thread reply says the receipt was paid in a specific month (e.g. "these were paid in October"), it goes on that month's board instead, with Owner Report Month set to that month. The receipt's own date stays in the Date column, and the Notes say why it was moved. It can then match a statement line anywhere on that month's board, not only one dated near the receipt.
- **Re-checking ✅ posts.** To make sure nothing from a ✅ post is missing, run the workflow by hand with its Slack message timestamp(s) in **recheck_posts**. Receipts already on Monday are skipped; only missing ones are added.
- **Duplicates.** A bill with the same amount and date as one already logged from another post is flagged in the thread instead of logged. Reply "not a duplicate" to log it anyway.
- **Replies on older posts.** The nightly run only looks at posts from the last 7 days. To pick up a thread reply on an older post, run the workflow by hand with a larger **lookback_days**.

`boards.json` holds the template board, the folder IDs, and the boards made before this existed (`existing_boards`). Don't rename or delete the template boards.

## Running locally

```bash
pip install -r requirements.txt
export SLACK_BOT_TOKEN=… SLACK_CHANNEL_ID=… MONDAY_API_TOKEN=… ANTHROPIC_API_KEY=…
DRY_RUN=true python -m receipt_bot.main
pytest -q
```

## Files

- `receipt_bot/main.py`: the nightly run (Slack → Claude → Monday → Slack reply)
- `receipt_bot/extractor.py`: Claude prompt and output fields
- `receipt_bot/matching.py`: account lookup, duplicate and statement-line matching
- `receipt_bot/bank.py`: reads the Bank Statements boards to find the line that paid each receipt
- `receipt_bot/diagnose.py`: the rules behind the bank boards' Issue column
- `receipt_bot/config.py`: column IDs, account and category labels
- `receipt_bot/boards.py`: finds or creates each month's board
- `boards.json`: template boards, folders, and older boards
- `property_aliases.json`: team nicknames for properties
- `.github/workflows/receipts.yml`: cron schedule (9 pm Toronto plus a midnight backup; a second run only picks up new posts)
