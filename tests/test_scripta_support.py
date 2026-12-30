import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from financial_ledger import FinanceError
from scripta_support import ScriptaSupport


class ScriptaSupportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.support = ScriptaSupport(
            owner_id=7, support_id=8, reply_sequence=AsyncMock(),
            products=lambda: [{"name": "Scripta", "id": "script", "is_active": True}],
            plans=lambda product_id: [{"is_active": True}],
            paused=lambda: False, quiet=lambda: False,
            classify_faq=lambda text: ["سلام"] if text.startswith("السلام عليكم") else ["شكر"] if text == "شكرا" else [],
            greeting_only=lambda text: text == "السلام عليكم",
            faq_reply=lambda category: {"سلام": "وعليكم السلام", "شكر": "تدللون، بالخدمة"}[category],
        )
        self.bot = NS(send_message=AsyncMock(), send_photo=AsyncMock(return_value=NS(message_id=2)),
                      get_business_connection=AsyncMock(),
                      delete_business_messages=AsyncMock())
        self.job = NS(schedule_removal=Mock())
        self.context = NS(bot=self.bot, job_queue=NS(run_once=Mock(return_value=self.job)))
        self.update = NS(edited_business_message=None)
        self.chat = NS(id=1234, full_name="Test Customer", username=None)

    def message(self, text, *, sender=1234, reply=None):
        return NS(business_connection_id="scripta", message_id=15, chat=self.chat,
                  from_user=NS(id=sender), text=text, reply_to_message=reply)

    async def test_resolves_distinct_connections_and_blocks_disabled_or_unknown_accounts(self):
        self.bot.get_business_connection.side_effect = [
            NS(id="scripta", user=NS(id=8), is_enabled=True),
            NS(id="medbox", user=NS(id=7), is_enabled=True),
            NS(id="other", user=NS(id=9), is_enabled=True),
        ]
        self.assertEqual(await self.support.role(self.bot, "scripta"), "scripta")
        self.assertEqual(await self.support.role(self.bot, "medbox"), "medbox")
        self.assertIsNone(await self.support.role(self.bot, "other"))
        await self.support.on_connection(
            NS(business_connection=NS(id="scripta", user=NS(id=8), is_enabled=False)), self.context,
        )
        self.assertIsNone(await self.support.role(self.bot, "scripta"))
        self.assertEqual(self.bot.get_business_connection.await_count, 3)

    async def run_reply(self, text="شكرا"):
        self.support.connections["scripta"] = "scripta"
        await self.support.handle_message(self.update, self.context, self.message(text))
        self.bot.send_message.assert_not_awaited()
        scheduled = self.context.job_queue.run_once.call_args
        self.context.job = self.job
        self.job.data = scheduled.kwargs["data"]
        await scheduled.args[0](self.context)

    async def test_thanks_uses_medbox_sequence_before_reply(self):
        async def sequence(*args):
            self.bot.send_message.assert_not_awaited()
        self.support.reply_sequence.side_effect = sequence
        await self.run_reply()
        self.support.reply_sequence.assert_awaited_once_with(self.context, 1234, "scripta", 15)
        self.bot.send_message.assert_awaited_once_with(
            business_connection_id="scripta", chat_id=1234, text="تدللون، بالخدمة")
        self.assertFalse(self.support.pending_replies)

    async def test_manual_reply_cancels_thanks_during_typing(self):
        async def sequence(*args):
            await self.support.handle_message(self.update, self.context, self.message("العفو", sender=8))
        self.support.reply_sequence.side_effect = sequence
        await self.run_reply()
        self.bot.send_message.assert_not_awaited()

    async def test_pause_during_thanks_suppresses_reply(self):
        self.support.paused = Mock(side_effect=[False, False, True])
        await self.run_reply()
        self.bot.send_message.assert_not_awaited()

    async def test_price_cancels_pending_greeting_and_replies_using_scripta_connection(self):
        await self.support.handle_message(self.update, self.context, self.message("السلام عليكم"))
        self.context.job_queue.run_once.assert_called_once()
        self.assertEqual(self.context.job_queue.run_once.call_args.args[1], 60)
        await self.run_reply("الأسعار")
        self.support.reply_sequence.assert_awaited_once_with(self.context, 1234, "scripta", 15)
        self.job.schedule_removal.assert_called_once()
        self.bot.send_message.assert_awaited_once()
        sent = self.bot.send_message.await_args.kwargs
        self.assertEqual((sent["business_connection_id"], sent["chat_id"]), ("scripta", 1234))
        self.assertIn("Go", sent["text"])

    async def test_greeting_waits_one_minute_then_uses_typing_sequence(self):
        await self.run_reply("السلام عليكم")
        self.assertEqual(self.context.job_queue.run_once.call_args.args[1], 60)
        self.support.reply_sequence.assert_awaited_once_with(self.context, 1234, "scripta", 15)
        self.bot.send_message.assert_awaited_once_with(
            business_connection_id="scripta", chat_id=1234, text="وعليكم السلام")

    async def test_combined_offer_uses_one_sequence_and_keeps_formatting(self):
        await self.run_reply("السلام عليكم باقات سكربتا")
        self.assertEqual(self.context.job_queue.run_once.call_args.args[1], 0)
        self.support.reply_sequence.assert_awaited_once()
        self.bot.send_message.assert_awaited_once()
        fields = self.bot.send_message.await_args.kwargs
        self.assertEqual(fields["parse_mode"], "HTML")
        self.assertTrue(fields["text"].startswith("وعليكم السلام"))
        self.assertIn("Standard", fields["text"])

    async def test_support_messages_and_customer_finance_commands_do_not_open_review(self):
        with patch("scripta_support.start_income", new_callable=AsyncMock) as income:
            for text in ("قبض", "ChatGPT", "عندي مشكلة بسكربتا"):
                await self.support.handle_message(self.update, self.context, self.message(text))
            income.assert_not_awaited()
        self.bot.send_message.assert_not_awaited()
        self.bot.send_photo.assert_not_awaited()

    async def test_authorized_receipt_review_uses_original_photo_and_scripta_connection(self):
        reply = NS(photo=[NS(file_id="proof")], from_user=NS(id=1234))
        with patch("scripta_support.ledger"), patch("scripta_support.start_income", new_callable=AsyncMock) as income:
            await self.support.handle_message(self.update, self.context, self.message("AC", sender=8, reply=reply))
        self.bot.send_photo.assert_awaited_once_with(chat_id=8, photo="proof", caption="وصل قبض سكربتا 🌿")
        quick = income.await_args.kwargs["quick"]
        self.assertEqual(quick["business_connection_id"], "scripta")
        self.assertEqual(quick["preferred_product_id"], "script")
        self.assertEqual(quick["operator_id"], 8)
        self.assertEqual(quick["proof_id"], "proof")
        self.bot.delete_business_messages.assert_awaited_once_with(
            business_connection_id="scripta", message_ids=[15],
        )

    async def test_finance_failure_reports_privately_and_allows_owner_to_retry(self):
        message = self.message("قبض", sender=8)
        with patch("scripta_support.start_income", new_callable=AsyncMock) as income:
            income.side_effect = [FinanceError("الدفتر غير متاح"), None]
            await self.support.handle_message(self.update, self.context, message)
            self.bot.delete_business_messages.assert_not_awaited()
            self.assertEqual(self.bot.send_message.await_args.kwargs["chat_id"], 8)
            await self.support.handle_message(self.update, self.context, message)
        self.assertEqual(income.await_args.kwargs["source"], "scripta_support")
        self.assertEqual(income.await_args.kwargs["quick"]["preferred_product_id"], "script")
        self.bot.delete_business_messages.assert_awaited_once()

    async def test_private_receipt_requires_the_scripta_operator_and_a_customer_id(self):
        self.update.effective_user = NS(id=8)
        self.update.effective_chat = NS(id=8, type="private")
        self.update.message = NS(caption="1234", photo=[NS(file_id="proof")], reply_text=AsyncMock())
        with patch("scripta_support.ledger"), patch("scripta_support.start_income", new_callable=AsyncMock) as income:
            await self.support.private_photo(self.update, self.context)
            self.assertEqual(income.await_args.kwargs["customer_id"], 1234)
            self.update.effective_chat.type = "group"
            await self.support.private_photo(self.update, self.context)
        income.assert_awaited_once()

    async def test_manage_bot_opens_card_with_scripta_button_and_sends_to_card_customer(self):
        self.bot.id = 6
        self.update.effective_user = NS(id=8)
        self.update.effective_chat = NS(id=8, type="private")
        self.update.message = NS(reply_text=AsyncMock())
        self.context.args = ["bizChat1234"]
        with patch("scripta_support.keyboard", side_effect=lambda rows: rows):
            self.assertTrue(await self.support.private_start(self.update, self.context))
        rendered = self.update.message.reply_text.await_args
        self.assertIn(("🌿 سكربتا", "scripta:offer"), rendered.kwargs["reply_markup"][0])
        card = NS(from_user=NS(id=6), text=rendered.args[0], reply_text=AsyncMock())
        self.update.callback_query = NS(data="scripta:offer", message=card, answer=AsyncMock())
        self.bot.get_business_connection.return_value = NS(id="scripta", user=NS(id=8), is_enabled=True)
        with patch.object(self.support, "_stored_connection_ids", return_value=["scripta"]):
            await self.support.private_callback(self.update, self.context)
        sent = self.bot.send_message.await_args.kwargs
        self.assertEqual((sent["chat_id"], sent["business_connection_id"], sent["parse_mode"]), (1234, "scripta", "HTML"))
        self.assertIn("Standard", sent["text"])
        self.support.reply_sequence.assert_not_awaited()
        self.context.job_queue.run_once.assert_not_called()
        card.reply_text.assert_awaited_once()

    async def test_reply_to_card_cannot_send_using_another_business_account(self):
        self.bot.id = 6
        self.update.effective_user = NS(id=8)
        self.update.effective_chat = NS(id=8, type="private")
        card = NS(from_user=NS(id=6), text="إدارة زبون سكربتا\nالتفاصيل\nمعرّف تليگرام 1234")
        self.update.message = NS(text="باقات", reply_to_message=card, reply_text=AsyncMock())
        self.bot.get_business_connection.return_value = NS(id="medbox", user=NS(id=7), is_enabled=True)
        with patch.object(self.support, "_stored_connection_ids", return_value=["medbox"]):
            await self.support.private_message(self.update, self.context)
        self.bot.send_message.assert_not_awaited()
        self.update.message.reply_text.assert_awaited_once()

    async def test_reply_to_old_card_uses_its_customer_instead_of_latest_card(self):
        self.bot.id = 6
        self.update.effective_user = NS(id=8)
        self.update.effective_chat = NS(id=8, type="private")
        card = NS(from_user=NS(id=6), text="إدارة زبون سكربتا\nالتفاصيل\nمعرّف تليگرام 2345")
        self.update.message = NS(text="سكربتا", reply_to_message=card, reply_text=AsyncMock())
        self.support.support_connection_id = "scripta"
        self.bot.get_business_connection.return_value = NS(id="scripta", user=NS(id=8), is_enabled=True)
        await self.support.private_message(self.update, self.context)
        self.assertEqual(self.bot.send_message.await_args.kwargs["chat_id"], 2345)
