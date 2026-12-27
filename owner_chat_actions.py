"""Private owner controls opened by Telegram Business Manage Bot."""
from dataclasses import dataclass
import logging
import re

from account_delivery import open_delivery_request
from debt_manager import cancel_debt_input, start_debt_for_customer
from expense_manager import start_expense
from finance_ui import keyboard, suspend_finance_inputs
from financial_ledger import FinanceError
from income_manager import start_income
from runtime_scheduler import run_io


logger = logging.getLogger(__name__)
START = re.compile(r"bizChat([1-9][0-9]{0,15})")
CALLBACK = re.compile(r"managechat:(income|debt|expense|delivery):([1-9][0-9]{0,15})")
PENDING = "manage_chat_delivery"
ACTIONS = {"income": "💵 قبض", "debt": "💳 دين", "expense": "💸 صرف",
           "delivery": "🔗 تسليم أو استبدال حساب"}


@dataclass
class OwnerChatServices:
    owner_id: int
    client: object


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
            f"إدارة الزبون\n{_name(customer)}{handle}\nمعرّف تليگرام {chat_id}",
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
    if not pending or not _owner_private(update) or not message or not message.text:
        return False
    reply = message.reply_to_message
    if not reply or reply.message_id != pending["prompt_id"]:
        return False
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
