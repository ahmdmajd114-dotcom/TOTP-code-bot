from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import unittest
import uuid
from unittest.mock import patch

from codero_manager import apply_to_income, amounts, remove_from_income
from financial_ledger import FinanceError
from income_manager import income_payload


class CoderoIncomeTests(unittest.TestCase):
    def test_discount_keeps_actual_payments_and_requires_full_receipt(self):
        state = {"customer_id": 123, "kind": "sale", "sales": 8000,
                 "operation_id": "PAY-TEST-1", "occurred_at": "2026-10-27T12:00:00Z",
                 "payments": [{"wallet": "ماستر", "amount": 5000}]}
        with patch("codero_manager.pending_code", return_value="ali_medbox.codero"):
            apply_to_income(state)
        self.assertEqual(state["payments"][0]["amount"], 5000)
        with self.assertRaises(FinanceError):
            income_payload(state)
        state["payments"][0]["amount"] = 6400
        payload = income_payload(state)
        self.assertEqual((payload["sales"], payload["quoted_sales"], payload["discount"]), (6400, 8000, 1600))
        self.assertEqual(amounts(8004), (1600, 6404, 1280))
        remove_from_income(state)
        self.assertEqual(state["sales"], 8000)

    def test_rejects_debt_and_customer_credit(self):
        for extra in ({"credit_used": 1}, {"settlements": [{"amount": 1}]}):
            with self.assertRaises(FinanceError):
                apply_to_income({"kind": "sale", "sales": 8000, **extra})


