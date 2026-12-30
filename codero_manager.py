"""Codero enrollment, customer referrals, and owner-reviewed payouts."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import escape
import logging
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from catalog_logic import format_customer_catalog_reply, split_plan_display_names
from intent_fallback import normalize_arabic_text
from financial_ledger import FinanceError, ledger, money
from runtime_scheduler import background_job, run_io


logger = logging.getLogger(__name__)
CODE = re.compile(r"[a-z0-9_]{1,60}_medbox\.codero", re.IGNORECASE | re.ASCII)
SUFFIX = "_medbox.codero"
STATUSES = {"pending": "بانتظار المراجعة", "processing": "قيد التحويل",
            "paid": "تم التحويل", "cancelled": "ملغي", "reversed": "تم التراجع"}
MEMBERS_PER_PAGE = 8
BALANCE_START = "codero_balance"
SHARE_START = "codero_share"


@dataclass
class CoderoServices:
    owner: int
    products: object
    plans: object
    support_url: str
    channel_url: str


_services = None


def configure_codero(config):
    global _services
    _services = config


def _rpc(name, **params):
    current = ledger()
    return current.client.rpc("codero_" + name, {"p_owner": _services.owner, **params}).execute().data


def _rows(table):
    return ledger().client.table("codero_" + table).select("*").eq("owner_id", _services.owner)


def _finish_commission_notice(notice, status, **fields):
    (ledger().client.table("codero_commission_notices").update({"status": status, **fields})
     .eq("owner_id", _services.owner).eq("sale_id", notice["sale_id"])
     .eq("status", "sending").eq("claimed_at", notice["claimed_at"]).execute())


def _commission_message(notice, link):
    text = (
        f"مبروك 🌿 انضافت عمولة كوديرو بقيمة {notice['amount']:,} د.ع لرصيدك.\n"
        f"رصيدك المتاح الآن {notice['balance']:,} د.ع.\n\n"
        "تگدر تشارك رابطك ويّا أصدقائك حتى يستفيدون من الخصم وتكسب عمولة على مشترياتهم المؤهلة.\n"
        f'<a href="{escape(link)}">رابط الإحالة الخاص بك</a>\n'
        f"{escape(link)}"
    )
    fields = {"text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if notice.get("withdrawal_threshold_reached") and notice["balance"] >= 5000:
        fields["text"] += (
            "\n\nمبروك 🌿 أصبح بإمكانك سحب رصيدك من كوديرو!\n\n"
            "اضغط الزر أدناه لتقديم طلب السحب."
        )
        fields["reply_markup"] = _markup([[_button("💸 اسحب رصيدك", "withdraw")]])
    return fields


@background_job
async def deliver_commission_notices(context):
    """Send notices only for committed commissions, independent of Sheets."""
    for _ in range(5):
        try:
            notice = await run_io(_rpc, "claim_commission_notice")
        except Exception as exc:
            if getattr(exc, "code", None) != "PGRST202":
                logger.exception("Could not claim a Codero commission notice")
            return
        if not notice:
            return
        try:
            member = await run_io(_member, notice["member_id"])
            link = support_referral_url(_services.support_url, member["code"])
        except Exception:
            # Nothing has been sent, so it is safe to retry the lookup.
            retry_at = datetime.now(timezone.utc) + timedelta(minutes=1)
            await run_io(_finish_commission_notice, notice, "pending", next_at=retry_at.isoformat())
            logger.exception("Could not prepare Codero referral link for sale %s", notice["sale_id"])
            continue
        if not await _send_notice(context, notice, notice["member_id"], _commission_message(notice, link),
                                  _finish_commission_notice):
            return


async def _send_notice(context, notice, chat_id, fields, finish):
    from telegram.error import BadRequest, Forbidden, RetryAfter

    try:
        message = await context.bot.send_message(chat_id=chat_id, **fields)
    except RetryAfter as exc:
        delay = exc.retry_after
        if isinstance(delay, timedelta):
            delay = delay.total_seconds()
        retry_at = datetime.now(timezone.utc) + timedelta(seconds=max(1, delay))
        await run_io(finish, notice, "pending", next_at=retry_at.isoformat())
        return False
    except (BadRequest, Forbidden):
        await run_io(finish, notice, "failed")
    except Exception:
        # Telegram may have accepted it before a network timeout.
        await run_io(finish, notice, "uncertain")
        logger.warning("Codero message delivery uncertain for %s", notice.get("sale_id") or notice.get("payout_id"))
    else:
        await run_io(finish, notice, "sent", message_id=message.message_id)
    return True


def _finish_payout_notice(notice, status, **fields):
    (ledger().client.table("codero_payout_notices").update({"status": status, **fields})
     .eq("owner_id", _services.owner).eq("payout_id", notice["payout_id"]).eq("event", notice["event"])
     .eq("status", "sending").eq("claimed_at", notice["claimed_at"]).execute())


def _payout_notice_fields(notice, bot_username):
    number = notice["payout_id"]
    amount = f"{notice['amount']:,}"
    if notice["event"] == "requested":
        return _services.owner, {
            "text": (f"💸 طلب سحب كوديرو جديد #{number}\nالمبلغ {amount} د.ع\n"
                     f"المشارك {notice['member_id']}"),
            "reply_markup": _markup([[_button("مراجعة طلب السحب", f"owner:{number}")]]),
        }
    if notice["event"] != "paid":
        raise ValueError("Unknown payout event")
    amount = amount.translate(str.maketrans("0123456789,", "٠١٢٣٤٥٦٧٨٩٬"))
    return notice["member_id"], {
        "text": ("تم تحويل أرباحك بنجاح ✅\n\n"
                 f"💰 المبلغ {amount} دينار عراقي\n🧾 رقم الطلب #{number}\n💳 طريقة التحويل ماستر كارد\n\n"
                 "شكراً لمساهمتك ويانا بحملة كوديرو 🌿\n"
                 "استمر بمشاركة كودك حتى تحصل على أرباح أكثر.\n\n"
                 f'<a href="https://t.me/{bot_username}?start={SHARE_START}">📨 افتح رسالة المشاركة</a>'),
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }


@background_job
async def deliver_payout_notices(context, payout_id=None):
    # Claim immediately after a commit. The scheduled worker also covers restarts.
    try:
        for _ in range(1 if payout_id is not None else 5):
            notice = await run_io(lambda: _rpc("claim_payout_notice", p_id=payout_id))
            if not notice:
                return
            recipient, fields = _payout_notice_fields(notice, context.bot.username)
            if not await _send_notice(context, notice, recipient, fields, _finish_payout_notice):
                return
    except Exception as exc:
        if getattr(exc, "code", None) == "PGRST202":
            if payout_id is not None:
                logger.warning("Install supabase_codero_payout_notices.sql for payout messages")
        else:
            logger.exception("Could not deliver Codero payout notice")


def _member(user_id):
    rows = _rows("members").eq("user_id", user_id).limit(1).execute().data
    return rows[0] if rows else None


def pending_code(customer_id):
    if _services is None or customer_id is None:
        return None
    try:
        return _rpc("quote", p_customer=customer_id)
    except Exception as exc:
        if getattr(exc, "code", None) == "PGRST202":
            return None
        raise FinanceError("تعذر التحقق من كوديرو. أعد فتح البطاقة بعد قليل.") from exc


def amounts(price):
    price = money(price)
    discount = price // 5
    payable = price - discount
    return discount, payable, payable // 5


def apply_to_income(state):
    if state.get("kind") != "sale" or state.get("correction_of") or not state.get("sales"):
        raise FinanceError("اختَر منتجاً وسعره أولاً حتى تستخدم كوديرو.")
    if state.get("credit_used") or state.get("settlements"):
        raise FinanceError("عملية كوديرو تحتاج دفعة كاملة مستقلة عن الدين والرصيد.")
    code = pending_code(state.get("customer_id"))
    if not code:
        raise FinanceError("ماكو كود كوديرو فعّال ومثبت لهذا الزبون، أو سبق أن استخدمه.")
    price = money(state["sales"])
    discount, payable, _ = amounts(price)
    if discount <= 0:
        raise FinanceError("المبلغ أقل من الحد اللازم لاحتساب الخصم بالدينار.")
    state.update(codero_code=code, codero_price=price, sales=payable, difference=None)


def remove_from_income(state):
    if state.pop("codero_code", None):
        state.update(sales=state.pop("codero_price"), difference=None)


def validate_income(state):
    if (state.get("kind") != "sale" or state.get("credit_used") or state.get("settlements")
            or state.get("difference") or state.get("correction_of")
            or sum(p["amount"] for p in state.get("payments", [])) != amounts(state["codero_price"])[1]):
        raise FinanceError("قبض كوديرو يحتاج كامل السعر المخفّض من الخزائن، بدفعة واحدة وبدون دين أو رصيد.")


def _button(label, action):
    from telegram import InlineKeyboardButton
    return InlineKeyboardButton(label, callback_data="codero:" + action)


def _url(label, url):
    from telegram import InlineKeyboardButton
    return InlineKeyboardButton(label, url=url)


def _markup(rows):
    from telegram import InlineKeyboardMarkup
    return InlineKeyboardMarkup(rows)


def _home():
    return _markup([[_button("كوديرو | Codero", "home")]])


def _products():
    return [p for p in _services.products() if p.get("is_active")]


def discounted_product_message(plans):
    visible = [plan for plan in plans if plan.get("is_active") and plan.get("show_to_customers", True)]
    if not visible:
        return None

    def discounted_price(plan):
        _, payable, _ = amounts(plan["price"])
        return f"مع خصم ٢٠٪ يصير {payable:,} د.ع"

    if len(visible) == 1:
        return discounted_price(visible[0])
    return "\n".join(
        f"{split_plan_display_names(plan['name'])[0]} — {discounted_price(plan)}"
        for plan in visible
    )


def split_owner_discount_shortcut(text):
    """Recognize an explicit manual quote without claiming a referral."""
    normalized = normalize_arabic_text(text)
    match = re.fullmatch(r"(.+?)\s+(?:كوديرو|codero)", normalized)
    return (match[1], True) if match else (text, False)


def customer_discount_quote(customer_id, plans):
    try:
        if pending_code(customer_id):
            return discounted_product_message(plans)
    except FinanceError:
        logger.exception("Could not verify Codero discount for catalog reply")
    return None


async def _show_offers(message, *, heading=""):
    products = await run_io(_products)
    prompt = "اختَر منتج حتى تشوف الباقات والأسعار." if products else "المنتجات ما ظهرت حالياً. جرّب بعد شوي."
    await message.reply_text(
        f"{heading}\n\n{prompt}" if heading else prompt,
        reply_markup=_markup([[_button(p["name"], f"offer:{p['id']}")] for p in products]
                             + [[_button("رجوع", "home")]]),
    )


async def show_codero_home(message, user_id):
    member = await run_io(lambda: _member(user_id))
    if member:
        rows = [[_button("كودي ورابطي", "share"), _button("رصيدي", "balance")]]
    else:
        rows = [[_button("أوافق وانضم", "join")]]
    await message.reply_text(
        "<b>كوديرو من MedBox 🌿</b>\n\n"
        "هي حملة ترويجية لمنتجاتنا تحصل من خلالها على نسبة لكل زبون ياتي من خلالك بالكود الذي ستحصل عليه\n"
        "كل ما عليك هو مشاركة الكود مع اصدقائك وبدورهم سيحصلون على تخفيض بنسبة 20% "
        "ولكن ضروري ارسالهم للكود وعند شرائهم لاي منتج ستحصل على نسبة 20% من كل شخص يشتري منتجا منا\n"
        "وتستطيع معرفة نسبة رصيدك من خلال البوت\n"
        "علما ان اقل مبلغ يمكنك سحبه هو 5 الف دينار عراقي.",
        parse_mode="HTML",
        reply_markup=_markup(rows),
    )


async def _show_balance(message, user_id):
    try:
        balance = await run_io(lambda: _rpc("balance", p_user=user_id))
        current = await run_io(lambda: _rows("payouts").eq("member_id", user_id)
                               .in_("status", ["pending", "processing"]).limit(1).execute().data)
        if balance is None or current is None:
            raise ValueError("Missing Codero balance or payout result")
    except Exception:
        logger.exception("Could not load Codero balance")
        await message.reply_text("تعذر عرض رصيدك حالياً، جرّب مرة ثانية بعد قليل.", reply_markup=_home())
        return
    rows = []
    if current:
        await _show_payout(message, current[0], owner=False)
    elif balance >= 5000:
        rows.append([_button("اسحب الرصيد المتاح", "withdraw")])
    rows.append([_button("رجوع", "home")])
    await message.reply_text(f"رصيدك المتاح {balance:,} د.ع\nأقل مبلغ للسحب ٥٬٠٠٠ د.ع.",
                             reply_markup=_markup(rows))


async def _show_share(message, member):
    if not member or not member["active"]:
        await message.reply_text("كودك مو فعّال حالياً.", reply_markup=_home())
        return
    code = member["code"]
    link = support_referral_url(_services.support_url, code)
    support_username = urlsplit(_services.support_url).path.strip("/")
    channel_link = f'\n\n<a href="{escape(_services.channel_url)}">انضم إلى قناة MedBox</a>' if _services.channel_url else ""
    await message.reply_text(
        "شارك الرسالة التالية أو اكتب أي رسالة تحب، المهم تضمّن رابط الإحالة أو الكود.",
        reply_markup=_markup([[_button("رجوع", "home")]]),
    )
    await message.reply_text(
        "<b>خصم بنسبة 20% على أي اشتراك دراسي من متجر Medbox Pro</b>\n"
        "يشمل اشتراكات ChatGPT وGoodnote وتطبيق التفريغ الدراسي Scripta.\n\n"
        "للاستفادة من الخصم اضغط على الرابط أدناه:\n"
        f'<a href="{escape(link)}">Medbox Pro</a>\n\n'
        f"أو أرسل الكود <code>{escape(code)}</code> إلى المعرّف التالي:\n"
        f"@{escape(support_username)}{channel_link}",
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


async def customer_start(message, context, user_id):
    payload = context.args[0] if context.args else ""
    if payload == SHARE_START:
        await _show_share(message, await run_io(_member, user_id))
        return
    if payload == BALANCE_START:
        await _show_balance(message, user_id)
        return
    if payload.startswith("ref_"):
        code = payload.removeprefix("ref_") + SUFFIX
        if CODE.fullmatch(code):
            await customer_code(message, user_id, code, business=False)
            return
    await show_codero_home(message, user_id)


def support_referral_url(support_url, code):
    return _support_draft_url(support_url, code)


def _support_draft_url(support_url, text):
    url = urlsplit(support_url)
    params = dict(parse_qsl(url.query, keep_blank_values=True))
    params.pop("profile", None)
    params["text"] = text
    return urlunsplit(url._replace(query=urlencode(params)))


SUPPORT_WELCOME = (
    "أهلاً وسهلاً بكم في متجر مدبوكس 🌿\n\n"
    "تتوفر الكثير من الاشتراكات لتطبيقات الذكاء الاصطناعي منها ChatGPT، "
    "وتطبيقات الكتابة مثل Goodnote وFreenote.\n"
    "ولا ننسى تطبيقنا المبدع Scripta، واللي يُستخدم لتفريغ محاضرات الدكاترة، "
    "والعديد من الاشتراكات الأخرى.\n\n"
    "مع خصم 20% على أي منتج تريد، علماً أن الخصم لمرة واحدة."
)


async def customer_code(message, user_id, text, *, business):
    if not _services or not CODE.fullmatch(text.strip()):
        return False
    try:
        status = await run_io(lambda: _rpc("claim", p_user=user_id, p_code=text.strip().lower()))
        heading = {
            "ok": "تم تثبيت كود كوديرو. خصمك ٢٠٪ على عملية شراء واحدة عند الدفع الكامل.",
            "used": "سبق استخدمت خصم كوديرو.",
            "locked": "عندك كود كوديرو مثبت بالفعل.",
            "self": (
                "هذا الكود مخصص للناس اللي تحيلهم\n"
                "شاركه وتحصل نسبة عن كل شخص يشترك\n"
                "وهو بدوره يحصل على تخفيض 20%"
            ),
            "invalid": "ما لكيت كود كوديرو فعّال بهالاسم.",
        }[status]
        if business:
            await message.reply_text(SUPPORT_WELCOME if status == "ok" else heading)
        elif status not in {"ok", "locked"}:
            await message.reply_text(heading)
        else:
            await _show_offers(message, heading=heading)
    except Exception:
        logger.exception("Could not process a Codero referral")
        await message.reply_text("تعذر عرض كوديرو حالياً. جرّب بعد شوي.")
    return True


def _payout(user_id, action, payout_id=None, amount=None, key=None):
    ledger().require_active()
    return _rpc("payout", p_user=user_id, p_action=action, p_id=payout_id, p_amount=amount, p_key=key)


async def _show_payout(message, request, *, owner):
    number, status = request["id"], request["status"]
    title = f"طلب سحب كوديرو #{number}\nالمبلغ {request['amount']:,} د.ع\n{STATUSES[status]}"
    rows = []
    if owner:
        title += f"\nالمشارك {request['member_id']}"
        if status == "pending":
            rows.append([_button("بدء التحويل", f"begin:{number}"), _button("رفض الطلب", f"cancelowner:{number}")])
        elif status == "processing":
            title += "\nشيّك كشف الماستر إذا انقطع الاتصال أو سبق حاولت التحويل. أكّد بعد ما ينجح التحويل."
            rows.append([_button("حوّلت وأثبتها", f"confirm:{number}"), _button("رفض بعد التحقق", f"rejectcheck:{number}")])
    else:
        if status == "pending":
            rows.append([_button("إلغاء طلب السحب", f"cancel:{number}")])
        if status in {"pending", "processing"}:
            title += "\nتواصل ويا الدعم وأرسل رقم الطلب ورقم بطاقة الماستر للاستلام فقط."
            draft = (f"السلام عليكم، عندي طلب سحب كوديرو #{number}\n"
                     f"المبلغ {request['amount']:,} د.ع\nرقم بطاقة الماستر للاستلام ")
            rows.append([_url("أرسل بيانات الاستلام للدعم", _support_draft_url(_services.support_url, draft))])
        rows.append([_button("كوديرو", "home")])
    await message.reply_text(title, reply_markup=_markup(rows) if rows else None)


async def owner_panel(update, context):
    if (not _services or update.effective_user.id != _services.owner
            or update.effective_chat.type != "private"):
        return
    try:
        payouts, members = await run_io(lambda: (
            _rows("payouts").in_("status", ["pending", "processing"]).order("id").limit(25).execute().data,
            _rows("members").order("joined_at", desc=True).limit(25).execute().data,
        ))
    except Exception:
        logger.exception("Could not read Codero owner panel")
        await update.message.reply_text("تعذر فتح كوديرو. تأكد من تثبيت ملف SQL بالمشروع.")
        return
    public_bot = await context.bot.get_me()
    text = f"كوديرو — الإدارة\nرابط زر المنشور\nhttps://t.me/{public_bot.username}?start=codero\n\nرابط الرصيد والسحب\nhttps://t.me/{public_bot.username}?start={BALANCE_START}\n\nآخر المسجلين\n" + (
        "\n".join(f"{m['user_id']} · {m['code']}" for m in members) or "ماكو بعد")
    text += "\n\nطلبات السحب المفتوحة"
    rows = [[_button(f"#{p['id']} · {p['amount']:,} د.ع · {STATUSES[p['status']]}", f"owner:{p['id']}")] for p in payouts]
    rows.insert(0, [_button("👥 المشاركون وأرصدتهم", "members_open")])
    rows.append([_button("معاينة واجهة الزبون", "home")])
    await update.message.reply_text(text, reply_markup=_markup(rows))


def _owner_member_page(page):
    offset = page * MEMBERS_PER_PAGE
    members = (_rows("members").order("joined_at", desc=True).order("user_id")
               .range(offset, offset + MEMBERS_PER_PAGE).execute().data)
    balances = [(member, _rpc("balance", p_user=member["user_id"])) for member in members[:MEMBERS_PER_PAGE]]
    return balances, len(members) > MEMBERS_PER_PAGE


async def _show_owner_members(message, page, *, open_list=False):
    balances, has_next = await run_io(_owner_member_page, page)
    if not balances:
        text = "ماكو مشاركين بكوديرو بعد." if page == 0 else "ماكو مشاركين بهالصفحة."
    else:
        entries = [
            f"{member['code']}\nمعرّف تليگرام {member['user_id']}"
            + ("" if member["active"] else " · غير فعّال")
            + f"\nالمتاح للسحب {balance:,} د.ع"
            for member, balance in balances
        ]
        text = f"👥 المشاركون بكوديرو · صفحة {page + 1}\n\n" + "\n\n".join(entries)
    navigation = []
    if page:
        navigation.append(_button("◀️ السابق", f"members:{page - 1}"))
    if has_next:
        navigation.append(_button("التالي ▶️", f"members:{page + 1}"))
    send = message.reply_text if open_list else message.edit_text
    await send(text, reply_markup=_markup([navigation]) if navigation else None)


async def _handle_callback(query, context):
    message = query.message
    user = query.from_user
    action, _, argument = query.data.removeprefix("codero:").partition(":")
    if action in {"members_open", "members"}:
        if user.id != _services.owner:
            return
        if action == "members_open":
            await _show_owner_members(message, 0, open_list=True)
        elif re.fullmatch(r"[0-9]{1,6}", argument):
            await _show_owner_members(message, int(argument))
    elif action in {"home", "products", "product"}:
        await show_codero_home(message, user.id)
    elif action in {"join", "share"}:
        member = await run_io(lambda: _rpc("join", p_user=user.id, p_username=user.username)) if action == "join" else await run_io(lambda: _member(user.id))
        await _show_share(message, member)
    elif action in {"offer", "offers"}:
        if not await run_io(lambda: pending_code(user.id)):
            await show_codero_home(message, user.id)
            return
        if action == "offers":
            await _show_offers(message)
            return

        def product_plans():
            product = next((item for item in _products() if str(item["id"]) == argument), None)
            return product, [p for p in _services.plans(argument) if p.get("is_active")] if product else []
        product, plans = await run_io(product_plans)
        regular_price = format_customer_catalog_reply(product, plans) if product else None
        if not regular_price:
            await message.reply_text("ماكو باقات بأسعار محددة لهذا المنتج حالياً.", reply_markup=_home())
            return
        buttons = [[_url("أطلب من الدعم", _services.support_url)], [_button("رجوع", "offers")]]
        await message.reply_text(regular_price, reply_markup=_markup(buttons))
        await message.reply_text(discounted_product_message(plans))
    elif action == "balance":
        await _show_balance(message, user.id)
    elif action == "withdraw":
        balance = await run_io(lambda: _rpc("balance", p_user=user.id))
        current = await run_io(lambda: _rows("payouts").eq("member_id", user.id).in_("status", ["pending", "processing"]).limit(1).execute().data)
        if current:
            await _show_payout(message, current[0], owner=False)
            return
        if balance < 5000:
            await message.reply_text("رصيدك المتاح أقل من ٥,٠٠٠ د.ع.", reply_markup=_home())
            return
        await message.reply_text(f"تريد تحجز {balance:,} د.ع للسحب على الماستر؟",
            reply_markup=_markup([[_button("تأكيد طلب السحب", f"request:{balance}"), _button("رجوع", "balance")]]))
    elif action in {"request", "cancel"}:
        request = await run_io(lambda: _payout(user.id, action, int(argument) if action == "cancel" else None,
                                                           int(argument) if action == "request" else None, message.message_id))
        if request:
            if action == "request" and request["status"] == "pending":
                await deliver_payout_notices(context, request["id"])
            await _show_payout(message, request, owner=False)
        else:
            await message.reply_text("تعذر حجز المبلغ. راجع رصيدك وطلباتك الحالية.", reply_markup=_home())
    elif action in {"owner", "begin", "confirm", "pay", "rejectcheck", "reject", "cancelowner"} and user.id == _services.owner:
        payout_id = int(argument)
        if action in {"confirm", "rejectcheck"}:
            text, label, next_action = (
                ("تأكد أن الحوالة وصلت فعلاً قبل تثبيت خصم الماستر.", "أكّد التحويل", "pay")
                if action == "confirm" else
                ("تأكد أن الحوالة ما انرسلت قبل تحرير المبلغ.", "حرّر المبلغ", "reject")
            )
            await message.reply_text(text, reply_markup=_markup([[_button(label, f"{next_action}:{payout_id}"),
                                                               _button("رجوع", f"owner:{payout_id}")]]))
            return
        request = await run_io(lambda: _payout(user.id, action, payout_id))
        if request:
            if action == "pay" and request["status"] == "paid":
                await deliver_payout_notices(context, request["id"])
            await _show_payout(message, request, owner=True)


async def handle_codero_callback(update, context):
    query = update.callback_query
    await query.answer()
    if not _services or query.message.chat.type != "private" or query.message.chat.id != query.from_user.id:
        return
    try:
        await _handle_callback(query, context)
    except FinanceError as exc:
        await query.message.reply_text(str(exc))
    except Exception:
        logger.exception("Codero action failed")
        await query.message.reply_text("تعذر إكمال الخطوة حالياً. افتح كوديرو وراجع الحالة قبل إعادة المحاولة.")


async def handle_codero_text(update, context):
    await customer_code(update.message, update.effective_user.id, update.message.text, business=False)
