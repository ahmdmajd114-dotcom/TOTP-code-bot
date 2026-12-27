"""Shared owner-only financial cards, persisted drafts and setup review."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable
import logging
import asyncio
from weakref import WeakSet
from runtime_scheduler import run_io, background_job

from financial_ledger import FinanceError, KINDS, ledger, now_iso, operation_id
from scripta_offer import SCRIPTA_SUPPORT_SOURCE

logger = logging.getLogger(__name__)
_services = None
_worker_loops = WeakSet()


@dataclass
class FinanceServices:
    owner_id: int
    products: Callable
    plans: Callable
    wallets: Callable
    identity: Callable
    button: Callable
    markup: Callable
    legacy_snapshot: Callable
    project: Callable
    subscription: Callable
    notify: Callable
    scripta_operator_id: int | None = None


def configure_finance_ui(services):
    global _services
    _services = services


def services():
    return _services


def keyboard(rows):
    return _services.markup([[_services.button(label, callback_data=callback) for label, callback in line] for line in rows])


def menu_keyboard(rows, back='finance_home'):
    return keyboard([*rows,[('◀️ رجوع',back)]])


def selected_wallet(state, action):
    try:
        name=state['wallet_options'][int(action[6:])]
    except (KeyError,IndexError,ValueError) as exc:
        raise FinanceError('قائمة الخزائن تغيّرت؛ اضغط رجوع وأعد اختيار الخزنة.') from exc
    if name not in services().wallets():
        raise FinanceError('هذه ليست خزنة معتمدة؛ اضغط رجوع وأعد اختيار الخزنة.')
    return name


def validate_card_wallets(payload):
    names={item['wallet'] for item in payload.get('payments',[])}
    for field in ('wallet','to_wallet'):
        if payload.get(field):names.add(payload[field])
    if names and not names.issubset(set(services().wallets())):
        raise FinanceError('البطاقة تحتوي خزنة غير معتمدة؛ أعد اختيار الخزنة قبل التثبيت.')


def draft(flow, **fields):
    return {'draft_id': operation_id('D')[2:12], 'operation_id': operation_id('PAY' if flow == 'income' else 'EXP'),
            'flow': flow, 'kind': 'sale' if flow == 'income' else 'expense', 'occurred_at': now_iso(),
            'step': 'product', 'history': [], 'revision': 0, 'awaiting': False, 'payments': [], **fields}


def navigate(state, step):
    if state.get('step') != step:
        state.setdefault('history', []).append(state.get('step', 'summary'))
    state['step'], state['awaiting'] = step, False


def back(state):
    state['step'] = state['history'].pop() if state.get('history') else 'summary'
    state['awaiting'] = False


def card_rows(state, rows):
    prefix = 'fi' if state['flow'] == 'income' else 'fe' if state['flow'] == 'expense' else 'fv'
    return keyboard([[(label, f"{prefix}:{state['draft_id']}:{state['revision']}:{action}") for label, action in line] for line in rows])


def scripta_card(state):
    return bool(_services.scripta_operator_id
                and state.get('operator_id') == _services.scripta_operator_id
                and state.get('source') == SCRIPTA_SUPPORT_SOURCE and state.get('flow') == 'income')


def _card_actor(update):
    query = getattr(update, 'callback_query', None)
    user = query.from_user if query else getattr(update, 'effective_user', None)
    chat = getattr(update, 'effective_chat', None)
    if user is None:
        return None
    if user.id == _services.owner_id:
        return user.id
    if user.id == _services.scripta_operator_id and chat and chat.type == 'private' and chat.id == user.id:
        return user.id
    return None


def _can_use_card(state, actor):
    return ((actor == _services.owner_id and not state.get('operator_id'))
            or (scripta_card(state) and state['operator_id'] == actor))


def _scripta_action(action):
    return (action in {'commit', 'back', 'cancel', 'split', 'date', 'editamount', 'editprice',
                       'diffprice', 'diffdiscount', 'difffee', 'resetdifference'}
            or any(action.startswith(prefix) and action[len(prefix):].isdigit() for prefix in ('plan', 'wallet')))


async def display(context, state, text, rows, query=None):
    recipient = _services.owner_id
    if scripta_card(state):
        recipient = state['operator_id']
        rows = [[(label, action) for label, action in row if _scripta_action(action)] for row in rows]
        rows = [row for row in rows if row]
        state['allowed_actions'] = [action for row in rows for _, action in row]
    state['revision'] += 1
    (await run_io(lambda: ledger().save_draft(state)))
    markup = card_rows(state, rows)
    if state.get('photo') and len(text)>1000:
        # Telegram photo captions have a lower limit than normal messages.
        # Keep the proof photo and move the complete review to a text card.
        if query:
            await query.edit_message_caption(caption='صورة الإثبات محفوظة؛ تفاصيل العملية بالبطاقة النصية أدناه.',reply_markup=None)
        state['photo']=False
        sent=await context.bot.send_message(chat_id=recipient,text=text[:4000],reply_markup=markup)
        state['message_id']=sent.message_id
        (await run_io(lambda: ledger().save_draft(state)))
        return
    if query and getattr(query.message,'message_id',state.get('message_id'))!=state.get('message_id'):
        query=None
    if query:
        if state.get('photo'):
            await query.edit_message_caption(caption=text, reply_markup=markup)
        else:
            await query.edit_message_text(text=text, reply_markup=markup)
    elif state.get('message_id'):
        method = context.bot.edit_message_caption if state.get('photo') else context.bot.edit_message_text
        field = 'caption' if state.get('photo') else 'text'
        await method(chat_id=recipient, message_id=state['message_id'], reply_markup=markup, **{field: text})
    else:
        sent = await context.bot.send_message(chat_id=recipient, text=text, reply_markup=markup)
        state['message_id'] = sent.message_id
        (await run_io(lambda: ledger().save_draft(state)))


def customer_text(state):
    return f"الزبون: {state.get('customer_name') or state.get('customer_id') or 'عام'}"


def suspend_finance_inputs(except_id=None, *, operator_id=None):
    """Keep unfinished cards, but never consume another feature's next text."""
    if ledger().mode()!='active':return
    rows=ledger().client.table('finance_drafts').select('state').eq('owner_id',_services.owner_id).contains('state',{'awaiting':True}).limit(200).execute().data or []
    for row in rows:
        state=row['state']
        if state.get('operator_id') == operator_id and state['draft_id']!=except_id:
            state['awaiting']=False
            ledger().save_draft(state)