@unittest.skipUnless(os.environ.get("CODERO_TEST_DSN"), "Set CODERO_TEST_DSN to isolated PostgreSQL with Codero installed")
class CoderoTransactions(unittest.TestCase):
    def sql(self, query, ok=True):
        result = subprocess.run(["psql", os.environ["CODERO_TEST_DSN"], "-XAt", "-v", "ON_ERROR_STOP=1", "-c", query],
                                capture_output=True, text=True)
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout)
        return result.stdout.strip()

    def setUp(self):
        self.owner = uuid.uuid4().int % 10**12
        self.sql(f"select finance_setup({self.owner},'begin');"
                 f"""select finance_setup({self.owner},'stage','{{"accounts":[{{"key":"wallet:ماستر","balance":100000}}],"debts":[],"operations":[]}}');"""
                 f"select finance_setup({self.owner},'activate');"
                 f"select codero_join({self.owner},10,'ali');select codero_join({self.owner},11,'ali');")

    def post(self, kind, oid, ok=True, **fields):
        payload = {"id": oid, "kind": kind, "occurred_at": "2026-10-27T12:00:00Z", **fields}
        return self.sql(f"select finance_post({self.owner},'{json.dumps(payload, ensure_ascii=False)}');", ok)

    def claim(self, customer, code="ali_medbox.codero"):
        return self.sql(f"select codero_claim({self.owner},{customer},'{code}');")

    def sale(self, customer, oid="PAY-CODERO-1", received=40000, ok=True, **extra):
        return self.post("sale", oid, ok, customer_id=customer, sales=40000,
                         quoted_sales=50000, discount=10000, product="Test",
                         codero_code="ali_medbox.codero", payments=[{"wallet": "ماستر", "amount": received}], **extra)

    def balance(self):
        return int(self.sql(f"select codero_balance({self.owner},10);"))

    def payout(self, user, action, payout_id="null", key="null"):
        return json.loads(self.sql(f"select coalesce(codero_payout({self.owner},{user},'{action}',{payout_id},null,{key}),'null');"))

    def treasury(self):
        return int(self.sql(f"select balance from finance_accounts where owner_id={self.owner} and key='wallet:ماستر';"))

    def test_referrals_validate_and_commit_once(self):
        self.assertEqual(self.claim(10), "self")
        self.assertEqual(self.claim(123, "missing_medbox.codero"), "invalid")
        self.assertEqual(self.claim(123), "ok")
        self.assertEqual(self.claim(123, "ali_11_medbox.codero"), "locked")
        self.sale(123, received=39000, new_debt=1000, ok=False)
        self.assertEqual(self.balance(), 0)
        self.assertEqual(self.treasury(), 100000)
        self.sale(123)
        self.assertTrue(json.loads(self.sale(123))["duplicate"])
        self.sale(123, "PAY-CODERO-2", ok=False)
        self.assertEqual(self.claim(123, "ali_11_medbox.codero"), "used")
        self.assertEqual(self.balance(), 8000)
        self.assertEqual(self.treasury(), 140000)

    def test_simultaneous_receipts_cannot_redeem_twice(self):
        self.claim(123)

        def try_sale(oid):
            try:
                self.sale(123, oid)
            except AssertionError as exc:
                self.assertIn("Codero referral is invalid or already used", str(exc))
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(try_sale, ["PAY-CODERO-A", "PAY-CODERO-B"]))
        self.assertEqual(sum(results), 1)
        self.assertEqual(self.balance(), 8000)
        self.assertEqual(self.treasury(), 140000)

    def test_campaign_is_not_publicly_writable(self):
        self.assertEqual(self.sql("select has_table_privilege('anon','codero_referrals','insert');"), 'f')
        self.assertEqual(self.sql("select has_function_privilege('authenticated','codero_claim(bigint,bigint,text)','execute');"), 'f')

    def test_payout_retries_and_refunds_keep_commission(self):
        self.claim(123)
        self.sale(123)
        request = self.payout(10, "request", key=17)
        payout_id = request["id"]
        self.assertEqual(self.balance(), 0)
        self.assertEqual(self.payout(10, "request", key=17)["id"], payout_id)
        self.assertIsNone(self.payout(456, "cancel", payout_id))
        self.assertEqual(self.payout(self.owner, "begin", payout_id)["status"], "processing")
        self.assertEqual(self.payout(self.owner, "cancelowner", payout_id)["status"], "processing")
        self.assertEqual(self.payout(self.owner, "pay", payout_id)["status"], "paid")
        self.assertEqual(self.payout(self.owner, "pay", payout_id)["status"], "paid")
        self.assertEqual(self.payout(10, "request", key=17)["status"], "paid")
        self.assertEqual(self.treasury(), 132000)
        self.post("refund", "REF-CODERO-1", customer_id=123, reference_id="PAY-CODERO-1",
                  payments=[{"wallet": "ماستر", "amount": 40000}])
        self.assertEqual(self.treasury(), 92000)
        self.assertEqual(self.balance(), 0)
        self.assertEqual(self.claim(123), "used")

    def test_commission_notice_is_queued_once_and_cancelled_if_sale_reversed(self):
        if self.sql("select to_regclass('public.codero_commission_notices') is not null") != 't':
            self.skipTest("Install supabase_codero_notifications.sql in the isolated test database")
        self.claim(123)
        self.sale(123, received=39000, new_debt=1000, ok=False)
        self.assertEqual(self.sql(f"select count(*) from codero_commission_notices where owner_id={self.owner}"), '0')
        self.sale(123)
        self.sale(123)
        self.assertEqual(self.sql(f"select count(*) from codero_commission_notices where owner_id={self.owner}"), '1')
        claim = f"select codero_claim_commission_notice({self.owner})"
        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = list(pool.map(lambda _: self.sql(claim), range(2)))
        notice, = (json.loads(result) for result in claims if result)
        self.assertEqual((notice['member_id'], notice['amount'], notice['balance']), (10, 8000, 8000))

        self.claim(124)
        self.sale(124, 'PAY-CODERO-2')
        self.post("reversal", "REV-CODERO-2", description="Mistake", reference_id="PAY-CODERO-2")
        self.assertEqual(self.sql(claim), '')
        self.assertEqual(self.sql(f"select status from codero_commission_notices where owner_id={self.owner} and sale_id='PAY-CODERO-2'"), 'cancelled')

    def test_cancel_reservation_and_reverse_mistaken_receipt(self):
        self.claim(123)
        self.sale(123)
        request = self.payout(10, "request", key=18)
        self.post("reversal", "REV-CODERO-1", ok=False, description="Mistake", reference_id="PAY-CODERO-1")
        self.assertEqual(self.treasury(), 140000)
        self.assertEqual(self.payout(10, "cancel", request["id"])["status"], "cancelled")
        self.assertEqual(self.balance(), 8000)
        self.post("reversal", "REV-CODERO-1", description="Mistake", reference_id="PAY-CODERO-1")
        self.assertEqual(self.balance(), 0)
        self.assertEqual(self.treasury(), 100000)
        self.assertEqual(self.claim(123), "ok")
