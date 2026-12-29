import json,os,subprocess,unittest,uuid
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock,patch

import account_delivery as ad
from financial_ledger import FinanceError


class TemplateTests(unittest.TestCase):
    def test_registration_confirms_capacity_with_original_server(self):
        data=dict(email='a@example.com',password='Password',secret='JBSWY3DPEHPK3PXP',capacity=7,code='test_code')
        old={'id':'account','capacity':3,'revision':2}
        with patch.object(ad,'rpc',side_effect=[{'id':'account','code':'test_code'},{'accounts':[old]},None,{'accounts':[{**old,'capacity':7}]}]) as rpc:
            self.assertEqual(ad.register_account(**data)['capacity'],7)
            self.assertEqual(rpc.call_args_list[2].args,('account',))
            self.assertEqual(rpc.call_args_list[2].kwargs,dict(id='account',revision=2,capacity=7))

    def test_registration_failure_is_retryable_without_false_success(self):
        data=dict(email='a@example.com',password='Password',secret='JBSWY3DPEHPK3PXP',capacity=7,code='test_code')
        old={'id':'account','capacity':3,'revision':2}
        for failure in (FinanceError('write failed'),None):
            with patch.object(ad,'rpc',side_effect=[{'id':'account'},{'accounts':[old]},failure,{'accounts':[old]}]):
                with self.assertRaises(FinanceError):ad.register_account(**data)
        with patch.object(ad,'rpc',side_effect=[{'id':'account','duplicate':True},{'accounts':[{**old,'capacity':7}]}]) as rpc:
            self.assertEqual(ad.register_account(**data)['capacity'],7)
            self.assertEqual(rpc.call_count,2)

    def test_postgres_fractional_timestamp_precision_is_supported(self):
        for fraction in ('1','12','123','1234','12345','123456'):
            value=ad.parse_time('2026-10-28T23:44:03.'+fraction+'+03:00')
            self.assertEqual(value.microsecond,int(fraction.ljust(6,'0')))
            self.assertIn('بغداد',ad.display_date('2026-10-28T23:44:03.'+fraction+'+03:00'))
    def test_compact_ids_keep_telegram_callback_under_64_bytes(self):
        value=str(uuid.uuid4());self.assertEqual(ad.expanded(ad.compact(value)),value)
        from finance_ui import configure_finance_ui
        import finance_ui
        old=finance_ui._services
        finance_ui._services=SimpleNamespace(button=lambda label,callback_data:callback_data,markup=lambda rows:rows)
        try:
            actions=['target_'+ad.compact(value),'plan_'+ad.compact(value),'fund_'+ad.funding_token('PAY-'+uuid.uuid4().hex)]
            rows=ad.markups({'id':value,'revision':999},[[('test',a)] for a in actions])
            self.assertTrue(all(len(row[0].encode())<=64 for row in rows))
        finally:finance_ui._services=old
    def test_exact_template_links_password_quote_and_html_escaping(self):
        text=ad.delivery_text('ali+tag@example.com','P<a&ss')
        self.assertIn('<blockquote>P&lt;a&amp;ss</blockquote>',text)
        self.assertIn('href="https://t.me/+IcHCjNi8_ilkZjdi">طريقة التسجيل',text)
        self.assertIn('href="https://t.me/+M8XsrznhCNJkNTA6">لو سمحت انضم للقناة',text)
        self.assertNotIn('secret',text)

    def test_totp_is_base32_not_six_digit_code(self):
        valid=dict(email='a@example.com',password='Password',secret='JBSWY3DPEHPK3PXP',capacity=3,code='test_code')
        self.assertEqual(ad.validate_account(valid)['capacity'],3)
        for change in ({'secret':'123456'},{'secret':'NOT!SECRET'},{'capacity':0},{'email':'bad'},{'code':'x'}):
            with self.assertRaises(FinanceError):ad.validate_account({**valid,**change})

    def test_rpc_errors_do_not_echo_credentials(self):
        old=ad._services;client=Mock();client.rpc.return_value.execute.side_effect=RuntimeError('secret_value password')
        ad._services=SimpleNamespace(client=client,owner_id=1)
        try:
            with self.assertRaises(FinanceError) as caught:ad.rpc('register',password='secret_value')
            self.assertNotIn('secret_value',str(caught.exception))
        finally:ad._services=old


