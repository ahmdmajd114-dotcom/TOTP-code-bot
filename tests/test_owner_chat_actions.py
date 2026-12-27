import unittest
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
