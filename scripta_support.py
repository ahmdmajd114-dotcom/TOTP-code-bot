"""Telegram Business routing and owner review for the separate Scripta account."""

from dataclasses import dataclass
import logging
import re
from typing import Callable

from catalog_logic import format_customer_catalog_reply
from customer_chat_menu import menu_command, send_menu
from financial_ledger import FinanceError, ledger
from finance_ui import handle_finance_input, keyboard
from income_manager import start_income
from intent_fallback import normalize_arabic_text
from interactive_classifier import has_support_signal
from runtime_scheduler import run_io
from scripta_offer import SCRIPTA_SUPPORT_SOURCE, is_direct_scripta_inquiry, is_scripta, telegram_offer_text


logger = logging.getLogger(__name__)
CARD_TITLE = "إدارة زبون سكربتا"
CARD_CUSTOMER = re.compile(r"معرّف تليگرام ([1-9][0-9]{0,15})")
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
    reply_sequence: Callable
    client: object = None

    def __post_init__(self):
        self.connections = {}
        self.greetings = {}
        self.pending_replies = {}
        self.support_connection_id = None

    @property
    def _connection_contact_key(self):
        return f"scripta-business:{self.support_id}"

    def remember_connection(self, connection):
        role = None
        if connection.is_enabled:
            if connection.user.id == self.owner_id:
                role = "medbox"
            elif connection.user.id == self.support_id:
                role = "scripta"
        self.connections[connection.id] = role

    async def on_connection(self, update, context):
        await self._remember_verified_connection(update.business_connection)

    async def _remember_verified_connection(self, connection):
        self.remember_connection(connection)
        if connection.user.id != self.support_id or not connection.is_enabled:
            if self.support_connection_id == connection.id:
                self.support_connection_id = None
            return
        if self.support_connection_id == connection.id:
            return
        self.support_connection_id = connection.id
        if self.client is not None:
            try:
                await run_io(lambda: self.client.table("customer_contacts").upsert({
                    "platform": "telegram", "external_id": self._connection_contact_key,
                    "chat_id": None, "business_connection_id": connection.id,
                }, on_conflict="platform,external_id").execute())
            except Exception:
                logger.exception("Could not persist the verified Scripta connection")

    async def role(self, bot, connection_id):
        if not connection_id:
            return None
        if connection_id not in self.connections:
            try:
                await self._remember_verified_connection(await bot.get_business_connection(connection_id))
            except Exception:
                logger.exception("Could not verify Telegram Business connection")
                return None
        return self.connections[connection_id]

    def _stored_connection_ids(self):
        if self.client is None:
            return []
        contacts = self.client.table("customer_contacts").select("business_connection_id").eq(
            "platform", "telegram",
        ).eq("external_id", self._connection_contact_key).limit(1).execute().data or []
        reminders = self.client.table("subscription_reminders").select("business_connection_id").eq(
            "source", SCRIPTA_SUPPORT_SOURCE,
        ).not_.is_("business_connection_id", "null").order("created_at", desc=True).limit(1).execute().data or []
        return [row["business_connection_id"] for row in contacts + reminders if row.get("business_connection_id")]

    async def _active_support_connection(self, bot):
        tried = set()
        connection_ids = [self.support_connection_id] if self.support_connection_id else []
        for from_storage in (False, True):
            if from_storage:
                connection_ids = await run_io(self._stored_connection_ids)
            for connection_id in connection_ids:
                if connection_id in tried:
                    continue
                tried.add(connection_id)
                try:
                    connection = await bot.get_business_connection(connection_id)
                except Exception:
                    logger.warning("Could not recheck a recorded Scripta connection", exc_info=True)
                    continue
                await self._remember_verified_connection(connection)
                if connection.id == connection_id and self.connections[connection_id] == "scripta":
                    return connection_id
        raise FinanceError("اتصال دعم سكربتا مو متاح هسّه. خَلّ توصل رسالة جديدة لحساب الدعم وجرب الزر مرة ثانية.")

    def product(self):
        return next((p for p in self.products() if p.get("is_active") and is_scripta(p)), None)

    def _private_operator(self, update):
        user, chat = update.effective_user, update.effective_chat
        return bool(user and chat and user.id == self.support_id and chat.type == "private" and chat.id == user.id)

    async def private_start(self, update, context):
        if not self._private_operator(update):
            return False
        args = context.args or []
        match = re.fullmatch(r"bizChat([1-9][0-9]{0,15})", args[0]) if len(args) == 1 else None
        if match:
            customer_id = int(match[1])
            if not self._valid_customer(customer_id):
                await update.message.reply_text("اختَر محادثة زبون من حساب دعم سكربتا.")
                return True
            await update.message.reply_text(
                f"{CARD_TITLE}\nتگدر ترد على البطاقة بـ«باقات» أو «قبض» أو «أرسل القائمة».\nمعرّف تليگرام {customer_id}",
                reply_markup=keyboard([[("🌿 سكربتا", "scripta:offer"),
                                        ("💵 قبض", "scripta:customer_income")]]),
            )
        else:
            await update.message.reply_text(
                "إدارة قبض سكربتا 🌿\nابدأ القبض هنا، أو أرسل صورة الوصل واكتب معرّف الزبون الرقمي بتعليق الصورة.",
                reply_markup=keyboard([[("💵 تسجيل قبض سكربتا", "scripta:income")]]),
            )
        return True

    async def private_callback(self, update, context):
        query = update.callback_query
        if not self._private_operator(update):
            await query.answer("هذا الزر لحساب دعم سكربتا.", show_alert=True)
            return
        await query.answer()
        if query.data == "scripta:income":
            await self._open_private_card(query.message, context)
            return
        customer_id = self._card_customer(query.message, context.bot.id)
        if customer_id is None:
            return
        await self._card_action(context, query.message, customer_id,
                                "باقات" if query.data == "scripta:offer" else "قبض")

    async def private_message(self, update, context):
        if not self._private_operator(update):
            return
        message = update.message
        text = normalize_arabic_text(message.text).strip()
        customer_id = self._card_customer(getattr(message, "reply_to_message", None), context.bot.id)
        if customer_id is not None:
            await self._card_action(context, message, customer_id, text)
        elif text == "قبض":
            await self._open_private_card(message, context)
        else:
            await handle_finance_input(update, context)

    def _valid_customer(self, customer_id):
        return 0 < customer_id < 2**52 and customer_id not in {self.owner_id, self.support_id}

    def _card_customer(self, message, bot_id):
        author = getattr(message, "from_user", None)
        if not author or author.id != bot_id:
            return None
        lines = (getattr(message, "text", None) or "").splitlines()
        if len(lines) != 3 or lines[0] != CARD_TITLE:
            return None
        match = CARD_CUSTOMER.fullmatch(lines[-1])
        return int(match[1]) if match and self._valid_customer(int(match[1])) else None

    async def _card_action(self, context, message, customer_id, text):
        command = menu_command(text)
        if command:
            try:
                connection_id = await self._active_support_connection(context.bot)
            except Exception:
                logger.warning("Could not resolve Scripta connection for shared menu", exc_info=True)
                await message.reply_text("اتصال دعم سكربتا مو متاح هسّه. راجع إعداد الربط.")
                return
            await send_menu(
                context.bot, message, scope="scripta", operator_id=self.support_id,
                customer_id=customer_id, connection_id=connection_id, pin=command == "pin",
            )
            return
        if text == "قبض":
            await self._open_private_card(message, context, customer_id=customer_id)
            return
        if text not in {"سكربتا", "سكريبتا", "scripta", "باقات", "الباقات"}:
            await message.reply_text("اكتب «باقات» حتى ترسل عرض سكربتا، أو «قبض» حتى تفتح بطاقة القبض.")
            return
        try:
            offer = await self.customer_offer()
            if not offer:
                raise FinanceError("ماكو باقات ظاهرة للزبائن حالياً. راجع كتالوج سكربتا.")
            connection_id = await self._active_support_connection(context.bot)
            self._cancel_reply((connection_id, customer_id))
            await context.bot.send_message(
                business_connection_id=connection_id, chat_id=customer_id, **telegram_offer_text(offer),
            )
        except FinanceError as exc:
            await message.reply_text(f"⚠️ {exc}")
            return
        except Exception:
            logger.exception("Could not confirm sending the Scripta offer")
            await message.reply_text("⚠️ ما تأكد إرسال الباقات. راجع محادثة الزبون وصلاحية الرد قبل ما تعيد الإرسال.")
            return
        await message.reply_text("✅ انرسلت باقات سكربتا للزبون.")

    async def private_photo(self, update, context):
        if not self._private_operator(update):
            return
        message = update.message
        identifier = (message.caption or "").strip()
        if not re.fullmatch(r"[1-9][0-9]{0,15}", identifier):
            await message.reply_text("أعد إرسال صورة الوصل وخلّي معرّف الزبون الرقمي وحده بتعليق الصورة.")
            return
        await self._open_private_card(
            message, context, customer_id=int(identifier), photo_id=message.photo[-1].file_id,
        )

    async def _open_private_card(self, message, context, **fields):
        try:
            await self._open_income(context, **fields)
        except FinanceError as exc:
            await message.reply_text(f"⚠️ {exc}")
        except Exception:
            logger.exception("Could not open a private Scripta income card")
            await message.reply_text("⚠️ تعذر فتح بطاقة قبض سكربتا.")

    async def _open_income(self, context, *, customer_id=None, customer_name=None,
                           customer_username=None, connection_id=None, photo_id=None):
        if customer_id is not None and not self._valid_customer(customer_id):
            raise FinanceError("اختَر زبوناً من حساب دعم سكربتا.")
        product = await run_io(self.product)
        if not product:
            raise FinanceError("فعّل منتج سكربتا بالكتالوج أولاً.")
        photo_message = None
        if photo_id:
            await run_io(lambda: ledger().require_active())
            photo_message = await context.bot.send_photo(
                chat_id=self.support_id, photo=photo_id, caption="وصل قبض سكربتا 🌿",
            )
        await start_income(
            context, customer_id=customer_id, customer_name=customer_name, photo_message=photo_message,
            source=SCRIPTA_SUPPORT_SOURCE, quick={
                "operator_id": self.support_id,
                "business_connection_id": connection_id,
                "customer_username": customer_username,
                "preferred_product_id": str(product["id"]),
                "proof_id": photo_id,
            },
        )

    async def _can_auto_reply(self):
        return not self.quiet() and not await run_io(self.paused)

    async def customer_offer(self):
        product = await run_io(self.product)
        if not product:
            return None
        plans = await run_io(self.plans, str(product["id"]))
        return format_customer_catalog_reply(product, plans)

    def _cancel_reply(self, key):
        self.pending_replies.pop(key, None)
        greeting = self.greetings.pop(key, None)
        if greeting:
            greeting.schedule_removal()

    async def _send_auto_reply(self, context):
        key, message_id, fields = context.job.data
        connection_id, customer_id = key
        if self.pending_replies.get(key) is not context.job:
            return
        self.greetings.pop(key, None)

        async def still_current():
            return (await self._can_auto_reply() and self.connections.get(connection_id) == "scripta"
                    and self.pending_replies.get(key) is context.job)

        try:
            if not await still_current():
                return
            await self.reply_sequence(context, customer_id, connection_id, message_id)
            if await still_current():
                await context.bot.send_message(
                    business_connection_id=connection_id, chat_id=customer_id, **fields,
                )
        finally:
            if self.pending_replies.get(key) is context.job:
                self.pending_replies.pop(key)

    async def handle_message(self, update, context, message):
        sender = message.from_user
        if not sender or getattr(message, "sender_business_bot", None):
            return
        connection_id, customer_id = key = (message.business_connection_id, message.chat.id)
        if sender.id not in {self.support_id, customer_id}:
            return
        text = (message.text or "").strip()
        self._cancel_reply(key)
        if sender.id == self.support_id:
            if update.edited_business_message is None:
                await self._owner_shortcut(context, message, text)
            return
        if update.edited_business_message is not None or not text or has_support_signal(text):
            return
        categories, greeting = self._faq(text)
        price_request = is_direct_scripta_inquiry(text) or PRICE_REQUEST.fullmatch(normalize_arabic_text(text))
        if context.job_queue is None or not (price_request or greeting or "شكر" in categories):
            return
        if not await self._can_auto_reply():
            return
        delay = 0
        if price_request:
            offer = await self.customer_offer()
            if not offer:
                return
            fields = telegram_offer_text(f"{greeting}\n\n{offer}" if greeting else offer)
        elif greeting and self.greeting_only(text):
            delay = 60
            fields = {"text": greeting}
        elif "شكر" in categories:
            fields = {"text": self.faq_reply("شكر")}
        else:
            return
        job = context.job_queue.run_once(self._send_auto_reply, delay, data=(key, message.message_id, fields))
        self.pending_replies[key] = job
        if delay:
            self.greetings[key] = job

    def _faq(self, text):
        categories = self.classify_faq(text)
        greeting = next((self.faq_reply(cat) for cat in ("سلام", "ترحيب") if cat in categories), None)
        return categories, greeting

    async def _owner_shortcut(self, context, message, text):
        if text.lower() not in {"قبض", "ac", "accept"}:
            return
        try:
            reply = message.reply_to_message
            photo_id = (reply.photo[-1].file_id
                        if reply and reply.photo and reply.from_user and reply.from_user.id == message.chat.id else None)
            if not photo_id and text != "قبض":
                raise FinanceError("استخدم AC كرد على صورة وصل من الزبون بحساب دعم سكربتا.")
            await self._open_income(
                context, customer_id=message.chat.id, customer_name=message.chat.full_name or "زبون",
                customer_username=message.chat.username, connection_id=message.business_connection_id, photo_id=photo_id,
            )
        except FinanceError as exc:
            await context.bot.send_message(chat_id=self.support_id, text=f"سكربتا 🌿\n{exc}")
            return
        except Exception:
            logger.exception("Could not open Scripta receipt review")
            try:
                await context.bot.send_message(
                    chat_id=self.support_id, text="⚠️ تعذّر فتح مراجعة قبض سكربتا. افتح البوت واضغط Start قبل إعادة المحاولة.",
                )
            except Exception:
                logger.warning("Could not reach Scripta operator in private chat", exc_info=True)
            return
        try:
            await context.bot.delete_business_messages(
                business_connection_id=message.business_connection_id, message_ids=[message.message_id],
            )
        except Exception:
            logger.warning("Could not delete the Scripta support shortcut", exc_info=True)
