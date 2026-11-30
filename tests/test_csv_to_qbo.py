import io
import json
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout

import csv_to_qbo as qbo


SAMPLES = Path(__file__).resolve().parent.parent / "samples"
CHASE_CSV = SAMPLES / "chase_checking_sample.csv"
STRIPE_CSV = SAMPLES / "stripe_payouts_sample.csv"
VALID_ACH = SAMPLES / "sample_valid.ach"


class TestCsvToQbo(unittest.TestCase):
    def test_chase_checking_qbo_and_deterministic_dedup_fitids(self) -> None:
        cfg = qbo.QBOConfig(intu_bid="3000", account_id="9876543210", account_type="CHECKING")
        txs_run1 = qbo.load_transactions_from_csv(CHASE_CSV, cfg)
        txs_run2 = qbo.load_transactions_from_csv(CHASE_CSV, cfg)

        self.assertEqual(len(txs_run1), 8)
        # Re-running the same CSV produces identical FITIDs
        self.assertEqual([t.fitid for t in txs_run1], [t.fitid for t in txs_run2])
        # All FITIDs inside the file are unique (including two identical same-day coffees!)
        self.assertEqual(len({t.fitid for t in txs_run1}), 8)

        coffees = [t for t in txs_run1 if "BLUE BOTTLE" in t.name]
        self.assertEqual(len(coffees), 2)
        self.assertNotEqual(coffees[0].fitid, coffees[1].fitid)

        check_tx = [t for t in txs_run1 if t.checknum == "1042"][0]
        self.assertEqual(check_tx.trntype, "CHECK")
        self.assertEqual(check_tx.amount, Decimal("-1250.00"))

        out = qbo.render_qbo(txs_run1, cfg, dtserver="20261130120000")
        self.assertIn("OFXHEADER:100", out)
        self.assertIn("<INTU.BID>3000", out)
        self.assertIn("<BANKMSGSRSV1>", out)
        self.assertIn("<ACCTTYPE>CHECKING", out)
        self.assertIn("<CHECKNUM>1042", out)
        self.assertIn("<BALAMT>5289.00", out)
        self.assertEqual(out.count("<STMTTRN>"), 8)

    def test_stripe_csv_uses_net_column_and_source_id(self) -> None:
        cfg = qbo.QBOConfig(intu_bid="2430", use_source_id=True, account_type="CHECKING")
        txs = qbo.load_transactions_from_csv(STRIPE_CSV, cfg)
        self.assertEqual(len(txs), 4)
        self.assertEqual(txs[0].fitid, "txn_1Q8a9b01")
        self.assertEqual(txs[0].amount, Decimal("1164.90"))
        # Net sum: 1164.90 + 47.28 - 49.00 - 1163.18 = 0.00
        total = sum((t.amount for t in txs), Decimal("0.00"))
        self.assertEqual(total, Decimal("0.00"))

    def test_credit_card_split_debit_credit_and_sgml_escaping(self) -> None:
        csv_body = (
            "Transaction Date,Merchant,Debit,Credit,Memo\n"
            "2026-11-10,AT&T <Cell>,85.40,,Plan & Data\n"
            "2026-11-12,AUTOPAY PAYMENT,,250.00,Thank you\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cc.csv"
            p.write_text(csv_body, encoding="utf-8")
            cfg = qbo.QBOConfig(account_type="CREDITCARD", intu_bid="10898", account_id="4111-XXXX")
            txs = qbo.load_transactions_from_csv(p, cfg)
            self.assertEqual(len(txs), 2)
            self.assertEqual(txs[0].amount, Decimal("-85.40"))
            self.assertEqual(txs[1].amount, Decimal("250.00"))
            self.assertEqual(txs[0].name, "AT&amp;T &lt;Cell&gt;")
            self.assertIn("Plan &amp; Data", txs[0].memo)
            self.assertLessEqual(len(qbo.sanitize_ofx_text("A" * 50, 32)), 32)

            out = qbo.render_qbo(txs, cfg, dtserver="20261130120000")
            self.assertIn("<CREDITCARDMSGSRSV1>", out)
            self.assertIn("<CCSTMTRS>", out)
            self.assertIn("<CCACCTFROM>", out)
            self.assertIn("<INTU.BID>10898", out)

    def test_nacha_valid_sample_passes(self) -> None:
        report = qbo.validate_nacha_file(VALID_ACH)
        self.assertTrue(report.valid, f"Unexpected issues: {report.issues}")
        self.assertEqual(report.total_lines, 10)
        self.assertEqual(report.data_lines, 6)
        self.assertEqual(report.padding_lines, 4)
        self.assertEqual(report.batch_count, 1)
        self.assertEqual(report.entry_addenda_count, 2)
        self.assertEqual(report.total_debit_cents, 41288)
        self.assertEqual(report.total_credit_cents, 245000)

    def test_nacha_detects_bad_aba_length_and_totals(self) -> None:
        lines = VALID_ACH.read_text(encoding="ascii").splitlines()
        # Break ABA check digit on line 3 (index 2) from '1' to '9'
        bad_entry = lines[2][:11] + "9" + lines[2][12:]
        # Truncate line 5 (Batch Control) to 90 chars
        short_ctrl = lines[4][:90]
        # Drop one padding line so line count is not multiple of 10
        broken = [lines[0], lines[1], bad_entry, lines[3], short_ctrl, lines[5]] + lines[6:9]

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "broken.ach"
            p.write_text("\n".join(broken) + "\n", encoding="ascii")
            report = qbo.validate_nacha_file(p)
            self.assertFalse(report.valid)
            codes = {issue.code for issue in report.issues}
            self.assertIn("BAD_RDFI_ABA", codes)
            self.assertIn("LINE_LENGTH", codes)
            self.assertIn("BLOCKING_FACTOR_PADDING", codes)

    def test_cli_json_and_validate_nacha_exit_codes(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = qbo.main([str(CHASE_CSV), "--format", "json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["transaction_count"], 8)

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = qbo.main(["--validate-nacha", str(VALID_ACH), "--format", "json"])
        self.assertEqual(rc2, 0)
        parsed2 = json.loads(buf2.getvalue())
        self.assertTrue(parsed2["valid"])


if __name__ == "__main__":
    unittest.main()
