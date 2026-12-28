"""Private owner controls opened by Telegram Business Manage Bot."""
from dataclasses import dataclass
import logging
import re
from types import SimpleNamespace
from typing import Callable

from account_delivery import open_delivery_request
from customer_chat_menu import menu_command, send_menu
from debt_manager import cancel_debt_input, start_debt_for_customer
from expense_manager import start_expense
from finance_ui import keyboard, suspend_finance_inputs
from financial_ledger import FinanceError
from income_manager import start_income
from runtime_scheduler import run_io
from scripta_offer import telegram_offer_text


logger = logging.getLogger(__name__)
START = re.compile(r"bizChat([1-9][0-9]{0,15})")
CALLBACK = re.compile(r"managechat:(income|debt|expense|delivery):([1-9][0-9]{0,15})")
PENDING = "manage_chat_delivery"
CARD_TITLE = "إدارة الزبون"
CARD_ID = re.compile(r"معرّف تليگرام ([1-9][0-9]{0,15})")
ACTIONS = {"income": "💵 قبض", "debt": "💳 دين", "expense": "💸 صرف",
           "delivery": "🔗 تسليم أو استبدال حساب"}


@dataclass
class OwnerChatServices:
    owner_id: int
    client: object
    dispatch: Callable
    current_connection: Callable


_services = None


def configure(config):
    global _services
    _services = config


def _owner_private(update):
    user, chat = update.effective_user, update.effective_chat
    return bool(_services and user and chat and user.id == _services.owner_id
                and chat.type == "private" and chat.id == user.id)


def _customer(chat_id):
    if chat_id == _services.owner_id:
        raise FinanceError("اختَر محادثة زبون من حساب الدعم.")
    rows = (_services.client.table("customer_contacts").select("display_name,username,business_connection_id")
            .eq("platform", "telegram").eq("chat_id", chat_id)
            .not_.is_("business_connection_id", "null").order("last_seen_at", desc=True)
            .limit(1).execute().data)
    if not rows:
        raise FinanceError("ما لقيت اتصال الدعم لهذا الزبون. افتح الزر من محادثة مربوطة بالبوت.")
    return rows[0]


def _name(customer):
    return customer.get("display_name") or "زبون"


def _business_send_error(exc):
    message = str(exc).lower().replace("_", " ")
    if any(reason in message for reason in (
        "business connection invalid", "business connection not found", "business connection is not available",
        "business connection is not active", "business connection is disabled",
    )):
        return "connection"
    if "business peer usage missing" in message:
        return "recent"
    if any(reason in message for reason in (
        "business peer invalid", "bot is not allowed to send messages", "chat write forbidden",
    )):
        return "permission"
    return None


async def send_customer_text(context, target, text, *, include_draft=False):
    """Send via Business and report definitive Telegram refusals privately."""
    chat_id = target.chat.id
    connection = target.business_connection_id
    message = telegram_offer_text(text)
    try:
        await context.bot.send_message(business_connection_id=connection, chat_id=chat_id, **message)
        return True
    except Exception as exc:
        reason = _business_send_error(exc)
        if not reason:
            raise
        if reason == "connection":
            current = await run_io(_services.current_connection)
            if current and current != connection:
                try:
                    await context.bot.send_message(business_connection_id=current, chat_id=chat_id, **message)
                    return True
                except Exception as retry_exc:
                    reason = _business_send_error(retry_exc)
                    if not reason:
                        raise
        logger.warning("Business send refused from private customer card (%s): %s", chat_id, reason)

    detail = {
        "connection": "اتصال Telegram Business المحفوظ انتهى. راجع ربط البوت بحساب الدعم.",
        "recent": "تليگرام يحتاج رسالة واردة من الزبون خلال آخر 24 ساعة حتى يسمح للبوت يرد.",
        "permission": "تليگرام ما سمح للبوت يرسل لهالمحادثة. راجع صلاحية الرد وآخر رسالة واردة.",
    }[reason]
    await context.bot.send_message(chat_id=_services.owner_id, text=f"⚠️ ما انرسلت الرسالة للزبون. {detail}")
    if include_draft:
        await context.bot.send_message(chat_id=_services.owner_id, **message)
    return False


async def handle_start(update, context):
    payload = context.args[0] if len(context.args or []) == 1 else ""
    match = START.fullmatch(payload)
    if not match:
        return False
    if not _owner_private(update):
        return True
    context.user_data.pop(PENDING, None)
    chat_id = int(match[1])
    try:
        customer = await run_io(_customer, chat_id)
        username = customer.get("username")
        handle = f" (@{username})" if username else ""
        await update.message.reply_text(
            f"{CARD_TITLE}\n{_name(customer)}{handle}\n"
            f"تگدر ترد على البطاقة باختصارك المعتاد أو بـ«أرسل القائمة».\nمعرّف تليگرام {chat_id}",
            reply_markup=keyboard([
                [(ACTIONS[action], f"managechat:{action}:{chat_id}") for action in ("income", "debt", "expense")],
                [(ACTIONS["delivery"], f"managechat:delivery:{chat_id}")],
            ]),
        )
    except FinanceError as exc:
        await update.message.reply_text(str(exc))
    except Exception:
        logger.exception("Could not open private Business customer card")
        await update.message.reply_text("تعذر فتح بطاقة الزبون. جرّب من نفس المحادثة بعد قليل.")
    return True