async def handle_finance_callback(update, context):
    query = update.callback_query
    actor = _card_actor(update)
    if actor is None or (actor != _services.owner_id and not query.data.startswith('fi:')):
        await query.answer('هذا الزر للأونر فقط.', show_alert=True)
        return
    try:
        prefix, key, revision, action = query.data.split(':', 3)
        # A late Telegram acknowledgement must never discard a valid payment.
        try:
            await query.answer()
        except Exception:
            logger.warning('Financial callback acknowledgement expired; continuing safely')
        state = (await run_io(lambda: ledger().draft(key)))
        if not _can_use_card(state, actor):
            raise FinanceError('هذه البطاقة تخص حساباً آخر.')
        delegated = scripta_card(state)
        if delegated and (query.message.message_id != state.get('message_id')
                          or action not in state.get('allowed_actions', ())):
            raise FinanceError('هذا الخيار غير متاح على بطاقة قبض سكربتا.')
        saved = None
        if action=='commit' or state.get('prepared_payload') or state.get('committed'):
            saved = await run_io(lambda: ledger().operation(state['operation_id']))
        if saved:
            state['committed'] = True
        if state.get('committed'):
            markup = None if delegated else menu_keyboard([[('تفاصيل العملية','finance_view_'+state['operation_id'])]])
            await query.message.reply_text(f"✅ العملية محفوظة برقم {state['operation_id']}؛ لم أكررها.", reply_markup=markup)
            return
        if delegated and int(revision) != state['revision']:
            raise FinanceError('استخدم الأزرار الحالية على بطاقة القبض.')
        if action == 'cancel':
            state['closed'], state['awaiting'] = True, False
            (await run_io(lambda: ledger().save_draft(state)))
            markup=None if delegated else menu_keyboard([])
            await query.edit_message_caption(caption='تم الإلغاء قبل التثبيت.', reply_markup=markup) if state.get('photo') else await query.edit_message_text('تم الإلغاء قبل التثبيت.', reply_markup=markup)
            return
        if state.get('closed'):
            raise FinanceError('هذه البطاقة ملغاة. افتح عملية جديدة.')
        if delegated and state.get('prepared_payload'):
            if action == 'commit':
                await commit_card(state, state['prepared_payload'], context, query)
                return
            raise FinanceError('أعد محاولة التثبيت بنفس البيانات أو ألغِ البطاقة.')
        (await run_io(lambda: suspend_finance_inputs(state['draft_id'], operator_id=state.get('operator_id'))))
        from income_manager import handle_income_action, render_income
        from expense_manager import handle_expense_action, render_expense
        from vault_manager import handle_vault_action, render_vault
        handler, render = {'fi': (handle_income_action, render_income), 'fe': (handle_expense_action, render_expense), 'fv': (handle_vault_action, render_vault)}[prefix]
        if int(revision) == state['revision']:
            if action == 'back':
                if not state.get('history'):
                    state['awaiting']=False
                    (await run_io(lambda: ledger().save_draft(state)))
                    if state.get('return_to'):
                        from reports_manager import handle_report_menu
                        await handle_report_menu(state['return_to'],query,context)
                    elif not delegated:
                        await show_finance(query.message)
                    else:
                        await query.message.reply_text('لبدء قبض آخر استخدم /start.')
                    return
                back(state)
            else:
                await handler(state, action, context, query)
                if state.get('committed'):
                    return
        await render(state, context, query)
    except FinanceError as exc:
        await query.message.reply_text(f'⚠️ {exc}')
    except Exception:
        logger.exception('Financial card failed')
        await query.message.reply_text('⚠️ تعذر إكمال البطاقة. أعد فتحها من المالية؛ لا تعتبرها مثبتة بدون رقم عملية.')