class DeliveryAccountsMenuTests(unittest.IsolatedAsyncioTestCase):
    async def test_accounts_menu_and_add_prompt_do_not_load_the_account_list(self):
        message = SimpleNamespace(reply_text=AsyncMock())
        context = SimpleNamespace(user_data={"delivery_admin_preview": {"token": "old"}})
        query = SimpleNamespace(from_user=SimpleNamespace(id=7), data="deliveryadmin:add",
                                answer=AsyncMock(), message=message)
        with patch.object(ad, "_services", SimpleNamespace(owner_id=7)), \
                patch.object(ad, "keyboard", side_effect=lambda rows: rows), \
                patch.object(ad, "rpc") as rpc, patch("finance_ui.suspend_finance_inputs"):
            await ad.show_admin(message, context)
            self.assertEqual(message.reply_text.await_args.kwargs["reply_markup"], [
                [("عرض الحسابات الموجودة", "deliveryadmin:search")],
                [("➕ إضافة حساب", "deliveryadmin:add")],
            ])
            await ad.handle_admin_callback(SimpleNamespace(callback_query=query), context)
        rpc.assert_not_called()
        self.assertEqual(context.user_data["delivery_admin_input"], "add")
        self.assertNotIn("delivery_admin_preview", context.user_data)
        self.assertIn("أرسل خمسة أسطر", message.reply_text.await_args.args[0])

    async def test_existing_accounts_list_opens_the_selected_account(self):
        account = {"id": str(uuid.uuid4()), "email": "test@example.com", "code": "test",
                   "capacity": 4, "enabled": True, "occupancy": {"seats": 1, "held": 0, "unreviewed": 0}}
        message = SimpleNamespace(reply_text=AsyncMock())
        context = SimpleNamespace(user_data={})
        query = SimpleNamespace(from_user=SimpleNamespace(id=7), data="deliveryadmin:search",
                                answer=AsyncMock(), message=message)
        with patch.object(ad, "_services", SimpleNamespace(owner_id=7)), \
                patch.object(ad, "keyboard", side_effect=lambda rows: rows), \
                patch.object(ad, "rpc", return_value={"accounts": [account]}) as rpc:
            await ad.handle_admin_callback(SimpleNamespace(callback_query=query), context)
            rpc.assert_not_called()
            self.assertIn("أرسل إيميل", message.reply_text.await_args.args[0])
            _, query.data = message.reply_text.await_args.kwargs["reply_markup"][0][0]
            await ad.handle_admin_callback(SimpleNamespace(callback_query=query), context)
            self.assertNotIn("delivery_admin_input", context.user_data)
            _, query.data = message.reply_text.await_args.kwargs["reply_markup"][0][0]
            await ad.handle_admin_callback(SimpleNamespace(callback_query=query), context)
        self.assertIn("test@example.com", message.reply_text.await_args.args[0])
        self.assertTrue(any(label == "تعديل السعة"
                            for row in message.reply_text.await_args.kwargs["reply_markup"] for label, _ in row))

    async def test_email_search_opens_matching_account_only_and_allows_retry(self):
        account = {"id": str(uuid.uuid4()), "email": "test+alias@example.com", "code": "test",
                   "capacity": 4, "enabled": True, "occupancy": {"seats": 1, "held": 0, "unreviewed": 0}}
        message = SimpleNamespace(text="test@example.com", reply_text=AsyncMock())
        update = SimpleNamespace(effective_user=SimpleNamespace(id=7), message=message)
        context = SimpleNamespace(user_data={"delivery_admin_input": "search"})
        with patch.object(ad, "_services", SimpleNamespace(owner_id=7)), \
                patch.object(ad, "keyboard", side_effect=lambda rows: rows), \
                patch.object(ad, "rpc", return_value={"accounts": [account]}) as rpc:
            self.assertTrue(await ad.handle_admin_input(update, context))
            self.assertIn("ما لكيت", message.reply_text.await_args.args[0])
            self.assertEqual(context.user_data["delivery_admin_input"], "search")
            message.text = " TEST+ALIAS@EXAMPLE.COM "
            self.assertTrue(await ad.handle_admin_input(update, context))
        self.assertEqual([call.args for call in rpc.call_args_list], [("list",), ("list",)])
        self.assertIn(account["email"], message.reply_text.await_args.args[0])
        self.assertIn(("تعديل السعة", f"deliveryadmin:capacity:{ad.compact(account['id'])}"),
                      message.reply_text.await_args.kwargs["reply_markup"][1])
        self.assertNotIn("delivery_admin_input", context.user_data)


class DeliveryFundingTests(unittest.IsolatedAsyncioTestCase):
    async def test_discounted_and_manually_accepted_payments(self):
        request_id = str(uuid.uuid4())
        plan_id = str(uuid.uuid4())
        option = dict(plan_id=plan_id, product_id='gpt', plan_name='Month', allocated=8000)
        payment = dict(id='PAY-1', available=6400, sales=6400, payload={})
        state = dict(funding_id=payment['id'], step='plan', mode='new')
        request = dict(id=request_id, revision=1, state=state)
        data = dict(request=request, funding=[payment])
        query = SimpleNamespace(from_user=SimpleNamespace(id=7), answer=AsyncMock(), message=AsyncMock())
        context = SimpleNamespace(user_data={})

        def save(action, **fields):
            if action == 'edit':
                request.update(state=fields['state'], revision=request['revision']+1)
            return data

        with patch.object(ad, '_services', SimpleNamespace(owner_id=7)), patch.object(ad, 'rpc', side_effect=save), patch.object(ad, 'catalog_options', return_value=[option]), patch.object(ad, 'show_card', new_callable=AsyncMock):
            async def click(action):
                query.data = f"dl:{ad.compact(request_id)}:{request['revision']}:{action}"
                await ad.handle_delivery_callback(SimpleNamespace(callback_query=query), context)

            plan_action = 'plan_'+ad.compact(plan_id)
            await click(plan_action)
            self.assertEqual(request['state']['step'], 'accept_amount')
            payment['available'] = 6000
            await click('accept_amount')
            self.assertEqual(request['state']['step'], 'accept_amount')
            payment['available'] = 6400
            await click('accept_amount')
            self.assertEqual(request['state']['step'], 'summary')
            self.assertEqual(request['state']['allocated'], 6400)
            self.assertEqual(request['state']['funding_id'], 'PAY-1')

            request['state'] = state
            payment['payload'] = dict(codero_code='demo_medbox.codero', product_id='gpt', plan_id=plan_id)
            await click(plan_action)
            self.assertEqual(request['state']['step'], 'summary')
            self.assertEqual(request['state']['allocated'], 6400)
            self.assertEqual(ad.payment_plan_options([{**option, 'plan_id':'other'}], payment), [])

