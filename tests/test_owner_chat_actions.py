import ast
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import owner_chat_actions as actions


class OwnerChatTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.context = NS(args=['bizChat1234'], user_data={})
        self.message = NS(reply_text=AsyncMock())
        self.update = NS(effective_user=NS(id=7), effective_chat=NS(id=7, type='private'), message=self.message)
        self.customer = dict(display_name='Test Customer', username=None, business_connection_id='business')

    async def test_business_start_opens_private_card_and_passes_customer_to_receipt(self):
        with patch.object(actions, '_services', NS(owner_id=7)), patch.object(actions, '_customer', return_value=self.customer) as read, patch.object(actions, 'keyboard', side_effect=lambda rows: rows), patch.object(actions, 'cancel_debt_input'), patch.object(actions, 'start_income', new_callable=AsyncMock) as income:
            self.assertTrue(await actions.handle_start(self.update, self.context))
            read.assert_called_once_with(1234)
            buttons = self.message.reply_text.await_args.kwargs['reply_markup']
            self.assertIn(('💵 قبض', 'managechat:income:1234'), buttons[0])
            self.update.callback_query = NS(data='managechat:income:1234', answer=AsyncMock(), message=self.message)
            await actions.handle_callback(self.update, self.context)
            income.assert_awaited_once_with(self.context, customer_id=1234, customer_name='Test Customer',
                quick={'business_connection_id':'business', 'customer_username':None})

    async def test_non_owner_cannot_open_card_or_trigger_callback(self):
        self.update.effective_user = NS(id=8)
        self.update.effective_chat = NS(id=8, type='private')
        self.update.callback_query = NS(data='managechat:income:1234', answer=AsyncMock())
        with patch.object(actions, '_services', NS(owner_id=7)), patch.object(actions, '_customer') as read:
            self.assertTrue(await actions.handle_start(self.update, self.context))
            await actions.handle_callback(self.update, self.context)
        read.assert_not_called()
        self.message.reply_text.assert_not_awaited()

    async def test_delivery_input_only_accepts_reply_to_private_prompt(self):
        self.context.user_data[actions.PENDING] = {'chat_id':1234, 'prompt_id':42}
        self.message.text = '00008'
        self.message.message_id = 44
        self.message.reply_to_message = NS(message_id=41)
        with patch.object(actions, '_services', NS(owner_id=7)), patch.object(actions, '_customer', return_value=self.customer), patch.object(actions, 'open_delivery_request', new_callable=AsyncMock, return_value=True) as review:
            self.assertFalse(await actions.handle_input(self.update, self.context))
            review.assert_not_awaited()
            self.message.reply_to_message.message_id = 42
            self.assertTrue(await actions.handle_input(self.update, self.context))
            review.assert_awaited_once_with(self.context, code='00008', customer_id=1234,
                customer_name='Test Customer', business_id='business', message_id=-(2**60 + 44))
            self.assertNotIn(actions.PENDING, self.context.user_data)

    async def test_shortcut_targets_replied_customer_card_with_other_delivery_pending(self):
        self.context.bot = NS(id=9)
        self.context.user_data[actions.PENDING] = {'chat_id': 5678, 'prompt_id': 42}
        self.message.text = 'قبض'
        self.message.message_id = 44
        self.message.reply_to_message = NS(
            message_id=41, from_user=NS(id=9),
            text='إدارة الزبون\nTest Customer\nمعرّف تليگرام 1234',
        )
        dispatch = AsyncMock(return_value=True)
        with patch.object(actions, '_services', NS(owner_id=7, dispatch=dispatch)), patch.object(
            actions, '_customer', return_value=self.customer,
        ) as read:
            self.assertTrue(await actions.handle_input(self.update, self.context))
            read.assert_called_once_with(1234)
            self.message.reply_to_message.from_user.id = 7
            self.assertFalse(await actions.handle_input(self.update, self.context))
        dispatch.assert_awaited_once()
        target = dispatch.await_args.args[2]
        self.assertEqual(target.chat.id, 1234)
        self.assertEqual(target.business_connection_id, 'business')
        self.assertEqual(dispatch.await_args.args[3], 'قبض')
        self.assertEqual(dispatch.await_args.kwargs, {'private': True})
        self.assertEqual(self.context.user_data[actions.PENDING]['chat_id'], 5678)

    async def test_private_payment_methods_send_details_without_deleting_business_message(self):
        bot_path = Path(__file__).resolve().parents[1] / 'bot.py'
        names = {'dispatch_customer_owner_shortcut', 'delete_owner_business_shortcut'}
        source = ast.parse(bot_path.read_text(encoding='utf-8'))
        functions = ast.Module(
            body=[node for node in source.body if getattr(node, 'name', None) in names],
            type_ignores=[],
        )
        namespace = {
            'financial_shortcut': AsyncMock(return_value=False),
            'is_owner_payment_shortcut': lambda text: text == 'دفع',
            'get_payment_methods': lambda: ['method'],
            'format_customer_payment_methods': lambda methods: 'Payment details',
            'run_io': actions.run_io,
            'owner_chat_actions': actions,
        }
        exec(compile(functions, str(bot_path), 'exec'), namespace)
        self.context.bot = NS(send_message=AsyncMock(), delete_business_messages=AsyncMock())
        target = NS(chat=NS(id=1234, full_name='Test Customer', username=None),
                    business_connection_id='business', message_id=44)
        dispatch = namespace['dispatch_customer_owner_shortcut']
        self.assertTrue(await dispatch(self.update, self.context, target, 'دفع', private=True))
        self.context.bot.send_message.assert_awaited_once_with(
            chat_id=1234, business_connection_id='business', text='Payment details',
        )
        self.context.bot.delete_business_messages.assert_not_awaited()
        self.assertTrue(await dispatch(self.update, self.context, target, 'دفع'))
        self.context.bot.delete_business_messages.assert_awaited_once_with(
            business_connection_id='business', message_ids=[44],
        )

    async def test_private_send_retries_only_after_invalid_connection(self):
        target = NS(chat=NS(id=1234), business_connection_id='old')
        send = AsyncMock(side_effect=[ValueError('Business_connection_invalid'), None])
        self.context.bot = NS(send_message=send)
        with patch.object(actions, '_services', NS(owner_id=7, current_connection=lambda: 'current')):
            await actions.send_customer_text(self.context, target, 'أهلاً وسهلاً', include_draft=True)
        self.assertEqual([call.kwargs for call in send.await_args_list], [
            {'business_connection_id': 'old', 'chat_id': 1234, 'text': 'أهلاً وسهلاً'},
            {'business_connection_id': 'current', 'chat_id': 1234, 'text': 'أهلاً وسهلاً'},
        ])

    async def test_private_send_returns_draft_when_recent_incoming_message_required(self):
        target = NS(chat=NS(id=1234), business_connection_id='business')
        send = AsyncMock(side_effect=[ValueError('BUSINESS_PEER_USAGE_MISSING'), None, None])
        self.context.bot = NS(send_message=send)
        with patch.object(actions, '_services', NS(owner_id=7)):
            await actions.send_customer_text(self.context, target, 'أهلاً وسهلاً', include_draft=True)
        self.assertEqual([call.kwargs['chat_id'] for call in send.await_args_list], [1234, 7, 7])
        self.assertIn('24 ساعة', send.await_args_list[1].kwargs['text'])
        self.assertEqual(send.await_args_list[2].kwargs['text'], 'أهلاً وسهلاً')

    async def test_private_send_does_not_retry_an_ambiguous_timeout(self):
        target = NS(chat=NS(id=1234), business_connection_id='business')
        self.context.bot = NS(send_message=AsyncMock(side_effect=TimeoutError))
        with self.assertRaises(TimeoutError):
            await actions.send_customer_text(self.context, target, 'أهلاً وسهلاً', include_draft=True)
        self.context.bot.send_message.assert_awaited_once()