async def handle_callback(update, context):
    query = update.callback_query
    if not _owner_private(update):
        await query.answer("للأونر فقط.", show_alert=True)
        return
    await query.answer()
    match = CALLBACK.fullmatch(query.data or "")
    if not match:
        return
    action, raw_chat_id = match.groups()
    chat_id = int(raw_chat_id)
    context.user_data.pop(PENDING, None)
    try:
        customer = await run_io(_customer, chat_id)
        if action in {"income", "expense"}:
            cancel_debt_input(context)
            flow = start_income if action == "income" else start_expense
            fields = {"customer_id": chat_id, "customer_name": _name(customer)}
            if action == "income":
                fields["quick"] = {"business_connection_id": customer["business_connection_id"],
                                   "customer_username": customer.get("username")}
            await flow(context, **fields)
        elif action == "debt":
            await run_io(suspend_finance_inputs)
            await start_debt_for_customer(context, chat_id, _name(customer), customer.get("username"))
        else:
            from telegram import ForceReply

            prompt = await query.message.reply_text(
                f"رد على هذي الرسالة برمز الحساب لتفتح مراجعة تسليم أو استبدال حساب لـ{_name(customer)}.",
                reply_markup=ForceReply(),
            )
            context.user_data[PENDING] = {"chat_id": chat_id, "prompt_id": prompt.message_id}
    except FinanceError as exc:
        await query.message.reply_text(str(exc))
    except Exception:
        logger.exception("Could not open private Business customer action")
        await query.message.reply_text("تعذر فتح الإجراء. أعد المحاولة من بطاقة الزبون.")


async def handle_input(update, context):
    pending = context.user_data.get(PENDING)
    message = update.message
    if not _owner_private(update) or not message or not message.text:
        return False
    reply = getattr(message, "reply_to_message", None)
    if not reply:
        return False
    if not pending or reply.message_id != pending["prompt_id"]:
        return await _handle_card_reply(update, context, message, reply)
    code = message.text.strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{4,40}", code):
        await message.reply_text("اكتب رمز الحساب وحده كرد على الطلب.")
        return True
    chat_id = pending["chat_id"]
    try:
        customer = await run_io(_customer, chat_id)
        opened = await open_delivery_request(
            context, code=code, customer_id=chat_id, customer_name=_name(customer),
            business_id=customer["business_connection_id"],
            # Leave positive Business IDs and small negative legacy reminder IDs intact.
            message_id=-(2**60 + message.message_id),
        )
        if opened:
            context.user_data.pop(PENDING, None)
        else:
            await message.reply_text("هذا الرمز مو مسجّل ضمن الحسابات المجهّزة للتسليم.")
    except FinanceError as exc:
        await message.reply_text(str(exc))
    except Exception:
        logger.exception("Could not open delivery from private Business customer card")
        await message.reply_text("تعذر فتح مراجعة التسليم. أعد المحاولة من بطاقة الزبون.")
    return True


async def _handle_card_reply(update, context, message, reply):
    author = getattr(reply, "from_user", None)
    if not author or author.id != context.bot.id:
        return False
    lines = (getattr(reply, "text", None) or "").splitlines()
    if len(lines) < 3 or lines[0] != CARD_TITLE:
        return False
    match = CARD_ID.fullmatch(lines[-1])
    if not match:
        return False
    chat_id = int(match[1])
    try:
        customer = await run_io(_customer, chat_id)
        command = menu_command(message.text)
        if command:
            await send_menu(
                context.bot, message, scope="medbox", operator_id=_services.owner_id,
                customer_id=chat_id, connection_id=customer["business_connection_id"], pin=command == "pin",
            )
            return True
        target = SimpleNamespace(
            chat=SimpleNamespace(id=chat_id, full_name=_name(customer), first_name=None,
                                 username=customer.get("username")),
            business_connection_id=customer["business_connection_id"],
            message_id=-(2**60 + message.message_id),
            reply_to_message=None,
        )
        if not await _services.dispatch(update, context, target, message.text, private=True):
            await message.reply_text("ما تعرّفت على الاختصار. استخدم أزرار البطاقة أو اكتب أحد أوامرك المعتادة.")
    except FinanceError as exc:
        await message.reply_text(str(exc))
    except Exception:
        logger.exception("Could not run private customer shortcut")
        await message.reply_text("تعذر تنفيذ الأمر. راجع البطاقة قبل إعادة المحاولة.")
    return True