@unittest.skipUnless(os.environ.get('ACCOUNT_DELIVERY_TEST_DSN'),'Local delivery database required')
class DeliverySQLTests(unittest.TestCase):
    def sql(self,sql,ok=True):
        r=subprocess.run(['/opt/homebrew/bin/psql',os.environ['ACCOUNT_DELIVERY_TEST_DSN'],'-XAt','-v','ON_ERROR_STOP=1','-c',sql],capture_output=True,text=True)
        if ok and r.returncode:self.fail(r.stderr)
        if not ok:self.assertNotEqual(r.returncode,0)
        return r.stdout.strip()
    def quoted(self,value):return "'"+json.dumps(value).replace("'","''")+"'::jsonb"
    def call(self,action,ok=True,**p):
        out=self.sql(f"select delivery_manage({self.owner},'{action}',{self.quoted(p)})",ok)
        return json.loads(out) if ok else out
    def setUp(self):
        self.owner=uuid.uuid4().int%10**12;self.customer=self.owner+100
        self.sql(f"select finance_setup({self.owner},'begin');select finance_setup({self.owner},'stage','{{\"accounts\":[],\"debts\":[],\"operations\":[]}}');select finance_setup({self.owner},'activate')")
        self.product=str(uuid.uuid4());self.plan=str(uuid.uuid4())
        self.sql(f"insert into catalog_products(id,name) values('{self.product}','ChatGPT');insert into catalog_plans(id,product_id,name,price,duration) values('{self.plan}','{self.product}','Month',8000,'30 days')")
        self.code='dl_'+uuid.uuid4().hex[:12]
        self.account=self.call('register',email=self.code+'@example.com',password='Password',secret='JBSWY3DPEHPK3PXP',capacity=3,code=self.code)['id']
    def sale(self,amount=8000,customer=None):
        oid='PAY-'+uuid.uuid4().hex
        p=dict(id=oid,kind='sale',occurred_at='2026-10-28T00:00:00Z',customer_id=customer or self.customer,product='ChatGPT',product_id=self.product,sales=amount,payments=[{'wallet':'master','amount':amount}])
        self.sql(f"select finance_post({self.owner},{self.quoted(p)})");return oid
    def start(self,customer=None,code=None,message_id=None):
        return self.call('start',id=str(uuid.uuid4()),customer_id=customer or self.customer,customer_name='Customer',code=code or self.code,business_id='test',message_id=message_id or uuid.uuid4().int%10**10)
    def select(self,data,**state):
        return self.call('edit',id=data['request']['id'],revision=data['request']['revision'],state=state)
    def prepare(self,mode='new',target=None,customer=None,funding=None,code=None,seats=1,days=30):
        d=self.start(customer=customer,code=code)
        state=dict(mode=mode,days=days,seats=seats,product='ChatGPT',product_id=self.product,plan_id=self.plan,plan_name='Month',allocated=8000)
        if mode in ('new','renew'):state['funding_id']=funding or self.sale(customer=customer)
        if target:state.update(target=target['id'],target_revision=target['revision'])
        return self.select(d,**state)
    def finish(self,d):
        rid=d['request']['id'];self.call('reserve',id=rid);self.call('claim',id=rid);self.call('sent',id=rid,message_id=123)
        return self.call('finish',id=rid)
    def test_register_retry_and_secret_not_in_normal_cards(self):
        data=self.call('list');self.assertNotIn('Password',json.dumps(data));self.assertNotIn('JBSWY',json.dumps(data))
        saved=self.call('register',email=self.code+'@example.com',password='Password',secret='JBSWY3DPEHPK3PXP',capacity=3,code=self.code)
        self.assertTrue(saved['duplicate']);self.assertEqual(saved['id'],self.account)
    def test_duplicate_command_uses_same_persisted_request(self):
        a=self.start(message_id=99);b=self.start(message_id=99)
        self.assertEqual(a['request']['id'],b['request']['id'])
    def test_register_existing_native_applies_seven_seats(self):
        code='native_'+uuid.uuid4().hex[:12]
        self.sql(f"insert into chatgpt_shared_accounts(email,password,totp_secret,capacity) values('{code}@example.com','Password','JBSWY3DPEHPK3PXP',3)")
        saved=self.call('register',email=code+'@example.com',password='Password',secret='JBSWY3DPEHPK3PXP',capacity=7,code=code)
        self.assertEqual(saved['capacity'],7)
        self.assertEqual(next(a for a in self.call('list')['accounts'] if a['id']==saved['id'])['capacity'],7)

    def test_reregister_updates_capacity_without_duplicate_or_overbooking(self):
        data=dict(email=self.code+'@example.com',password='Password',secret='JBSWY3DPEHPK3PXP',capacity=7,code=self.code)
        self.assertEqual(self.call('register',**data)['capacity'],7)
        count=self.sql(f"select count(*) from delivery_accounts where owner_id={self.owner}")
        self.assertTrue(self.call('register',**data)['duplicate'])
        self.assertEqual(self.sql(f"select count(*) from delivery_accounts where owner_id={self.owner}"),count)
        pending=self.prepare(seats=4);self.call('reserve',id=pending['request']['id'])
        self.call('register',**{**data,'capacity':3},ok=False)
        self.call('register',**{**data,'capacity':0},ok=False)
        self.assertEqual(self.call('list')['accounts'][0]['capacity'],7)
        other=self.owner;self.owner+=1
        try:self.call('register',**data,ok=False)
        finally:self.owner=other
    def test_new_delivery_has_one_contract_and_idempotent_finish(self):
        d=self.prepare();r=self.finish(d);again=self.call('finish',id=d['request']['id'])
        self.assertTrue(again['duplicate']);self.assertEqual(len(r['contracts']),1)
        self.assertEqual(r['occupancy']['people'],1);self.assertEqual(r['occupancy']['seats'],1)
        self.assertEqual(self.sql(f"select count(*) from delivery_periods where owner_id={self.owner}"),'1')
    def test_same_customer_two_subscriptions_count_one_person_two_seats(self):
        self.finish(self.prepare());r=self.finish(self.prepare())
        self.assertEqual(len(r['contracts']),2);self.assertEqual((r['occupancy']['people'],r['occupancy']['seats']),(1,2))
    def test_capacity_reservations_serialize_concurrent_owners_actions(self):
        requests=[self.prepare(customer=self.customer+i,seats=2) for i in range(2)]
        def reserve(d):
            result=subprocess.run(['/opt/homebrew/bin/psql',os.environ['ACCOUNT_DELIVERY_TEST_DSN'],'-XAt','-v','ON_ERROR_STOP=1','-c',f"select delivery_manage({self.owner},'reserve',{self.quoted({'id':d['request']['id']})})"],capture_output=True,text=True)
            return result.returncode==0
        with ThreadPoolExecutor(2) as pool:results=list(pool.map(reserve,requests))
        self.assertEqual(sum(results),1)
    def test_repeated_claim_cannot_send_twice(self):
        d=self.prepare();rid=d['request']['id'];self.call('reserve',id=rid);self.call('claim',id=rid)
        self.call('claim',id=rid,ok=False)
        self.call('cancel',id=rid,ok=False)
        self.assertEqual(self.call('get',id=rid)['request']['status'],'sending')
    def test_reserved_seat_released_on_cancel_and_no_contract_created(self):
        d=self.prepare(seats=3);rid=d['request']['id'];self.call('reserve',id=rid)
        self.call('cancel',id=rid)
        result=self.call('reserve',id=self.prepare(customer=self.customer+1,seats=3)['request']['id'])
        self.assertEqual(result['request']['status'],'reserved')
    def test_smaller_approved_payment_funds_delivery_without_creating_debt(self):
        funding = self.sale(amount=6400)
        data = self.prepare(funding=funding)
        data = self.select(data, **{**data['request']['state'], 'allocated': 6400})
        finished = self.finish(data)
        self.assertEqual(finished['request']['status'], 'complete')
        self.assertEqual(self.sql(f"select allocated from delivery_periods where owner_id={self.owner} and funding_id='{funding}'"), '6400')
        self.assertEqual(self.sql(f"select count(*) from finance_debts where owner_id={self.owner}"), '0')
        self.assertEqual(self.sql(f"select count(*) from finance_operations where owner_id={self.owner} and kind<>'opening'"), '1')

    def test_payment_allocation_cannot_be_reused(self):
        funding=self.sale();self.finish(self.prepare(funding=funding))
        d=self.prepare(funding=funding);self.call('reserve',id=d['request']['id'],ok=False)
    def test_split_payment_supports_two_explicit_subscriptions(self):
        funding=self.sale(16000);self.finish(self.prepare(funding=funding));r=self.finish(self.prepare(funding=funding))
        self.assertEqual(len(r['contracts']),2)
        self.call('reserve',id=self.prepare(funding=funding)['request']['id'],ok=False)
    def test_renewal_extends_selected_contract_without_extra_seat(self):
        first=self.finish(self.prepare());c=first['contracts'][0]
        r=self.finish(self.prepare(mode='renew',target=c))
        self.assertEqual(len(r['contracts']),1);self.assertEqual(r['occupancy']['seats'],1)
        self.assertGreater(r['contracts'][0]['ends_at'],c['ends_at'])
    def test_compensation_changes_exact_contract_not_siblings(self):
        self.finish(self.prepare());r=self.finish(self.prepare());target=r['contracts'][0];sibling=r['contracts'][1]
        result=self.finish(self.prepare(mode='comp',target=target,days=7))
        unchanged=next(c for c in result['contracts'] if c['id']==sibling['id'])
        self.assertEqual(unchanged['ends_at'],sibling['ends_at'])
    def test_debt_is_created_only_on_finish_without_cash(self):
        d=self.prepare(funding='debt');self.call('reserve',id=d['request']['id'])
        self.assertEqual(self.sql(f'select count(*) from finance_debts where owner_id={self.owner}'),'0')
        self.call('claim',id=d['request']['id']);self.call('sent',id=d['request']['id']);self.call('finish',id=d['request']['id'])
        self.assertEqual(self.sql(f'select sum(remaining) from finance_debts where owner_id={self.owner}'),'8000')
        self.assertEqual(self.sql(f'select count(*) from finance_entries where owner_id={self.owner}'),'0')
    def test_owner_cannot_read_or_modify_other_owner_request(self):
        d=self.start();old=self.owner;self.owner+=1
        self.call('get',id=d['request']['id'],ok=False);self.owner=old
    def test_changed_credentials_block_sending_and_secrets_require_claim(self):
        d=self.prepare();rid=d['request']['id'];self.call('reserve',id=rid)
        self.assertEqual(self.sql(f"select delivery_credentials({self.owner},'{rid}')"),'')
        self.sql(f"update chatgpt_shared_accounts set password='OtherPassword' where id=(select native_id from delivery_accounts where id='{self.account}')")
        self.call('claim',id=rid,ok=False)
    def test_uncertain_owner_confirmation_finishes_without_reclaim(self):
        d=self.prepare();rid=d['request']['id'];self.call('reserve',id=rid);self.call('claim',id=rid)
        self.call('resolve_sent',id=rid);r=self.call('finish',id=rid)
        self.assertEqual(r['request']['status'],'complete')
    def test_undo_changes_subscription_not_money_and_is_not_repeatable(self):
        d=self.prepare();r=self.finish(d)
        before=self.sql(f'select finance_read({self.owner})')
        result=self.call('undo',id=d['request']['id'])
        self.assertTrue(result['request']['result']['undone']);self.assertEqual(result['occupancy']['unreviewed'],1)
        self.call('release_access',id=self.account,customer_id=self.customer)
        self.assertEqual(self.call('get',id=d['request']['id'])['occupancy']['seats'],0)
        self.assertEqual(self.sql(f'select finance_read({self.owner})'),before)
        self.call('undo',id=d['request']['id'],ok=False)
    def test_code_permission_exact_account_expiry_and_disabled(self):
        r=self.finish(self.prepare());legacy=self.sql(f"select legacy_id from delivery_accounts where id='{self.account}'")
        p=json.loads(self.sql(f"select delivery_code_permission({self.customer},'{legacy}')"));self.assertTrue(p['allowed'])
        self.sql(f"update delivery_contracts set ends_at=now()-interval '1 day',starts_at=now()-interval '30 days' where owner_id={self.owner}")
        p=json.loads(self.sql(f"select delivery_code_permission({self.customer},'{legacy}')"));self.assertFalse(p['allowed'])

    def test_replace_one_contract_preserves_other_old_account_entitlement(self):
        first=self.finish(self.prepare());both=self.finish(self.prepare());target=both['contracts'][0]
        code2='dl_'+uuid.uuid4().hex[:12]
        second=self.call('register',email=code2+'@example.com',password='Password',secret='JBSWY3DPEHPK3PXP',capacity=3,code=code2)
        result=self.finish(self.prepare(mode='replace',target=target,code=code2))
        old_legacy=self.sql(f"select legacy_id from delivery_accounts where id='{self.account}'")
        permission=json.loads(self.sql(f"select delivery_code_permission({self.customer},'{old_legacy}')"))
        self.assertTrue(permission['allowed']);self.assertEqual(len(result['contracts']),2)
        self.assertEqual(next(c for c in result['contracts'] if c['id']==target['id'])['ends_at'],target['ends_at'])

    def test_guard_blocks_financial_reversal_until_delivery_is_reversed(self):
        funding=self.sale();d=self.prepare(funding=funding);self.finish(d)
        reverse={'id':'REV-'+uuid.uuid4().hex,'kind':'reversal','reference_id':funding,'occurred_at':'2026-10-28T00:00:00Z'}
        self.sql(f'select finance_post({self.owner},{self.quoted(reverse)})',False)
        self.call('undo',id=d['request']['id'])
        self.sql(f'select finance_post({self.owner},{self.quoted(reverse)})')

    def test_payer_is_distinct_from_beneficiary(self):
        payer=self.customer+9;funding=self.sale(customer=payer)
        data=self.start();data=self.select(data,mode='new',payer_id=payer,funding_id=funding,days=30,seats=1,allocated=8000,product='ChatGPT',product_id=self.product,plan_id=self.plan)
        result=self.finish(data);c=result['contracts'][0]
        self.assertEqual((c['customer_id'],c['payer_id']),(self.customer,payer))

    def test_reviewed_legacy_reminder_preserves_duration_and_does_not_post_money(self):
        legacy=self.sql(f"select legacy_id from delivery_accounts where id='{self.account}'")
        self.sql(f"insert into totp_links(chat_id,account_id) values({self.customer},{legacy});insert into delivery_legacy_holds(account_id,customer_id) values('{self.account}',{self.customer})")
        rem=self.sql(f"insert into subscription_reminders(customer_chat_id,customer_name,subscription_type,product_name,started_at,expires_at,status) values({self.customer},'Old','shared','ChatGPT',now()-interval '23 days',now()+interval '7 days','active') returning id")
        before=self.sql(f'select finance_read({self.owner})');d=self.start()
        self.assertEqual(d['occupancy']['unreviewed'],1)
        r=self.call('import_reminder',id=d['request']['id'],reminder_id=int(rem.splitlines()[0]))
        self.assertEqual(r['occupancy']['seats'],1);self.assertEqual(r['occupancy']['unreviewed'],0)
        self.assertEqual(self.sql(f'select finance_read({self.owner})'),before)

    def legacy_replacement(self):
        """An old TOTP-only account needs no delivery registration."""
        old=self.sql(f"insert into totp_accounts(label,secret,link_code) values('old@example.com','JBSWY3DPEHPK3PXP','old_{self.code}') returning id").splitlines()[0]
        self.sql(f"insert into totp_links(chat_id,account_id) values({self.customer},{old});insert into customer_totp_account_links(customer_chat_id,account_id,is_primary) values({self.customer},'{old}',true)")
        funding=self.sale()
        reminder=self.sql(f"insert into subscription_reminders(customer_chat_id,customer_name,product_name,started_at,expires_at,status,financial_operation_id,scheduled_message_id,scheduled_message_status) values({self.customer},'Old','ChatGPT',now()-interval '23 days',now()+interval '7 days','active','{funding}',456,'scheduled') returning id").splitlines()[0]
        d=self.start();oldrem=next(x for x in d['legacy_reminders'] if str(x['id'])==reminder)
        self.assertIn(old,[x['id'] for x in d['legacy_accounts']])
        d=self.select(d,mode='replace',legacy_reminder_id=int(reminder),legacy_account_id=old,legacy_ends_at=oldrem['ends_at'],seats=1,step='summary')
        return d,old,reminder,funding

    def test_direct_legacy_replacement_preserves_payment_dates_and_idempotency(self):
        d,old,reminder,funding=self.legacy_replacement()
        financial=self.sql(f'select finance_read({self.owner})')
        rem_before=self.sql(f'select to_jsonb(r) from subscription_reminders r where id={reminder}')
        result=self.finish(d)
        self.assertEqual(self.sql(f'select finance_read({self.owner})'),financial)
        self.assertEqual(result['request']['result']['ends_at'],json.loads(rem_before)['expires_at'])
        self.assertEqual(result['request']['result']['funding_id'],funding)
        self.assertEqual(self.sql(f'select count(*) from delivery_accounts where owner_id={self.owner}'),'1')
        self.assertEqual(self.sql(f'select to_jsonb(r) from subscription_reminders r where id={reminder}'),rem_before)
        self.assertTrue(self.call('finish',id=d['request']['id'])['duplicate'])
        self.assertEqual(self.sql(f"select status from customer_totp_account_links where customer_chat_id={self.customer} and account_id='{old}'"),'cancelled')
        undo=self.call('undo',id=d['request']['id'])
        self.assertTrue(undo['request']['result']['undone'])
        self.assertEqual(self.sql(f'select account_id from totp_links where chat_id={self.customer}'),old)
        self.assertEqual(self.sql(f'select finance_read({self.owner})'),financial)
        self.assertEqual(self.sql(f'select to_jsonb(r) from subscription_reminders r where id={reminder}'),rem_before)

    def test_legacy_replacement_capacity_cancel_and_competing_reservation(self):
        d,old,reminder,funding=self.legacy_replacement()
        occupied=self.prepare(customer=self.customer+1,seats=3);self.call('reserve',id=occupied['request']['id'])
        self.call('reserve',id=d['request']['id'],ok=False)
        self.assertEqual(self.sql(f'select account_id from totp_links where chat_id={self.customer}'),old)
        self.call('cancel',id=occupied['request']['id'])
        self.call('reserve',id=d['request']['id'])
        other=self.select(self.start(),**d['request']['state'])
        self.call('reserve',id=other['request']['id'],ok=False)
        self.call('cancel',id=d['request']['id'])
        self.assertEqual(self.sql(f'select count(*) from delivery_contracts where owner_id={self.owner}'),'0')

    def test_legacy_replacement_rejects_changed_dates_and_wrong_customer(self):
        d,old,reminder,funding=self.legacy_replacement()
        self.call('reserve',id=d['request']['id'])
        self.sql(f"update subscription_reminders set expires_at=expires_at+interval '1 day' where id={reminder}")
        self.call('claim',id=d['request']['id'],ok=False)
        self.call('cancel',id=d['request']['id'])
        other=self.select(self.start(customer=self.customer+1),**d['request']['state'])
        self.call('reserve',id=other['request']['id'],ok=False)

    def test_legacy_replacement_funding_is_not_spent_again(self):
        d,old,reminder,funding=self.legacy_replacement();self.finish(d)
        self.call('reserve',id=self.prepare(funding=funding)['request']['id'],ok=False)

    def test_legacy_replacement_owner_button_uses_old_reminder_directly(self):
        import asyncio
        async def exercise():
            selected,old,reminder,funding=self.legacy_replacement()
            data=self.start();request=data['request'];saved_services=ad._services
            ad._services=SimpleNamespace(owner_id=self.owner)
            query=SimpleNamespace(from_user=SimpleNamespace(id=self.owner),answer=AsyncMock(),
                data=f"dl:{ad.compact(request['id'])}:{request['revision']}:replaceold_{reminder}",
                message=SimpleNamespace(reply_text=AsyncMock()))
            try:
                with patch.object(ad,'rpc',side_effect=lambda action,**p:self.call(action,**p)),patch.object(ad,'show_card',new_callable=AsyncMock):
                    await ad.handle_delivery_callback(SimpleNamespace(callback_query=query),SimpleNamespace(user_data={}))
                state=self.call('get',id=request['id'])['request']['state']
                self.assertEqual(state['step'],'summary')
                self.assertEqual(state['mode'],'replace')
                self.assertEqual(state['legacy_reminder_id'],int(reminder))
                self.assertEqual(state['legacy_account_id'],old)
            finally:ad._services=saved_services
        asyncio.run(exercise())

    def test_legacy_replacement_keeps_other_subscriptions(self):
        d,old,reminder,funding=self.legacy_replacement()
        sibling=self.sql(f"insert into subscription_reminders(customer_chat_id,customer_name,product_name,started_at,expires_at,status) values({self.customer},'Other','ChatGPT',now(),now()+interval '9 days','active') returning id").splitlines()[0]
        before=self.sql(f'select to_jsonb(r) from subscription_reminders r where id={sibling}')
        self.finish(d)
        self.assertEqual(self.sql(f'select to_jsonb(r) from subscription_reminders r where id={sibling}'),before)
        self.assertEqual(self.sql(f"select status from customer_totp_account_links where customer_chat_id={self.customer} and account_id='{old}'"),'active')

    def test_failed_reservation_has_no_debt_or_subscription_side_effect(self):
        occupied=self.prepare(customer=self.customer+1,seats=3);self.call('reserve',id=occupied['request']['id'])
        d=self.prepare(funding='debt');self.call('reserve',id=d['request']['id'],ok=False)
        self.assertEqual(self.sql(f'select count(*) from finance_debts where owner_id={self.owner}'),'0')
        self.assertEqual(self.sql(f'select count(*) from delivery_contracts where owner_id={self.owner}'),'0')

    def test_funding_claim_is_shared_by_followup_projection_and_legacy_link(self):
        funding=self.sale();d=self.prepare(funding=funding);self.call('reserve',id=d['request']['id'])
        self.assertEqual(self.sql(f"select delivery_funding_managed({self.owner},'{funding}')"),'t')

    def test_credentials_update_is_atomic_preserves_contracts_and_blocks_stale_send(self):
        result=self.finish(self.prepare());before=deepcopy(result['contracts'])
        reserved=self.prepare();self.call('reserve',id=reserved['request']['id'])
        account=self.call('list')['accounts'][0]
        self.call('credentials',id=self.account,revision=account['revision'],password='NewPassword',secret='KRSXG5DSNFXGOIDB')
        self.call('claim',id=reserved['request']['id'],ok=False)
        self.assertEqual(self.call('get',id=reserved['request']['id'])['contracts'],before)
        legacy=self.sql(f"select secret from totp_accounts where id::text=(select legacy_id from delivery_accounts where id='{self.account}')")
        self.assertEqual(legacy,'KRSXG5DSNFXGOIDB')
        self.assertNotIn('NewPassword',self.sql(f'select details from delivery_events where owner_id={self.owner}'))

    def test_undo_renewal_restores_original_end_and_keeps_original_subscription(self):
        first=self.finish(self.prepare());c=first['contracts'][0]
        renewal=self.prepare(mode='renew',target=c);self.finish(renewal)
        r=self.call('undo',id=renewal['request']['id'])
        self.assertEqual(r['contracts'][0]['ends_at'],c['ends_at']);self.assertEqual(r['occupancy']['seats'],1)

    def test_old_unmanaged_customer_keeps_legacy_permission_until_review(self):
        legacy=self.sql(f"select legacy_id from delivery_accounts where id='{self.account}'")
        self.sql(f"insert into totp_links(chat_id,account_id) values({self.customer},{legacy})")
        r=json.loads(self.sql(f"select delivery_code_permission({self.customer},'{legacy}')"))
        self.assertFalse(r['managed'])

    def test_capacity_change_cannot_evict_seated_or_reserved_customers(self):
        self.finish(self.prepare(seats=2));a=self.call('list')['accounts'][0]
        self.call('account',id=self.account,revision=a['revision'],capacity=1,ok=False)
        self.assertEqual(self.call('list')['accounts'][0]['capacity'],3)

    def test_send_and_duplicate_callback_through_real_sql_and_mock_telegram(self):
        import asyncio,finance_ui
        async def exercise():
            old_ad=ad._services;old_ui=finance_ui._services
            def invoke(action,**p):return self.call(action,**p)
            def credentials(name,p):
                return SimpleNamespace(execute=lambda:SimpleNamespace(data=json.loads(self.sql(f"select delivery_credentials({self.owner},'{p['p_id']}')"))))
            client=Mock();client.rpc.side_effect=credentials;client.table.return_value.select.return_value.eq.return_value.eq.return_value.execute.return_value.data=[]
            ad._services=ad.DeliveryServices(client,self.owner,Mock(),Mock(),Mock(),Mock(),AsyncMock(return_value=True),AsyncMock(),Mock())
            finance_ui._services=SimpleNamespace(button=lambda label,callback_data:SimpleNamespace(text=label,callback_data=callback_data),markup=lambda rows:SimpleNamespace(inline_keyboard=rows))
            context=SimpleNamespace(user_data={},bot=SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=9))))
            msg=SimpleNamespace(reply_text=AsyncMock())
            try:
                d=self.prepare();reserved=self.call('reserve',id=d['request']['id'])
                with patch('account_delivery.rpc',side_effect=invoke):
                    await ad.show_card(msg,context,reserved)
                    q=SimpleNamespace(from_user=SimpleNamespace(id=self.owner),data=f"dl:{ad.compact(d['request']['id'])}:{reserved['request']['revision']}:send",message=msg,answer=AsyncMock())
                    await ad.handle_delivery_callback(SimpleNamespace(callback_query=q),context)
                    await ad.handle_delivery_callback(SimpleNamespace(callback_query=q),context)
                self.assertEqual(context.bot.send_message.call_count,1)
                self.assertIn('طريقة التسجيل',context.bot.send_message.call_args.kwargs['text'])
                self.assertEqual(self.call('get',id=d['request']['id'])['request']['status'],'complete')
            finally:ad._services=old_ad;finance_ui._services=old_ui
        asyncio.run(exercise())

    def test_anon_cannot_access_rpc_or_credentials(self):
        for function in ('delivery_manage(bigint,text,jsonb)','delivery_credentials(bigint,uuid)','delivery_code_permission(bigint,text)'):
            self.assertEqual(self.sql(f"select has_function_privilege('anon','{function}','execute')"),'f')

    def test_legacy_adoption_consumes_already_activated_sale_without_new_money(self):
        funding=self.sale();legacy=self.sql(f"select legacy_id from delivery_accounts where id='{self.account}'")
        self.sql(f"insert into totp_links(chat_id,account_id) values({self.customer},{legacy})")
        rem=self.sql(f"insert into subscription_reminders(customer_chat_id,customer_name,subscription_type,product_name,started_at,expires_at,status,financial_operation_id) values({self.customer},'Old','shared','ChatGPT',now()-interval '23 days',now()+interval '7 days','active','{funding}') returning id").splitlines()[0]
        d=self.start();self.call('import_reminder',id=d['request']['id'],reminder_id=int(rem))
        d=self.prepare(funding=funding);self.call('reserve',id=d['request']['id'],ok=False)

    def test_expired_hold_can_be_reviewed_again_without_duplicate_money(self):
        d=self.prepare();rid=d['request']['id'];self.call('reserve',id=rid)
        self.sql(f"update delivery_requests set hold_until=now()-interval '1 minute' where id='{rid}'")
        self.call('claim',id=rid,ok=False);result=self.call('reserve',id=rid)
        self.assertEqual(result['request']['status'],'reserved')
        self.assertEqual(self.sql(f'select count(*) from delivery_periods where owner_id={self.owner}'),'0')

    def test_old_assignment_path_cannot_overbook_registered_account(self):
        native=self.sql(f"select native_id from delivery_accounts where id='{self.account}'")
        self.sql(f"insert into chatgpt_account_assignments(account_id,customer_chat_id,status) values('{native}',{self.customer},'active')",False)

    def test_delivery_resource_returns_capacity_and_current_holds(self):
        r=self.prepare(seats=2);self.call('reserve',id=r['request']['id'])
        legacy=self.sql(f"select legacy_id from delivery_accounts where id='{self.account}'")
        data=json.loads(self.sql(f"select delivery_account_customers('{legacy}')"))
        self.assertEqual(data['resource']['occupancy']['held'],2)
        self.assertEqual(data['resource']['capacity'],3)


