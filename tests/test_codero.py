from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import codero_manager as codero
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


class CoderoPayoutNoticeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for name, value in {
            "_services": SimpleNamespace(owner=99, support_url="https://t.me/medbox_support?profile", channel_url=""),
            "_markup": lambda rows: rows, "_button": lambda label, action: action, "_url": lambda label, url: url,
        }.items():
            mock = patch.object(codero, name, value)
            mock.start()
            self.addCleanup(mock.stop)
        self.request = dict(id=12, amount=6400, status="pending", member_id=42)

    async def test_support_draft(self):
        from urllib.parse import parse_qs, urlsplit
        message = AsyncMock()
        await codero._show_payout(message, self.request, owner=False)
        link = urlsplit(message.reply_text.call_args.kwargs["reply_markup"][1][0])
        self.assertEqual(link.path, "/medbox_support")
        self.assertEqual(set(parse_qs(link.query)), {"text"})
        draft = parse_qs(link.query)["text"][0]
        self.assertIn("#12", draft)
        self.assertIn("6,400", draft)

    async def test_recipients_and_private_sharing(self):
        notice = dict(self.request, payout_id=12, event="requested")
        owner, fields = codero._payout_notice_fields(notice, "Totpc_bot")
        self.assertEqual((owner, fields["reply_markup"]), (99, [["owner:12"]]))
        notice["event"] = "paid"
        member, fields = codero._payout_notice_fields(notice, "Totpc_bot")
        self.assertEqual(member, 42)
        self.assertIn("٦٬٤٠٠", fields["text"])
        self.assertIn("https://t.me/Totpc_bot?start=codero_share", fields["text"])
        message = AsyncMock()
        with patch.object(codero, "_member", return_value={"code":"test_medbox.codero", "active":True}) as lookup:
            await codero.customer_start(message, SimpleNamespace(args=["codero_share"]), 53)
        lookup.assert_called_once_with(53)
        self.assertEqual(message.reply_text.await_count, 2)
        self.assertIn("test_medbox.codero", message.reply_text.call_args.args[0])

    async def test_notify_on_committed_status_only(self):
        for action, status, send in [("request:6400","pending",True), ("pay:12","processing",False),
                                     ("pay:12","paid",True), ("owner:12","paid",False)]:
            query = SimpleNamespace(message=SimpleNamespace(message_id=23), data="codero:"+action,
                                    from_user=SimpleNamespace(id=42 if action.startswith("request") else 99))
            with patch.object(codero, "_payout", return_value=dict(self.request,status=status)), patch.object(
                codero, "deliver_payout_notices", new_callable=AsyncMock
            ) as notify, patch.object(codero, "_show_payout", new_callable=AsyncMock):
                await codero._handle_callback(query, None)
                self.assertEqual(notify.await_count, int(send))
                if send:
                    notify.assert_awaited_once_with(None, 12)

    async def test_notice_timeout_and_retry(self):
        errors = SimpleNamespace(BadRequest=type("BadRequest",(Exception,),{}), Forbidden=type("Forbidden",(Exception,),{}),
                                 RetryAfter=type("RetryAfter",(Exception,),{"retry_after":3}))
        notice = dict(self.request, payout_id=12, event="paid")
        for failure, status in [(TimeoutError(), "uncertain"), (errors.RetryAfter(), "pending"),
                                (errors.Forbidden(), "failed"), (None,"sent")]:
            bot = SimpleNamespace(username="Totpc_bot", send_message=AsyncMock(side_effect=failure,return_value=SimpleNamespace(message_id=3)))
            with patch.dict("sys.modules", {"telegram.error": errors}), patch.object(
                codero, "_rpc", return_value=notice
            ), patch.object(codero, "_finish_payout_notice") as finish, patch.object(codero, "logger") as log:
                await codero.deliver_payout_notices(SimpleNamespace(bot=bot), 12)
                log.exception.assert_not_called()
                self.assertEqual(finish.call_args.args, (notice, status))
                self.assertEqual(bot.send_message.call_args.kwargs["chat_id"],42)


class CoderoBalanceLinkTests(unittest.IsolatedAsyncioTestCase):
    async def test_balance_link_only_offers_eligible_user_a_withdrawal(self):
        for amount, pending, eligible in [(0, [], False), (4999, [], False), (5000, [], True),
                                          (6400, [], True), (6400, [{"id": 7}], False), (6400, None, False)]:
            with self.subTest(amount=amount, pending=pending):
                message = AsyncMock()
                rows = Mock()
                rows.eq.return_value.in_.return_value.limit.return_value.execute.return_value.data = pending
                with patch.object(codero, "_rpc", return_value=amount) as rpc, patch.object(
                    codero, "_rows", return_value=rows
                ), patch.object(codero, "_show_payout", new_callable=AsyncMock) as payout, patch.object(
                    codero, "_button", side_effect=lambda label, action: action
                ), patch.object(codero, "_markup", side_effect=lambda buttons: buttons), patch.object(codero, "logger"):
                    await codero.customer_start(message, SimpleNamespace(args=["codero_balance"]), 42)
                rpc.assert_called_once_with("balance", p_user=42)
                rows.eq.assert_called_once_with("member_id", 42)
                self.assertEqual(payout.await_count, int(bool(pending)))
                sent = message.reply_text.call_args
                self.assertEqual(["withdraw"] in sent.kwargs["reply_markup"], eligible)
                self.assertIn("تعذر" if pending is None else f"{amount:,} د.ع", sent.args[0])


class CoderoMemberListTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_list_uses_member_balance_and_does_not_show_extra_page_row(self):
        members = [{"user_id": i, "code": f"u{i}_medbox.codero", "active": True} for i in range(9)]
        rows = Mock()
        rows.order.return_value = rows
        rows.range.return_value = rows
        rows.execute.return_value = SimpleNamespace(data=members)
        message = SimpleNamespace(reply_text=AsyncMock())
        with patch.object(codero, "_rows", return_value=rows), patch.object(
            codero, "_rpc", side_effect=lambda _, p_user: p_user * 1280,
        ) as balance, patch.object(codero, "_button", side_effect=lambda label, action: (label, action)), patch.object(
            codero, "_markup", side_effect=lambda buttons: buttons,
        ):
            await codero._show_owner_members(message, 0, open_list=True)
        rows.range.assert_called_once_with(0, 8)
        self.assertEqual(balance.call_count, 8)
        sent = message.reply_text.await_args
        self.assertIn("1,280 د.ع", sent.args[0])
        self.assertIn("u7_medbox.codero", sent.args[0])
        self.assertNotIn("u8_medbox.codero", sent.args[0])
        self.assertEqual(sent.kwargs["reply_markup"][0][0][1], "members:1")

    async def test_member_list_refuses_customer_callback(self):
        query = SimpleNamespace(message=SimpleNamespace(), from_user=SimpleNamespace(id=11), data="codero:members:0")
        with patch.object(codero, "_services", SimpleNamespace(owner=10)), patch.object(
            codero, "_show_owner_members", new_callable=AsyncMock,
        ) as show:
            await codero._handle_callback(query, SimpleNamespace())
        show.assert_not_awaited()


class CoderoWithdrawalNoticeTests(unittest.TestCase):
    def test_withdrawal_button_only_on_crossing_with_available_balance(self):
        with patch.object(codero, "_button", side_effect=lambda label, action: (label, action)), patch.object(
            codero, "_markup", side_effect=lambda rows: rows,
        ):
            for crossed, balance, expected in [(True, 5000, True), (True, 6400, True),
                                               (False, 6400, False), (True, 4999, False)]:
                fields = codero._commission_message({
                    "amount": 1280, "balance": balance, "withdrawal_threshold_reached": crossed,
                }, "https://t.me/example")
                self.assertEqual("reply_markup" in fields, expected)
                self.assertEqual("أصبح بإمكانك سحب رصيدك" in fields["text"], expected)
                if expected:
                    self.assertEqual(fields["reply_markup"][0][0][1], "withdraw")

    def test_owner_explicit_discount_quote_for_live_product_prices(self):
        from catalog_logic import find_owner_catalog_shortcut
        products = [{"name": "ChatGPT", "aliases": ["جات"], "is_active": True}]
        for command in ("جات كوديرو", "ج كوديرو", "ChatGPT Codero"):
            product_text, discount = codero.split_owner_discount_shortcut(command)
            self.assertTrue(discount)
            self.assertEqual(find_owner_catalog_shortcut(product_text, products), products[0])
        self.assertEqual(codero.split_owner_discount_shortcut("جات"), ("جات", False))
        self.assertEqual(codero.discounted_product_message([
            {"name": "شهر", "price": 8000, "is_active": True},
            {"name": "قديم", "price": 20000, "is_active": False},
        ]), "مع خصم ٢٠٪ يصير 6,400 د.ع")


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

    def test_withdrawal_crossing_is_saved_per_commission_even_if_messages_wait(self):
        if self.sql("select count(*) from information_schema.columns where table_schema='public' and table_name='codero_commission_notices' and column_name='withdrawal_threshold_reached'") != "1":
            self.skipTest("Requires updated commission notice schema")
        for customer in (123, 124, 125):
            self.claim(customer)
            self.post("sale", f"PAY-THRESHOLD-{customer}", customer_id=customer, sales=20000,
                      quoted_sales=25000, discount=5000, product="Test",
                      codero_code="ali_medbox.codero", payments=[{"wallet": "ماستر", "amount": 20000}])
        self.assertEqual(self.sql(f"select withdrawal_threshold_reached from codero_commission_notices where owner_id={self.owner} order by sale_id"), "f\nt\nf")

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

    def test_payout_notices_claim_once_and_skip_stale_requests(self):
        if self.sql("select to_regclass('public.codero_payout_notices') is not null") != 't':
            self.skipTest("Install supabase_codero_payout_notices.sql")
        self.claim(123)
        self.sale(123)
        first = self.payout(10, "request", key=15)
        self.payout(10, "cancel", first["id"])
        claim = f"select codero_claim_payout_notice({self.owner})"
        self.assertEqual(self.sql(claim), "")
        pid = self.payout(10, "request", key=16)["id"]
        self.payout(10, "request", key=16)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.sql, [claim, f"select codero_claim_payout_notice({self.owner},{pid})"]))
        notice, = [json.loads(x) for x in results if x]
        self.assertEqual((notice["event"],notice["payout_id"]), ("requested",pid))
        self.payout(self.owner, "begin", pid)
        self.assertEqual(self.sql(claim), "")
        self.payout(self.owner, "pay", pid)
        self.payout(self.owner, "pay", pid)
        paid = json.loads(self.sql(claim))
        self.assertEqual((paid["event"],paid["amount"],paid["member_id"]), ("paid",8000,10))
        self.assertEqual(self.sql(claim), "")
        self.assertEqual(self.treasury(),132000)
        self.sql(f"update codero_payout_notices set status='pending' where owner_id={self.owner} and event='paid'")
        self.post("reversal", "REV-PAYOUT", description="Returned", reference_id=f"EXP-CODERO-{pid}")
        self.assertEqual(self.sql(claim), "")
        self.assertEqual(self.balance(),8000)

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