async def handle_finance_input(update, context):
    message = update.message
    actor = _card_actor(update)
    if not message or not message.text or actor is None:
        return False
    try:
        if not (await run_io(lambda: ledger().active())):
            return False
        # A reply selects that card exactly. Otherwise only one waiting draft
        # may consume input, including after a process restart.
        rows = (await run_io(lambda: ledger().client.table('finance_drafts').select('state').eq('owner_id', _services.owner_id).contains('state', {'awaiting': True}).order('updated_at', desc=True).limit(30).execute())).data or []
        candidates = [r['state'] for r in rows if _can_use_card(r['state'], actor)
                      and not r['state'].get('closed') and not r['state'].get('committed')
                      and not (scripta_card(r['state']) and r['state'].get('prepared_payload'))]
        if message.reply_to_message:
            candidates = [s for s in candidates if s.get('message_id') == message.reply_to_message.message_id]
        if not candidates:
            return False
        if len(candidates) != 1:
            await message.reply_text('عندك أكثر من بطاقة تنتظر إدخالاً؛ رد على البطاقة المطلوبة حتى ما يختلط المبلغ.')
            return True
        state = candidates[0]
        from income_manager import income_input, render_income
        from expense_manager import expense_input, render_expense
        from vault_manager import vault_input, render_vault
        handler, render = {'income': (income_input, render_income), 'expense': (expense_input, render_expense), 'vault': (vault_input, render_vault)}[state['flow']]
        await run_io(handler,state,message.text)
        state['awaiting'] = False
        await render(state, context)
        return True
    except FinanceError as exc:
        await message.reply_text(f'⚠️ {exc}')
        return True
    except Exception:
        logger.exception('Failed to load persisted financial input')
        await message.reply_text('⚠️ تعذر قراءة البطاقة المالية؛ لم أسجل المبلغ بعملية أخرى.')
        return True


