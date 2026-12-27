"""Telegram Business routing and owner review for the separate Scripta account."""

from dataclasses import dataclass
import logging
import re
from types import SimpleNamespace
from typing import Callable

from catalog_logic import format_customer_catalog_reply
from financial_ledger import FinanceError
from income_manager import start_income
from intent_fallback import normalize_arabic_text
from interactive_classifier import has_support_signal
from runtime_scheduler import run_io
from scripta_offer import SCRIPTA_SUPPORT_SOURCE, is_direct_scripta_inquiry, is_scripta, telegram_offer_text


logger = logging.getLogger(__name__)
PRICE_REQUEST = re.compile(
    r"(?:(?:السلام عليكم|مرحبا|هلا)[،,]? )?"
    r"(?:(?:شكد|كم|شنو) (?:ال)?(?:سعر|اسعار|باقات|اشتراك)|"
    r"(?:ال)?(?:سعر|اسعار|باقات|اشتراك)(?: شكد| كم)?|شكد|بشكد)[؟?!.]*"
)


@dataclass
class ScriptaSupport:
    owner_id: int
    support_id: int
    products: Callable
    plans: Callable
    paused: Callable
    quiet: Callable
    classify_faq: Callable
    greeting_only: Callable
    faq_reply: Callable
    receipt_review: Callable

    def __post_init__(self):
        self.connections = {}
        self.greetings = {}

    def remember_connection(self, connection):
        role = None
        if connection.is_enabled:
            if connection.user.id == self.owner_id:
                role = "medbox"
            elif connection.user.id == self.support_id:
                role = "scripta"
        self.connections[connection.id] = role

    async def on_connection(self, update, context):
        self.remember_connection(update.business_connection)

    async def role(self, bot, connection_id):
        if not connection_id:
            return None
        if connection_id not in self.connections:
            try:
                self.remember_connection(await bot.get_business_connection(connection_id))
            except Exception:
                logger.exception("Could not verify Telegram Business connection")
                return None
        return self.connections[connection_id]

    def product(self):
        return next((p for p in self.products() if p.get("is_active") and is_scripta(p)), None)

    async def _can_auto_reply(self):
        return not self.quiet() and not await run_io(self.paused)

    async def _send_greeting(self, context):
        key, reply = context.job.data
        if self.greetings.get(key) is not context.job:
            return
        del self.greetings[key]
        connection_id, customer_id = key
        if self.connections.get(connection_id) == "scripta" and await self._can_auto_reply():
            await context.bot.send_message(business_connection_id=connection_id, chat_id=customer_id, text=reply)

    async def handle_message(self, update, context, message):
        sender = message.from_user
        if not sender or getattr(message, "sender_business_bot", None):
            return
        connection_id, customer_id = key = (message.business_connection_id, message.chat.id)
        if sender.id not in {self.support_id, customer_id}:
            return
        text = (message.text or "").strip()
        old_job = self.greetings.pop(key, None)
        if old_job:
            old_job.schedule_removal()
        if sender.id == self.support_id:
            if update.edited_business_message is None:
                await self._owner_shortcut(update, context, message, text)
            return
        if update.edited_business_message is not None or not text or has_support_signal(text):
            return
        categories, greeting = self._faq(text)
        price_request = is_direct_scripta_inquiry(text) or PRICE_REQUEST.fullmatch(normalize_arabic_text(text))
        if not (price_request or greeting or "شكر" in categories) or not await self._can_auto_reply():
            return
        if price_request:
            product = await run_io(self.product)
            if not product:
                return
            plans = await run_io(self.plans, str(product["id"]))
            offer = format_customer_catalog_reply(product, plans)
            if not offer:
                return
            reply = f"{greeting}\n\n{offer}" if greeting else offer
            await context.bot.send_message(
                business_connection_id=connection_id, chat_id=customer_id, **telegram_offer_text(reply),
            )
        elif greeting and self.greeting_only(text):
            if context.job_queue is not None:
                self.greetings[key] = context.job_queue.run_once(self._send_greeting, 60, data=(key, greeting))
        elif "شكر" in categories:
            await context.bot.send_message(
                business_connection_id=connection_id, chat_id=customer_id, text=self.faq_reply("شكر"),
            )

    def _faq(self, text):
        categories = self.classify_faq(text)
        greeting = next((self.faq_reply(cat) for cat in ("سلام", "ترحيب") if cat in categories), None)
        return categories, greeting

    async def _owner_shortcut(self, update, context, message, text):
        if text.lower() not in {"قبض", "ac", "accept"}:
            return
        try:
            product = await run_io(self.product)
            if not product:
                raise FinanceError("فعّل منتج سكربتا بالكتالوج أولاً.")
            reply = message.reply_to_message
            if reply and reply.photo and reply.from_user and reply.from_user.id == message.chat.id:
                receipt = SimpleNamespace(chat=message.chat, business_connection_id=message.business_connection_id,
                                          photo=reply.photo)
                sent = await self.receipt_review(
                    update, context, receipt, bypass_rate_limit=True, preferred_product_id=str(product["id"]),
                )
                if not sent:
                    raise FinanceError("تعذر فتح مراجعة صورة قبض سكربتا.")
            elif text == "قبض":
                await start_income(
                    context, customer_id=message.chat.id, source=SCRIPTA_SUPPORT_SOURCE,
                    customer_name=message.chat.full_name or "زبون", quick={
                        "business_connection_id": message.business_connection_id,
                        "customer_username": message.chat.username,
                        "preferred_product_id": str(product["id"]),
                    },
                )
            else:
                raise FinanceError("استخدم AC كرد على صورة وصل من الزبون بحساب دعم سكربتا.")
        except FinanceError as exc:
            await context.bot.send_message(chat_id=self.owner_id, text=f"سكربتا 🌿\n{exc}")
            return
        except Exception:
            logger.exception("Could not open Scripta receipt review")
            await context.bot.send_message(
                chat_id=self.owner_id, text="⚠️ تعذّر فتح مراجعة قبض سكربتا. راجع بطاقات القبض قبل إعادة المحاولة.",
            )
            return
        try:
            await context.bot.delete_business_messages(
                business_connection_id=message.business_connection_id, message_ids=[message.message_id],
            )
        except Exception:
            logger.warning("Could not delete the Scripta support shortcut", exc_info=True)
