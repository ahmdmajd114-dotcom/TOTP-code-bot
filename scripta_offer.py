"""Approved Scripta offer for Telegram customer conversations."""

from html import escape
import re

from intent_fallback import normalize_arabic_text


SCRIPTA_NAMES = ("scripta", "سكربتا", "سكريبتا")
SCRIPTA_SUPPORT_SOURCE = "scripta_support"
_NAME = rf"(?:{'|'.join(SCRIPTA_NAMES)})"
_DIRECT_INQUIRY = re.compile(
    rf"(?:(?:السلام عليكم|مرحبا|هلا)[،,]? )?"
    rf"(?:(?:(?:شنو|شكد|كم|اريد|عندكم)(?: سعر| اشتراك| باقات)?|سعر|اشتراك|باقات) )?"
    rf"(?:تطبيق )?{_NAME}"
    rf"(?: (?:شكد|بشكد|كم|متوفر|موجود))?[؟?!.]*"
)
SCRIPTA_OFFER_HTML = """<b>باقات الاشتراك بتطبيق سكربتا 🎧</b>

كل باقة مدتها <b>شهر</b>، وتگدر تجدّدها عند انتهائها.

<b>🟢 Go | للاستخدام الخفيف</b>
• السعر 5,000 دينار
• رصيد الباقة 5,000 نقطة

<b>🔵 Standard | للاستخدام المنتظم</b>
• السعر 10,000 دينار
• رصيد الباقة 12500 نقطة

<b>🟣 Plus | للاستخدام المكثّف</b>
• السعر 15,000 دينار
• رصيد الباقة 22000 نقطة

<b>شكد تستهلك كل دقيقة تفريغ؟</b>

• <b>الاقتصادي</b> — حوالي <b>3.33 نقطة بالدقيقة</b>. أقل كلفة، وقد تقل دقته بالمحاضرات العراقية.

• <b>المتوازن</b> — حوالي <b>5.83 نقطة بالدقيقة</b>. جودة عالية بكلفة أقل.

• <b>المتقدم</b> — حوالي <b>33.33 نقطة بالدقيقة</b>. أعلى دقة للمحاضرات العراقية.

*الأرقام تقريبية."""
SCRIPTA_OFFER_TEXT = re.sub(r"</?b>", "", SCRIPTA_OFFER_HTML)


def is_scripta(product):
    return normalize_arabic_text(str(product.get("name") or "")) in SCRIPTA_NAMES


def is_direct_scripta_inquiry(text):
    return bool(_DIRECT_INQUIRY.fullmatch(normalize_arabic_text(text)))


def telegram_offer_text(text):
    """Apply bold styling to the approved text, preserving any attached greeting."""
    if SCRIPTA_OFFER_TEXT not in text:
        return {"text": text}
    return {
        "text": escape(text).replace(escape(SCRIPTA_OFFER_TEXT), SCRIPTA_OFFER_HTML),
        "parse_mode": "HTML",
    }
