import sys
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import customer_chat_menu as menu


class CustomerChatMenuTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.connection = NS(user=NS(id=7), is_enabled=True)
        self.bot = NS(get_business_connection=AsyncMock(return_value=self.connection),
                      send_message=AsyncMock(return_value=NS(message_id=42)),
                      pin_chat_message=AsyncMock(return_value=True), edit_message_text=AsyncMock())
        self.response = NS(reply_text=AsyncMock())

    async def test_sends_and_pins_the_same_message_only_in_selected_chat(self):
        self.assertEqual(menu.menu_command("ثبّت القائمة"), "pin")
        with patch.object(menu, "_home", return_value={"text": "MedBox Pro"}):
            await menu.send_menu(self.bot, self.response, scope="medbox", operator_id=7,
                                 customer_id=123, connection_id="business", pin=True)
        self.bot.send_message.assert_awaited_once_with(
            chat_id=123, business_connection_id="business", text="MedBox Pro",
        )
        self.bot.pin_chat_message.assert_awaited_once_with(
            chat_id=123, business_connection_id="business", message_id=42, disable_notification=True,
        )

    async def test_cannot_send_via_another_operators_connection(self):
        await menu.send_menu(self.bot, self.response, scope="medbox", operator_id=8,
                             customer_id=123, connection_id="business")
        self.bot.send_message.assert_not_awaited()
        self.bot.pin_chat_message.assert_not_awaited()

    async def test_payment_button_edits_shared_message_for_both_participants(self):
        telegram = NS(InlineKeyboardButton=lambda *args, **kwargs: NS(**kwargs), InlineKeyboardMarkup=lambda rows: rows)
        message = NS(chat=NS(id=123), message_id=42, business_connection_id="business")
        handler = menu.callback_handler(owner_id=7, scripta_id=None, payment_text=lambda: "طرق الدفع المعتمدة",
                                        scripta_offer=None, products=None, product=None, plans=None)
        with patch.dict(sys.modules, {"telegram": telegram, "telegram.error": NS(BadRequest=ValueError)}):
            for actor_id in (7, 123, 456):
                query = NS(from_user=NS(id=actor_id), message=message, data="customer_menu:medbox:payment",
                           answer=AsyncMock())
                await handler(NS(callback_query=query), NS(bot=self.bot))
        self.assertEqual(self.bot.edit_message_text.await_count, 2)
        fields = self.bot.edit_message_text.await_args.kwargs
        self.assertEqual((fields["chat_id"], fields["message_id"], fields["text"]), (123, 42, "طرق الدفع المعتمدة"))
        self.assertEqual(fields["reply_markup"][0][0].callback_data, "customer_menu:medbox:home")

    async def test_customer_browses_active_products_and_visible_plans_in_same_message(self):
        telegram = NS(InlineKeyboardButton=lambda label, **kwargs: NS(label=label, **kwargs),
                      InlineKeyboardMarkup=lambda rows: rows)
        product_id = "12345678-1234-1234-1234-123456789012"
        canva = {"id": product_id, "name": "Canva", "is_active": True}
        disabled = {"id": "disabled", "name": "Disabled", "is_active": False}
        plans = [
            {"name": "سنة", "price": 25000, "is_active": True},
            {"name": "باقة مخفية", "price": 10000, "is_active": True, "show_to_customers": False},
        ]
        handler = menu.callback_handler(
            owner_id=7, scripta_id=None, payment_text=None, scripta_offer=None,
            products=lambda: [canva, disabled], product=lambda key: canva if key == product_id else None,
            plans=lambda _: plans,
        )
        query = NS(from_user=NS(id=123), message=NS(chat=NS(id=123), message_id=42,
                                                    business_connection_id="business"),
                   data="customer_menu:medbox:products", answer=AsyncMock())
        with patch.dict(sys.modules, {"telegram": telegram, "telegram.error": NS(BadRequest=ValueError)}):
            await handler(NS(callback_query=query), NS(bot=self.bot))
            keyboard = self.bot.edit_message_text.await_args.kwargs["reply_markup"]
            self.assertEqual([row[0].label for row in keyboard], ["Canva", "◀️ رجوع"])
            query.data = keyboard[0][0].callback_data
            self.assertRegex(query.data, menu.CALLBACK_PATTERN)
            self.assertLessEqual(len(query.data.encode()), 64)
            await handler(NS(callback_query=query), NS(bot=self.bot))
        fields = self.bot.edit_message_text.await_args.kwargs
        self.assertEqual(fields["message_id"], 42)
        self.assertIn("25 ألف", fields["text"])
        self.assertNotIn("باقة مخفية", fields["text"])
        self.assertEqual(fields["reply_markup"][0][0].callback_data, "customer_menu:medbox:products")