async def commit_card(state, payload, context, query):
    delegated = scripta_card(state)
    if delegated and (
        payload.get('source') != SCRIPTA_SUPPORT_SOURCE or payload['kind'] != 'sale'
        or not payload.get('plan_id') or not payload.get('subscription') or not payload.get('customer_id')
        or payload.get('product_id') != state.get('preferred_product_id') or not payload.get('payments')
        or payload.get('settlements') or payload.get('credit_used') or payload.get('credit_added')
        or payload.get('new_debt') or payload.get('codero_code') or state.get('correction_of')
    ):
        raise FinanceError('ثبّت باقة سكربتا مدفوعة بعد اختيار الزبون والخزنة.')
    (await run_io(lambda: validate_card_wallets(payload)))
    if state.get('correction_of'):
        payload['correction_of'] = state['correction_of']
    # Save the final immutable request before submitting it. Lost responses and
    # restarts then retry the exact same ID/date/amount, never a new operation.
    state['operation_id']=payload['id']
    state['prepared_payload']=payload
    (await run_io(lambda: ledger().save_draft(state)))
    (await run_io(lambda: ledger().post(payload, correction=state.get('correction_of'))))
    state['committed'], state['awaiting'] = True, False
    try:
        await run_io(lambda: ledger().save_draft(state))
    except FinanceError:
        # The atomic operation + outbox succeeded. Its ID is authoritative even
        # if the optional draft's status cannot be refreshed.
        logger.exception('Committed finance operation; draft status refresh pending')
    # finance_post creates the durable outbox in the same transaction. The
    # periodic worker owns Sheets/subscription retries; confirmation never waits
    # on Google. A restart between here and the worker loses no queued work.
    message = (f"✅ تم حفظ العملية المالية.\nرقم العملية: {payload['id']}"
               '\nمزامنة الشيت والمتابعة بالطابور وتكتمل بالخلفية.')
    rows=[[('تفاصيل العملية','finance_view_'+payload['id'])]]
    if payload['kind']!='reversal':rows.append([('↩️ التراجع عن العملية','finance_reverse_'+payload['id'])])
    markup=None if delegated else menu_keyboard(rows)
    if state.get('photo'):
        try:
            await query.edit_message_caption(caption=message, reply_markup=markup)
        except Exception:
            await query.message.reply_text(message,reply_markup=markup)
    else:
        try:
            await query.edit_message_text(message, reply_markup=markup)
        except Exception:
            await query.message.reply_text(message,reply_markup=markup)
    application=getattr(context,'application',None)
    if application is not None and application.running:
        application.create_task(finance_worker(context))
    if not delegated:
        try:
            await _services.notify(context, payload)
        except Exception:
            logger.exception('Financial notification failed after commit')


@background_job
async def finance_worker(context):
    loop=asyncio.get_running_loop()
    if loop in _worker_loops:
        return
    _worker_loops.add(loop)
    try:
        if not (await run_io(lambda: ledger().active())):
            return
        job = (await run_io(lambda: ledger().claim_outbox()))
        if not job:
            return
        try:
            await _services.project(job['payload'])
        except Exception as exc:
            logger.exception('Financial projection retry queued: %s', job['id'])
            (await run_io(lambda: ledger().ack_outbox(job, str(type(exc).__name__))))
        else:
            (await run_io(lambda: ledger().ack_outbox(job)))
    except FinanceError:
        logger.warning('Financial worker unavailable; no money fallback performed')
    finally:
        _worker_loops.discard(loop)


async def show_finance(message):
    try:
        mode = (await run_io(lambda: ledger().mode(refresh=True)))
        if mode=='active':(await run_io(lambda: suspend_finance_inputs()))
        if mode != 'active':
            text = ('المالية الجديدة جاهزة للتهيئة. بعد قراءة البيانات يعرض البوت أرقام البداية قبل اعتمادها.\n'
                    'يلزم تشغيل ملف supabase_financial_ledger.sql مرة واحدة إذا لم تُثبّت الجداول.')
            rows = [[('📄 ملف التهيئة', 'finance_sql')], [('🔎 تهيئة ومراجعة البداية', 'finance_setup')]]
            if mode == 'review':
                text += '\nالمالية تنتظر اعتماد المراجعة أو إلغاءها.'
                rows += [[('✅ اعتماد أرقام البداية', 'finance_activate')], [('إلغاء التهيئة', 'finance_setup_cancel')]]
        else:
            from reports_manager import financial_report
            text = (await run_io(lambda: financial_report('today')))
            rows = [[('💵 قبض', 'finance_income'), ('💸 مصروف', 'finance_expense')],
                    [('💳 الديون والأرصدة', 'finance_customers'), ('📊 التقارير', 'finance_reports')],
                    [('🏦 الخزن والتحويل', 'finance_vaults'), ('📋 سجل العمليات', 'finance_records')],
                    [('⏳ تحتاج متابعة', 'finance_pending')]]
        await message.reply_text(text, reply_markup=keyboard(rows))
    except FinanceError as exc:
        await message.reply_text(f'⚠️ {exc}',reply_markup=keyboard([[('ملف الجداول المحدث','finance_sql')],[('تحديث','finance_home')]]))