class DeliveryUITests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.old=ad._services
        ad._services=SimpleNamespace(owner_id=99,client=Mock())
        self.context=SimpleNamespace(user_data={},bot=SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=7)),delete_business_messages=AsyncMock()))
        self.message=SimpleNamespace(reply_text=AsyncMock())
    def tearDown(self):ad._services=self.old
    async def test_delete_command_precedes_lookup_and_duplicate_command_is_persisted(self):
        order=[];self.context.bot.delete_business_messages.side_effect=lambda **kw:order.append('delete')
        bm=SimpleNamespace(business_connection_id='b',message_id=1,chat=SimpleNamespace(full_name='User',first_name='User'))
        def lookup(*args,**kw):order.append('read');return {'managed':False}
        with patch('account_delivery.rpc',side_effect=lookup):self.assertFalse(await ad.start_link(self.context,bm,1,'/link code'))
        self.assertEqual(order,['delete','read'])
    async def test_send_timeout_does_not_finish_or_resend(self):
        r={'id':str(uuid.uuid4()),'state':{'mode':'new'},'customer_id':1,'business_id':'b'};data={'request':r}
        calls=[]
        def call(action,**kw):calls.append(action);return data
        ad._services.client.rpc.return_value.execute.return_value.data={'email':'a@example.com','password':'Password'}
        self.context.bot.send_message.side_effect=TimeoutError()
        with patch('account_delivery.rpc',side_effect=call),patch('account_delivery.show_card',new=AsyncMock()):await ad.send_delivery(self.context,self.message,data)
        self.assertEqual(calls,['claim','get']);self.assertEqual(self.context.bot.send_message.call_count,1)

    async def test_login_guidance_only_after_committed_delivery(self):
        request={'id':str(uuid.uuid4()),'state':{'mode':'new'},'sent_message_id':7}
        result={'request':request}
        ad._services.login_started=AsyncMock()
        with patch.object(ad,'rpc',return_value=result),patch.object(ad,'show_card',new=AsyncMock()),patch.object(ad,'retry_followup',new=AsyncMock()):
            await ad.finish_delivery(self.context,self.message,result)
        ad._services.login_started.assert_awaited_once_with(self.context,request,7)

    async def test_failed_contract_write_never_starts_guidance(self):
        request={'id':str(uuid.uuid4()),'state':{'mode':'new'},'sent_message_id':7}
        ad._services.login_started=AsyncMock()
        with patch.object(ad,'rpc',side_effect=FinanceError('failed')):
            with self.assertRaises(FinanceError):await ad.finish_delivery(self.context,self.message,{'request':request})
        ad._services.login_started.assert_not_awaited()

    async def test_guidance_failure_does_not_repeat_credentials_or_rollback_delivery(self):
        request={'id':str(uuid.uuid4()),'state':{'mode':'resend'},'sent_message_id':7}
        result={'request':request}
        ad._services.login_started=AsyncMock(side_effect=RuntimeError('unavailable'))
        with patch.object(ad,'rpc',return_value=result) as rpc,patch.object(ad,'show_card',new=AsyncMock()):
            await ad.finish_delivery(self.context,self.message,result)
        self.assertEqual(rpc.call_count,1)
        self.context.bot.send_message.assert_not_awaited()

    async def test_renewal_does_not_start_login_guidance(self):
        request={'id':str(uuid.uuid4()),'state':{'mode':'renew'},'sent_message_id':7}
        result={'request':request}
        ad._services.login_started=AsyncMock()
        with patch.object(ad,'rpc',return_value=result),patch.object(ad,'show_card',new=AsyncMock()),patch.object(ad,'retry_followup',new=AsyncMock()):
            await ad.finish_delivery(self.context,self.message,result)
        ad._services.login_started.assert_not_awaited()
