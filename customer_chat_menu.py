"""Shared inline menu sent from a private Telegram Business customer card."""

from functools import partial
import logging

from catalog_logic import format_customer_catalog_reply
from intent_fallback import normalize_arabic_text
from runtime_scheduler import run_io
from scripta_offer import telegram_offer_text


logger = logging.getLogger(__name__)
CALLBACK_PATTERN = (
    r"^customer_menu:(?:medbox:(?:home|payment|products|p:[0-9a-f-]{36})|scripta:(?:home|plans))$"
)


def menu_command(text):
    return {"ارسل القائمه": "send", "ثبت القائمه": "pin"}.get(normalize_arabic_text(text))


def _home(scope):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    if scope == "scripta":
        title = "🌿 سكربتا"
        buttons = [InlineKeyboardButton("الباقات", callback_data="customer_menu:scripta:plans")]
    else:
        title = "MedBox Pro"
        buttons = [
            InlineKeyboardButton("الباقات", callback_data="customer_menu:medbox:products"),
            InlineKeyboardButton("طرق الدفع", callback_data="customer_menu:medbox:payment"),
        ]
    return {"text": title, "reply_markup": InlineKeyboardMarkup([buttons])}


async def send_menu(bot, private_message, *, scope, operator_id, customer_id, connection_id, pin=False):
    try:
        connection = await bot.get_business_connection(connection_id)
        if not connection.is_enabled or connection.user.id != operator_id:
            await private_message.reply_text("اتصال حساب الدعم لهذا الزبون مو متاح. افتح بطاقته من حساب الدعم الصحيح.")
            return
        sent = await bot.send_message(
            chat_id=customer_id, business_connection_id=connection_id, **_home(scope),
        )
    except Exception:
        logger.exception("Could not send shared customer menu")
        await private_message.reply_text("ما تأكد إرسال القائمة. شيّك محادثة الزبون قبل ما تعيد المحاولة.")
        return
    if pin:
        try:
            pinned = await bot.pin_chat_message(
                chat_id=customer_id, business_connection_id=connection_id, message_id=sent.message_id,
                disable_notification=True,
            )
            if pinned:
                await private_message.reply_text("انرسلت القائمة وتثبّتت بمحادثة الزبون.")
                return
        except Exception:
            logger.exception("Could not pin shared customer menu")
        await private_message.reply_text("انرسلت القائمة، بس ما تأكد التثبيت. تگدر تثبت نفس الرسالة من محادثة الزبون.")
        return
    await private_message.reply_text("انرسلت القائمة بمحادثة الزبون.")


def callback_handler(*, owner_id, scripta_id, payment_text, scripta_offer, products, product, plans):
    return partial(_handle_callback, owner_id=owner_id, scripta_id=scripta_id,
                   payment_text=payment_text, scripta_offer=scripta_offer,
                   products=products, product=product, plans=plans)


async def _handle_callback(update, context, *, owner_id, scripta_id, payment_text, scripta_offer,
                           products, product, plans):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    from telegram.error import BadRequest

    query = update.callback_query
    message = query.message
    connection_id = getattr(message, "business_connection_id", None)
    if not connection_id:
        await query.answer("افتح القائمة من محادثة الدعم.")
        return
    _, scope, action = query.data.split(":", 2)
    operator_id = owner_id if scope == "medbox" else scripta_id
    if query.from_user.id not in (operator_id, message.chat.id):
        await query.answer("القائمة تخص هالمحادثة.")
        return
    try:
        connection = await context.bot.get_business_connection(connection_id)
        if not connection.is_enabled or connection.user.id != operator_id:
            await query.answer("اتصال الدعم مو متاح حالياً.")
            return
        if action == "home":
            fields = _home(scope)
        elif action == "products":
            rows = [
                [InlineKeyboardButton(item["name"], callback_data=f"customer_menu:medbox:p:{item['id']}")]
                for item in await run_io(products) if item.get("is_active")
            ]
            text = "اختَر المنتج حتى تشوف باقاته وأسعاره." if rows else "ماكو منتجات متاحة حالياً."
            rows.append([InlineKeyboardButton("◀️ رجوع", callback_data="customer_menu:medbox:home")])
            fields = {"text": text, "reply_markup": InlineKeyboardMarkup(rows)}
        else:
            back = f"customer_menu:{scope}:home"
            if action.startswith("p:"):
                product_id = action[2:]
                item = await run_io(product, product_id)
                text = None
                if item and item.get("is_active"):
                    text = format_customer_catalog_reply(item, await run_io(plans, product_id))
                text = text or "باقات هذا المنتج غير متاحة حالياً."
                back = "customer_menu:medbox:products"
            else:
                text = await run_io(payment_text) if action == "payment" else await scripta_offer()
            if not text:
                await query.answer("المعلومات مو متاحة حالياً.", show_alert=True)
                return
            fields = telegram_offer_text(text)
            fields["reply_markup"] = InlineKeyboardMarkup([[
                InlineKeyboardButton("◀️ رجوع", callback_data=back),
            ]])
        await context.bot.edit_message_text(
            chat_id=message.chat.id, message_id=message.message_id,
            business_connection_id=connection_id, **fields,
        )
    except BadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            logger.warning("Telegram rejected the shared menu update", exc_info=True)
            await query.answer("ما صار تحديث القائمة هسّه.", show_alert=True)
            return
    except Exception:
        logger.exception("Could not update shared customer menu")
        await query.answer("ما صار تحديث القائمة هسّه.", show_alert=True)
        return
    await query.answer()
