# csv-to-qbo-cli

A zero-dependency Python 3 CLI (`csv_to_qbo.py`) for bookkeepers, accountants, and developers to convert bank and Stripe CSV exports into valid **Intuit QuickBooks Web Connect (`.qbo` / OFX 1.02 SGML)** files with deterministic deduplicated `FITID`s and configurable `INTU.BID`, plus a local **94-character NACHA ACH file validator** (`--validate-nacha`).

> **Try it Free in Your Browser (100% Local, Zero Upload):** Convert bank & Stripe CSVs to QuickBooks Web Connect (`.qbo` / OFX) with deterministic deduplicated `FITID`s, build MACRS depreciation schedules, and validate NACHA ACH files completely client-side — a one-time-payment alternative to ProperSoft Bank2QBO & MoneyThumb. Launch **[BookBridge (`https://qboconvert.hanzilla.co`)](https://qboconvert.hanzilla.co)** · [CSV to QBO Converter](https://qboconvert.hanzilla.co/csv-to-qbo-converter) · [NACHA ACH Validator](https://qboconvert.hanzilla.co/nacha-file-validator)

> **Need Excel/PDF workpapers for your team?** This CLI is **100% free & MIT-licensed forever**.
> For teammates wanting browser-local Excel/PDF exports (0 bytes uploaded): **[BookBridge Free Demo](https://qboconvert.hanzilla.co)** · **[Free 7-Day Firm Trial (No Card)](https://qboconvert.hanzilla.co/?trial=1)** · **[One-Time Pack ($19, 50 exports, No Subscription)](https://buy.stripe.com/4gM00l4DT4Adg1KfcTgQE02)** · **[Firm Annual Unlimited ($199/yr, Stripe PDF Invoice)](https://buy.stripe.com/bJe6oJeeteaNaHq1m3gQE03)** · Use code **`FIRM20`** at checkout for **20% off**.

## What It Does

- **QuickBooks `.qbo` (OFX 1.02 SGML) Generation:**
  - Auto-detects common bank & Stripe CSV headers (`Posting Date`, `Transaction Date`, `Created (UTC)`, `Description`, `Merchant`, `Net`, `Amount`, or split `Debit` / `Credit` columns) and currency formats (`$1,234.56`, `(45.00)`).
  - Supports Checking, Savings, Money Market, Credit Line (`<BANKMSGSRSV1>`), and Credit Card (`<CREDITCARDMSGSRSV1>` / `<CCSTMTRS>`) statement schemas.
  - Configurable `<INTU.BID>`, `<ORG>`, `<FID>`, `<BANKID>`, `<ACCTID>`, and `<LEDGERBAL>`.
  - **Deterministic Deduplicated `<FITID>`s:** SHA-256 fingerprint of `(account_id, date, cents, normalized_payee, occurrence_index)` so re-importing overlapping date ranges never duplicates posted transactions in QuickBooks, while two legitimate same-day, same-amount charges in one CSV still receive distinct `FITID`s.
  - Strict USASCII / SGML entity escaping (`&amp;`, `&lt;`, `&gt;`) and QuickBooks field-length clamping (`NAME` <= 32, `MEMO` <= 255).
- **NACHA ACH 94-Character Validator (`--validate-nacha`):**
  - Verifies exact 94-character fixed-width lines across Record Types `1`, `5`, `6`, `7`, `8`, and `9`.
  - Validates 9-digit ABA routing MOD-10 check digits on File Header and every Entry Detail (Type `6`).
  - Recomputes and reconciles Batch Control (Type `8`) and File Control (Type `9`) entry/addenda counts, 10-digit Entry Hashes, total debit/credit cents, block counts, and `999...9` blocking-factor-10 padding.

## Quick Usage

```bash
# Convert a Chase-style checking CSV to QuickBooks .qbo
python3 csv_to_qbo.py samples/chase_checking_sample.csv \
  --intu-bid 3000 \
  --account-id 9876543210 \
  --output chase_nov2026.qbo

# Convert a Stripe balance CSV using Stripe transaction IDs as FITIDs
python3 csv_to_qbo.py samples/stripe_payouts_sample.csv \
  --use-source-id \
  --intu-bid 2430 \
  --org "Stripe" \
  --output stripe_nov2026.qbo

# Convert a credit card CSV with inverted sign convention
python3 csv_to_qbo.py card_export.csv \
  --account-type CREDITCARD \
  --invert-amounts \
  --intu-bid 10898 \
  --output amex_nov2026.qbo

# Validate a 94-character NACHA ACH file (Markdown or JSON)
python3 csv_to_qbo.py --validate-nacha samples/sample_valid.ach
python3 csv_to_qbo.py --validate-nacha samples/sample_valid.ach --format json
```

### Sample NACHA Output

```markdown
# NACHA ACH Validation Report — PASS

- **File:** `samples/sample_valid.ach`
- **Lines:** 10 total (6 data + 4 block-padding)
- **Batches:** 1 | **Entries/Addenda:** 2
- **Entry Hash:** `0004700961`
- **Total Debits:** `$412.88` | **Total Credits:** `$2,450.00`
- **Errors:** 0 | **Warnings:** 0

All 94-character records, ABA routing checksums, hashes, totals, and blocking-factor padding passed.
```

## CLI Options

| Flag | Default | Description |
| --- | --- | --- |
| `input_path` | *(required unless `--validate-nacha`)* | Input bank or Stripe CSV path |
| `-o`, `--output` | *(stdout)* | Output `.qbo` or validation report path |
| `--intu-bid` | `3000` | Intuit Bank ID (`<INTU.BID>`) |
| `--org` | `Wells Fargo` | Financial Institution `<ORG>` name |
| `--fid` | `3000` | Financial Institution `<FID>` |
| `--bank-id` | `121000248` | Routing / `<BANKID>` for bank statements |
| `--account-id` | `000012345678` | Account number (`<ACCTID>`) |
| `--account-type` | `CHECKING` | `CHECKING`, `SAVINGS`, `MONEYMRKT`, `CREDITLINE`, or `CREDITCARD` |
| `--currency` | `USD` | 3-letter ISO currency code |
| `--ledger-balance` | *(sum of txns)* | Explicit ending `<LEDGERBAL>` amount |
| `--invert-amounts` | `false` | Negate all transaction amounts (for positive-charge credit card CSVs) |
| `--use-source-id` | `false` | Prefer CSV transaction ID column for `<FITID>` when present |
| `--date-col` / `--name-col` / `--memo-col` / `--amount-col` | *(auto)* | Override auto-detected CSV column names |
| `--validate-nacha` | — | Validate a 94-char NACHA ACH file (exits `0` on pass, `1` on errors) |
| `--format` | `qbo` | `qbo` or `json` (CSV mode); `markdown` or `json` (NACHA mode) |

## Running Tests

```bash
python3 -m unittest
```

## License

MIT — see [LICENSE](LICENSE).