async def handle_finance_menu(update, context):
    query = update.callback_query
    if query.from_user.id != _services.owner_id:
        await query.answer('للأونر فقط.', show_alert=True)
        return
    await query.answer()
    data = query.data
    try:
        context.user_data.pop('delivery_input',None)
        context.user_data.pop('delivery_admin_input',None)
        context.user_data.pop('statistics_input',None)
        context.user_data.pop('finance_report_input',None)
        if data == 'finance_home':
            await show_finance(query.message)
        elif data == 'finance_customers':
            from debt_manager import cancel_debt_input, show_debt_main
            cancel_debt_input(context)
            await show_debt_main(query.message, finance=True)
        elif data == 'finance_sql':
            with Path(__file__).with_name('supabase_financial_ledger.sql').open('rb') as document:
                await context.bot.send_document(chat_id=_services.owner_id, document=document, caption='شغّل الملف مرة واحدة في SQL Editor بمشروع Supabase نفسه، ثم اضغط تهيئة ومراجعة.')
        elif data == 'finance_setup':
            (await run_io(lambda: ledger().setup('begin')))
            try:
                snapshot = (await run_io(lambda: _services.legacy_snapshot()))
                (await run_io(lambda: ledger().setup('stage', snapshot)))
            except Exception:
                (await run_io(lambda: ledger().setup('cancel')))
                raise
            accounts = '\n'.join(f"{a['key'].replace('wallet:', '')}: {a['balance']:,}" for a in snapshot['accounts'] if a['key'].startswith('wallet:'))
            text = (f"مراجعة البداية\nحركات قديمة: {len(snapshot['operations'])}\nديون مفتوحة: {sum(d['remaining']>0 for d in snapshot['debts'])}\n{accounts}\n\n"
                    'هذه أرصدة البداية فقط؛ استيراد الماضي لن يضيفها مرة ثانية للخزن.\n'
                    'إجمالي المبيعات والربح للبيانات القديمة غير مكتمل لغياب تصنيفها التفصيلي.')
            if snapshot['warnings']:
                text += '\n\n' + '\n'.join(snapshot['warnings'])
            text += '\n\nالمالية متوقفة حتى تعتمد هذه الأرقام أو تلغي التهيئة.'
            await query.edit_message_text(text[:4000], reply_markup=menu_keyboard([[('✅ اعتماد أرقام البداية', 'finance_activate')], [('إلغاء والعودة للنظام السابق', 'finance_setup_cancel')]]))
        elif data == 'finance_activate':
            (await run_io(lambda: ledger().setup('activate')))
            await show_finance(query.message)
        elif data == 'finance_setup_cancel':
            (await run_io(lambda: ledger().setup('cancel')))
            await query.edit_message_text('أُلغيت التهيئة؛ البيانات القديمة بقيت كما هي.',reply_markup=menu_keyboard([]))
        elif data == 'finance_income':
            from debt_manager import cancel_debt_input
            cancel_debt_input(context)
            for key in ('pending_catalog_input','pending_payment_input','pending_shared_account','campaign_draft','pending_manual_subscription','pending_personal_reminder'):
                context.user_data.pop(key,None)
            from income_manager import start_income
            await start_income(context)
        elif data == 'finance_expense':
            from debt_manager import cancel_debt_input
            cancel_debt_input(context)
            for key in ('pending_catalog_input','pending_payment_input','pending_shared_account','campaign_draft','pending_manual_subscription','pending_personal_reminder'):
                context.user_data.pop(key,None)
            from expense_manager import start_expense
            await start_expense(context)
        elif data.startswith(('finance_vaults','finance_walletaudit','finance_walletlog')):
            from vault_manager import handle_vault_menu
            await handle_vault_menu(data,query,context)
        elif data.startswith('finance_credit_'):
            from customer_balance_manager import start_credit_adjustment
            await start_credit_adjustment(context,int(data[len('finance_credit_'):]))
        elif data.startswith('finance_draft_'):
            state=(await run_io(lambda: ledger().draft(data[len('finance_draft_'):])))
            from income_manager import render_income
            from expense_manager import render_expense
            from vault_manager import render_vault
            if state.get('committed') or state.get('closed'):raise FinanceError('هذه البطاقة مثبتة أو ملغاة.')
            await {'income':render_income,'expense':render_expense,'vault':render_vault}[state['flow']](state,context)
        elif data.startswith(('finance_reports', 'finance_period_', 'finance_records', 'finance_view_', 'finance_pending', 'finance_reverse_', 'finance_refund_', 'finance_correct_', 'finance_customer_lookup')):
            from reports_manager import handle_report_menu
            await handle_report_menu(data, query, context)
        elif data.startswith('finance_wallet_'):
            from vault_manager import start_vault_action
            await start_vault_action(context, data[len('finance_wallet_'):])
    except FinanceError as exc:
        await query.message.reply_text(f'⚠️ {exc}')
    except Exception:
        logger.exception('Financial menu failed')
        await query.message.reply_text('⚠️ تعذر إكمال الطلب. لم أعتبر البيانات المفقودة أصفاراً.')
