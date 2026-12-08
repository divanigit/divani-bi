# -*- coding: utf-8 -*-
"""
app.py — Divani BI server (Render web service)
==============================================
Mobile-first agents-performance dashboard over Priority ERP data.

- Serves index.html behind a branded /login page (signed session cookie).
- /api/meta   — data coverage (min/max dates) + last sync time.
- /api/range  — order data for a date range (line-level up to ~3 months,
                agent-level aggregates beyond), queried from Supabase.
- /api/refresh — manual "refresh now" (rate-limited), pulls today+yesterday
                from Priority OData into Supabase.
- Background thread: every REFRESH_MINUTES pulls today+yesterday;
  nightly (~03:10 Israel) re-pulls the last 120 days to catch
  retroactive edits/cancellations, plus one older 90-day slice per night
  (deep_rotate) so a cancellation entered long after the order date is
  not lost to אחוז ביטולים, which buckets by order date.
  The same thread also takes ONE website price snapshot a day at 04:00 Israel
  (bi_web_prices) — the expected price that price control compares orders against.

Env (set in Render, never committed):
    DASH_PASS, SUPABASE_URL, SUPABASE_SECRET_KEY,
    PRI_USER, PRI_PASS, PRI_BASE, REFRESH_MINUTES (optional, default 15)
"""
import base64
import datetime as dt
import gzip
import hashlib
import hmac
import json
import secrets
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               RedirectResponse, Response)

import regions
import voicenter as vc   # מרכזיית ווייסנטר → bi_calls (דורון, 2.12.2026)
import calls_board as cb  # המסך /calls: וואטסאפ וטלפון לפי סניף (דורון, 3.12.2026)
import site_cost
import xlsx

HERE = os.path.dirname(os.path.abspath(__file__))
INDEX = os.path.join(HERE, "index.html")
IL = ZoneInfo("Asia/Jerusalem")

DASH_PASS = os.environ.get("DASH_PASS", "")
DASH_PASS_ADMIN = os.environ.get("DASH_PASS_ADMIN", "")  # Doron's personal password
DASH_PASS_ASK2 = os.environ.get("DASH_PASS_ASK2", "")  # Haim: ask-enabled personal password
DASH_PASS_DOV = os.environ.get("DASH_PASS_DOV", "")  # Dov (operations mgr): own credential, regular view access
DASH_PASS_SHARON = os.environ.get("DASH_PASS_SHARON", "")  # Sharon: own credential, regular view access
DASH_PASS_ITAMAR = os.environ.get("DASH_PASS_ITAMAR", "")  # Itamar: own credential, owner rights
DASH_PASS_RACHEL = os.environ.get("DASH_PASS_RACHEL", "")  # רחל (כספים ועיצוב): own credential, owner rights (דורון, שאלה 114, 27.9.2026)
DASH_PASS_IDO = os.environ.get("DASH_PASS_IDO", "")  # עידו אהרון: regular view, without any profit figure
DASH_PASS_YOATZ = os.environ.get("DASH_PASS_YOATZ", "")  # חברת היועצים המלווה (MVP): own credential, regular view access, no owner/ask rights (דורון, 12.10.2026)
DASH_PASS_ROM = os.environ.get("DASH_PASS_ROM", "")  # רום (הזמנות האתר): תצוגה רגילה + חיפוש הזמנה (דורון, שאלה 119, 29.10.2026)
DASH_PASS_KEREN = os.environ.get("DASH_PASS_KEREN", "")  # קרן (ספקית האתר): רק בריאות האתר + קלריטי, בלי שמות לקוחות (דורון, 20.10.2026)
DASH_PASS_KFIR = os.environ.get("DASH_PASS_KFIR", "")  # כפיר (דיגיטאץ'): בריאות האתר בלבד, סיסמה אישית (הבקשה, 12.11.2026)
DASH_PASS_EYAL = os.environ.get("DASH_PASS_EYAL", "")  # אייל (דיגיטאץ'): בריאות האתר בלבד, סיסמה אישית (הבקשה, 12.11.2026)
DASH_PASS_DGS_EYAL = os.environ.get("DASH_PASS_DGS_EYAL", "")  # אייל (דיגיטאץ'): מסך המכירות הנפרד /digitouch בלבד, שם משתמש eyal (הבקשה, 7.12.2026)
DASH_PASS_DGS_ADI = os.environ.get("DASH_PASS_DGS_ADI", "")  # עדי (דיגיטאץ'): מסך המכירות הנפרד /digitouch בלבד, שם משתמש adi (הבקשה, 7.12.2026)
CLARITY_TOKEN = os.environ.get("CLARITY_TOKEN", "")  # Microsoft Clarity → Settings → Data export → API token
OWL_CART_SECRET = os.environ.get("OWL_CART_SECRET", "")  # לכידת עגלות מהאתר: חתימת HMAC משותפת עם התוסף
HEALTH_SHARE_TOKEN = os.environ.get("HEALTH_SHARE_TOKEN", "")  # קישור בריאות האתר לדיגיטאץ' — טוקן נפרד, מסך אחד בלבד, בלי שום גישה לינשוף
VOICENTER_API_CODE = os.environ.get("VOICENTER_API_CODE", "")  # קוד הגישה ל-Call Log API של ווייסנטר. ריק = משיכת השיחות כבויה (דורון מדביק ב-Render, 2.12.2026)
VOICENTER_BACKFILL_FLOOR = os.environ.get("VOICENTER_BACKFILL_FLOOR", "2019-01-01")  # עד לאן אחורה טוענים היסטוריה
GLASSIX_ALERT_TOKEN = os.environ.get("GLASSIX_ALERT_TOKEN", "")  # בקרת גלסיקס → "דוח נשלח למייל" לפס האדום של דורון בלבד (16.11.2026). ריק = נקודת הקצה כבויה
if not HEALTH_SHARE_TOKEN and OWL_CART_SECRET:
    # אין צורך במשתנה סביבה נוסף: הטוקן נגזר מ-OWL_CART_SECRET בגזירה חד-כיוונית
    # (לא ניתן לשחזר ממנו את הסוד). יציב בין דיפלויים. לסובב: להגדיר HEALTH_SHARE_TOKEN במפורש.
    HEALTH_SHARE_TOKEN = hmac.new(OWL_CART_SECRET.encode("utf-8"), b"health-share-v1", hashlib.sha256).hexdigest()[:32]
SB_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SB_KEY = os.environ.get("SUPABASE_SECRET_KEY", "")
PRI_USER = os.environ.get("PRI_USER", "")
PRI_PASS = os.environ.get("PRI_PASS", "")
PRI_BASE = os.environ.get("PRI_BASE", "").rstrip("/")
REFRESH_MINUTES = max(5, int(os.environ.get("REFRESH_MINUTES", "15") or 15))

COOKIE_NAME = "dvbi_session"
MAX_LINE_SPAN_DAYS = 92
# כמה ימים אחורה מרענן סנכרון הקבלות של רבע השעה. חייב לשבת כאן ולא ליד שאר
# קבועי הקבלות: הרפרשר עולה כחוט באמצע קריאת המודול, ומשתמש בו לפני שהשורות
# שבהמשך הקובץ בכלל רצו. ההסבר למה עשרה ולא יומיים נמצא ב-_refresher.
RC_AUTO_DAYS = 10

ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
ASK_MODEL = os.environ.get("ASK_MODEL", "claude-sonnet-5")
# pricing for the live cost indicator (USD per million tokens; override via env
# if the model/pricing changes) + USD->ILS rate
ASK_PRICE_IN = float(os.environ.get("ASK_PRICE_IN", "3.0"))
ASK_PRICE_OUT = float(os.environ.get("ASK_PRICE_OUT", "15.0"))
ASK_USD_ILS = float(os.environ.get("ASK_USD_ILS", "3.7"))

app = FastAPI(title="Divani BI", docs_url=None, redoc_url=None, openapi_url=None)

_state = {"last_sync": None, "last_rc": None, "last_manual": 0.0, "minmax": None,
          "minmax_at": 0.0, "pending": [], "pending_at": None, "slip_halt": None,
          "last_web": None, "last_prices": None, "last_pulse": None,
          "last_weborders": None, "last_calls": None}


# ---------- auth ----------

def _session_token() -> str:
    return hmac.new(DASH_PASS.encode("utf-8"), b"divani-bi-session-v1", hashlib.sha256).hexdigest()


def _admin_token() -> str:
    # keyed on the ADMIN password: the code is public, so a manager knowing the
    # shared password must not be able to derive this cookie value
    return hmac.new(DASH_PASS_ADMIN.encode("utf-8"), b"divani-bi-admin-v1", hashlib.sha256).hexdigest()


def _itamar_token() -> str:
    # Owner rights, but keyed on his own password rather than Doron's, so that
    # clearing DASH_PASS_ITAMAR ends his session instead of leaving him holding
    # a cookie identical to the admin one.
    return hmac.new(DASH_PASS_ITAMAR.encode("utf-8"), b"divani-bi-itamar-v1",
                    hashlib.sha256).hexdigest()


def _rachel_token() -> str:
    # Same shape as Itamar: owner rights, keyed on her own password.
    return hmac.new(DASH_PASS_RACHEL.encode("utf-8"), b"divani-bi-rachel-v1",
                    hashlib.sha256).hexdigest()


def _ask2_token() -> str:
    return hmac.new(DASH_PASS_ASK2.encode("utf-8"), b"divani-bi-ask2-v1", hashlib.sha256).hexdigest()


def _ido_token() -> str:
    # keyed on his own password, so the shared password cannot produce this cookie
    return hmac.new(DASH_PASS_IDO.encode("utf-8"), b"divani-bi-ido-v1", hashlib.sha256).hexdigest()


def _yoatz_token() -> str:
    # keyed on the consultants' own password: clearing DASH_PASS_YOATZ ends their sessions
    return hmac.new(DASH_PASS_YOATZ.encode("utf-8"), b"divani-bi-yoatz-v1", hashlib.sha256).hexdigest()


def _rom_token() -> str:
    # מחיקת DASH_PASS_ROM ב-Render מנתקת את רום מיד
    return hmac.new(DASH_PASS_ROM.encode("utf-8"), b"divani-bi-rom-v1", hashlib.sha256).hexdigest()


def _dov_token() -> str:
    # דב (מנהל תפעול) מקבל עוגייה משלו ולא את המשותפת, כדי שהשרת יוכל לפתוח לו
    # את "מי עובד בלייקי" בלי לפתוח אותו לכל מי שמחזיק בסיסמה המשותפת (הבקשה, 2.11.2026).
    # מחיקת DASH_PASS_DOV ב-Render מנתקת אותו מיד.
    return hmac.new(DASH_PASS_DOV.encode("utf-8"), b"divani-bi-dov-v1", hashlib.sha256).hexdigest()


def _sharon_token() -> str:
    # שרון מקבלת עוגייה משלה ולא את המשותפת (22.11.2026, דורון: "אפשר לפתוח לחיים שרון רום ודב"), כדי שהשרת
    # יוכל לפתוח לה את גלאסיקס בלי לפתוח אותו לכל מי שמחזיק בסיסמה המשותפת. מחיקת DASH_PASS_SHARON ב-Render מנתקת אותה מיד.
    return hmac.new(DASH_PASS_SHARON.encode("utf-8"), b"divani-bi-sharon-v1", hashlib.sha256).hexdigest()


def _kfir_token() -> str:
    # מחיקת DASH_PASS_KFIR ב-Render מנתקת את כפיר מיד
    return hmac.new(DASH_PASS_KFIR.encode("utf-8"), b"divani-bi-kfir-v1", hashlib.sha256).hexdigest()


def _eyal_token() -> str:
    # מחיקת DASH_PASS_EYAL ב-Render מנתקת את אייל מיד
    return hmac.new(DASH_PASS_EYAL.encode("utf-8"), b"divani-bi-eyal-v1", hashlib.sha256).hexdigest()


def _keren_token() -> str:
    # keyed on her own password: clearing DASH_PASS_KEREN ends her sessions
    return hmac.new(DASH_PASS_KEREN.encode("utf-8"), b"divani-bi-keren-v1", hashlib.sha256).hexdigest()


# בעלים יכול לראות את הינשוף בדיוק כמו קרן (דורון, 25.10.2026): כפתור "קרן" במסך הראשי
# שם עוגייה נפרדת. כל עוד היא קיימת, השרת מתייחס אליו כאל קרן לכל דבר — אותם שערים,
# אותו סינון — ולא כבעלים. העוגייה לבדה לא שווה כלום: בלי עוגיית בעלים אמיתית היא נבדקת ונזרקת.
PREVIEW_COOKIE = "dvbi_as"


def _is_doron(request: Request) -> bool:
    # כפתור "קרן" ותצוגת קרן — לדורון בלבד, לא לאיתמר ולא לרחל (דורון, 25.10.2026)
    tok = request.cookies.get(COOKIE_NAME, "")
    return bool(DASH_PASS_ADMIN) and hmac.compare_digest(tok, _admin_token())


def _keren_preview(request: Request) -> bool:
    return request.cookies.get(PREVIEW_COOKIE, "") == "keren" and _is_doron(request)


def _rom_preview(request: Request) -> bool:
    # דורון רואה את הינשוף בדיוק כמו רום (דורון, 1.11.2026): אותה עוגיית תצוגה, ערך "rom"
    return request.cookies.get(PREVIEW_COOKIE, "") == "rom" and _is_doron(request)


def _yoatz_preview(request: Request) -> bool:
    # דורון רואה את הינשוף בדיוק כמו סבינה והיועצים (דורון, 1.11.2026): אותה עוגיית תצוגה, ערך "yoatz"
    return request.cookies.get(PREVIEW_COOKIE, "") == "yoatz" and _is_doron(request)


def _dov_preview(request: Request) -> bool:
    # דורון רואה את הינשוף בדיוק כמו דב (הבקשה, 2.11.2026): אותה עוגיית תצוגה, ערך "dov"
    return request.cookies.get(PREVIEW_COOKIE, "") == "dov" and _is_doron(request)


def _sharon_preview(request: Request) -> bool:
    # דורון רואה את הינשוף בדיוק כמו שרון (22.11.2026): אותה עוגיית תצוגה, ערך "sharon"
    return request.cookies.get(PREVIEW_COOKIE, "") == "sharon" and _is_doron(request)


def _digi_preview(request: Request) -> bool:
    # הבעלים רואה את הינשוף בדיוק כמו כפיר ואייל (הבקשה, 12.11.2026): אותה עוגיית תצוגה, ערך "digi"
    return request.cookies.get(PREVIEW_COOKIE, "") == "digi" and _is_doron(request)


def _digi_who(request: Request) -> str:
    """כפיר או אייל מדיגיטאץ' (או ריק). לכל אחד סיסמה ועוגייה משלו, כדי שיומן הכניסות
    יידע מי נכנס, ואפשר יהיה לנתק אחד בלי השני."""
    tok = request.cookies.get(COOKIE_NAME, "")
    if DASH_PASS_KFIR and hmac.compare_digest(tok, _kfir_token()):
        return "כפיר"
    if DASH_PASS_EYAL and hmac.compare_digest(tok, _eyal_token()):
        return "אייל"
    return ""


def _is_digi(request: Request) -> bool:
    """דיגיטאץ' (כפיר, אייל): מסך בריאות האתר בלבד, צפייה בלבד. השער _dg_gate חוסם כל דבר אחר."""
    return _digi_preview(request) or bool(_digi_who(request))


# ---------- דיגיטאץ' — מסך המכירות הנפרד (/digitouch) ----------
# הבקשה, 7.12.2026: "ממשק לדיגיטאץ' עם שני משתמשים אייל ועדי כולל משתמש וסיסמה של 15 תווים ... רק
# מכירות ... לפי סוכנים לפי סניפים לפי מוצרים ורק עם שם פרטי של הלקוח וללא סימנים מזהים אחרים",
# נפרד מהינשוף: כניסה משלו (שם משתמש + סיסמה), עוגייה משלו, ושער (_dgs_gate) שמשאיר את מי שמחזיק
# בה בתוך /digitouch בלבד. העוגייה הזאת אינה _logged_in בשום מסלול אחר של הינשוף.
DGS_COOKIE = "dvbi_dgs"
DGS_NAMES = {"eyal": "אייל", "adi": "עדי"}
DGS_VAT = 0.18                 # מע"מ 18% מ-1.1.2025; המסך מראה הזמנות מ-1.1.2026 בלבד, ולכן שיעור אחד
DGS_FIRST = dt.date(2026, 1, 1)


def _dgs_pass(user: str) -> str:
    return {"eyal": DASH_PASS_DGS_EYAL, "adi": DASH_PASS_DGS_ADI}.get(user, "")


def _dgs_token(user: str) -> str:
    # מפתח = הסיסמה של אותו אדם: מחיקת DASH_PASS_DGS_<שם> ב-Render מנתקת אותו מיד
    return hmac.new(_dgs_pass(user).encode("utf-8"), ("divani-bi-dgs-" + user + "-v1").encode("utf-8"),
                    hashlib.sha256).hexdigest()


def _dgs_who(request: Request) -> str:
    """אייל או עדי (או ריק). לכל אחד סיסמה ועוגייה משלו, כדי שיומן הכניסות יידע מי נכנס
    ואפשר יהיה לנתק אחד בלי השני."""
    tok = request.cookies.get(DGS_COOKIE, "")
    if not tok:
        return ""
    for user, label in DGS_NAMES.items():
        if _dgs_pass(user) and hmac.compare_digest(tok, _dgs_token(user)):
            return label
    return ""


def _dgs_preview(request: Request) -> bool:
    # הבעלים רואה את המסך בדיוק כמו אייל ועדי: אותה עוגיית תצוגה, ערך "digisales"
    return request.cookies.get(PREVIEW_COOKIE, "") == "digisales" and _is_doron(request)


def _is_dgs(request: Request) -> bool:
    return _dgs_preview(request) or bool(_dgs_who(request))


def _preview_label(request: Request) -> str:
    """שם התצוגה שהבעלים נמצא בה עכשיו, או ריק."""
    if _keren_preview(request):
        return "קרן"
    if _rom_preview(request):
        return "רום"
    if _yoatz_preview(request):
        return "סבינה"
    if _dov_preview(request):
        return "דב"
    if _sharon_preview(request):
        return "שרון"
    if _digi_preview(request):
        return "כפיר ואייל"
    if _dgs_preview(request):
        return "אייל ועדי (מכירות)"
    return ""


def _is_keren(request: Request) -> bool:
    if _keren_preview(request):
        return True
    if not DASH_PASS_KEREN:
        return False
    tok = request.cookies.get(COOKIE_NAME, "")
    return hmac.compare_digest(tok, _keren_token())


def _is_yoatz(request: Request) -> bool:
    if _yoatz_preview(request):
        return True
    if not DASH_PASS_YOATZ:
        return False
    tok = request.cookies.get(COOKIE_NAME, "")
    return hmac.compare_digest(tok, _yoatz_token())


def _is_rom(request: Request) -> bool:
    if _rom_preview(request):
        return True
    if not DASH_PASS_ROM:
        return False
    tok = request.cookies.get(COOKIE_NAME, "")
    return hmac.compare_digest(tok, _rom_token())


def _is_dov(request: Request) -> bool:
    if _dov_preview(request):
        return True
    if not DASH_PASS_DOV:
        return False
    tok = request.cookies.get(COOKIE_NAME, "")
    return hmac.compare_digest(tok, _dov_token())


def _is_sharon(request: Request) -> bool:
    if _sharon_preview(request):
        return True
    if not DASH_PASS_SHARON:
        return False
    tok = request.cookies.get(COOKIE_NAME, "")
    return hmac.compare_digest(tok, _sharon_token())


def _can_gx(request: Request) -> bool:
    """גלאסיקס בינשוף (עמודת גלאסיקס בסוכנים, "גלאסיקס בלבד" בסניפים, משפך גלאסיקס): הבעלים, חיים, שרון, רום ודב
    (דורון, 22.11.2026 00:1x: "אפשר לפתוח לחיים שרון רום ודב"). לא הסיסמה המשותפת, לא עידו, לא קרן, לא היועצים."""
    return (_is_admin(request) or _is_ask2(request) or _is_sharon(request)
            or _is_rom(request) or _is_dov(request))


def _can_see_likey(request: Request) -> bool:
    """מי עובד בלייקי: הבעלים, ודב (הבקשה, 2.11.2026). ניהול החשבונות והסיסמאות
    של לייקי נשאר לבעלים בלבד."""
    return _is_admin(request) or _is_dov(request)


def _can_ops(request: Request) -> bool:
    """ינשוף גיבור (אגף התפעול): הבעלים דורון, ודב מנהל התפעול (הבקשה, 2.11.2026 ערב) —
    כדי שדב ישחק ויגיד מה חסר, מה טוב ומה מיותר. הסברים ושאלות פתוחות נשארים לבעלים."""
    if _is_dov(request):
        return True
    return _is_doron(request) and request.cookies.get(PREVIEW_COOKIE, "") in ("", "dov")


def _ops_owner(request: Request) -> bool:
    """הסברים, האפיון והשאלות הפתוחות במסך: רק דורון, ולא כשהוא רואה כמו דב."""
    return _is_doron(request) and not request.cookies.get(PREVIEW_COOKIE, "")


def _can_search_orders(request: Request) -> bool:
    """חיפוש הזמנה: בעלים, ורום (דורון, שאלה 119, 29.10.2026). רום מקליד את הזמנות האתר
    בפריוריטי ורואה שם את פרטי הלקוח ממילא."""
    return _is_admin(request) or _is_rom(request)


def _can_reports(request: Request) -> bool:
    """ממשק הדוחות: בעלים, ורום (דורון, 4.11.2026 ערב: "תפתח את זה גם לרום"). רום רואה
    ממילא את פרטי הלקוח בחיפוש ההזמנות, ודוח הקבלות הוא אותם לקוחות."""
    return _is_admin(request) or _is_rom(request)


def _can_calls(request: Request) -> bool:
    """המסך "וואטסאפ וטלפון לפי סניף" (/calls): דורון, חיים, רום, דב ושרון — בדיוק הרשימה שניתנה בתשובה
    לשאלה 16 (3.12.2026 14:30: "אני חיים רום דב שרון"). לא איתמר, לא רחל, לא הסיסמה המשותפת, לא עידו,
    לא היועצים, לא קרן ולא דיגיטאץ'. כשדורון רואה את הינשוף כמו מישהו אחר (העין) — לפי אותו אדם.
    כל שינוי נעשה כאן, במקום אחד: הדף, ה-API, שורת התפריט והגוש בלוח הראשי נשענים כולם על הפונקציה הזו."""
    if _is_ask2(request) or _is_rom(request) or _is_dov(request) or _is_sharon(request):
        return True
    return _is_doron(request) and not request.cookies.get(PREVIEW_COOKIE, "")


def _is_noprofit(request: Request) -> bool:
    # קרן רואה מחזורים בלי רווח, בדיוק כמו עידו (דורון, 25.10.2026)
    if _is_keren(request):
        return True
    if not DASH_PASS_IDO:
        return False
    tok = request.cookies.get(COOKIE_NAME, "")
    return hmac.compare_digest(tok, _ido_token())


def _is_ask2(request: Request) -> bool:
    if not DASH_PASS_ASK2:
        return False
    tok = request.cookies.get(COOKIE_NAME, "")
    return hmac.compare_digest(tok, _ask2_token())


def _can_ask(request: Request) -> bool:
    return _is_admin(request) or _is_ask2(request)


def _is_admin(request: Request, raw: bool = False) -> bool:
    # Two credentials carry owner rights, each with its own cookie value. The
    # empty check per entry is not decoration: an unset env var would otherwise
    # produce a real digest of the empty key, and anyone able to compute it
    # would be an owner.
    # raw=True: מי הוא באמת, גם כשהוא כרגע רואה את הינשוף כמו קרן
    if not raw and request.cookies.get(PREVIEW_COOKIE, "") in ("keren", "rom", "yoatz", "dov", "digi", "sharon", "digisales"):
        return False
    tok = request.cookies.get(COOKIE_NAME, "")
    if DASH_PASS_ADMIN and hmac.compare_digest(tok, _admin_token()):
        return True
    if DASH_PASS_ITAMAR and hmac.compare_digest(tok, _itamar_token()):
        return True
    if DASH_PASS_RACHEL and hmac.compare_digest(tok, _rachel_token()):
        return True
    return False


def _logged_in(request: Request) -> bool:
    if not DASH_PASS:
        return False
    tok = request.cookies.get(COOKIE_NAME, "")
    return (hmac.compare_digest(tok, _session_token()) or _is_admin(request)
            or _is_ask2(request) or _is_noprofit(request) or _is_yoatz(request)
            or _is_keren(request) or _is_rom(request) or _is_dov(request)
            or _is_sharon(request) or _is_digi(request))


def _health_ok(request: Request) -> bool:
    # גישה מוגבלת אך ורק למסך "בריאות האתר" (/status) ולשלוש קריאות הנתונים שלו
    # (זמינות/מהירות/התראות). טוקן נפרד לגמרי מסיסמאות הינשוף: אינו נחשב _logged_in
    # באף מסלול אחר, ולכן אינו מקנה גישה לאף נתון מכירות/רווח או למסך אחר.
    k = request.query_params.get("k", "")
    return bool(HEALTH_SHARE_TOKEN) and bool(k) and hmac.compare_digest(k, HEALTH_SHARE_TOKEN)


def _match(p: str, expected: str) -> bool:
    # case-insensitive + trimmed (Likey lesson: mobile auto-capitalize lockouts)
    return bool(expected) and p.strip().casefold() == expected.strip().casefold()


def _pass_ok(p: str) -> bool:
    return (_match(p, DASH_PASS) or _match(p, DASH_PASS_ADMIN)
            or _match(p, DASH_PASS_ASK2) or _match(p, DASH_PASS_DOV)
            or _match(p, DASH_PASS_SHARON) or _match(p, DASH_PASS_ITAMAR)
            or _match(p, DASH_PASS_IDO) or _match(p, DASH_PASS_RACHEL)
            or _match(p, DASH_PASS_YOATZ) or _match(p, DASH_PASS_KEREN)
            or _match(p, DASH_PASS_ROM)
            or _match(p, DASH_PASS_KFIR) or _match(p, DASH_PASS_EYAL))


_ALL_PASS = (("DASH_PASS", "המשותפת"), ("DASH_PASS_ADMIN", "דורון"),
             ("DASH_PASS_ASK2", "חיים"), ("DASH_PASS_DOV", "דב"),
             ("DASH_PASS_SHARON", "שרון"), ("DASH_PASS_ITAMAR", "איתמר"),
             ("DASH_PASS_IDO", "עידו"), ("DASH_PASS_RACHEL", "רחל"),
             ("DASH_PASS_YOATZ", "יועצים"), ("DASH_PASS_KEREN", "קרן"),
             ("DASH_PASS_ROM", "רום"),
             ("DASH_PASS_KFIR", "כפיר"), ("DASH_PASS_EYAL", "אייל"))


def _pass_collisions():
    """Env vars that hold the same password. Two people then share one identity."""
    seen, bad = {}, []
    for var, name in _ALL_PASS:
        val = globals().get(var, "")
        if not val:
            continue
        key = val.strip().casefold()          # exactly the comparison _match uses
        if key in seen:
            bad.append((seen[key], name))
        else:
            seen[key] = name
    return bad


def _identity(p: str):
    """(label for the login log, cookie value) for a password that already passed _pass_ok.

    Ordered least-privileged-first on purpose. Nothing guarantees the seven env values
    are distinct, and the old order checked ADMIN/ASK2 before IDO: an Ido password that
    happened to equal Doron's or Haim's handed Ido their cookie, profit figures included.
    Now a collision can only ever take rights away, never grant them. The label is decided
    in the same place as the cookie, so /logins can no longer name one person while the
    browser is holding someone else's session.
    """
    if _match(p, DASH_PASS_KFIR):
        return "כפיר", _kfir_token()
    if _match(p, DASH_PASS_EYAL):
        return "אייל", _eyal_token()
    if _match(p, DASH_PASS_KEREN):
        return "קרן", _keren_token()
    if _match(p, DASH_PASS_IDO):
        return "עידו", _ido_token()
    if _match(p, DASH_PASS_YOATZ):
        return "יועצים", _yoatz_token()
    if _match(p, DASH_PASS_DOV):
        return "דב", _dov_token()
    if _match(p, DASH_PASS_SHARON):
        return "שרון", _sharon_token()     # 22.11.2026: עוגייה משלה (גלאסיקס)
    if _match(p, DASH_PASS):
        return "משותף", _session_token()
    if _match(p, DASH_PASS_ROM):
        return "רום", _rom_token()
    if _match(p, DASH_PASS_ASK2):
        return "חיים", _ask2_token()
    if _match(p, DASH_PASS_ADMIN):
        return "אדמין", _admin_token()
    if _match(p, DASH_PASS_ITAMAR):
        return "איתמר", _itamar_token()
    if _match(p, DASH_PASS_RACHEL):
        return "רחל", _rachel_token()
    return "?", ""


def _who(p: str) -> str:
    return _identity(p)[0]


def _who_cookie(request: Request) -> str:
    """מי מחזיק את העוגייה. דב, שרון והסיסמה המשותפת חולקים עוגייה אחת ולכן
    חוזרים כ'צוות'; המסך משלים שם נציג שנשמר בדפדפן."""
    tok = request.cookies.get(COOKIE_NAME, "")
    if DASH_PASS_ADMIN and hmac.compare_digest(tok, _admin_token()):
        return "דורון"
    if DASH_PASS_ITAMAR and hmac.compare_digest(tok, _itamar_token()):
        return "איתמר"
    if DASH_PASS_RACHEL and hmac.compare_digest(tok, _rachel_token()):
        return "רחל"
    if DASH_PASS_ASK2 and hmac.compare_digest(tok, _ask2_token()):
        return "חיים"
    if DASH_PASS_IDO and hmac.compare_digest(tok, _ido_token()):
        return "עידו"
    if DASH_PASS_YOATZ and hmac.compare_digest(tok, _yoatz_token()):
        return "יועצים"
    if DASH_PASS_KEREN and hmac.compare_digest(tok, _keren_token()):
        return "קרן"
    if DASH_PASS_ROM and hmac.compare_digest(tok, _rom_token()):
        return "רום"
    if DASH_PASS_SHARON and hmac.compare_digest(tok, _sharon_token()):
        return "שרון"
    if _digi_who(request):
        return _digi_who(request)
    return "צוות"


# ---------- the no-profit role (עידו) ----------
# One gate for every /api/ answer, and it denies by default: an endpoint that is not
# listed here returns "בפיתוח" instead of leaking a number nobody checked.
# A blacklist would fail open the day someone adds an endpoint and forgets this table.

def _np_range(d):
    # lines mode: every item is [pdes, partname, qprice, qprofit] — profit is index 3, unnamed
    if d.get("mode") == "lines":
        for r in d.get("rows") or []:
            k = r.get("k")
            if isinstance(k, list):
                r["k"] = [(t[:3] if isinstance(t, list) else t) for t in k]
        return d
    agg = d.get("agg") or {}
    for g in agg.get("agents") or []:
        g.pop("p", None)
    for g in agg.get("branches") or []:
        g.pop("p", None)
        g.pop("pp", None)      # the phone slice of the branch profit
    return d


def _np_dimtree(d):
    agg = d.get("agg") or {}
    agg.pop("total_p", None)
    for g in agg.get("rows") or []:
        g.pop("p", None)
        for c in g.get("cities") or []:      # אזורים: הערים שבתוך כל אזור
            c.pop("p", None)
    rest = agg.get("rest")
    if isinstance(rest, dict):
        rest.pop("p", None)
    return d


def _np_agentreport(d):
    for b in d.get("branches") or []:
        b.pop("margin", None)
        for r in b.get("reps") or []:
            r.pop("margin", None)
    return d


def _np_compensation(d):
    # /api/moneydown is blocked for the no-profit user, and the compensation payload
    # carries the same numbers in miniature: the period money-down total, the part of it
    # that is not linked to a fault report, and the negative money broken down per
    # catalog description. Without this the block on the other endpoint means nothing.
    agg = d.get("agg")
    if not isinstance(agg, dict):
        return d
    meta = agg.get("meta")
    if isinstance(meta, dict):
        for k in ("money_down_total", "money_down_orders",
                  "money_down_sales", "money_down_sales_orders"):
            meta.pop(k, None)
    agg.pop("unlinked", None)
    amb = agg.get("ambiguity")
    if isinstance(amb, dict):
        amb.pop("rows", None)      # per-description negative money = the money-down drill
    return d


_NP_STRIP = {
    "/api/meta": None,
    "/api/range": _np_range,
    "/api/dim": _np_dimtree,
    "/api/tree": _np_dimtree,
    "/api/products": _np_dimtree,
    "/api/hours": None,             # כניסות בלבד — אין בו שום שדה רווח   # same shape: agg.rows[].p, agg.total_p, agg.rest.p
    # יחס המרה: כניסות, קבוצות, קונים ומכירות סניף. אפס שדות רווח,
    # ולכן אין מה לסנן — כמו מסך השעות. הקו האדום של עידו הוא רווח גולמי.
    "/api/conversion": None,
    "/api/hygiene": None,
    "/api/siteconv": None,        # סשנים, הזמנות אתר ומכירות אתר. אין רווח.
    "/api/sitesales": None,       # מכירות בשקלים בשני הצדדים. אין רווח.
    # הייצוא מחזיר את מה שהלקוח שלח. מה שלא הגיע למסך שלו לא יכול
    # להגיע לקובץ, ולכן אין כאן מה לסנן בשנית.
    "/api/xlsx": None,
    "/api/segdrill": _np_dimtree,
    "/api/agentreport": _np_agentreport,
    "/api/panel": None,
    "/api/pareto": None,
    "/api/baskets": None,
    "/api/branchsrc": None,
    "/api/custcount": None,       # ספירת לקוחות בלבד. אין רווח.
    "/api/cancels": None,
    "/api/cancelorders": None,
    "/api/series": None,
    "/api/cancelcase": None,
    "/api/compensation": _np_compensation,
    "/api/dow": None,
    "/api/collect": None,
    "/api/cash": None,
    "/api/pending": None,
    "/api/refresh": None,
    # קליטת עגלות מהאתר: מאומת ב-HMAC, לא נמשך ע"י משתמש. אין בו רווח.
    "/api/cartcapture": None,
}
# התובנות מוצגות לעידו כ"בפיתוח" (דורון, 30.8.2026), ולכן גם הנתונים
# עצמם לא נמשכים: מסך שכתוב עליו "בפיתוח" ובכל זאת מוריד נתונים הוא
# מסך שמשקר על עצמו.
_NP_BLOCK = {"/api/moneydown", "/api/flags", "/api/flag", "/api/ask",
             "/api/pareto", "/api/panel", "/api/insights"}
# נתיבים שלגבי המשתמש ללא רווח אינם קיימים כלל. dev:true היה מספר לו
# שיש מסך והוא ייפתח בהמשך; 404 לא מספר כלום.
_NP_HIDE = {"/api/pricecontrol"}

# key names that can only mean profit — a second net under the per-endpoint strippers.
# "p" is deliberately absent: in the agent report it is a mix percentage, not profit.
_NP_KEYS = ("profit", "qprofit", "gross_profit", "gp", "total_p", "profit_pct",
            "margin", "margin_pct", "pm", "net_p", "net_p_m")


def _np_scrub(x):
    if isinstance(x, dict):
        for k in _NP_KEYS:
            x.pop(k, None)
        for v in x.values():
            _np_scrub(v)
    elif isinstance(x, list):
        for v in x:
            _np_scrub(v)
    return x


# חברת היועצים (MVP) — דורון, 12.10.2026: רואים רק את שבעת המסכים הרגילים
# (סוכנים, סניפים, מזומן, מקדמות, שירות, מקורות הגעה, פילוח). כל דף אחר מחזיר
# אותם לדף הבית, וכל קריאת נתונים אחרת עונה "בפיתוח" — גם אם הכתובת מוקלדת ביד.
_YZ_API_ALLOW = {"/api/meta", "/api/range", "/api/cash", "/api/collect",
                 "/api/pending", "/api/custcount",   # מספר לקוחות לתקופה — גם ליועצים (הבקשה, 1.11.2026)
                 "/api/messages", "/api/refresh"}
_YZ_PAGE_BLOCK = {"/agent-report", "/conversion", "/traffic", "/customers", "/abandoned",
                  "/site", "/status", "/logins", "/nav-preview", "/reports"}


# קרן, ספקית האתר (דורון, 20.10.2026): רק בריאות האתר וקלריטי. אין לה גישה לשמות
# לקוחות — לא מכירות, לא נטישות, לא יומן ההודעות הפנימי. רשימה מותרת בלבד: כל
# כתובת אחרת, גם שתתווסף בעתיד, חוסמת. דף הבית מעביר אותה לבריאות האתר.
_KR_PAGE_ALLOW = {"/", "/site", "/clarity", "/abandoned", "/logout", "/login", "/view-as/off"}
# נטישות בקופה (דורון, 25.10.2026): קרן רואה את הרשימה ואת ההזמנה לעומק — כולל שם וטלפון,
# בהחלטת דורון (הסכם סודיות). צפייה בלבד: /api/abandoned/action (רישום שיחה) חסום לה.
_KR_SITE_API = {"/api/site", "/api/site/now", "/api/site/drill", "/api/clarity",
                "/api/abandoned", "/api/abandoned/order"}
# מכירות (דורון, 25.10.2026): מחזורים לכל תקופה — סניפים כולל טלפוני, אתר, מוצרים,
# פילוח לפי קטגוריה/מוצר/עיר/מגזר/מקור הגעה. בלי רווח (קרן נחשבת "בלי רווח",
# ושער _np_gate מנקה כל תשובה) ובלי מסך סוכנים.
_KR_SALES_API = {"/api/meta", "/api/range", "/api/dim", "/api/tree", "/api/products",
                 "/api/segdrill", "/api/branchsrc", "/api/sitesales", "/api/series", "/api/xlsx"}
_KR_API_ALLOW = _KR_SITE_API | _KR_SALES_API
_KR_DIMS = {"fam", "grp", "part", "city", "region", "sector", "source", "branch", "branchp"}

# במסכי המכירות אסור לקרן לראות שם לקוח או כל פרט מזהה שלו (דורון, 25.10.2026;
# נטישות וקלריטי — "זה בסדר", נשארים פתוחים). כל תשובת מכירות עוברת כאן: שמות לקוחות,
# מספרי לקוח, טלפון, מייל, כתובת ומספרי הזמנה נמחקים; שמות סוכנים גם (הוא לא רוצה
# שתראה סוכנים). מספרים לא נוגעים — "c" ו-"o" הם גם ספירות, ורק מחרוזת נמחקת.
_KR_ID_STR = {"c", "cn", "cd", "cdes", "cust", "custname", "customer", "name", "fname", "lname",
              "phone", "phone2", "tel", "mobile", "email", "mail", "address", "addr", "street",
              "o", "order", "ordname", "number", "outcome_ref", "glassix", "called_by", "a", "agent",
              "agentname", "note", "reason"}
_KR_ID_DROP = {"agents", "customers", "cust_list", "orders_list", "other_orders"}


def _kr_scrub(x, _maps=None):
    """מחיקת פרטים מזהים. לקוח והזמנה מקבלים כינוי ("לקוח 7", "הזמנה 3") ולא מחרוזת
    ריקה: המסך סופר לקוחות ומחשב ממוצע ללקוח לפי מספר הלקוח, וריקון איחד את כולם
    ללקוח אחד (דורון ראה "לקוחות 1" וממוצע ששווה לכל המכירות, 25.10.2026).
    הכינוי עקבי בתוך תשובה אחת בלבד, ולכן לא ניתן לחבר אותו ללקוח אמיתי."""
    if _maps is None:
        _maps = {"c": {}, "o": {}}

    def alias(kind, key):
        m = _maps[kind]
        if key not in m:
            m[key] = len(m) + 1
        return m[key]

    if isinstance(x, dict):
        cust = x.get("cn") if isinstance(x.get("cn"), str) and x.get("cn") else None
        if cust is None and isinstance(x.get("c"), str) and x.get("c"):
            cust = x.get("c")
        if cust is not None:
            n = alias("c", cust)
            if isinstance(x.get("cn"), str):
                x["cn"] = "k%d" % n
            if isinstance(x.get("c"), str):
                x["c"] = "לקוח %d" % n
        if isinstance(x.get("o"), str) and x.get("o"):
            x["o"] = "הזמנה %d" % alias("o", x["o"])
        for k in list(x.keys()):
            v = x[k]
            if k in ("c", "cn", "o"):
                continue
            if k in _KR_ID_DROP and isinstance(v, (list, dict)):
                x.pop(k)
            elif k in _KR_ID_STR and isinstance(v, str):
                x[k] = ""
            else:
                _kr_scrub(v, _maps)
    elif isinstance(x, list):
        for v in x:
            _kr_scrub(v, _maps)
    return x



@app.middleware("http")
async def _kr_gate(request: Request, call_next):
    if not _is_keren(request):
        return await call_next(request)
    path = request.url.path
    if path.startswith("/api/"):
        if path not in _KR_API_ALLOW:
            return JSONResponse({"error": "auth"}, status_code=403)
        q = request.query_params
        # בלי שמות סוכנים: טבלת הסניפים בלבד, ופילוח רק לפי המימדים שלמעלה
        if path == "/api/range" and q.get("by", "a") != "b":
            return JSONResponse({"error": "auth"}, status_code=403)
        if path in ("/api/dim", "/api/series") and q.get("dim") and q.get("dim") not in _KR_DIMS:
            return JSONResponse({"error": "auth"}, status_code=403)
        resp = await call_next(request)
        if path not in _KR_SALES_API:
            return resp          # נטישות (בהסכמת דורון, הסכם סודיות), בריאות האתר וקלריטי — בלי ניקוי
        ctype = (resp.headers.get("content-type") or "").lower()
        if not hasattr(resp, "body_iterator") or "json" not in ctype:
            return resp
        body = b"".join([chunk async for chunk in resp.body_iterator])
        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception:
            return JSONResponse({"error": "auth"}, status_code=403)
        return JSONResponse(_kr_scrub(payload), status_code=resp.status_code)
    if path in _KR_PAGE_ALLOW:
        return await call_next(request)
    return RedirectResponse("/site", status_code=303)


# דיגיטאץ' — כפיר ואייל (הבקשה, 12.11.2026): מסך בריאות האתר בלבד, צפייה בלבד.
# רשימה מותרת בלבד: כל כתובת אחרת, גם שתתווסף בעתיד, חסומה. אין כאן שום נתון על לקוחות:
# בלי מכירות, בלי נטישות, בלי קלריטי, בלי יומן ההודעות הפנימי, ובלי אפשרות למחוק התראה.
_DG_PAGE_ALLOW = {"/site", "/logout", "/login", "/view-as/off"}
_DG_API_ALLOW = {"/api/site", "/api/site/now", "/api/site/drill"}
_DG_ALERT_KINDS = {"down", "slow", "silent", "cert"}      # התראות האתר בלבד; לא רשימת המלאי (ops) ולא שום סוג אחר


def _dg_alerts(rows):
    return [r for r in rows if isinstance(r, dict) and (r.get("kind") or "") in _DG_ALERT_KINDS] if isinstance(rows, list) else rows


# ---------- התראות לדורון בלבד (16.11.2026) ----------
# הסוג 'glassix' = "דוח גלסיקס HH:MM נשלח למייל" — בקרת גלסיקס (GlassixMonitor\send_outlook.ps1) מודיעה
# דרך /api/alerts/push שדוח יצא. רואה אותו רק העוגייה האישית של דורון, ולא כשהוא רואה את הינשוף
# כמו מישהו אחר (העין). לא דב, לא רום, לא סבינה והיועצים, לא עידו, לא איתמר ורחל.
_PRIVATE_ALERT_KINDS = {"glassix"}


def _private_alerts_ok(request: Request) -> bool:
    return _is_doron(request) and not request.cookies.get(PREVIEW_COOKIE, "")


def _hide_private_alerts(rows, request: Request, field: str = "kind"):
    """מסיר את ההתראות הפרטיות מכל רשימה שיוצאת למי שאינו דורון. field = שם שדה הסוג בשורה."""
    if not isinstance(rows, list) or _private_alerts_ok(request):
        return rows
    return [r for r in rows if not (isinstance(r, dict) and (r.get(field) or "") in _PRIVATE_ALERT_KINDS)]


@app.middleware("http")
async def _dg_gate(request: Request, call_next):
    if not _is_digi(request):
        return await call_next(request)
    path = request.url.path
    if path.startswith("/api/"):
        if path not in _DG_API_ALLOW or request.method != "GET":
            return JSONResponse({"error": "auth"}, status_code=403)
        return await call_next(request)
    if path in _DG_PAGE_ALLOW:
        return await call_next(request)
    return RedirectResponse("/site", status_code=303)


# דיגיטאץ' — מסך המכירות הנפרד: מי שמחזיק בעוגיית /digitouch (או הבעלים בתצוגה שלהם) נשאר
# בתוך המסך הזה ושתי קריאות הנתונים שלו. כל כתובת אחרת של הינשוף חוזרת ל-/digitouch.
_DGS_PAGE_ALLOW = {"/digitouch", "/digitouch/login", "/digitouch/logout", "/view-as/off", "/health"}
_DGS_API_ALLOW = {"/api/digitouch/sales", "/api/digitouch/sales.xlsx"}


@app.middleware("http")
async def _dgs_gate(request: Request, call_next):
    if not _is_dgs(request):
        return await call_next(request)
    path = request.url.path
    if path.startswith("/api/"):
        if path not in _DGS_API_ALLOW or request.method != "GET":
            return JSONResponse({"error": "auth"}, status_code=403)
        return await call_next(request)
    if path in _DGS_PAGE_ALLOW:
        return await call_next(request)
    return RedirectResponse("/digitouch", status_code=303)


@app.middleware("http")
async def _yz_gate(request: Request, call_next):
    path = request.url.path
    if not _is_yoatz(request):
        return await call_next(request)
    if path.startswith("/api/") and path not in _YZ_API_ALLOW:
        return JSONResponse({"dev": True})
    if path in _YZ_PAGE_BLOCK or path.startswith("/form/"):
        return RedirectResponse("/", status_code=303)
    return await call_next(request)


@app.middleware("http")
async def _np_gate(request: Request, call_next):
    path = request.url.path
    if not (path.startswith("/api/") and _is_noprofit(request)):
        return await call_next(request)        # everybody else: nothing changes
    if path in _KR_SITE_API and _is_keren(request):
        return await call_next(request)        # מסכי האתר של קרן: אין בהם רווח, ושער _kr_gate כבר סינן
    if path in _NP_HIDE:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    if path in _NP_BLOCK or path not in _NP_STRIP:
        return JSONResponse({"dev": True})
    resp = await call_next(request)
    # Deny by default on the way out too: EVERY json answer is scrubbed, whatever its
    # status code. Gating on 200 used to hand any non-200 body back untouched, so a future
    # 206/207/500 that carries data would have shipped profit straight to the no-profit user.
    ctype = (resp.headers.get("content-type") or "").lower()
    if (not hasattr(resp, "body_iterator") or "json" not in ctype
            or resp.status_code in (204, 304)):
        return resp           # redirect / html / empty — never a data payload of ours
    body = b"".join([chunk async for chunk in resp.body_iterator])
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception:
        return JSONResponse({"dev": True}, status_code=resp.status_code)
    fn = _NP_STRIP[path]
    if fn is not None and isinstance(payload, dict):
        payload = fn(payload)
    return JSONResponse(_np_scrub(payload), status_code=resp.status_code)


def _login_html(err: str = "") -> str:
    e = '<div class="err">' + err + "</div>" if err else ""
    return ("""<!DOCTYPE html><html lang="he" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex,nofollow">
<title>דיוואני — כניסה</title><style>
:root{--bd:#0d9668;--bg:#ffffff;--surface:#f4f8f6;--line2:#cdd8d2;--tx:#18241f;--tx3:#8a978f;--dfg:#a3271f}
@media (prefers-color-scheme:dark){:root{--bd:#2fbf8f;--bg:#0f1512;--surface:#19211d;--line2:#35423b;--tx:#e9efeb;--tx3:#6f7d76;--dfg:#f0968f}}
html,body{background:var(--bg);color:var(--tx);margin:0;font-family:system-ui,-apple-system,"Segoe UI",Roboto,"Noto Sans Hebrew",Arial,sans-serif}
.wrap{min-height:100svh;display:flex;align-items:center;justify-content:center;padding:24px}
.card{width:100%;max-width:330px;text-align:center}
.bd{font-size:13px;font-weight:500;letter-spacing:.16em;color:var(--bd);text-transform:uppercase}
h1{font-size:21px;font-weight:500;margin:8px 0 4px}p{font-size:13px;color:var(--tx3);margin:0 0 18px}
input{width:100%;height:46px;border:1px solid var(--line2);border-radius:10px;background:var(--surface);color:var(--tx);font-family:inherit;font-size:16px;text-align:center;box-sizing:border-box}
button{width:100%;height:46px;margin-top:10px;border:0;border-radius:10px;background:var(--bd);color:#fff;font-family:inherit;font-size:15px;font-weight:500;cursor:pointer}
.err{color:var(--dfg);font-size:13px;margin-top:10px;min-height:18px}
</style></head><body><div class="wrap"><form class="card" method="post" action="/login" autocomplete="off">
<div class="bd">דיוואני</div><h1>דוחות ביצועים</h1><p>הזן סיסמה כדי להיכנס — למנהלים בלבד</p>
<input name="p" type="password" placeholder="סיסמה" autocapitalize="off" autocorrect="off" spellcheck="false">
<button type="submit">כניסה</button>__ERR__</form></div></body></html>""").replace("__ERR__", e)


@app.get("/site")
def site_health(request: Request):
    """מסך בריאות האתר — זמינות, מהירות, התראות. אותה תבנית כמו /conversion.

    אין בו נתון רווח ולכן פתוח לכל מי שמחובר. המספרים באים מסופאבייס בלבד
    (bi_site_probe, bi_site_speed, bi_alerts) — השרת הזה רק מגיש.
    """
    if not _logged_in(request):
        return RedirectResponse("/login", status_code=303)
    try:
        with open(os.path.join(HERE, "site_health.html"), encoding="utf-8") as f:
            html = f.read()
    except Exception:
        return HTMLResponse("<div dir='rtl' style='font-family:sans-serif;padding:40px'>"
                            "המסך לא נמצא.</div>", status_code=404)
    role = '<script>window.OWL_ROLE={"noprofit":%s,"owner":%s,"ops":%s};</script>' % (
        "true" if (_is_noprofit(request) or _is_digi(request)) else "false",
        "true" if _is_admin(request) else "false",
        "true" if _can_ops(request) else "false")
    if _is_digi(request):
        # דיגיטאץ': אותו מסך, צפייה בלבד. בלי תפריט הינשוף, בלי קלריטי, בלי כפתור ההסברים,
        # בלי יומן ההודעות הפנימי ובלי מחיקת התראות (גם השרת חוסם: _dg_gate).
        role += _keren_bar(request)
        role += ('<script>window.OWL_DIGI=1;window.OWL_SHARE=1;</script>'
                 '<style>.owlham,#clarbtn,#explbtn,.card:has(#msgList),'
                 '.alertbar .ax,.alertbar .acb,.abulk{display:none!important}</style>')
    if _is_keren(request):
        role += _keren_bar(request) + _keren_nav(request, "/site")
        # קרן: בלי תפריט הינשוף, בלי יומן ההודעות הפנימי ובלי "ראיתי"; במקומם קישור לקלריטי
        role += ('<script>window.OWL_KEREN=1;</script>'
                 '<style>.owlham,.card:has(#msgList),#alertbar,.card:has(#alertsList),'
                 '.vbox[data-drill="alerts"]{display:none!important}</style>')
    html = html.replace("</head>", role + _owner_keren(request) + _ops_switch(request) + chr(10) + "</head>", 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache, must-revalidate"})


@app.get("/status")
def site_health_share(request: Request):
    """מסך "בריאות האתר" לשיתוף עם דיגיטאץ' — אותו מסך בדיוק, בלי תפריט, בלי יציאה,
    בלי יומן ההודעות הפנימי, ובלי אפשרות לסמן "ראיתי". מאחורי טוקן נפרד (HEALTH_SHARE_TOKEN)
    שאינו מקנה שום גישה לינשוף או לנתוני מכירות/רווח. דורון שולח את הקישור, לא הינשוף.
    """
    if not _health_ok(request):
        return HTMLResponse(
            "<div dir='rtl' style='font-family:system-ui,sans-serif;padding:48px;text-align:center;color:#333'>"
            "הקישור אינו תקין או שפג. פנה לדורון.</div>", status_code=403)
    try:
        with open(os.path.join(HERE, "site_health.html"), encoding="utf-8") as f:
            html = f.read()
    except Exception:
        return HTMLResponse("<div dir='rtl' style='font-family:sans-serif;padding:40px'>המסך לא נמצא.</div>",
                            status_code=404)
    k = json.dumps(HEALTH_SHARE_TOKEN)
    inject = (
        '<script>window.OWL_ROLE={"noprofit":true,"owner":false};window.OWL_SHARE=1;</script>'
        '<style>.owlham,.brandcol .out,#clarbtn{display:none!important}'
        '.card:has(#msgList){display:none!important}'
        '.alertbar .ax{display:none!important}</style>'
        "<script>(function(){var K=" + k + ";var of=window.fetch;"
        "window.fetch=function(u,o){try{if(typeof u==='string'){"
        "if(u.indexOf('/api/messages')===0)return Promise.resolve(new Response('{\"rows\":[]}',{headers:{'Content-Type':'application/json'}}));"
        "if(u.indexOf('/api/alerts/ack')===0)return Promise.resolve(new Response('{\"ok\":true}',{headers:{'Content-Type':'application/json'}}));"
        "if(u.indexOf('/api/')===0)u+=(u.indexOf('?')<0?'?':'&')+'k='+encodeURIComponent(K);"
        "}}catch(e){}return of(u,o);};})();</script>"
    )
    html = html.replace("</head>", inject + chr(10) + "</head>", 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache, must-revalidate"})


_rum_src = {"at": 0.0, "v": None}


def _rum_hosts():
    """מאיזה אתר הגיעו מדידות "מהירות אצל לקוחות" (דורון, 27.10.2026: לוודא שזה האתר
    החי ולא סביבת פיתוח). 1,000 המדידות האחרונות ב-bi_rum, ספירה לפי כתובת. שמות
    העמודות לא מתועדים כאן, אז מנסים כמה שמות לעמודת הזמן ומחפשים כתובת בכל שדה.
    נשמר 10 דקות, כי המסך מתרענן כל דקה."""
    if time.time() - _rum_src["at"] < 600:
        return _rum_src["v"]
    rows = None
    for col in ("created_at", "ts", "at", "measured_at", "recorded_at", "inserted_at"):
        try:
            rows = sb_select("bi_rum?select=*&order=%s.desc&limit=1000" % col)
            break
        except Exception:
            continue
    if rows is None:
        try:
            rows = sb_select("bi_rum?select=*&limit=1000")   # בלי עמודת זמן מוכרת: מדגם, לא האחרונות
        except Exception:
            rows = None
    v = None
    if rows is not None:
        hosts = {}
        for r in rows:
            h = ""
            for k in ("site", "host", "hostname", "origin", "url", "page_url", "page", "href", "location"):
                x = r.get(k)
                if isinstance(x, str) and x:
                    h = urllib.parse.urlsplit(x).netloc if "://" in x else ("" if x.startswith("/") else x)
                    if h:
                        break
            h = (h or "לא ידוע").lower()
            hosts[h] = hosts.get(h, 0) + 1
        known = {k: c for k, c in hosts.items() if k != "לא ידוע"}
        # שמות השדות בלבד (בלי ערכים), כדי לדעת איפה הכתובת יושבת אם לא נמצאה
        v = {"n": len(rows), "hosts": sorted(({"host": k, "n": c} for k, c in hosts.items()), key=lambda x: -x["n"])
             if known else [], "cols": sorted({k for r in rows[:50] for k in r}),
             "test": sum(1 for r in rows if r.get("is_test") in (True, 1, "true", "t"))}
    _rum_src.update(at=time.time(), v=v)
    return v


@app.get("/api/site/now")
def api_site_now(request: Request):
    """"עכשיו" למסך בריאות האתר: סבב הבדיקה האחרון (כל דקה) לפי עמוד, מדידת המעבדה האחרונה לדף הבית,
    מהירות אצל לקוחות אמיתיים בשעה האחרונה (bi_rum, מרגע שהתוסף בחי), ומספר ההתראות הפתוחות.
    ספים לצבעים (דורון, 18.9.2026): תגובת שרת ירוק עד 0.5 שנ', צהוב עד 1.5, אדום מעל או כשעמוד לא עונה."""
    if not (_logged_in(request) or _health_ok(request)):
        return JSONResponse({"error": "auth"}, status_code=401)
    try:
        d = sb_rpc("bi_site_now", {}) or {}
        if isinstance(d, dict):
            # המונה הפרטי (glassix) מצטרף למונה אצל דורון בלבד; אצל כל אחד אחר הוא נמחק
            n_priv = d.pop("alerts_open_private", 0) or 0
            if _private_alerts_ok(request):
                d["alerts_open"] = (d.get("alerts_open") or 0) + n_priv
        if _is_keren(request) and isinstance(d, dict):
            d["alerts_open"] = 0
        if _is_digi(request) and isinstance(d, dict):
            try:
                d["alerts_open"] = len(_dg_alerts(sb_rpc("bi_alerts_open", {}) or []))
            except Exception:
                d["alerts_open"] = 0
        if isinstance(d, dict):
            try:
                d["rum_src"] = _rum_hosts()
            except Exception:
                d["rum_src"] = None
        return JSONResponse(d, headers={"Cache-Control": "no-store"})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)


@app.get("/api/alerts")
def api_alerts(request: Request):
    """ההתראות הפתוחות כרגע — לפס האדום בראש כל מסך. ריק = הכל תקין."""
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    try:
        rows = sb_rpc("bi_alerts_open", {}) or []
        if not _can_ops(request):
            rows = [r for r in rows if (r.get("kind") or "") != "ops"]   # רשימת הבוקר של ינשוף גיבור — רק למי שיש לו אותו
        rows = _hide_private_alerts(rows, request)                          # "דוח גלסיקס נשלח" — דורון בלבד
        return JSONResponse({"open": rows})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)


def _range_args(h, f, t):
    """חלון זמן למסכי האתר. from/to = תאריכים (YYYY-MM-DD) בשעון ישראל, 'עד' כולל את היום כולו.
    בלי from/to — h שעות אחורה מעכשיו. מחזיר (from_iso, to_iso, hours)."""
    now = dt.datetime.now(IL)
    if f:
        try:
            d0 = dt.datetime.strptime(f, "%Y-%m-%d").replace(tzinfo=IL)
            d1 = (dt.datetime.strptime(t, "%Y-%m-%d").replace(tzinfo=IL) if t else now)
            if t:
                d1 = d1 + dt.timedelta(days=1)
            if d1 <= d0:
                d1 = d0 + dt.timedelta(days=1)
            hrs = max(1, int((d1 - d0).total_seconds() // 3600))
            return d0.isoformat(), d1.isoformat(), hrs
        except ValueError:
            pass
    h = max(1, min(int(h or 24), 24 * 400))
    return (now - dt.timedelta(hours=h)).isoformat(), (now + dt.timedelta(minutes=1)).isoformat(), h


@app.get("/api/messages")
def api_messages(request: Request, h: int = 720, f: str = "", t: str = ""):
    """כל ההודעות שנשלחו לטלפון (התראות, חזר לתקין, בוקר) עם הטקסט — גישה רטרואקטיבית."""
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    p_from, p_to, _ = _range_args(h, f, t)
    try:
        rows = sb_rpc("bi_messages_range2", {"p_from": p_from, "p_to": p_to}) or []
        # bi_messages_range2 מחזירה גם alert_kind — הדחיפות של ההתראות הפרטיות נסתרות ממי שאינו דורון
        return JSONResponse({"rows": _hide_private_alerts(rows, request, "alert_kind")})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)


@app.post("/api/alerts/ack")
async def api_alerts_ack(request: Request):
    """'ראיתי' — מסתיר התראה פתוחה מהפס האדום (לכולם) עד שתיסגר ותיפתח מחדש. לא סוגר אותה."""
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    # מ-12.11.2026 (הבקשה): אפשר לשלוח גם רשימה {"ids":[...]} — מחיקה של כמה התראות בלחיצה אחת.
    # {"id": N} הישן ממשיך לעבוד.
    ids = []
    try:
        body = await request.json()
        raw = body.get("ids") if isinstance(body.get("ids"), list) else [body.get("id")]
        for x in raw[:200]:
            try:
                n = int(x)
            except (TypeError, ValueError):
                continue
            if n > 0 and n not in ids:
                ids.append(n)
    except Exception:
        ids = []
    if not ids:
        return JSONResponse({"error": "bad request"}, status_code=400)
    who = _who_cookie(request)
    try:
        if len(ids) == 1:
            sb_rpc("bi_alert_ack", {"p_id": ids[0], "p_who": who})
        else:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=6) as ex:
                list(ex.map(lambda i: sb_rpc("bi_alert_ack", {"p_id": i, "p_who": who}), ids))
        return JSONResponse({"ok": True, "n": len(ids)})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)


_PUSH_KEY_RE = re.compile(r"[A-Za-z0-9_.:-]{1,80}")
_PUSH_HHMM_RE = re.compile(r"\d{2}:\d{2}")


@app.post("/api/alerts/push")
async def api_alerts_push(request: Request):
    """התראה מבחוץ לפס האדום של דורון בלבד (16.11.2026): בקרת גלסיקס (send_outlook.ps1) מודיעה שדוח
    נשלח למייל. אימות בטוקן ייעודי (GLASSIX_ALERT_TOKEN ב-Render, אותו ערך כ-OWL_ALERT_TOKEN ב-.env של
    הבקרה) ולא בעוגיית התחברות — לבקרה אין ולא יהיה מפתח סופאבייס. הסוג נקבע כאן (glassix) ולא על ידי
    השולח, ולכן השולח אינו יכול לייצר התראת אתר/ops. כל דוח חדש סוגר את ההתראה הקודמת מאותו סוג, כדי
    שהפס יראה רק את הדוח האחרון. הדחיפה לטלפון של דורון נעשית בתוך bi_alert_push (bi_alert_notify → ntfy).
    הסקריפט השולח הוא ASCII בלבד, ולכן הכותרת העברית נבנית כאן: "דוח גלסיקס HH:MM נשלח למייל".
    גוף: {time:"HH:MM", subject, to} או במקום זה {key, title, body}. ריק GLASSIX_ALERT_TOKEN = 404."""
    if not GLASSIX_ALERT_TOKEN:
        return JSONResponse({"error": "off"}, status_code=404)
    auth = request.headers.get("authorization", "")
    tok = auth[7:].strip() if auth.lower().startswith("bearer ") else request.headers.get("x-alert-token", "")
    if not tok or not hmac.compare_digest(tok, GLASSIX_ALERT_TOKEN):
        return JSONResponse({"error": "auth"}, status_code=401)
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError("not an object")
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)
    if (body.get("kind") or "glassix") != "glassix":
        return JSONResponse({"error": "kind"}, status_code=400)
    now = dt.datetime.now(IL)
    hhmm = str(body.get("time") or "")
    if not _PUSH_HHMM_RE.fullmatch(hhmm):
        hhmm = now.strftime("%H:%M")

    def _clean(v, n):
        return re.sub(r"\s+", " ", str(v or "")).strip()[:n]
    key = _clean(body.get("key"), 80)
    if not _PUSH_KEY_RE.fullmatch(key):
        key = "glassix_" + now.strftime("%Y-%m-%d_") + hhmm.replace(":", "")
    title = _clean(body.get("title"), 120) or f"דוח גלסיקס {hhmm} נשלח למייל"
    subject, to = _clean(body.get("subject"), 200), _clean(body.get("to"), 200)
    desc = _clean(body.get("body"), 600) or " · ".join(p for p in (subject, ("אל: " + to) if to else "") if p)[:600]
    try:
        r = sb_rpc("bi_alert_push", {"p_key": key, "p_kind": "glassix", "p_title": title, "p_body": desc,
                                     "p_priority": 3, "p_tags": ["email"], "p_close_kind": True})
        print(f"alerts/push: {key} new={r.get('new') if isinstance(r, dict) else '?'}", flush=True)
        return JSONResponse({"ok": True, "key": key, "title": title, "result": r})
    except Exception as e:
        return JSONResponse({"error": str(e)[:200]}, status_code=502)


_GX_HEX_RE = re.compile(r"^[0-9a-f]{32}$")
_GX_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?$")


def _gx_ts(v):
    v = str(v or "").strip()
    return v if _GX_ISO_RE.fullmatch(v) else None


def _gx_txt(v, n):
    return re.sub(r"\s+", " ", str(v or "")).strip()[:n]


@app.get("/api/glassix/funnel")
def api_glassix_funnel(request: Request, d_from: str = "", d_to: str = "", bucket: str = "week"):
    """משפך גלאסיקס (דורון 20.11.2026 13:4x; שאלה 34 = כן): כמה פניות נכנסו למכירות בגלאסיקס בתקופה, כמה מהן קנו עד 30 יום
    אחרי הפנייה, בטלפון (סוג הזמנה טלפוני בפריוריטי) או בסניף, ויחסי ההמרה. לבעלים, חיים, שרון, רום ודב (_can_gx,
    דורון 22.11.2026): לכל אחד אחר {dev:true}, כמו קניבליזציה. החישוב: bi_glassix_funnel (cloud\\sql\\bi_glassix_funnel.sql)."""
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    if not _can_gx(request):
        return JSONResponse({"dev": True})
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    agg = sb_rpc("bi_glassix_funnel", {"p_from": f.isoformat(), "p_to": t.isoformat()}) or {}
    # 22.11.2026 (דורון, שאלה 37 = א): יחס ההמרה לאורך זמן, תקופה-תקופה (יום / שבוע / חודש), אותה הגדרה.
    if bucket not in ("day", "week", "month"):
        bucket = "week"
    if bucket == "day" and (t - f).days > 62:
        bucket = "week"
    agg["bucket"] = bucket
    agg["series"] = sb_rpc("bi_glassix_funnel_series",
                           {"p_from": f.isoformat(), "p_to": t.isoformat(), "p_bucket": bucket}) or []
    return JSONResponse({"mode": "gxfunnel", "agg": agg})


@app.post("/api/glassix/sales")
async def api_glassix_sales(request: Request):
    """שיחות המכירה בגלאסיקס מהבקרה שבמחשב של דורון (20.11.2026, דורון: עמודת „גלאסיקס” בביצועי סוכנים + כפתור
    „גלאסיקס בלבד” בסניפים; שאלה 31 = ג). השולח: GlassixMonitor\\push_glassix_sales.py, בכל ריצה. אימות באותו
    טוקן של ההתראה (GLASSIX_ALERT_TOKEN) — לבקרה אין ולא יהיה מפתח סופאבייס. הטלפונים מגיעים כבר מגובבים
    (md5 של 9 הספרות האחרונות, כמו bi_customers.phones_h) — מספר טלפון גולמי לא נכנס לכאן ולא נשמר.
    גוף: {tickets:[{ticket, phone_h, opened, closed, state, agent, first_cust, last_cust, last_agent, n_cust, n_agent,
    protocol}], deals:[{ticket, at, phone_h, agent, kind, product, amount}], coverage:[{from, to}] (ימים שנטענו במלואם)}. upsert: bi_glassix_sales על ticket,
    bi_glassix_deals על ticket+at. המשמעות העסקית (30 יום אחורה, רמה 1/2) יושבת ב-bi_gx_level בסופאבייס."""
    if not GLASSIX_ALERT_TOKEN:
        return JSONResponse({"error": "off"}, status_code=404)
    auth = request.headers.get("authorization", "")
    tok = auth[7:].strip() if auth.lower().startswith("bearer ") else request.headers.get("x-alert-token", "")
    if not tok or not hmac.compare_digest(tok, GLASSIX_ALERT_TOKEN):
        return JSONResponse({"error": "auth"}, status_code=401)
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError("not an object")
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)
    rows, deals = [], []
    for t in (body.get("tickets") or [])[:2000]:
        if not isinstance(t, dict):
            continue
        try:
            tid = int(t.get("ticket"))
        except (TypeError, ValueError):
            continue
        h = str(t.get("phone_h") or "").lower()
        if tid <= 0 or not _GX_HEX_RE.fullmatch(h):
            continue
        rows.append({"ticket": tid, "phone_h": h, "opened": _gx_ts(t.get("opened")), "closed": _gx_ts(t.get("closed")),
                     "state": _gx_txt(t.get("state"), 20), "agent": _gx_txt(t.get("agent"), 80),
                     "first_cust": _gx_ts(t.get("first_cust")), "last_cust": _gx_ts(t.get("last_cust")),
                     "last_agent": _gx_ts(t.get("last_agent")),
                     "n_cust": max(0, min(int(t.get("n_cust") or 0), 100000)), "n_agent": max(0, min(int(t.get("n_agent") or 0), 100000)),
                     "protocol": _gx_txt(t.get("protocol"), 30), "pushed_at": dt.datetime.now(dt.timezone.utc).isoformat()})
    for d in (body.get("deals") or [])[:2000]:
        if not isinstance(d, dict):
            continue
        try:
            tid = int(d.get("ticket"))
        except (TypeError, ValueError):
            continue
        h, at = str(d.get("phone_h") or "").lower(), _gx_ts(d.get("at"))
        if tid <= 0 or not at or not _GX_HEX_RE.fullmatch(h):
            continue
        deals.append({"ticket": tid, "at": at, "phone_h": h, "agent": _gx_txt(d.get("agent"), 80),
                      "kind": _gx_txt(d.get("kind"), 20) or "sale", "product": _gx_txt(d.get("product"), 120),
                      "amount": _gx_txt(d.get("amount"), 120), "pushed_at": dt.datetime.now(dt.timezone.utc).isoformat()})
    # 21.11.2026 19:1x (Doron: "כשאני מפלטר 'מתחילת השנה' הסכום נמוך באופן לא תקין"): coverage = which calendar days are
    # FULLY loaded; the funnel's first_data is the start of the unbroken covered stretch (bi_glassix_coverage).
    cover = []
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=3))).date()
    for c in (body.get("coverage") or [])[:50]:
        if not isinstance(c, dict):
            continue
        try:
            f, to = dt.date.fromisoformat(str(c.get("from"))), dt.date.fromisoformat(str(c.get("to")))
        except (TypeError, ValueError):
            continue
        if f <= to and to <= today + dt.timedelta(days=1) and (to - f).days <= 400:
            cover.append({"from_d": f.isoformat(), "to_d": to.isoformat(), "pushed_at": dt.datetime.now(dt.timezone.utc).isoformat()})
    try:
        if rows:
            sb_upsert("bi_glassix_sales?on_conflict=ticket", rows)
        if deals:
            sb_upsert("bi_glassix_deals?on_conflict=ticket,at", deals)
        if cover:
            sb_upsert("bi_glassix_coverage?on_conflict=from_d,to_d", cover)
        print(f"glassix/sales: {len(rows)} tickets, {len(deals)} deals, {len(cover)} coverage", flush=True)
        return JSONResponse({"ok": True, "tickets": len(rows), "deals": len(deals), "coverage": len(cover)})
    except Exception as e:
        return JSONResponse({"error": str(e)[:200]}, status_code=502)


@app.get("/api/site")
def api_site(request: Request, h: int = 24, strategy: str = "mobile", f: str = "", t: str = ""):
    """כל מה שמסך בריאות האתר צריך בקריאה אחת.

    h = חלון בשעות, או f/t = טווח תאריכים חופשי (שעון ישראל). strategy = mobile / desktop.
    כל חלק נכשל לבד: חלק שנפל מחזיר error במקום להפיל את המסך כולו —
    כך זמינות עדיין מוצגת גם אם מדידת המהירות טרם התחילה.
    """
    if not (_logged_in(request) or _health_ok(request)):
        return JSONResponse({"error": "auth"}, status_code=401)
    p_from, p_to, hrs = _range_args(h, f, t)
    strategy = "desktop" if strategy == "desktop" else "mobile"
    out = {"hours": hrs, "from": p_from, "to": p_to, "strategy": strategy}
    rng = {"p_from": p_from, "p_to": p_to}
    parts = {
        "availability": ("bi_site_status_range", rng),
        "availability_series": ("bi_site_probe_series_range", rng),
        "speed": ("bi_site_speed_status_range", rng),
        "speed_series": ("bi_site_speed_series_range", dict(rng, p_strategy=strategy)),
        "alerts_open": ("bi_alerts_open", {}),
        "alerts_recent": ("bi_alerts_range", rng),
        "health": ("bi_health", {}),
        "product_issues": ("bi_web_product_issues", {}),
    }
    # במקביל: כל חלק לבד, כדי שהמסך לא יחכה לסכום של שמונה קריאות.
    from concurrent.futures import ThreadPoolExecutor
    def _one(item):
        key, (fn, params) = item
        try:
            return key, (sb_rpc(fn, params) or [])
        except Exception as e:
            return key, {"error": str(e)}
    with ThreadPoolExecutor(max_workers=8) as ex:
        for key, val in ex.map(_one, parts.items()):
            out[key] = val
    if isinstance(out.get("health"), list):
        out["health"] = [r for r in out["health"] if r.get("flow_group") == "אתר האינטרנט"]
    if _is_keren(request):
        # בלי התראות בכלל אצל קרן (דורון, 25.10.2026)
        out["alerts_open"] = []
        out["alerts_recent"] = []
    if _is_digi(request):
        # דיגיטאץ': רק התראות על האתר עצמו
        out["alerts_open"] = _dg_alerts(out.get("alerts_open"))
        out["alerts_recent"] = _dg_alerts(out.get("alerts_recent"))
    out["alerts_open"] = _hide_private_alerts(out.get("alerts_open"), request)
    out["alerts_recent"] = _hide_private_alerts(out.get("alerts_recent"), request)
    try:
        out["cert"] = (sb_select("bi_site_cert?select=host,issuer,not_after,days_left,ok,err,checked_at&host=eq.vdivani.co.il") or [None])[0]
    except Exception as e:
        out["cert"] = {"error": str(e)}
    return JSONResponse(out)


@app.get("/api/site/drill")
def api_site_drill(request: Request, what: str = "", h: int = 24, f: str = "", t: str = "",
                   page: str = "", bucket: str = "", url: str = "", strategy: str = "mobile", id: int = 0):
    """דריל-דאון למסך בריאות האתר. what:
       fails  — הבדיקות שנכשלו (page / bucket אופציונליים)
       bucket — זמן תגובת שרת לפי עמוד בשעה/יום אחד
       runs   — המדידות הבודדות של עמוד (url; bucket אופציונלי), כולל "מה מאט"
       alert  — פרטי התראה (id) עם ההודעות שנשלחו והכשלים שמאחוריה"""
    if not (_logged_in(request) or _health_ok(request)):
        return JSONResponse({"error": "auth"}, status_code=401)
    p_from, p_to, _ = _range_args(h, f, t)
    strategy = "desktop" if strategy == "desktop" else "mobile"
    try:
        if what == "fails":
            rows = sb_rpc("bi_site_probe_fails", {"p_from": p_from, "p_to": p_to,
                                                  "p_page": page or None, "p_bucket": bucket or None})
        elif what == "bucket":
            rows = sb_rpc("bi_site_probe_bucket", {"p_bucket": bucket})
        elif what == "runs":
            rows = sb_rpc("bi_site_speed_runs", {"p_from": p_from, "p_to": p_to, "p_url": url,
                                                 "p_strategy": strategy, "p_bucket": bucket or None})
        elif what == "alert":
            rows = sb_rpc("bi_alert_detail", {"p_id": int(id)})
            rows = _hide_private_alerts(rows, request)
            if _is_keren(request):
                rows = []
            if _is_digi(request):
                # רק התראות האתר, ובלי רשימת ההודעות שנשלחו לטלפונים שלנו
                rows = [dict(r, sent=[]) for r in _dg_alerts(rows or [])]
        else:
            return JSONResponse({"error": "what?"}, status_code=400)
        return JSONResponse({"rows": rows or []})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)


# ---------- קלריטי (Microsoft Clarity) ----------
# Data Export API: עד 10 קריאות ביום לפרויקט, נתונים של 1–3 הימים האחרונים בלבד.
# לכן כל תשובה נשמרת בזיכרון 6 שעות, ויש תקרה של 9 קריאות ביום (שעון ישראל) —
# אחרי התקרה מוצגת התשובה האחרונה שנשמרה. חינם, לא נוגע בקרדיט של Anthropic.
CLARITY_URL = "https://www.clarity.ms/export-data/api/v1/project-live-insights"
CLARITY_TTL = 6 * 3600
CLARITY_DAY_CAP = 9
_CLARITY_DIMS = {"": None, "url": "URL", "device": "Device", "browser": "Browser"}
_clarity_cache = {}                       # (days, dim) -> (fetched_at, rows)
_clarity_budget = {"day": "", "used": 0, "block": 0.0, "last": ""}
_clarity_lock = threading.Lock()
# עמודים שיכולים לשאת פרטי לקוח (הזמנה, חשבון) — לא מוצגים בכלל
_CLARITY_PRIVATE = re.compile(r"order-received|my-account|view-order|lost-password|order-pay|/wp-admin", re.I)
_EMAIL_RE = re.compile(r"[^\s@/?&=]+@[^\s@/?&=]+\.[a-z]{2,}", re.I)


def _clarity_clean(rows):
    """בלי שמות לקוחות: כתובות בלי פרמטרים (שם יושבים מפתחות הזמנה ומיילים),
    עמודי הזמנה/חשבון נמחקים, וכל דבר שנראה כמו מייל מוסתר."""
    out = []
    for m in rows if isinstance(rows, list) else []:
        info = []
        for r in (m.get("information") or []) if isinstance(m, dict) else []:
            if not isinstance(r, dict):
                continue
            r2, drop = {}, False
            for k, v in r.items():
                if isinstance(v, str):
                    if v.startswith("http") or v.startswith("/"):
                        if _CLARITY_PRIVATE.search(v):
                            drop = True
                        v = v.split("?", 1)[0].split("#", 1)[0]
                    v = _EMAIL_RE.sub("[מוסתר]", v)
                r2[k] = v
            if not drop:
                info.append(r2)
        out.append({"metricName": m.get("metricName") if isinstance(m, dict) else "",
                    "information": _clarity_merge(info)})
    return out


def _clarity_num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _clarity_url(v: str) -> str:
    # אותו עמוד מגיע בכמה כתיבים: מקודד/עברית, עם/בלי / בסוף, אותיות גדולות בדומיין
    v = urllib.parse.unquote(v)
    if v.startswith("http"):
        pr = urllib.parse.urlsplit(v)
        v = pr.scheme + "://" + pr.netloc.lower() + (pr.path.rstrip("/") or "/")
    return v


def _clarity_merge(info):
    """קלריטי מחזיר שורה לכל כתובת מלאה, כולל פרמטרים (fbclid, gclid, utm) שייחודיים
    לכל הקלקה על מודעה. אחרי שהפרמטרים נחתכים, עמוד אחד מתפצל למאות שורות.
    כאן הן מאוחדות: ספירות מסוכמות, אחוזים וממוצעים לפי משקל הביקורים של כל שורה.
    בלי זה המסך הציג רק את השורה האחרונה (12 ביקורים לעמוד מתוך 15 אלף)."""
    groups, order = {}, []
    for r in info:
        key = []
        for k, v in r.items():
            if isinstance(v, str) and _clarity_num(v) is None:
                if v.startswith("http") or v.startswith("/"):
                    v = _clarity_url(v)
                    r[k] = v
                key.append((k, v))
        key = tuple(sorted(key))
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(r)
    out = []
    for key in order:
        rows = groups[key]
        if len(rows) == 1:
            out.append(rows[0])
            continue
        merged = dict(key)
        w = [(_clarity_num(r.get("sessionsCount") or r.get("totalSessionCount")) or 1) for r in rows]
        num_keys = {k for r in rows for k, v in r.items() if k not in merged and _clarity_num(v) is not None}
        for k in num_keys:
            vals = [(_clarity_num(r.get(k)), wi) for r, wi in zip(rows, w) if _clarity_num(r.get(k)) is not None]
            kl = k.lower()
            if "percentage" in kl or "average" in kl or kl.endswith("time"):
                tw = sum(wi for _, wi in vals) or 1
                merged[k] = round(sum(v * wi for v, wi in vals) / tw, 2)
            else:
                merged[k] = sum(v for v, _ in vals)
        out.append(merged)
    # אחרי האיחוד הסדר של קלריטי כבר לא נכון — ממיינים מחדש לפי הספירה
    cnt = lambda r: -(_clarity_num(r.get("totalSessionCount") or r.get("sessionsCount") or r.get("visitsCount")) or 0)
    return sorted(out, key=cnt)


def _clarity_call(days: int, dim: str):
    """קריאה אחת לקלריטי, בתוך תקרת היום. מחזיר (rows, "") או (None, הודעה).
    יום התקרה לפי UTC: כנראה זה גם היום של קלריטי, והוא מתחלף ב-02:00/03:00 שעון ישראל."""
    with _clarity_lock:
        day = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        if _clarity_budget["day"] != day:
            _clarity_budget.update(day=day, used=0)
        if time.time() < _clarity_budget["block"]:
            return None, "קלריטי סירב בקריאה האחרונה — מנסים שוב בעוד פחות משעה."
        if _clarity_budget["used"] >= CLARITY_DAY_CAP:
            return None, "נוצלו הקריאות של היום לקלריטי. מחר בבוקר יתעדכן."
        _clarity_budget["used"] += 1
    q = {"numOfDays": str(days)}
    if _CLARITY_DIMS.get(dim):
        q["dimension1"] = _CLARITY_DIMS[dim]
    req = urllib.request.Request(CLARITY_URL + "?" + urllib.parse.urlencode(q),
                                 headers={"Authorization": "Bearer " + CLARITY_TOKEN,
                                          "Content-Type": "application/json",
                                          "User-Agent": "divani-bi/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            rows = _clarity_clean(json.loads(r.read().decode("utf-8")))
        _clarity_budget["last"] = "ok " + dt.datetime.now(IL).strftime("%d.%m %H:%M")
        return rows, ""
    except urllib.error.HTTPError as e:
        # 26.10: הקלריטי סירב בלילה, והשמירה הלילית ניסתה כל 15 דקות. כל סירוב נספר
        # בתקרה, אז עד 05:45 התקרה נגמרה בלי שום תשובה, והינשוף לא ניסה שוב עד מחר.
        # סירוב (429/401/403) לא נספר, ואחריו מחכים שעה לפני שמנסים שוב.
        with _clarity_lock:
            _clarity_budget["last"] = "HTTP %s %s" % (e.code, dt.datetime.now(IL).strftime("%d.%m %H:%M"))
            if e.code in (401, 403, 429):
                _clarity_budget["used"] = max(0, _clarity_budget["used"] - 1)
                _clarity_budget["block"] = time.time() + 3600
        return None, {401: "המפתח של קלריטי לא תקין או פג.", 403: "המפתח של קלריטי לא תקין או פג.",
                      429: "נוצלו הקריאות של היום לקלריטי. מחר בבוקר יתעדכן."}.get(
                          e.code, "קלריטי לא ענה (קוד %s)." % e.code)
    except Exception as e:
        _clarity_budget["last"] = "%s %s" % (type(e).__name__, dt.datetime.now(IL).strftime("%d.%m %H:%M"))
        return None, "קלריטי לא ענה: " + type(e).__name__


def _clarity_state():
    """מצב הקריאות לקלריטי, לבדיקה: כמה נוצלו היום, מה קרה בקריאה האחרונה."""
    b = _clarity_budget
    return {"used": b["used"], "cap": CLARITY_DAY_CAP, "last": b["last"],
            "retry_at": dt.datetime.fromtimestamp(b["block"], IL).strftime("%H:%M") if b["block"] > time.time() else ""}


def _clarity_db_get(day: str, key: str):
    try:
        r = sb_select("bi_clarity_daily?select=metrics,fetched_at&day=eq.%s&dim=eq.%s"
                      % (day, urllib.parse.quote(key)))
        return r[0] if r else None
    except Exception:
        return None


def _clarity_db_put(day: str, key: str, rows):
    try:
        sb_upsert("bi_clarity_daily?on_conflict=day,dim",
                  [{"day": day, "dim": key, "metrics": rows,
                    "fetched_at": dt.datetime.now(dt.timezone.utc).isoformat()}])
        return True
    except Exception as e:
        print("clarity save failed:", repr(e)[:200], flush=True)
        return False


def _clarity_fetch(days: int, dim: str):
    """נתוני "חי" (1 או 3 ימים אחרונים). נשמרים בזיכרון ובמסד 6 שעות, כך שהעלאה
    מחדש של השרת לא שורפת שוב קריאות מתוך ה-10 של היום."""
    key = (days, dim)
    now = time.time()
    with _clarity_lock:
        hit = _clarity_cache.get(key)
    if not hit:
        row = _clarity_db_get(dt.datetime.now(IL).date().isoformat(), "live%d:%s" % (days, dim))
        if row:
            try:
                at = dt.datetime.fromisoformat(row["fetched_at"].replace("Z", "+00:00")).timestamp()
                hit = (at, row["metrics"])
                with _clarity_lock:
                    _clarity_cache[key] = hit
            except Exception:
                pass
    if hit and now - hit[0] < CLARITY_TTL:
        return hit[1], hit[0], ""
    rows, err = _clarity_call(days, dim)
    if rows is None:
        if hit:
            return hit[1], hit[0], err + " — מוצג העדכון האחרון"
        return None, None, err
    with _clarity_lock:
        _clarity_cache[key] = (now, rows)
    _clarity_db_put(dt.datetime.now(IL).date().isoformat(), "live%d:%s" % (days, dim), rows)
    return rows, now, ""


# ---- שמירה לילית: היסטוריה שקלריטי עצמו לא שומר (דורון, 25.10.2026) ----
# קלריטי מוסר רק 1–3 ימים אחרונים. כל לילה אחרי 03:30 (אחרי שהתקרה של קלריטי
# מתאפסת) הינשוף מושך "24 השעות האחרונות" לכל מבט ושומר כ"יום של אתמול".
# 4 קריאות בלילה מתוך 10. ממנה בונים כל תקופה: שבוע, חודש, מתאריך עד תאריך.
CLARITY_NIGHT_AT = (3, 30)
_clarity_night = {"done": None}


def sync_clarity_daily():
    if not CLARITY_TOKEN:
        return
    now = dt.datetime.now(IL)
    if (now.hour, now.minute) < CLARITY_NIGHT_AT or _clarity_night["done"] == now.date():
        return
    day = (now.date() - dt.timedelta(days=1)).isoformat()
    try:
        have = {r["dim"] for r in sb_select("bi_clarity_daily?select=dim&day=eq." + day) or []}
    except Exception as e:
        print("clarity daily: table read failed:", repr(e)[:200], flush=True)
        return
    for dim in _CLARITY_DIMS:
        if dim in have:
            continue
        rows, err = _clarity_call(1, dim)
        if rows is None:
            print("clarity daily %s/%s: %s" % (day, dim or "total", err), flush=True)
            return                       # ננסה שוב בסבב הבא (כל 15 דקות)
        if not _clarity_db_put(day, dim, rows):
            return
        have.add(dim)
    _clarity_night["done"] = now.date()


def _clarity_range(f: str, t: str, dim: str):
    """איחוד ימים שמורים לתקופה אחת: ספירות מסוכמות, אחוזים בשקלול ביקורים
    (אותו _clarity_merge שמאחד כתובות). "גולשים שונים" מסוכם, אז גולש שחזר בכמה
    ימים נספר יותר מפעם אחת."""
    rows = sb_select("bi_clarity_daily?select=day,metrics&dim=eq.%s&day=gte.%s&day=lte.%s&order=day.asc"
                     % (urllib.parse.quote(dim), f, t)) or []
    by_metric, order = {}, []
    for r in rows:
        for m in r.get("metrics") or []:
            name = m.get("metricName") or ""
            if name not in by_metric:
                by_metric[name] = []
                order.append(name)
            by_metric[name].extend(dict(x) for x in (m.get("information") or []))
    return [{"metricName": n, "information": _clarity_merge(by_metric[n])} for n in order], len(rows)


def _clarity_odd_note(f: str, t: str) -> str:
    """יום שנשמר לא בלילה (קלריטי סירב, והשמירה הצליחה רק בהמשך) מכסה 24 שעות שמסתיימות
    בשעת השמירה, לא יום קלנדרי מלא. התאריך לא משתנה, רק מסבירים (26.10.2026)."""
    try:
        rows = sb_select("bi_clarity_daily?select=day,fetched_at&dim=eq.&day=gte.%s&day=lte.%s&order=day.asc"
                         % (f, t)) or []
    except Exception:
        return ""
    odd = []
    for r in rows:
        try:
            at = dt.datetime.fromisoformat(r["fetched_at"].replace("Z", "+00:00")).astimezone(IL)
        except Exception:
            continue
        if not ((3, 30) <= (at.hour, at.minute) <= (5, 0)):
            odd.append("%s (עד %s)" % (dt.date.fromisoformat(r["day"]).strftime("%d.%m"), at.strftime("%H:%M")))
    if not odd:
        return ""
    return ("חלק מהימים מכסים 24 שעות שמסתיימות בשעת השמירה, לא יום קלנדרי מלא: "
            + ", ".join(odd) + ".")


def _clarity_cover(total_metrics, url_metrics):
    """כמה ביקורים נכנסו לפילוח לפי עמוד, מול הסה"כ."""
    tot = [r for m in (total_metrics or []) if m.get("metricName") == "Traffic" for r in m.get("information") or []]
    got = sum(_clarity_num(r.get("totalSessionCount")) or 0
              for m in url_metrics if m.get("metricName") == "Traffic" for r in m.get("information") or [])
    return {"pages": round(got),
            "total": round(_clarity_num(tot[0].get("totalSessionCount")) or 0) if tot else None}


def _clarity_avail():
    try:
        a = sb_select("bi_clarity_daily?select=day&dim=eq.&order=day.asc&limit=1") or []
        b = sb_select("bi_clarity_daily?select=day&dim=eq.&order=day.desc&limit=1") or []
        return {"min": a[0]["day"], "max": b[0]["day"]} if a and b else None
    except Exception:
        return None


def _owner_keren(request: Request) -> str:
    """כפתור "קרן" לבעלים בכל מסך, לא רק במסך הראשי (דורון, 25.10.2026: חיפש אותו
    בבריאות האתר ולא מצא). נכנס לשורת הכפתורים העליונה של המסך."""
    # 21.11.2026 (דורון: "תעיף לי מהממשק של הינשוף את הכפתור שכתוב עליו קרן ותעביר לי את זה תחת העין"): אין יותר כפתור
    # „קרן” באף מסך. התצוגה כמו קרן נבחרת מהעין במסך הראשי (שורה vakeren → /view-as/keren), והעוגייה מחזיקה בכל המסכים.
    # הפונקציה נשארת כדי שששת המסכים שקוראים לה לא ישתנו; היא מחזירה ריק.
    return ""


def _ops_switch(request: Request) -> str:
    """הכפתור החכם מכירות/תפעול בכל מסך של ינשוף המכירות, למי שיש לו את ינשוף גיבור
    (הבקשה, 2.11.2026 ערב: "המעבר צריך להיות מהתפריט ובנוסף מכל מסך בכל מקום"). במסך הראשי
    הוא יושב בכותרת (index.html, גוש OPS); בשאר המסכים הסקריפט מצמיד אותו למטה."""
    if not _can_ops(request):
        return ""
    return ('<script>document.addEventListener("DOMContentLoaded",function(){'
            'if(document.getElementById("opsswitch"))return;'
            'var d=document.createElement("div");d.id="opsswitch";d.setAttribute("dir","rtl");'
            'd.style.cssText="position:fixed;bottom:calc(12px + env(safe-area-inset-bottom,0px));right:max(12px,env(safe-area-inset-right,0px));z-index:200;'
            'display:inline-flex;border:1px solid #c9d3e0;border-radius:999px;overflow:hidden;background:#fff;box-shadow:0 4px 18px rgba(16,28,46,.18);font:600 12.5px system-ui,sans-serif";'
            'd.innerHTML=\'<span style="padding:8px 13px;min-height:36px;display:inline-flex;align-items:center;background:rgba(13,150,104,.12);color:#0b6e4f">מכירות</span>'
            '<a href="/ops" style="padding:8px 13px;min-height:36px;display:inline-flex;align-items:center;color:#2457a6;text-decoration:none">תפעול</a>\';'
            'document.body.appendChild(d);'
            # 22.11.2026 (דורון: "הקפסולה למטה מכירות/תפעול מסתירה לי"): הכפתור צף מעל השורות
            # האחרונות ומעל חלונות שנפתחים מלמטה (כרטיס לקוח). מקום בסוף העמוד, והכפתור נעלם
            # כל עוד חלון [aria-modal] פתוח, וכשגוללים למטה. גלילה למעלה מחזירה אותו.
            'document.body.style.paddingBottom="calc(64px + env(safe-area-inset-bottom,0px))";'
            'function modal(){var m=document.querySelectorAll("[aria-modal=true],dialog[open]");'
            'for(var i=0;i<m.length;i++){var e=m[i];if(e.closest("[aria-hidden=true]"))continue;'
            'if(e.getClientRects().length&&getComputedStyle(e).visibility!=="hidden")return true;}return false;}'
            'var down=false,ly=window.scrollY,cur=null;'
            'function upd(){var h=modal()||down;if(h===cur)return;cur=h;'  # בלי כתיבה כשאין שינוי: אחרת המשקיף מעיר את עצמו
            'd.style.opacity=h?"0":"1";d.style.pointerEvents=h?"none":"";'
            'd.setAttribute("aria-hidden",h?"true":"false");}'
            'd.style.transition="opacity .18s";'
            'window.addEventListener("scroll",function(){var y=window.scrollY;if(Math.abs(y-ly)<8)return;'
            'down=y>ly&&y>80;ly=y;upd();},{passive:true});'
            'new MutationObserver(upd).observe(document.body,{subtree:true,attributes:true,'
            'attributeFilter:["class","aria-hidden","style","open","hidden"],childList:true});'
            'upd();});</script>')


_OWL_NAV_RE = re.compile(r"window\.OWL_NAV = \[.*?\n\];", re.S)
_OWL_MENU_CSS = (
    '<style>'
    '.owlbar{display:flex;align-items:center;gap:11px;margin:0 0 12px}'
    '.owlham{width:46px;height:46px;flex:none;border:1px solid var(--line,#e2e9e5);border-radius:13px;'
    'background:var(--surface,#f4f8f6);color:var(--tx,#18241f);display:grid;place-items:center;cursor:pointer;padding:0}'
    '.owlham svg{width:24px;height:24px;fill:none;stroke:currentColor;stroke-width:1.9;stroke-linecap:round}'
    '.owlov{position:fixed;inset:0;background:rgba(10,18,14,.45);z-index:320;display:none;text-align:start}'
    '.owlov.on{display:block}'
    '.owlsheet{position:absolute;top:0;bottom:0;inset-inline-end:0;width:min(330px,88vw);background:var(--bg,#fff);'
    'color:var(--tx,#18241f);border-inline-start:1px solid var(--line,#e2e9e5);padding:14px;overflow:auto;'
    'font-family:inherit;direction:rtl}'
    '.owlhead{display:flex;align-items:center;justify-content:space-between;margin:0 0 10px}'
    '.owlhead b{font-size:17px}'
    '.owlx{width:44px;height:44px;border:0;background:transparent;color:inherit;cursor:pointer;border-radius:10px;'
    'display:grid;place-items:center;padding:0}'
    '.owlx svg{width:20px;height:20px;fill:none;stroke:currentColor;stroke-width:2.2;stroke-linecap:round}'
    '.owlg{font-size:10.5px;font-weight:700;letter-spacing:.09em;color:var(--tx3,#8a978f);margin:12px 4px 5px}'
    '.owlsheet a{display:flex;align-items:center;gap:9px;min-height:44px;padding:9px 11px;border-radius:11px;'
    'text-decoration:none;color:inherit;font-size:15px;border:1px solid transparent}'
    '.owlsheet a:hover{background:var(--surface,#f4f8f6);border-color:var(--line,#e2e9e5)}'
    '@media print{.owlbar,.owlov{display:none!important}}'
    '</style>')
_OWL_MENU_JS = r"""
(function(){
  function build(){
    if (document.getElementById('owlham')) return;
    var role = window.OWL_MENU_ROLE || {}, h = '', pend = null;
    (window.OWL_NAV || []).forEach(function(it){
      var last = it[it.length - 1];
      if (last === 'profit' && role.noprofit) return;
      if (last === 'ops' && !role.ops) return;
      if (last === 'rep' && !role.reports) return;
      if (last === 'calls' && !role.calls) return;
      if (it[0] === 'g') { pend = it[1]; return; }
      if (pend) { h += '<div class="owlg">' + pend + '</div>'; pend = null; }
      var href = it[0] === 'a' ? it[1] : '/?v=' + it[1];
      h += '<a href="' + href + '">' + it[2] + '</a>';
    });
    var bar = document.createElement('div');
    bar.className = 'owlbar';
    bar.innerHTML = '<button type="button" class="owlham" id="owlham" aria-label="תפריט">' +
      '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3.5 7h17"/><path d="M3.5 12h17"/><path d="M3.5 17h17"/></svg></button>';
    var ov = document.createElement('div');
    ov.className = 'owlov'; ov.id = 'owlov';
    ov.innerHTML = '<div class="owlsheet" role="dialog" aria-modal="true" aria-label="תפריט">' +
      '<div class="owlhead"><b>תפריט</b><button type="button" class="owlx" id="owlx" aria-label="סגירה">' +
      '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12"/><path d="M18 6L6 18"/></svg></button></div>' +
      '<div id="owllist">' + h + '</div></div>';
    var hd = document.querySelector('.hdr') || document.querySelector('header.top') || document.querySelector('.top');
    if (hd && hd.parentNode) hd.parentNode.insertBefore(bar, hd.nextSibling);
    else { bar.style.padding = '10px 16px 0'; document.body.insertBefore(bar, document.body.firstChild); }
    document.body.appendChild(ov);
    function open(){ ov.classList.add('on'); document.body.style.overflow = 'hidden'; }
    function close(){ ov.classList.remove('on'); document.body.style.overflow = ''; }
    document.getElementById('owlham').addEventListener('click', open);
    document.getElementById('owlx').addEventListener('click', close);
    ov.addEventListener('click', function(e){ if (e.target === ov) close(); });
    document.addEventListener('keydown', function(e){ if (e.key === 'Escape' && ov.classList.contains('on')) close(); });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', build); else build();
})();
"""


def _role_reports(request: Request) -> str:
    """שורת "דוחות להורדה" בתפריט של יחס ההמרה ושל תמהיל התנועה מוצגת רק למי שרשאי לפתוח
    את מסך הדוחות (בעלים ורום). התפקיד מוזרק מהשרת, כמו ops."""
    if not _can_reports(request):
        return ""
    return "<script>window.OWL_ROLE=window.OWL_ROLE||{};window.OWL_ROLE.reports=true;</script>"


def _role_calls(request: Request) -> str:
    """שורת "וואטסאפ וטלפון לפי סניף" בתפריט של יחס ההמרה ושל תמהיל התנועה: רק למי שרשאי לפתוח את
    המסך (_can_calls). התפקיד מוזרק מהשרת, כמו reports."""
    if not _can_calls(request):
        return ""
    return "<script>window.OWL_ROLE=window.OWL_ROLE||{};window.OWL_ROLE.calls=true;</script>"


def _owl_menu(request: Request, rom: bool = False) -> str:
    """תפריט הינשוף (ההמבורגר) למסכים שאין להם תפריט משלהם — לקוחות, חיפוש הזמנות, דוחות,
    קלריטי וינשוף גיבור (דורון, 22.11.2026: "אין את ההמבורגר של התפריט בראש העמוד. זה צריך להיות
    בכל מקום שהוא בממשק של הינשוף"). רשימת התפריט אינה עותק נוסף: היא נקראת מ-conversion.html,
    אותו מקור ש-QA משווה ללוח הראשי. שורות הרווח נחתכות בשרת למי שאינו רואה רווח, בדיוק כמו שם.
    שכבות עם מסך אחד או ניווט משלהן (קרן, היועצים, רום, דיגיטאץ') נשארות בלי תפריט, כמו עד היום."""
    # rom=True: במסך "וואטסאפ וטלפון לפי סניף" גם רום מקבל את כפתור התפריט (הבקשה, 3.12.2026: "תוודא שיהיה לו").
    # בשאר המסכים שלו אין שינוי.
    if _is_keren(request) or _is_yoatz(request) or (_is_rom(request) and not rom) or _is_digi(request):
        return ""
    try:
        with open(os.path.join(HERE, "conversion.html"), encoding="utf-8") as f:
            m = _OWL_NAV_RE.search(f.read())
    except Exception:
        m = None
    if not m:
        return ""
    nav = m.group(0)
    np = _is_noprofit(request)
    if np:
        nav = re.sub(r"/\*NOPROFIT\*/.*?/\*ENDNOPROFIT\*/", "", nav, flags=re.S)
    role = '{"noprofit":%s,"ops":%s,"reports":%s,"calls":%s}' % ("true" if np else "false",
                                                               "true" if _can_ops(request) else "false",
                                                               "true" if _can_reports(request) else "false",
                                                               "true" if _can_calls(request) else "false")
    return (_OWL_MENU_CSS + "<script>" + nav + "\nwindow.OWL_MENU_ROLE=" + role + ";" + _OWL_MENU_JS + "</script>")


def _keren_nav(request: Request, here: str) -> str:
    """שורת ניווט קטנה בין שלושת המסכים של קרן (אצלה תפריט הינשוף מוסתר)."""
    if not _is_keren(request):
        return ""
    items = (("/", "מכירות"), ("/site", "בריאות האתר"), ("/clarity", "קלריטי"), ("/abandoned", "נטישות בקופה"))
    links = "".join('<a href="%s"%s>%s</a>' % (u, ' class="on"' if u == here else "", t) for u, t in items)
    return ('<style>#krnav{display:flex;gap:6px;flex-wrap:wrap;margin:0 0 12px}'
            '#krnav a{font:500 13px system-ui,sans-serif;padding:7px 12px;border-radius:999px;'
            'border:1px solid #cdd8d2;color:inherit;text-decoration:none}'
            '#krnav a.on{background:#4a3aa7;border-color:#4a3aa7;color:#fff}</style>'
            '<script>window.OWL_KEREN=1;document.addEventListener("DOMContentLoaded",function(){'
            'var n=document.createElement("nav");n.id="krnav";n.innerHTML=%s;'
            'var h=document.querySelector("h1");if(h)h.parentNode.insertBefore(n,h);'
            'else{n.style.padding="10px 16px 0";document.body.insertBefore(n,document.body.firstChild);}});</script>'
            % json.dumps(links, ensure_ascii=False))


def _keren_bar(request: Request) -> str:
    """תגית קטנה בפינה השמאלית העליונה כשבעלים רואה כמו קרן. לחיצה עליה מחזירה
    לתצוגה שלו (דורון, 25.10.2026: במקום פס רחב). 29.10.2026: הכיתוב "קרן" לבדו נראה לו
    ככפתור שקרן עצמה רואה — לכן "יציאה מתצוגת קרן"."""
    who = _preview_label(request)
    if not who:
        return ""
    return ('<style>#krbar{position:fixed;top:8px;left:8px;z-index:200;background:#4a3aa7;color:#fff;'
            'font:600 12px system-ui,sans-serif;padding:4px 10px;border-radius:999px;'
            'text-decoration:none;opacity:.9}</style>'
            '<script>document.addEventListener("DOMContentLoaded",function(){'
            'var b=document.createElement("a");b.id="krbar";b.href="/view-as/off";'
            'b.title="חזרה לתצוגה שלי";b.textContent="יציאה מתצוגת ' + who + '";'
            'document.body.appendChild(b);});</script>')


@app.get("/view-as/keren")
def view_as_keren(request: Request):
    if not _is_doron(request):
        return RedirectResponse("/", status_code=303)
    resp = RedirectResponse("/site", status_code=303)
    resp.set_cookie(PREVIEW_COOKIE, "keren", max_age=8 * 3600, httponly=True,
                    secure=True, samesite="lax")
    return resp


@app.get("/view-as/rom")
def view_as_rom(request: Request):
    if not _is_doron(request):
        return RedirectResponse("/", status_code=303)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(PREVIEW_COOKIE, "rom", max_age=8 * 3600, httponly=True,
                    secure=True, samesite="lax")
    return resp


@app.get("/view-as/yoatz")
def view_as_yoatz(request: Request):
    if not _is_doron(request):
        return RedirectResponse("/", status_code=303)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(PREVIEW_COOKIE, "yoatz", max_age=8 * 3600, httponly=True,
                    secure=True, samesite="lax")
    return resp


@app.get("/view-as/dov")
def view_as_dov(request: Request):
    if not _is_doron(request):
        return RedirectResponse("/", status_code=303)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(PREVIEW_COOKIE, "dov", max_age=8 * 3600, httponly=True,
                    secure=True, samesite="lax")
    return resp


@app.get("/view-as/sharon")
def view_as_sharon(request: Request):
    if not _is_doron(request):
        return RedirectResponse("/", status_code=303)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(PREVIEW_COOKIE, "sharon", max_age=8 * 3600, httponly=True,
                    secure=True, samesite="lax")
    return resp


@app.get("/view-as/digi")
def view_as_digi(request: Request):
    if not _is_doron(request):
        return RedirectResponse("/", status_code=303)
    resp = RedirectResponse("/site", status_code=303)
    resp.set_cookie(PREVIEW_COOKIE, "digi", max_age=8 * 3600, httponly=True,
                    secure=True, samesite="lax")
    return resp


@app.get("/view-as/off")
def view_as_off(request: Request):
    resp = RedirectResponse("/", status_code=303)
    resp.delete_cookie(PREVIEW_COOKIE)
    return resp


# ---------- דיגיטאץ' — מסך המכירות הנפרד (/digitouch): מסלולים ----------
@app.get("/view-as/digisales")
def view_as_digisales(request: Request):
    if not _is_doron(request):
        return RedirectResponse("/", status_code=303)
    resp = RedirectResponse("/digitouch", status_code=303)
    resp.set_cookie(PREVIEW_COOKIE, "digisales", max_age=8 * 3600, httponly=True,
                    secure=True, samesite="lax")
    return resp


_DGS_HTML = "digitouch_sales.html"
_dgs_cache = {}   # (from, to) -> (time, data). חמש דקות: רענון חוזר לא מריץ שוב שתי שאילתות של שנה


def _dgs_today() -> dt.date:
    return dt.datetime.now(IL).date()


def _dgs_range(request: Request):
    """from/to מהכתובת (YYYY-MM-DD). ברירת מחדל: היום. גבולות: מ-1.1.2026 ועד היום."""
    today = _dgs_today()

    def one(k):
        v = (request.query_params.get(k) or "").strip()
        return dt.date.fromisoformat(v) if v else today      # ValueError -> 400 אצל הקורא

    f, t = one("from"), one("to")
    f, t = max(f, DGS_FIRST), min(t, today)
    if f > t:
        f, t = t, f
    return f, t


def _dgs_data(f: dt.date, t: dt.date, fresh: bool = False) -> dict:
    """שתי קריאות לסופאבייס (הזמנות, מוצרים) והסיכומים לפי סוכן ולפי סניף נבנים כאן.
    ההגדרה זהה למסכי הסניפים בינשוף (bi_branch_sources) — אותם חוקי ברזל, אותם ששת הסניפים.
    fresh=True (כפתור הרענון במסך, הבקשה 8.12.2026): מדלג על מטמון חמש הדקות, אבל לא יותר
    מפעם בחמש שניות לאותה תקופה — לחיצות חוזרות לא מריצות שוב ושוב שתי שאילתות של שנה."""
    key = (f.isoformat(), t.isoformat())
    hit = _dgs_cache.get(key)
    if hit and time.time() - hit[0] < (5 if fresh else 300):
        return hit[1]
    prm = {"p_from": key[0], "p_to": key[1]}
    orders = sb_rpc("bi_digi_orders", prm) or []
    products = sb_rpc("bi_digi_products", prm) or []
    ag, br, net = {}, {}, 0.0
    for o in orders:
        n = float(o.get("n") or 0)
        net += n
        k = (o.get("a") or "—", o.get("b") or "")
        a = ag.setdefault(k, {"agent": k[0], "branch": k[1], "orders": 0, "net": 0.0})
        a["orders"] += 1
        a["net"] += n
        b = br.setdefault(k[1], {"branch": k[1], "store": [0, 0.0], "phone": [0, 0.0], "site": [0, 0.0]})
        ch = {"בטלפון": "phone", "אתר": "site"}.get(o.get("ch"), "store")
        b[ch][0] += 1
        b[ch][1] += n
    agents = sorted(ag.values(), key=lambda x: -x["net"])
    for a in agents:
        a["net"] = round(a["net"], 2)
    branches = []
    for b in br.values():
        branches.append({"branch": b["branch"],
                         "orders": b["store"][0] + b["phone"][0] + b["site"][0],
                         "net": round(b["store"][1] + b["phone"][1] + b["site"][1], 2),
                         "store": {"orders": b["store"][0], "net": round(b["store"][1], 2)},
                         "phone": {"orders": b["phone"][0], "net": round(b["phone"][1], 2)},
                         "site": {"orders": b["site"][0], "net": round(b["site"][1], 2)}})
    branches.sort(key=lambda x: -x["net"])
    data = {"from": key[0], "to": key[1], "vat": DGS_VAT, "first": DGS_FIRST.isoformat(),
            "today": _dgs_today().isoformat(), "updated": _state.get("last_sync"),
            "totals": {"orders": len(orders), "net": round(net, 2)},
            "agents": agents, "branches": branches, "products": products, "orders": orders}
    _dgs_cache[key] = (time.time(), data)
    while len(_dgs_cache) > 48:
        _dgs_cache.pop(next(iter(_dgs_cache)))
    return data


def _dgs_login_html(err: str = "") -> str:
    e = '<div class="err">' + err + "</div>" if err else ""
    return ("""<!DOCTYPE html><html lang="he" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex,nofollow">
<title>ויטוריו דיוואני — מכירות — כניסה</title><style>
:root{--bd:#0d9668;--bg:#f4f8f6;--card:#ffffff;--line2:#cdd8d2;--tx:#0f1512;--tx3:#53635c;--dfg:#a3271f}
html,body{background:var(--bg);color:var(--tx);margin:0;font-family:"Heebo","Assistant",system-ui,-apple-system,"Segoe UI",Roboto,"Noto Sans Hebrew",Arial,sans-serif}
.wrap{min-height:100svh;display:flex;align-items:center;justify-content:center;padding:24px}
.card{width:100%;max-width:400px;background:var(--card);border:1px solid #e2e9e5;border-radius:14px;padding:22px 18px;box-sizing:border-box}
h1{font-size:19px;font-weight:700;margin:0 0 4px;text-align:center}
.vd{font-size:12px;letter-spacing:.14em;color:var(--tx3);text-align:center;margin:0 0 14px;direction:ltr}
p{font-size:13px;color:var(--tx3);margin:0 0 16px;text-align:center}
label{display:block;font-size:13px;font-weight:700;margin:0 0 6px}
input{width:100%;height:46px;border:1px solid var(--line2);border-radius:10px;background:var(--bg);color:var(--tx);font-family:inherit;font-size:16px;padding:0 12px;box-sizing:border-box;margin:0 0 12px}
button{width:100%;height:46px;border:0;border-radius:10px;background:var(--bd);color:#fff;font-family:inherit;font-size:16px;font-weight:700;cursor:pointer;margin-top:4px}
.err{color:var(--dfg);font-size:13px;margin:0 0 10px;text-align:center}
.ft{font-size:12px;color:var(--tx3);text-align:center;margin:14px 0 0}
</style></head><body><div class="wrap"><form class="card" method="post" action="/digitouch/login" autocomplete="on">
<div class="vd">VITORIO DIVANI</div><h1>מכירות — כניסה</h1><p>הזמנות מ-1.1.2026 · לפי סוכנים, סניפים ומוצרים</p>""" + e + """
<label for="u">שם משתמש</label><input id="u" name="u" autocomplete="username" autocapitalize="none" autocorrect="off" spellcheck="false" required>
<label for="p">סיסמה</label><input id="p" name="p" type="password" autocomplete="current-password" maxlength="40" required>
<button type="submit">כניסה</button>
<div class="ft">כל כניסה נרשמת ביומן עם השם והשעה</div>
</form></div></body></html>""")


@app.get("/digitouch/login")
def dgs_login_get(request: Request):
    if _is_dgs(request):
        return RedirectResponse("/digitouch", status_code=303)
    return HTMLResponse(_dgs_login_html(), headers={"Cache-Control": "no-store"})


@app.post("/digitouch/login")
async def dgs_login_post(request: Request):
    ip = _client_ip(request)
    if _too_many_fails(ip):
        return HTMLResponse(_dgs_login_html("יותר מדי ניסיונות — נסה שוב בעוד עשר דקות"), status_code=429)
    body = (await request.body()).decode("utf-8", "replace")
    form = urllib.parse.parse_qs(body)
    u = form.get("u", [""])[0].strip().casefold()
    p = form.get("p", [""])[0]
    user = {"eyal": "eyal", "אייל": "eyal", "adi": "adi", "עדי": "adi"}.get(u, "")
    if not user or not _match(p, _dgs_pass(user)):
        _note_fail(ip)
        _log_login(request, False, (DGS_NAMES.get(user) or u[:20] or "?") + " (דיגיטאץ' מכירות)")
        return HTMLResponse(_dgs_login_html("שם משתמש או סיסמה שגויים"), status_code=401)
    _log_login(request, True, DGS_NAMES[user] + " (דיגיטאץ' מכירות)")
    resp = RedirectResponse("/digitouch", status_code=303)
    # ספק חיצוני: 30 יום, ואז סיסמה מחדש (כמו כפיר ואייל במסך בריאות האתר)
    resp.set_cookie(DGS_COOKIE, _dgs_token(user), max_age=60 * 60 * 24 * 30,
                    httponly=True, secure=_is_https(request), samesite="lax")
    return resp


@app.get("/digitouch/logout")
def dgs_logout(request: Request):
    resp = RedirectResponse("/digitouch/login", status_code=303)
    resp.delete_cookie(DGS_COOKIE)
    return resp


@app.get("/digitouch")
def dgs_page(request: Request):
    if not _is_dgs(request):
        return RedirectResponse("/digitouch/login", status_code=303)
    try:
        with open(os.path.join(HERE, _DGS_HTML), encoding="utf-8") as f:
            html = f.read()
    except Exception:
        return HTMLResponse("<div dir='rtl' style='font-family:sans-serif;padding:40px'>המסך לא נמצא.</div>",
                            status_code=404)
    who = _dgs_who(request) or "אייל ועדי (תצוגה)"
    cfg = {"who": who, "today": _dgs_today().isoformat(), "first": DGS_FIRST.isoformat(),
           "vat": DGS_VAT, "preview": _dgs_preview(request)}
    inj = "<script>window.DGS=" + json.dumps(cfg, ensure_ascii=False) + ";</script>" + _keren_bar(request)
    html = html.replace("</head>", inj + chr(10) + "</head>", 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@app.get("/api/digitouch/sales")
def dgs_api_sales(request: Request):
    if not _is_dgs(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    try:
        f, t = _dgs_range(request)
    except ValueError:
        return JSONResponse({"error": "bad date"}, status_code=400)
    try:
        data = _dgs_data(f, t, fresh=request.query_params.get("fresh") == "1")
    except Exception as e:
        print("digitouch sales failed:", repr(e)[:200], flush=True)
        return JSONResponse({"error": "data"}, status_code=502)
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@app.get("/api/digitouch/sales.xlsx")
def dgs_api_xlsx(request: Request):
    """אקסל: שורה לכל הזמנה (לקוח עם שלוש הזמנות = שלוש שורות), ערך אחד בכל תא, הסכום גם לפני
    וגם כולל מע"מ. אין בו שעת רכישה: בפריוריטי תאריך ההזמנה (CURDATE) הוא יום בלי שעה."""
    if not _is_dgs(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    try:
        f, t = _dgs_range(request)
        data = _dgs_data(f, t)
    except ValueError:
        return JSONResponse({"error": "bad date"}, status_code=400)
    except Exception as e:
        print("digitouch xlsx failed:", repr(e)[:200], flush=True)
        return JSONResponse({"error": "data"}, status_code=502)
    rng = f.strftime("%d.%m.%Y") + " – " + t.strftime("%d.%m.%Y")
    stamp = dt.datetime.now(IL).strftime("%d.%m.%Y %H:%M")
    rows = [[("הזמנות ויטוריו דיוואני — " + rng, "t")],
            [("שורה לכל הזמנה · שם פרטי בלבד · הזמנות (לא אספקות) · הופק " + stamp, "s")],
            [],
            [(h, "h") for h in ("מספר הזמנה", "יום הרכישה", "סניף", "ערוץ", "סוכן", "שם פרטי לקוח",
                                "סכום לפני מע\"מ ₪", "סכום כולל מע\"מ ₪")]]
    for o in data["orders"]:
        n = float(o.get("n") or 0)
        rows.append([(o.get("o") or "", "s"), (o.get("d") or "", "d"), (o.get("b") or "", "s"),
                     (o.get("ch") or "", "s"), (o.get("a") or "", "s"), (o.get("fn") or "", "s"),
                     (round(n, 2), "c"), (round(n * (1 + DGS_VAT), 2), "c")])
    blob = xlsx.build([("הזמנות", rows, [16, 12, 13, 9, 12, 14, 16, 16])])
    who = _dgs_who(request) or "תצוגה"
    _log_login(request, True, who + " (דיגיטאץ' מכירות) · אקסל " + rng + " · " + str(len(data["orders"])) + " הזמנות")
    name = "divani_orders_" + f.strftime("%d.%m.%Y") + "-" + t.strftime("%d.%m.%Y") + ".xlsx"
    return Response(blob, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": "attachment; filename=" + name,
                             "Cache-Control": "no-store"})


# ---------- חיפוש הזמנות (דורון, 25.10.2026) ----------
# לבעלים בלבד. מחפש לפי מספר הזמנה, שם, טלפון, מייל או מספר לקוח, בשני מקורות:
# הזמנות פריוריטי (bi_order_lines) והזמנות האתר (bi_web_orders). הטלפון של לקוחות
# פריוריטי לא נשמר אצלנו בכלל (רק גיבוב, מטעמי פרטיות), ולכן חיפוש בטלפון מוצא את
# הזמנת האתר, ומשם את הזמנת פריוריטי שמקושרת אליה דרך מספר ההזמנה באתר (REFERENCE).
_OS_LINES = "bi_order_lines"
_OS_REF_COLS = ("wr", "wref", "web_ref", "reference", "woo_ref")   # שם העמודה של REFERENCE לא מתועד
_os_ref_col = {"v": None}


def _os_sel(path):
    try:
        return sb_select(path) or []
    except Exception as e:
        print("ordersearch:", path.split("?")[0], repr(e)[:160], flush=True)
        return []


def _os_like(v):
    return urllib.parse.quote("*" + v.replace("*", "").replace(",", " ") + "*")


def _os_ref_column():
    if _os_ref_col["v"] is None:
        for c in _OS_REF_COLS:
            try:
                sb_select("%s?select=%s&limit=1" % (_OS_LINES, c))
                _os_ref_col["v"] = c
                break
            except Exception:
                continue
        else:
            _os_ref_col["v"] = ""
    return _os_ref_col["v"]


def _os_pri(filter_qs):
    ref = _os_ref_column()
    cols = "ordname,ord_date,cdes,custname,branch,agent,status,otype,pdes,qprice" + ("," + ref if ref else "")
    return _os_sel("%s?select=%s&%s&order=ord_date.desc&limit=600" % (_OS_LINES, cols, filter_qs))


_OS_WEB_COLS = "number,date_created,status,total,billing_name,billing_phone,billing_city,customer_email,payment_method"


def _os_web(filter_qs, limit=60):
    return _os_sel("bi_web_orders?select=%s&%s&order=date_created.desc&limit=%d" % (_OS_WEB_COLS, filter_qs, limit))


def _os_digits(v):
    return re.sub(r"\D", "", v or "")


@app.get("/api/ordersearch")
def api_ordersearch(request: Request, q: str = ""):
    if not _can_search_orders(request):
        return JSONResponse({"error": "auth"}, status_code=403)
    q = (q or "").strip()[:80]
    if len(q) < 2:
        return JSONResponse({"error": "צריך לפחות 2 תווים"}, status_code=400)
    digits = _os_digits(q)
    has_letters = bool(re.search(r"[A-Za-z\u0590-\u05FF]", q))
    pri, web = [], []
    if "@" in q:
        web += _os_web("customer_email=ilike." + _os_like(q))
    if has_letters:
        # מספר הזמנה בפריוריטי (SO26INT000624) או שם לקוח
        pri += _os_pri("or=(ordname.ilike.%s,cdes.ilike.%s,custname.eq.%s)"
                       % (_os_like(q), _os_like(q), urllib.parse.quote(q)))
        web += _os_web("billing_name=ilike." + _os_like(q))
    if digits and not has_letters:
        if len(digits) >= 7:                       # טלפון
            tail = digits[-9:]
            cand = _os_web("billing_phone=ilike." + _os_like(digits[-4:]), limit=400)
            web += [w for w in cand if _os_digits(w.get("billing_phone")).endswith(tail)]
        if len(digits) <= 8:                       # מספר הזמנה באתר / מספר לקוח / סוף מספר הזמנה
            web += _os_web("number=eq." + digits)
            pri += _os_pri("or=(ordname.ilike.%s,custname.eq.%s)" % (_os_like(digits), urllib.parse.quote(q)))
    # קישור בין שני המקורות דרך מספר ההזמנה באתר
    ref = _os_ref_column()
    if ref:
        nums = sorted({str(w.get("number")) for w in web if w.get("number")} - {""})
        if nums:
            pri += _os_pri("%s=in.(%s)" % (ref, ",".join(urllib.parse.quote(n) for n in nums[:50])))
        refs = sorted({str(r.get(ref) or "").strip() for r in pri} - {""})
        refs = [x for x in refs if x.isdigit()]
        if refs:
            web += _os_web("number=in.(%s)" % ",".join(refs[:50]))
    orders = {}
    for r in pri:
        o = r.get("ordname") or ""
        if not o:
            continue
        g = orders.setdefault(o, {"ordname": o, "date": r.get("ord_date"), "name": r.get("cdes") or "",
                                  "cust": r.get("custname") or "", "branch": r.get("branch") or "",
                                  "agent": r.get("agent") or "", "status": r.get("status") or "",
                                  "type": r.get("otype") or "", "web": (r.get(ref) or "") if ref else "",
                                  "total": 0.0, "items": [], "_k": set()})
        k = (r.get("pdes"), r.get("qprice"))
        if k in g["_k"]:
            continue
        g["_k"].add(k)
        price = float(r.get("qprice") or 0)
        g["total"] += price
        if price and r.get("pdes"):
            g["items"].append({"d": r.get("pdes"), "s": round(price)})
    pri_out = sorted(orders.values(), key=lambda g: str(g["date"] or ""), reverse=True)[:60]
    for g in pri_out:
        g.pop("_k", None)
        g["total"] = round(g["total"])
    seen, web_out = set(), []
    for w in web:
        n = str(w.get("number") or "")
        if n and n not in seen:
            seen.add(n)
            web_out.append(w)
    web_out.sort(key=lambda w: str(w.get("date_created") or ""), reverse=True)
    return JSONResponse({"q": q, "priority": pri_out, "web": web_out[:60]},
                        headers={"Cache-Control": "no-store"})


# פרטי לקוח מלאים להזמנה (דורון, 25.10.2026: "אני צריך שייתן את כל הפרטים המזהים כולל
# טלפונים. הכל"). נשלף מפריוריטי בזמן הצפייה בלבד ולא נשמר אצלנו — הטלפון של לקוחות
# פריוריטי לא נכנס למסד (מזעור מידע). בלי $select: שדה שלא קיים בפריוריטי מחזיר 400
# ומפיל את כל הבקשה (לקח CELLPHONE מ-17.9), ולכן מושכים הכל ובוחרים כאן.
_OS_ID_FIELD = re.compile(r"PHONE|TEL|FAX|MAIL|ADDR|CITY|STATE|ZIP|COUNTRY|CUSTDES|CDES|NAME|SPEC2|"
                          r"WTAXNUM|VATNUM|IDNUM|CONTACT|NOTE|REMARK|SHIP|DETAILS", re.I)
_OS_LABELS = {"CUSTDES": "שם", "CDES": "שם", "CUSTNAME": "מס' לקוח", "PHONE": "טלפון", "SPEC2": "טלפון נוסף",
              "FAX": "פקס", "EMAIL": "מייל", "ADDRESS": "כתובת", "ADDRESS2": "כתובת 2", "ADDRESS3": "כתובת 3",
              "STATE": "עיר", "STATEA": "עיר", "CITYNAME": "עיר", "ZIP": "מיקוד", "COUNTRYNAME": "ארץ",
              "WTAXNUM": "ת.ז./ח.פ.", "VATNUM": "מספר עוסק", "PHONENUM": "טלפון", "CELLPHONE": "נייד",
              "NAME": "שם איש קשר", "ORDNAME": "מס' הזמנה", "DETAILS": "פרטים", "SHIPREMARK": "הערת משלוח"}


def _os_pri_get(path):
    auth = "Basic " + base64.b64encode(f"{PRI_USER}:{PRI_PASS}".encode("utf-8")).decode("ascii")
    j = json.loads(_http(f"{PRI_BASE}/{path}", {"Authorization": auth, "Accept": "application/json"},
                         timeout=60).decode("utf-8"))
    return j.get("value", []) if isinstance(j, dict) else []


def _os_pick(rec):
    out = []
    for k, v in (rec or {}).items():
        if isinstance(v, (int, float)) and not isinstance(v, bool) and k in ("ZIP",):
            v = str(v)
        if not isinstance(v, str) or not v.strip() or not _OS_ID_FIELD.search(k):
            continue
        if k.endswith("_SUBFORM"):
            continue
        out.append({"k": _OS_LABELS.get(k, k), "v": v.strip(), "f": k})
    return out


@app.get("/api/ordersearch/detail")
def api_ordersearch_detail(request: Request, ord: str = "", cn: str = ""):
    if not _can_search_orders(request):
        return JSONResponse({"error": "auth"}, status_code=403)
    if not (PRI_BASE and PRI_USER):
        return JSONResponse({"error": "אין חיבור לפריוריטי."})
    o = re.sub(r"[^A-Za-z0-9_-]", "", ord or "")[:30]
    c = re.sub(r"[^A-Za-z0-9_-]", "", cn or "")[:30]
    out = {"cust": [], "order": [], "ship": [], "errors": []}
    if c:
        try:
            recs = _os_pri_get("CUSTOMERS?$filter=CUSTNAME%20eq%20'" + urllib.parse.quote(c) + "'")
            out["cust"] = _os_pick(recs[0]) if recs else []
        except Exception as e:
            out["errors"].append("כרטיס לקוח: " + type(e).__name__)
    if o:
        recs = []
        try:
            recs = _os_pri_get("ORDERS?$filter=ORDNAME%20eq%20'" + urllib.parse.quote(o) + "'&$expand=SHIPTO2_SUBFORM")
        except Exception:
            try:
                recs = _os_pri_get("ORDERS?$filter=ORDNAME%20eq%20'" + urllib.parse.quote(o) + "'")
            except Exception as e:
                out["errors"].append("הזמנה: " + type(e).__name__)
        if recs:
            r0 = recs[0]
            out["order"] = [x for x in _os_pick(r0) if x["f"] not in ("CDES", "CUSTNAME", "ORDNAME", "AGENTNAME", "BRANCHNAME")]
            ship = r0.get("SHIPTO2_SUBFORM")
            if isinstance(ship, dict):
                ship = [ship]
            for srec in ship or []:
                out["ship"] += _os_pick(srec)
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@app.get("/orders")
def orders_page(request: Request):
    """חיפוש הזמנות — לבעלים ולרום."""
    if not _logged_in(request):
        return RedirectResponse("/login", status_code=303)
    if not _can_search_orders(request):
        return RedirectResponse("/", status_code=303)
    try:
        with open(os.path.join(HERE, "orders.html"), encoding="utf-8") as f:
            html = f.read()
    except Exception:
        return HTMLResponse("<div dir='rtl' style='font-family:sans-serif;padding:40px'>המסך לא נמצא.</div>",
                            status_code=404)
    html = html.replace("</head>", _owl_menu(request) + chr(10) + "</head>", 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache, must-revalidate"})


@app.get("/clarity")
def clarity_page(request: Request):
    """קלריטי — איך גולשים מתנהגים באתר: ביקורים, גלילה, הקלקות כועסות, שגיאות. בלי שמות לקוחות."""
    if not _logged_in(request):
        return RedirectResponse("/login", status_code=303)
    try:
        with open(os.path.join(HERE, "clarity.html"), encoding="utf-8") as f:
            html = f.read()
    except Exception:
        return HTMLResponse("<div dir='rtl' style='font-family:sans-serif;padding:40px'>"
                            "המסך לא נמצא.</div>", status_code=404)
    role = '<script>window.OWL_ROLE={"noprofit":%s,"owner":%s,"keren":%s};</script>' % (
        "true" if _is_noprofit(request) else "false",
        "true" if _is_admin(request) else "false",
        "true" if _is_keren(request) else "false")
    role += _keren_bar(request) + _keren_nav(request, "/clarity")
    html = html.replace("</head>", role + _owl_menu(request) + _owner_keren(request) + _ops_switch(request) + chr(10) + "</head>", 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache, must-revalidate"})


@app.get("/api/clarity")
def api_clarity(request: Request, days: int = 3, dim: str = "", f: str = "", t: str = ""):
    """days=1/3: חי מקלריטי. f/t (YYYY-MM-DD): מהשמירה הלילית, בלי לגעת במכסה."""
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    if not CLARITY_TOKEN:
        return JSONResponse({"error": "חסר מפתח של קלריטי (CLARITY_TOKEN ב-Render)."})
    dim = dim if dim in _CLARITY_DIMS else ""
    if f:
        try:
            d0 = dt.date.fromisoformat(f)
            d1 = dt.date.fromisoformat(t) if t else d0
        except ValueError:
            return JSONResponse({"error": "תאריך לא תקין."}, status_code=400)
        if d1 < d0:
            d0, d1 = d1, d0
        try:
            rows, n = _clarity_range(d0.isoformat(), d1.isoformat(), dim)
        except Exception:
            return JSONResponse({"error": "השמירה הלילית עוד לא הופעלה (חסרה הטבלה bi_clarity_daily).",
                                 "avail": None})
        avail = _clarity_avail()
        if not n:
            return JSONResponse({"error": "אין נתונים שמורים לתקופה הזו. השמירה הלילית התחילה "
                                          + (("ב-" + avail["min"]) if avail else "רק עכשיו")
                                          + ", ומה שלפני כן קלריטי לא מוסר.", "avail": avail})
        cover = None
        if dim == "url":
            try:
                cover = _clarity_cover(_clarity_range(d0.isoformat(), d1.isoformat(), "")[0], rows)
            except Exception:
                pass
        return JSONResponse({"from": d0.isoformat(), "to": d1.isoformat(), "dim": dim, "metrics": rows,
                             "stored_days": n, "span_days": (d1 - d0).days + 1, "avail": avail,
                             "cover": cover, "at": "", "note": _clarity_odd_note(d0.isoformat(), d1.isoformat())}, headers={"Cache-Control": "no-store"})
    days = 1 if days <= 1 else 3
    rows, at, note = _clarity_fetch(days, dim)
    if rows is None:
        return JSONResponse({"error": note, "avail": _clarity_avail(), "state": _clarity_state()})
    at_il = dt.datetime.fromtimestamp(at, IL).strftime("%d.%m %H:%M")
    cover = None
    if dim == "url":
        # קלריטי שולח בפילוח לפי עמוד רק חלק מהשורות (כל הקלקה על מודעה היא כתובת נפרדת,
        # והן נחתכות). 25.10: 1,358 ביקורים מתוך 15,486. המסך מציג את זה במפורש.
        main = _clarity_cache.get((days, ""))
        cover = _clarity_cover(main[1] if main else [], rows)
    return JSONResponse({"days": days, "dim": dim, "metrics": rows, "at": at_il, "note": note, "cover": cover,
                         "avail": _clarity_avail(), "state": _clarity_state()}, headers={"Cache-Control": "no-store"})


@app.get("/abandoned")
def abandoned_page(request: Request):
    """נטישות בקופה — מי הגיע לתשלום ולא שילם. רשימה לנציג שמתקשר. מאחורי סיסמה."""
    if not _logged_in(request):
        return RedirectResponse("/login", status_code=303)
    try:
        with open(os.path.join(HERE, "checkout_abandon.html"), encoding="utf-8") as f:
            html = f.read()
    except Exception:
        return HTMLResponse("<div dir='rtl' style='font-family:sans-serif;padding:40px'>"
                            "המסך לא נמצא.</div>", status_code=404)
    role = '<script>window.OWL_ROLE={"noprofit":%s,"owner":%s,"ops":%s};</script>' % (
        "true" if _is_noprofit(request) else "false",
        "true" if _is_admin(request) else "false",
        "true" if _can_ops(request) else "false")
    if _is_keren(request):
        # קרן: צפייה בלבד — בלי תפריט הינשוף, בלי יומן ההודעות הפנימי ובלי רישום שיחות
        role += (_keren_bar(request) + _keren_nav(request, "/abandoned")
                 + '<style>.owlham,.card:has(#msgList),#actChips,#actMsg{display:none!important}</style>')
    html = html.replace("</head>", role + _owner_keren(request) + _ops_switch(request) + chr(10) + "</head>", 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache, must-revalidate"})


@app.get("/api/abandoned/order")
def api_abandoned_order(request: Request, number: str = ""):
    """הזמנה אחת לעומק: הפריטים, התשלום, סיבת הביטול (מהערות ווקומרס), והזמנות אחרות של אותו לקוח."""
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    try:
        return JSONResponse({"rows": sb_rpc("bi_web_order_detail", {"p_number": number}) or []})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)


@app.post("/api/abandoned/action")
async def api_abandoned_action(request: Request):
    """רישום פעולה על נטישה: call (נרשם אוטומטית בלחיצה על הטלפון) / answered / no_answer /
    not_interested / irrelevant / note. זה מה שמאפשר להבדיל 'הוצל בשיחה' מ'קנה לבד'."""
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    number = str(body.get("number") or "").strip()
    action = str(body.get("action") or "").strip()
    if not number or action not in ("call", "answered", "no_answer", "not_interested", "irrelevant", "note"):
        return JSONResponse({"error": "bad request"}, status_code=400)
    who = _who_cookie(request)
    rep = str(body.get("who") or "").strip()[:40]
    if rep:
        who = rep if who == "צוות" else f"{who} ({rep})"
    try:
        rid = sb_rpc("bi_abandon_action", {"p_number": number, "p_action": action, "p_who": who,
                                           "p_note": str(body.get("note") or "")[:300] or None})
        return JSONResponse({"ok": True, "id": rid, "who": who})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)


@app.post("/api/cartcapture")
async def api_cartcapture(request: Request):
    """לכידת עגלה מהאתר בזמן אמת, מהתוסף owl-cart-capture. מאומת ב-HMAC משותף
    (OWL_CART_SECRET) ולא מאחורי סיסמת המסך — התוסף מדבר עם השרת ישירות. שלב
    'form' = הוקלד טלפון או מייל (יש למי לפנות), 'cart' = רק הוסיף לעגלה.
    הקליטה מצטברת: כל פעימה משלימה שדות ואינה דורסת מה שכבר נלכד (bi_cart_upsert)."""
    raw = await request.body()
    sig = request.headers.get("X-OWL-Sign", "")
    good = OWL_CART_SECRET and sig and hmac.compare_digest(
        sig, hmac.new(OWL_CART_SECRET.encode("utf-8"), raw, hashlib.sha256).hexdigest())
    if not good:
        return JSONResponse({"error": "auth"}, status_code=401)
    try:
        b = json.loads(raw.decode("utf-8"))
    except Exception:
        return JSONResponse({"error": "bad json"}, status_code=400)
    if not str(b.get("cart_id") or "").strip():
        return JSONResponse({"error": "no cart_id"}, status_code=400)
    email = str(b.get("email") or "").strip().lower()
    # הזמנות בדיקה של הצוות לא נכנסות לרשימת מי לפנות אליו.
    if email.endswith("@divani.co.il") or re.match(r"^(test|בדיקה|demo)", email):
        return JSONResponse({"ok": True, "skipped": "staff"})
    try:
        stage = sb_rpc("bi_cart_upsert", {"p": b})
        return JSONResponse({"ok": True, "stage": stage})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)


@app.get("/api/abandoned")
def api_abandoned(request: Request, days: int = 30, f: str = "", t: str = ""):
    """הזמנות אתר שהגיעו לקופה ולא שולמו (failed / pending / cancelled שלא בוטלו ידנית),
    למעט לקוח שהשלים הזמנה אחרת תוך שבוע. סיכום מול מה ששולם באותה תקופה."""
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    days = max(1, min(int(days), 3650))
    p_from, p_to, _ = _range_args(days * 24, f, t)
    rng = {"p_from": p_from, "p_to": p_to}
    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as ex:
            fs = ex.submit(sb_rpc, "bi_web_abandoned_summary_range", rng)
            fr = ex.submit(sb_rpc, "bi_web_abandoned_range", rng)
            return JSONResponse({"days": days, "from": p_from, "to": p_to,
                                 "summary": fs.result() or [], "rows": fr.result() or []})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)


# ---------- supabase / priority helpers ----------

def _http(url, headers, data=None, timeout=180, method=None):
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def sb_rpc(fn: str, params: dict):
    body = json.dumps(params).encode("utf-8")
    out = _http(f"{SB_URL}/rest/v1/rpc/{fn}",
                {"apikey": SB_KEY, "Authorization": "Bearer " + SB_KEY,
                 "Content-Type": "application/json"}, data=body, timeout=120)
    return json.loads(out.decode("utf-8")) if out else None


def sb_insert(table: str, row: dict):
    body = json.dumps(row).encode("utf-8")
    _http(f"{SB_URL}/rest/v1/{table}",
          {"apikey": SB_KEY, "Authorization": "Bearer " + SB_KEY,
           "Content-Type": "application/json", "Prefer": "return=minimal"},
          data=body, timeout=60)


def sb_upsert(path: str, rows: list):
    # path = "table?on_conflict=col_a,col_b" (PostgREST bulk upsert).
    # merge-duplicates = a row that already exists is overwritten, not duplicated.
    body = json.dumps(rows, ensure_ascii=False).encode("utf-8")
    _http(f"{SB_URL}/rest/v1/{path}",
          {"apikey": SB_KEY, "Authorization": "Bearer " + SB_KEY,
           "Content-Type": "application/json",
           "Prefer": "resolution=merge-duplicates,return=minimal"},
          data=body, timeout=120)


def sb_select(path: str):
    # path = "table?select=...&order=...&limit=..." (PostgREST GET)
    out = _http(f"{SB_URL}/rest/v1/{path}",
                {"apikey": SB_KEY, "Authorization": "Bearer " + SB_KEY},
                timeout=30)
    return json.loads(out.decode("utf-8")) if out else []


# REFERENCE carries the WooCommerce order number on website orders — the only
# field that links the two systems. Verified 17.8.26: of 25 Priority orders in a
# three-week window that had one, 23 matched a live website order exactly.
PRI_SEL = ("$select=ORDNAME,CURDATE,ORDSTATUSDES,AGENTNAME,CUSTNAME,CDES,BRANCHNAME,"
           "TYPEDES,REFERENCE"
           "&$expand=ORDERITEMS_SUBFORM($select=PARTNAME,PDES,QPRICE,QPROFIT,TQUANT)")


def priority_pull(d_from: dt.date, d_to: dt.date):
    """Pull orders whose CURDATE date-string is within [d_from, d_to]."""
    auth = "Basic " + base64.b64encode(f"{PRI_USER}:{PRI_PASS}".encode("utf-8")).decode("ascii")
    lo = (d_from - dt.timedelta(days=1)).isoformat() + "T00:00:00%2B02:00"
    hi = (d_to + dt.timedelta(days=2)).isoformat() + "T00:00:00%2B02:00"
    url = f"{PRI_BASE}/ORDERS?$filter=CURDATE%20ge%20{lo}%20and%20CURDATE%20lt%20{hi}&{PRI_SEL}"
    orders, guard = [], 0
    while url and guard < 100:
        guard += 1
        j = json.loads(_http(url, {"Authorization": auth, "Accept": "application/json"},
                             timeout=180).decode("utf-8"))
        orders += j.get("value", [])
        url = j.get("@odata.nextLink")
    rows, n_orders = [], 0
    lo_s, hi_s = d_from.isoformat(), d_to.isoformat()
    for o in orders:
        d = (o.get("CURDATE") or "")[:10]
        if not (lo_s <= d <= hi_s):
            continue
        lines = o.get("ORDERITEMS_SUBFORM") or []
        if not lines:
            continue
        n_orders += 1
        for i, ln in enumerate(lines):
            rows.append({"o": o.get("ORDNAME") or "", "d": d,
                         "a": o.get("AGENTNAME") or "", "cn": o.get("CUSTNAME") or "",
                         "c": o.get("CDES") or "", "b": o.get("BRANCHNAME") or "",
                         "st": o.get("ORDSTATUSDES") or "",
                         "t": o.get("TYPEDES") or "",
                         "pn": ln.get("PARTNAME") or "", "pd": ln.get("PDES") or "",
                         "s": round(float(ln.get("QPRICE") or 0), 2),
                         "p": round(float(ln.get("QPROFIT") or 0), 2),
                         "q": (None if ln.get("TQUANT") is None
                               else round(float(ln.get("TQUANT") or 0), 3)),
                         "ln": i,
                         "wr": (o.get("REFERENCE") or "").strip()})
    return n_orders, rows


# ---------- מכירות האתר בזמן אמת (דורון 27.10.2026, שאלה 116 = א) ----------
# הזמנת אתר ששולמה באשראי (processing/completed) ועדיין לא הוקלדה לפריוריטי נכנסת מיד
# ל-bi_order_lines כהזמנה זמנית (ordname WEB<מספר>, src='web', סניף 103), בתאריך הכניסה
# האמיתי באתר. כשההזמנה מופיעה בפריוריטי (webref) הזמנית נמחקת ופריוריטי מנצחת על התוכן;
# התאריך נשאר תאריך האתר, ואם רום הקליד תאריך אחר נרשם pri_date (סימן קריאה אדום במסך).
# התוכנית נבנית ב-SQL (bi_site_sales_plan, קריאה בלבד); הכתיבה כאן דרך REST, כי מחיקה
# ב-SQL שנשלח מהכלים חסומה על ידי מגן הבטיחות. רווח זמני מעלות האתר (raw_price_-_base).
WEB_VAT = 1.18
WEB_DELIVERY_PROFIT = 0.10     # רווח על הובלה = 10% ממחיר ההובלה (דורון, 29.11.2026)


def _sb_req(method, path, body=None, prefer="return=minimal"):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(f"{SB_URL}/rest/v1/{path}", data=data, method=method,
                                 headers={"apikey": SB_KEY, "Authorization": "Bearer " + SB_KEY,
                                          "Content-Type": "application/json", "Prefer": prefer})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def sb_delete(path):
    return _sb_req("DELETE", path)


def sb_patch(path, row):
    return _sb_req("PATCH", path, row)


_web_cost_cache = {}
_web_cost_fail_at = 0.0        # מתי נכשלה לאחרונה קריאת עלות מהאתר
WEB_COST_RETRY_SEC = 120       # אחרי כישלון לא מנסים שוב באותו סבב, כדי שאתר חסום לא יעכב את הסנכרון


def woo_product_cost(auth, pid):
    """עלות המוצר באתר — מטא raw_price_-_base (המדויק, דורון 27.9.26). None אם אין.

    28.11.2026 (שאלה 380): קריאה שנכשלה לא נשמרת בזיכרון. עד אז כישלון אחד (למשל 403 כשהאתר חסם
    את השרת, 27–28.11.2026) נשמר כ"אין עלות" עד שהשרת עלה מחדש, וההזמנה הזמנית הוצגה עם רווח 0.
    עכשיו הסבב הבא מנסה שוב, והרווח מתתקן לבד. רק תשובה אמיתית מהאתר נשמרת (כולל 404 — מוצר שנמחק).
    """
    global _web_cost_fail_at
    if pid in _web_cost_cache:
        return _web_cost_cache[pid]
    if time.time() - _web_cost_fail_at < WEB_COST_RETRY_SEC:
        return None
    cost = None
    try:
        req = urllib.request.Request(f"{WOO_API}/products/{pid}?_fields=meta_data",
                                     headers={"Authorization": auth, "User-Agent": "divani-bi/1.0",
                                              "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            for m in (json.loads(r.read().decode("utf-8")).get("meta_data") or []):
                if m.get("key") == "raw_price_-_base" and m.get("value") not in (None, ""):
                    cost = float(m.get("value"))
    except Exception as e:
        if isinstance(e, urllib.error.HTTPError) and e.code == 404:
            _web_cost_cache[pid] = None      # המוצר נמחק מהאתר — תשובה סופית
            return None
        _web_cost_fail_at = time.time()
        print(f"site-sales: cost read failed for product {pid}: {e!r}", flush=True)
        return None
    _web_cost_cache[pid] = cost
    return cost


def sync_site_sales(d_from, d_to):
    plan = sb_rpc("bi_site_sales_plan", {"p_from": d_from.isoformat(), "p_to": d_to.isoformat()}) or {}
    auth = _woo_auth()
    # האתר הוא סניף, לא נציג (דורון 27.10): הזמנה זמנית מקבלת את הנציג שפריוריטי מצמידה
    # להזמנות אתר (ב-2026: רום ב-98.6%), כדי שלא ייווצר "נציג" מדומה בדוח הסוכנים.
    site_agent = (plan.get("agent") or "רום")
    n_ret = n_red = n_prov = 0
    # 1. הזמנה זמנית שפריוריטי כבר קלטה (או שבוטלה באתר) — נמחקת
    for on in (plan.get("retire") or []):
        sb_delete("bi_order_lines?ordname=eq." + urllib.parse.quote(on))
        n_ret += 1
    # 2. הזמנת אתר בפריוריטי שתאריכה שונה מתאריך האתר — התאריך חוזר להיות של האתר, pri_date נרשם
    for r in (plan.get("redate") or []):
        on, pri, site = r["ordname"], r["pri_date"], r["site_date"]
        q = urllib.parse.quote(on)
        sb_delete(f"bi_order_lines?ordname=eq.{q}&ord_date=neq.{pri}")   # עותקים שכבר הוזזו בסבב קודם
        sb_patch(f"bi_order_lines?ordname=eq.{q}&ord_date=eq.{pri}", {"ord_date": site, "pri_date": pri})
        n_red += 1
    # 3. הזמנות ששולמו ועדיין לא בפריוריטי — נכתבות מחדש כזמניות
    for o in (plan.get("provisional") or []):
        num = str(o["number"]); on = "WEB" + num; site = o["site_date"]
        sb_delete("bi_order_lines?ordname=eq." + on)
        base = {"ordname": on, "ord_date": site, "agent": site_agent, "custname": (o.get("cust") or ("W" + num)),
                "cdes": (o.get("cdes") or "")[:120], "branch": "103", "status": "אתר-זמני",
                "otype": "אתר דיוואני", "webref": "", "src": "web"}   # בלי webref: הגשר של האתר לא רואה שורות זמניות; המספר בשם ההזמנה (WEB<מספר>)
        rows, ln, lines_total = [], 0, 0.0
        for li in (o.get("lines") or []):
            tot = float(li.get("total") or 0); qty = float(li.get("qty") or 1)
            net = round(tot / WEB_VAT, 2); lines_total += tot
            cost = woo_product_cost(auth, li.get("pid")) if (auth and li.get("pid")) else None
            # עלות האתר (raw_price_-_base) כוללת מע"מ, כמו כל נתוני האתר (הכלל מ-27.9.2026, שאלה 338):
            # רווח לפני מע"מ = מחיר נטו פחות העלות חלקי 1.18. עד 27.11.2026 העלות הופחתה כמו שהיא
            # ממחיר שכבר נוקה ממע"מ, והרווח של הזמנה זמנית הוצג נמוך מדי (17.7% במקום 27.8% ב-15 הזמנות).
            profit = round(net - (cost * qty) / WEB_VAT, 2) if cost is not None else 0.0
            rows.append(dict(base, partname=(li.get("partname") or f"WEB-{li.get('pid')}"),
                             pdes=(li.get("name") or "")[:120], qprice=net, qprofit=profit,
                             line_no=ln, tquant=qty, qprice_list=net, qprofit_list=profit)); ln += 1
        ship = float(o.get("shipping") or 0)
        if ship > 0:
            net = round(ship / WEB_VAT, 2)
            dprof = round(net * WEB_DELIVERY_PROFIT, 2)   # הובלה: רווח 10% מהמחיר (דורון, 29.11.2026)
            rows.append(dict(base, partname="DELWEB", pdes="הובלה", qprice=net, qprofit=dprof,
                             line_no=ln, tquant=1, qprice_list=net, qprofit_list=dprof)); ln += 1
        fee = round(float(o.get("total") or 0) - lines_total - ship, 2)   # הרכבה/עמלה שמעל השורות
        if fee > 0.5:
            net = round(fee / WEB_VAT, 2)
            rows.append(dict(base, partname="003", pdes="הרכבה", qprice=net, qprofit=0,
                             line_no=ln, tquant=1, qprice_list=net, qprofit_list=0)); ln += 1
        for row in rows:
            sb_insert("bi_order_lines", row)
        n_prov += 1
    if n_ret or n_red or n_prov:
        print(f"site-sales: provisional {n_prov}, redated {n_red}, retired {n_ret}", flush=True)


# ---------- רווח גולמי לפי עלות האתר (דורון, 29–30.11.2026) ----------
# מחירון העלות שבאתר (raw_price_-_base) מייצג את עלות המוצר בכל הערוצים, גם בסניפים. לכן הרווח
# בינשוף (qprofit) מחושב לפיו: מחיר פחות עלות האתר חלקי 1.18, והובלה = 10% מהמחיר. הרווח של
# פריוריטי נשמר ב-qprofit_pri. החישוב עצמו ב-SQL (bi_site_cost_apply, נקרא מתוך bi_alloc_discounts),
# מהתאריך שב-bi_site_cost_cfg.from_date (null = כבוי). כאן רק שני דברים שה-SQL לא יכול לעשות:
# (1) להתאים מק"ט חדש של פריוריטי למוצר באתר (site_cost.match) — מק"טים של ספות נולדים כל יום;
# (2) לקרוא פעם ביום את העלויות מהאתר. עלות שהשתנתה חלה מאותו יום והלאה (bi_site_cost_hist).
_site_products = {"at": 0.0, "rows": []}


def _site_products_cached():
    if _site_products["rows"] and time.time() - _site_products["at"] < 6 * 3600:
        return _site_products["rows"]
    raw = sb_select("bi_site_products?select=product_id,name,cost&cost=gt.0&limit=5000")
    _site_products["rows"] = site_cost.prep_site(
        [{"id": r["product_id"], "name": r.get("name"), "cost": r.get("cost")} for r in raw])
    _site_products["at"] = time.time()
    return _site_products["rows"]


def site_cost_map(since: dt.date) -> int:
    """מתאים מק"טים שנמכרו מ-since ועדיין אין להם מוצר באתר. מק"ט בלי התאמה חד-משמעית נשאר
    על הרווח של פריוריטי, ונבדק שוב בסבב הבא (למשל כשפרטי המק"ט מגיעים מפריוריטי)."""
    cfg = sb_select("bi_site_cost_cfg?select=from_date&id=eq.1")
    start = (cfg[0].get("from_date") if cfg else None)
    if not start:
        return 0
    since = max(since, dt.date.fromisoformat(start))
    parts = sb_rpc("bi_site_cost_unmapped", {"p_from": since.isoformat()}) or []
    site = _site_products_cached()
    if not parts or not site:
        return 0
    rows = []
    for part in parts:
        pick, how = site_cost.match(part, site)
        if pick:
            rows.append({"partname": part["partname"], "product_id": pick["id"], "how": how})
    for i in range(0, len(rows), 500):
        sb_upsert("bi_part_site_cost?on_conflict=partname", rows[i:i + 500])
    if rows:
        print(f"site-cost: matched {len(rows)} new part(s) of {len(parts)} unmatched", flush=True)
    return len(rows)


def sync_site_costs() -> int:
    """קריאה יומית של עלויות המוצרים מהאתר (מפתח קריאה בלבד, עד בקשה בשנייה)."""
    auth = _woo_auth()
    if not auth:
        return 0
    rows, page, pages = [], 1, 1
    while page <= pages and page <= 30:
        url = (f"{WOO_API}/products?per_page=100&page={page}&status=any"
               f"&_fields=id,name,status,meta_data")
        req = urllib.request.Request(url, headers={"Authorization": auth, "User-Agent": "divani-bi/1.0",
                                                   "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=90) as r:
            data = json.loads(r.read().decode("utf-8"))
            pages = int({k.lower(): v for k, v in dict(r.headers).items()}.get("x-wp-totalpages") or 1)
        for pr in data:
            cost = ""
            for m in (pr.get("meta_data") or []):
                if m.get("key") == "raw_price_-_base" and m.get("value") not in (None, ""):
                    try:
                        cost = float(m.get("value"))
                    except (TypeError, ValueError):
                        cost = ""
            rows.append({"id": pr["id"], "name": pr.get("name"), "status": pr.get("status"), "cost": cost})
        page += 1
        time.sleep(1.1)
    if len(rows) < 100:      # קריאה חלקית או אתר ריק — לא נוגעים בעלויות
        raise RuntimeError(f"site costs: only {len(rows)} products read")
    changed = sb_rpc("bi_site_cost_snapshot", {"p_rows": rows}) or 0
    _site_products["at"] = 0.0
    print(f"site-cost: {len(rows)} products read, {changed} cost change(s)", flush=True)
    return len(rows)


def sync_window(kind: str, d_from: dt.date, d_to: dt.date, skip_if_empty: bool = False):
    t0 = time.time()
    n_orders, rows = priority_pull(d_from, d_to)
    # skip_if_empty guards the OLD windows: bi_replace_window deletes the window first,
    # so an empty pull (a Priority hiccup) would blank real history.
    if skip_if_empty and not rows:
        return
    sb_rpc("bi_replace_window", {"p_from": d_from.isoformat(), "p_to": d_to.isoformat(),
                                 "p_rows": rows})
    # פיזור הנחות ("קיזוז") לפריטים בחלון שנכתב עכשיו (דורון, 14.10.2026, שאלה 114=א):
    # הגולמי (מחירון) נשמר ב-qprice_list/qprofit_list, והנטו אחרי ההנחה ב-qprice/qprofit,
    # כך שכל מסך מראה רווח לפי פריט על המחיר ששולם. סכום ההזמנה לא משתנה. ה-RPC אידמפוטנטי.
    # מגודר: כשל כאן לעולם לא מפיל את הסנכרון.
    # מק"טים חדשים בחלון מותאמים למוצר באתר לפני חישוב הרווח (bi_alloc_discounts מחיל את עלות האתר).
    try:
        site_cost_map(d_from)
    except Exception as e:
        print("site-cost map failed:", repr(e)[:300], flush=True)
    try:
        sb_rpc("bi_alloc_discounts", {"p_from": d_from.isoformat(), "p_to": d_to.isoformat()})
    except Exception as e:
        print("alloc-discounts failed:", repr(e)[:300], flush=True)
    # מכירות האתר בזמן אמת — הזמנות ששולמו באשראי ועוד לא בפריוריטי, תאריך האתר, סימון פערי תאריך.
    # מגודר: כשל כאן לעולם לא מפיל את הסנכרון.
    try:
        sync_site_sales(d_from, d_to)
    except Exception as e:
        print("site-sales failed:", repr(e)[:300], flush=True)
    took = int((time.time() - t0) * 1000)
    # A sale can use a SKU created minutes earlier (the generator mints them per order).
    # Until the catalog knows it, the line has no family and falls into the unclassified
    # bucket — that is how a single day once showed 41% of sales as "אחר".
    try:
        if sb_rpc("bi_unknown_parts", {"p_from": d_from.isoformat(), "p_to": d_to.isoformat()}):
            sync_parts()
    except Exception:
        pass
    try:
        sb_insert("bi_sync_log", {"kind": kind, "d_from": d_from.isoformat(),
                                  "d_to": d_to.isoformat(), "orders": n_orders,
                                  "lines": len(rows), "took_ms": took})
    except Exception:
        pass
    _state["last_sync"] = dt.datetime.now(IL).strftime("%d.%m.%Y %H:%M")
    _state["minmax"] = None  # bust cache



# ---------- שיחות טלפון מווייסנטר → bi_calls (דורון, 2.12.2026) ----------
# דורון 11:00: "חיבור של הינשוף למרכזייה — דשבורד שייתן חיווי כמה שיחות נכנסות ויוצאות
# מכל סניף ולכל שלוחה." המשיכה: voicenter.py (תרגום), כאן הכתיבה והתזמון.
# שלושה מסלולים, כולם כבויים כל עוד VOICENTER_API_CODE ריק:
#   · כל סבב (15 דקות): החלון של 3 השעות האחרונות — רשומה מופיעה אצלם "כמה דקות" אחרי
#     השיחה, והחפיפה לא מזיקה כי call_id הוא המפתח (upsert).
#   · לילי: 3 ימים אחורה, ליתר ביטחון.
#   · היסטוריה (thread נפרד בעלייה): יום-יום אחורה מהיום הראשון שכבר אצלנו עד
#     VOICENTER_BACKFILL_FLOOR או 90 ימים ריקים ברצף; הסמן calls_backfill נשמר במסד
#     (bi_job_mark) כך שהפעלה מחדש של Render ממשיכה מאותו יום. כלל "היסטוריה מלאה תמיד".
# רמת בקשות: voicenter.py שומר רווח של 2.2 שניות — 27 בדקה מתוך 30 מותרות.
CALLS_LIVE_HOURS = 3
CALLS_NIGHT_DAYS = 3
CALLS_EMPTY_STOP = 90           # כל כך הרבה ימים ריקים ברצף = הגענו לפני תחילת החשבון
_calls_state = {"backfill": None, "backfill_err": None, "last_err": None}


def sync_calls_window(kind: str, t_from: dt.datetime, t_to: dt.datetime) -> int:
    """מושך חלון (UTC) מווייסנטר וכותב ל-bi_calls. מחזיר כמה שורות נכתבו."""
    if not VOICENTER_API_CODE:
        return 0
    t0 = time.time()
    cdrs = vc.fetch_range(VOICENTER_API_CODE, t_from, t_to,
                          log=lambda m: print(m, flush=True))
    rows, seen = [], set()
    for c in cdrs:
        r = vc.to_row(c, IL)
        if r and r["call_id"] not in seen:
            seen.add(r["call_id"])
            rows.append(r)
    for i in range(0, len(rows), 500):
        sb_upsert("bi_calls?on_conflict=call_id", rows[i:i + 500])
    try:
        sb_insert("bi_sync_log", {"kind": "calls-" + kind,
                                  "d_from": t_from.astimezone(IL).date().isoformat(),
                                  "d_to": t_to.astimezone(IL).date().isoformat(),
                                  "orders": 0, "lines": len(rows), "took_ms": int((time.time() - t0) * 1000)})
    except Exception as e:
        print("calls sync-log failed:", repr(e)[:200], flush=True)
    return len(rows)


def sync_calls(nightly: bool = False):
    if not VOICENTER_API_CODE:
        return
    now = dt.datetime.now(dt.timezone.utc)
    back = dt.timedelta(days=CALLS_NIGHT_DAYS) if nightly else dt.timedelta(hours=CALLS_LIVE_HOURS)
    try:
        n = sync_calls_window("nightly" if nightly else "auto", now - back, now + dt.timedelta(minutes=5))
        _state["last_calls"] = now.astimezone(IL).strftime("%d.%m.%Y %H:%M")
        _calls_state["last_err"] = None
        if n:
            print("calls: %d row(s) in the last %s" % (n, "3 days" if nightly else "3 hours"), flush=True)
    except vc.VoicenterError as e:
        # 2 = קוד לא תקין · 4 = הכתובת של השרת לא מאושרת אצלם · 1 = יותר מדי בקשות
        _calls_state["last_err"] = "%s (%s)" % (e.desc, e.number)
        print("calls: voicenter refused:", e, flush=True)
        raise


def _calls_backfill():
    """היסטוריה: יום-יום אחורה. רץ ב-thread משלו, לא בתוך סבב ה-15 דקות, כי שנה = ~15 דקות
    של בקשות ואסור שזה יעכב את פריוריטי. נעצר לבד; הפעלה מחדש ממשיכה מהסמן."""
    if not VOICENTER_API_CODE:
        return
    time.sleep(90)                                   # לתת לשרת לעלות ולסבב הראשון לעבור
    try:
        floor = dt.date.fromisoformat(VOICENTER_BACKFILL_FLOOR)
    except Exception:
        floor = dt.date(2019, 1, 1)
    day = _job_last("calls_backfill")
    if day is None:
        try:
            st = sb_rpc("bi_calls_status", {}) or {}
            day = dt.date.fromisoformat(st["first_day"]) if st.get("first_day") else dt.datetime.now(IL).date()
        except Exception:
            day = dt.datetime.now(IL).date()
    if day <= floor:
        _calls_state["backfill"] = "done"
        return
    empty, fails = 0, 0
    while day > floor and empty < CALLS_EMPTY_STOP:
        day = day - dt.timedelta(days=1)
        t0 = dt.datetime.combine(day, dt.time.min, tzinfo=IL)
        t1 = t0 + dt.timedelta(days=1)
        try:
            n = sync_calls_window("backfill", t0, t1)
        except vc.VoicenterError as e:
            _calls_state["backfill_err"] = "%s (%s)" % (e.desc, e.number)
            print("calls backfill paused at %s: %s" % (day, e), flush=True)
            # 1 = מגבלת קצב: דקה. 4 = הכתובת של השרת לא מאושרת (קרה 2.12.2026 12:48: רנדר יצא
            # מ-74.220.51.210 וווייסנטר הכירו רק את .131) או 2 = קוד לא תקין: ווייסנטר מתקנים
            # מהצד שלהם, ולכן מחכים חצי שעה ומנסים שוב את אותו יום במקום למות עד הפעלה מחדש.
            time.sleep(65 if str(e.number) == "1" else 1800)
            day = day + dt.timedelta(days=1)
            continue
        except Exception as e:
            # מסד/רשת. חמישה כשלונות ברצף = משהו שבור (למשל הטבלה לא נוצרה) — עוצרים,
            # ולא ממשיכים לבקש מווייסנטר כל חצי דקה. הפעלה מחדש של השרת מנסה שוב.
            fails += 1
            _calls_state["backfill_err"] = repr(e)[:200]
            print("calls backfill error at %s (%d): %s" % (day, fails, repr(e)[:200]), flush=True)
            if fails >= 5:
                print("calls backfill stopped after %d consecutive errors" % fails, flush=True)
                return
            time.sleep(30)
            day = day + dt.timedelta(days=1)
            continue
        fails = 0
        empty = empty + 1 if n == 0 else 0
        _job_mark("calls_backfill", day)
        _calls_state["backfill"] = day.isoformat()
    _calls_state["backfill"] = "done"
    print("calls backfill finished at %s (empty streak %d)" % (day, empty), flush=True)

# ---------- deep rotation: older windows, one slice a night ----------
# The nightly window is the last 120 days. An order cancelled MORE than four months
# after it was written (Priority allows it) would otherwise never be re-read, and
# אחוז ביטולים buckets cancellations by ORDER date — so an old month's rate would be
# understated forever. One older slice per night keeps the whole rotation fresh
# without pulling years of orders in a single request.
DEEP_DAYS = 730        # how far back the rotation reaches
DEEP_CHUNK = 90        # days re-pulled per night
_deep_i = 0


def deep_rotate(today: dt.date):
    global _deep_i
    span = DEEP_DAYS - 120
    n = max(1, -(-span // DEEP_CHUNK))     # ceil
    i = _deep_i % n
    _deep_i = i + 1
    hi = today - dt.timedelta(days=121 + i * DEEP_CHUNK)
    lo = hi - dt.timedelta(days=DEEP_CHUNK - 1)
    floor = today - dt.timedelta(days=DEEP_DAYS)
    if lo < floor:
        lo = floor
    if hi < lo:
        return
    sync_window("deep", lo, hi, skip_if_empty=True)
    try:
        # אותה פרוסה גם לאספקות — תעודת משלוח/סטטוס של הזמנה ישנה מתעדכנים באיחור
        delivery_push(delivery_pull(lo, hi, "CURDATE"))
    except Exception as e:
        print("delivery deep-rotate failed:", repr(e)[:300], flush=True)


# ---------- receipts (קבלות) → cash indicator ----------

PAY_CARD_WORDS = ("ישראכרט", "ויזה", "אמריקן", "מאסטר", "דיינרס", "אשראי")


def _pay_kind(name: str) -> str:
    n = name or ""
    if "ביט" in n:
        return "bit"
    if "העברה" in n:
        return "transfer"
    if any(w in n for w in PAY_CARD_WORDS):
        return "card"
    return "other"


def priority_pull_receipts(d_from: dt.date, d_to: dt.date):
    """Pull receipts (TINVOICES) whose IVDATE date-string is within [d_from, d_to],
    flattened to one row per payment component. $select is NOT combinable with
    $expand on TINVOICES (server returns empty rows) — pull full headers."""
    auth = "Basic " + base64.b64encode(f"{PRI_USER}:{PRI_PASS}".encode("utf-8")).decode("ascii")
    lo = (d_from - dt.timedelta(days=1)).isoformat() + "T00:00:00%2B02:00"
    hi = (d_to + dt.timedelta(days=2)).isoformat() + "T00:00:00%2B02:00"
    url = (f"{PRI_BASE}/TINVOICES?$filter=IVDATE%20ge%20{lo}%20and%20IVDATE%20lt%20{hi}"
           "&$expand=TPAYMENT_SUBFORM,TPAYMENT2_SUBFORM")
    # _pri_pages raises when the page guard runs out. The old loop stopped quietly,
    # and bi_replace_rc_window then deleted the whole window and wrote back only
    # the part that was read — cash too low, with nothing in the log to say so.
    recs = list(_pri_pages(url, auth, guard_max=100))
    rows, n_receipts = [], 0
    lo_s, hi_s = d_from.isoformat(), d_to.isoformat()
    for r in recs:
        d = (r.get("IVDATE") or "")[:10]
        if not (lo_s <= d <= hi_s):
            continue
        comps = []
        cash = float(r.get("CASHPAYMENT") or 0)
        if cash:
            comps.append(("cash", "מזומן", cash, None))
        for ln in (r.get("TPAYMENT_SUBFORM") or []):
            amt = float(ln.get("QPRICE") or 0)
            if amt:
                comps.append(("check", ("שיק " + (ln.get("BANKNAME") or "")).strip(),
                              amt, (ln.get("PAYDATE") or "")[:10] or None))
        for ln in (r.get("TPAYMENT2_SUBFORM") or []):
            amt = float(ln.get("QPRICE") or 0)
            nm = ln.get("PAYMENTNAME") or ""
            if amt:
                comps.append((_pay_kind(nm), nm, amt, (ln.get("PAYDATE") or "")[:10] or None))
        if not comps:
            continue
        n_receipts += 1
        base = {"iv": r.get("IVNUM") or "", "d": d, "b": r.get("BRANCHNAME") or "",
                "a": r.get("AGENTNAME") or "", "cn": r.get("CUSTNAME") or "",
                "c": r.get("CDES") or "", "o": r.get("ORDNAME") or "",
                "st": r.get("STATDES") or ""}
        for k, m, s, pd in comps:
            row = dict(base)
            row.update({"k": k, "m": m, "s": round(s, 2), "pd": pd or ""})
            rows.append(row)
    return n_receipts, rows


def sync_receipts_window(kind: str, d_from: dt.date, d_to: dt.date):
    t0 = time.time()
    n_receipts, rows = priority_pull_receipts(d_from, d_to)
    sb_rpc("bi_replace_rc_window", {"p_from": d_from.isoformat(), "p_to": d_to.isoformat(),
                                    "p_rows": rows})
    took = int((time.time() - t0) * 1000)
    try:
        sb_insert("bi_sync_log", {"kind": "rc-" + kind, "d_from": d_from.isoformat(),
                                  "d_to": d_to.isoformat(), "orders": n_receipts,
                                  "lines": len(rows), "took_ms": took})
    except Exception:
        pass
    _state["last_rc"] = dt.datetime.now(IL).strftime("%d.%m.%Y %H:%M")


# ---------- customer attributes + product catalog sync (פילוח) ----------

def _pri_pages(url: str, auth: str, guard_max: int = 200):
    """Yield rows across OData pages. A guard exhaustion with pages left is a
    truncated pull — raise so callers never mistake it for a complete sync."""
    guard = 0
    while url and guard < guard_max:
        guard += 1
        j = json.loads(_http(url, {"Authorization": auth, "Accept": "application/json"},
                             timeout=180).decode("utf-8"))
        for r in j.get("value", []):
            yield r
        url = j.get("@odata.nextLink")
    if url:
        raise RuntimeError(f"pagination guard exhausted ({guard_max} pages), pull truncated")


def sync_customers_window(days_back: int):
    """Upsert minimal customer attributes (city/sector/source only — privacy
    minimization) for customers created in the last `days_back` days."""
    auth = "Basic " + base64.b64encode(f"{PRI_USER}:{PRI_PASS}".encode("utf-8")).decode("ascii")
    lo = (dt.datetime.now(IL).date() - dt.timedelta(days=days_back)).isoformat()
    # PHONE/CELLPHONE נמשכים רק כדי לסגור מעגל לנטישות בקופה (17.9.26): ה-RPC מגבב
    # אותם (md5 של 9 הספרות האחרונות) ושומר גיבוב בלבד. הטלפון עצמו לא נשמר אצלנו.
    url = (f"{PRI_BASE}/CUSTOMERS?$filter=CREATEDDATE%20ge%20{lo}T00:00:00%2B02:00"
           # CELLPHONE אינו שדה של CUSTOMERS — ה-400 שהוא גרם הקפיא את סנכרון הלקוחות
           # מ-17.9 עד 20.9.2026 (bi_customers עצר ב-16.9). הטלפון הנוסף הוא SPEC2.
           "&$select=CUSTNAME,CITYNAME,RONY_SUGCUSTDES,SPEC4,CREATEDDATE,PHONE,SPEC2")
    rows = [{"cn": r.get("CUSTNAME") or "", "ct": r.get("CITYNAME") or "",
             "sc": r.get("RONY_SUGCUSTDES") or "", "sr": r.get("SPEC4") or "",
             "cr": (r.get("CREATEDDATE") or "")[:10],
             "ph": [x for x in (r.get("PHONE"), r.get("SPEC2")) if x]}
            for r in _pri_pages(url, auth)]
    if rows:
        for i in range(0, len(rows), 2000):
            sb_rpc("bi_upsert_customers", {"p_rows": rows[i:i + 2000]})
    return len(rows)


# descriptor words that are never a model name (parser guard)
_NOT_MODEL = ("בד", "עור", "צבע", "גודל", "רגלי", "רגל", "מבצע", "קיזוז", "מספר",
              "ימין", "שמאל", "פינה", "אוכל", "נפתח", "סלון", "זכוכית", "עץ")


def parse_model_version(pdes: str):
    """Model + version from a part description.
    Grammar: 'X-דגם-<model>-<version...>' or '<type>-<model>-<version...>'."""
    toks = [t.strip() for t in pdes.replace("+", "-").split("-") if t.strip()]
    if not toks:
        return "", ""
    if "דגם" in toks:
        i = toks.index("דגם")
        if i + 1 < len(toks):
            m = toks[i + 1]
            if m.isdigit() or m in _NOT_MODEL:   # 'ידית דגם 31', 'השוואת דגם'
                return "", ""
            return m, "-".join(toks[i + 2:])
        return "", ""
    # chair-style grammar: type-model-version...
    if len(toks) >= 2 and not toks[1].isdigit() and toks[1] not in _NOT_MODEL:
        return toks[1], "-".join(toks[2:])
    return "", ""


def sync_parts():
    """Upsert the full part catalog (part -> family, parsed model/version, and the
    model name Priority itself holds in LOGPART.SPEC9).

    Two model columns on purpose. `model` is parse_model_version() reading PARTDES,
    which takes the second token — so 'ספה פינתי סטארה נפתח-למיטה' comes out as
    'פינתי' and four corner-sofa models (סטארה, סיאם, סליפו, לאוס — 386 units in
    2026) collapse into one meaningless bucket. `pri_model` is SPEC9, filled by
    whoever built the part, and covers 99.7 percent of 2026 units. Display reads
    coalesce(nullif(pri_model,''), model) so the 16 units SPEC9 misses still get
    the parsed name."""
    auth = "Basic " + base64.b64encode(f"{PRI_USER}:{PRI_PASS}".encode("utf-8")).decode("ascii")
    url = f"{PRI_BASE}/LOGPART?$select=PARTNAME,PARTDES,FAMILYDES,SPEC9"
    rows = []
    for r in _pri_pages(url, auth, guard_max=400):
        d = r.get("PARTDES") or ""
        m, v = parse_model_version(d)
        rows.append({"pn": r.get("PARTNAME") or "", "f": r.get("FAMILYDES") or "",
                     "d": d, "m": m, "v": v,
                     "mp": (r.get("SPEC9") or "").strip()})
    if rows:
        for i in range(0, len(rows), 2000):
            sb_rpc("bi_upsert_parts", {"p_rows": rows[i:i + 2000]})
    return len(rows)


SN_SEL = ("$select=CUSTNOTE,TODOREFA,CURDATE,STIME,CUSTNAME,CUSTDES,AGENTNAME,BRANCHNAME,"
          "STATDES,CLOSED,CLOSEDATE,ESTR_MALFCODE,ESTR_MALFDES,ESTR_ACCOUNTDES,"
          "RSOL_PARTNAME,RSOL_PARTDES,SUBJECT,REMARK,IVDES,TOPICDES,USERLOGIN,OUSERLOGIN")


def sync_service_notes_window(days_back: int):
    """Upsert the service/activity log (CUSTNOTESA) for records OPENED in the last
    `days_back` days. Window is on CURDATE (opening date, immutable) — a note is
    closed and its fault reason filled in days or months after it opens, so the
    nightly call uses a wide window to pick those later edits up."""
    auth = "Basic " + base64.b64encode(f"{PRI_USER}:{PRI_PASS}".encode("utf-8")).decode("ascii")
    lo = (dt.datetime.now(IL).date() - dt.timedelta(days=days_back)).isoformat()
    url = (f"{PRI_BASE}/CUSTNOTESA?$filter=CURDATE%20ge%20{lo}T00:00:00%2B02:00"
           f"&{SN_SEL}")
    rows = [{"id": r.get("CUSTNOTE"), "o": (r.get("TODOREFA") or "").strip(),
             "d": (r.get("CURDATE") or "")[:10], "t": r.get("STIME") or "",
             "cn": r.get("CUSTNAME") or "", "cd": r.get("CUSTDES") or "",
             "a": r.get("AGENTNAME") or "", "b": r.get("BRANCHNAME") or "",
             "st": r.get("STATDES") or "", "cl": r.get("CLOSED") or "",
             "cld": (r.get("CLOSEDATE") or "")[:10],
             "mc": r.get("ESTR_MALFCODE") or "", "md": r.get("ESTR_MALFDES") or "",
             "ad": r.get("ESTR_ACCOUNTDES") or "",
             "pn": r.get("RSOL_PARTNAME") or "", "pd": r.get("RSOL_PARTDES") or "",
             "sb": r.get("SUBJECT") or "", "rm": r.get("REMARK") or "",
             "iv": r.get("IVDES") or "", "tp": r.get("TOPICDES") or "",
             "u": r.get("USERLOGIN") or "", "ou": r.get("OUSERLOGIN") or ""}
            for r in _pri_pages(url, auth) if r.get("CUSTNOTE") is not None]
    if rows:
        for i in range(0, len(rows), 1000):
            sb_rpc("bi_upsert_service_notes", {"p_rows": rows[i:i + 1000]})
    return len(rows)


# ---------- אספקות → bi_order_dates / bi_line_dates / bi_deliveries / bi_status_log / bi_date_changes ----------
# ממשק ניטור לקוחות (20.9.2026). טבלאות נפרדות לחלוטין מ-bi_order_lines: המכירות
# נשארות "הזמנות" (הכרעת דורון 23.8.2026); כאן נמדדת האספקה מול ההבטחה.
#
# תעודות המשלוח (DOCUMENTS_D) חסומות ברישיון — אבל ORDERS/$expand=ORDERSDOCS_SUBFORM
# מחזיר אותן מצד ההזמנה (אומת חי 20.9.2026). CURDATE של התעודה = יום ההפצה.
# ORDSTATUSDES='בוצעה' נקבע ברגע יצירת התעודה, ימים לפני ההפצה — לא תאריך אספקה.
# SQL: cloud/sql/bi_delivery_sync.sql
DLV_SEL = ("$select=ORDNAME,CURDATE,ORDSTATUSDES,STATUSDATE,DUEDATE,RSOL_DUEDATE,FVIT_DAYSPRI,"
           "RSOL_DELIVERYTYPE,DISTRLINEDES,ESTR_REASONCODE,ESTR_REASONDES,BRANCHNAME,TYPECODE,"
           "TYPEDES,CUSTNAME,ESTR_ORDNAME,ESTR_MALFCODE,ESTR_MALFDES,RSOL_SERVPARTNAME,ESTR_ACCOUNTDES"
           "&$expand=ORDERITEMS_SUBFORM($select=PARTNAME,DUEDATE,PRDATE,TQUANT,ESTR_TYPEPARTDES,SUPNAME,TBALANCE),"
           "ORDERSDOCS_SUBFORM($select=OLINE,TLINE,CURDATE,DOCDES,DOCNO,STATDES,PARTNAME,TQUANT,TYPE),"
           "DOCTODOLISTLOG_SUBFORM($select=UDATE,STATDES,USERLOGIN,DURATIONDAYS),"
           "ORD_CHANGES_LOG_SUBFORM($select=LINE,FIELD,OLDVALUE,NEWVALUE,UDATE,USERLOGIN)")


def _d10(v):
    return (v or "")[:10]


def _num(v):
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def delivery_map_order(o: dict) -> dict:
    """Priority order (with the four subforms) → the compact shape bi_upsert_delivery_batch reads."""
    lines = [{"i": i, "pn": ln.get("PARTNAME") or "", "q": _num(ln.get("TQUANT")),
              "due": _d10(ln.get("DUEDATE")), "pr": _d10(ln.get("PRDATE")),
              "bal": _num(ln.get("TBALANCE")), "ty": ln.get("ESTR_TYPEPARTDES") or "",
              "sup": ln.get("SUPNAME") or ""}
             for i, ln in enumerate(o.get("ORDERITEMS_SUBFORM") or [])]
    docs = [{"no": d.get("DOCNO") or "", "tl": d.get("TLINE"), "ol": d.get("OLINE"),
             "pn": d.get("PARTNAME") or "", "q": _num(d.get("TQUANT")), "d": _d10(d.get("CURDATE")),
             "des": d.get("DOCDES") or "", "ty": d.get("TYPE") or "", "st": d.get("STATDES") or ""}
            for d in (o.get("ORDERSDOCS_SUBFORM") or []) if d.get("DOCNO")]
    log = [{"u": s.get("UDATE") or "", "st": s.get("STATDES") or "",
            "by": s.get("USERLOGIN") or "", "dd": _num(s.get("DURATIONDAYS"))}
           for s in (o.get("DOCTODOLISTLOG_SUBFORM") or []) if s.get("UDATE")]
    chg = [{"ln": c.get("LINE"), "u": c.get("UDATE") or "", "old": c.get("OLDVALUE") or "",
            "new": c.get("NEWVALUE") or "", "by": c.get("USERLOGIN") or ""}
           for c in (o.get("ORD_CHANGES_LOG_SUBFORM") or [])
           if c.get("FIELD") == "ת. אספקה" and c.get("UDATE")]
    # Priority's UDATE has minute resolution: two status hops in the same minute
    # collide on the (ordname, udate, statdes) key and break the batch upsert.
    def _dedupe(rows, key):
        seen, out = {}, []
        for r in rows:
            seen[key(r)] = r
        return list(seen.values())
    docs = _dedupe(docs, lambda d: (d["no"], d["tl"]))
    log = _dedupe(log, lambda s: (s["u"], s["st"]))
    chg = _dedupe(chg, lambda c: (c["ln"], c["u"], c["new"]))
    return {"o": o.get("ORDNAME") or "", "d": _d10(o.get("CURDATE")),
            "cn": o.get("CUSTNAME") or "", "b": o.get("BRANCHNAME") or "",
            "t": o.get("TYPEDES") or "", "tc": o.get("TYPECODE") or "",
            "st": o.get("ORDSTATUSDES") or "", "sd": _d10(o.get("STATUSDATE")),
            "due": _d10(o.get("DUEDATE")), "plan": _d10(o.get("RSOL_DUEDATE")),
            "dp": o.get("FVIT_DAYSPRI"), "dt": o.get("RSOL_DELIVERYTYPE") or "",
            "dl": o.get("DISTRLINEDES") or "", "rc": o.get("ESTR_REASONCODE") or "",
            "rd": o.get("ESTR_REASONDES") or "", "so": o.get("ESTR_ORDNAME") or "",
            "mc": o.get("ESTR_MALFCODE") or "", "md": o.get("ESTR_MALFDES") or "",
            "sp": o.get("RSOL_SERVPARTNAME") or "", "ad": o.get("ESTR_ACCOUNTDES") or "",
            "lines": lines, "docs": docs, "log": log, "chg": chg}


def delivery_pull(d_from: dt.date, d_to: dt.date, field: str = "CURDATE"):
    """Orders whose `field` (CURDATE or STATUSDATE) falls in [d_from, d_to], mapped."""
    auth = "Basic " + base64.b64encode(f"{PRI_USER}:{PRI_PASS}".encode("utf-8")).decode("ascii")
    lo = (d_from - dt.timedelta(days=1)).isoformat() + "T00:00:00%2B02:00"
    hi = (d_to + dt.timedelta(days=2)).isoformat() + "T00:00:00%2B02:00"
    url = f"{PRI_BASE}/ORDERS?$filter={field}%20ge%20{lo}%20and%20{field}%20lt%20{hi}&{DLV_SEL}"
    lo_s, hi_s = d_from.isoformat(), d_to.isoformat()
    out = []
    for o in _pri_pages(url, auth):
        if lo_s <= _d10(o.get(field)) <= hi_s and o.get("ORDNAME"):
            out.append(delivery_map_order(o))
    return out


def delivery_push(orders: list, chunk: int = 200) -> int:
    n = 0
    for i in range(0, len(orders), chunk):
        r = sb_rpc("bi_upsert_delivery_batch", {"p_orders": orders[i:i + chunk]})
        n += int(r or 0)
    return n


def sync_delivery_window(days_back: int, by_status: bool = True) -> int:
    """15-min: orders OPENED in the window + orders whose STATUS changed in the window
    (a delivery note flips the status, so that is how an old order's shipment shows up).
    Nightly: a wide CURDATE window only — the promise is 2–6 weeks, so 120 days covers
    the whole open population and the deep rotation re-reads older history."""
    today = dt.datetime.now(IL).date()
    lo = today - dt.timedelta(days=days_back)
    orders = delivery_pull(lo, today, "CURDATE")
    if by_status:
        seen = {o["o"] for o in orders}
        orders += [o for o in delivery_pull(lo, today, "STATUSDATE") if o["o"] not in seen]
    return delivery_push(orders)


# ---------- שביעות רצון → bi_feedback (20.9.2026) ----------
# הודעות לקוח מגלסיקס מקובצות לכרטיס×יום (bi_feedback_units), ומסווגות ב-Haiku 4.5:
# תודה / תלונה על מוצר / עיכוב / שירות / כסף / ניטרלי + סנטימנט + מוצר + ציטוט קצר.
# רץ בכל סבב של הרפרשר על עד FB_BATCH יחידות, וסיווג היסטורי מקומי דרך
# cloud/backfill_feedback.py. קודי התקלה של פריוריטי נכנסים בלי LLM (bi_feedback_from_notes).
# פרטיות: לשרת נשלח הטקסט בלבד (בלי שם/טלפון); נשמר ציטוט של עד 120 תווים.
# SQL: cloud/sql/bi_feedback.sql
FB_MODEL = os.environ.get("FB_MODEL", "claude-haiku-4-5-20251001")
FB_BATCH = 1500         # units per refresher cycle (75 calls, ~5 min). 20.9: הרשימה צריכה להיות מוכנה מחר — ההיסטוריה נגמרת תוך שעה
FB_PER_CALL = 20        # units per API call
FB_SYSTEM = """אתה מסווג הודעות של לקוחות של חנות רהיטים ישראלית (ויטוריו דיוואני: ספות, פינות אוכל, כיסאות, מיטות, מזרנים, ארונות, כורסאות).
לכל יחידה (הודעות שלקוח כתב באותו יום בשיחה אחת, ולפעמים ההודעה האחרונה של הנציג לפניהן כהקשר) החזר שורה אחת.

kind — בדיוק אחד:
- thanks — רק כשיש שבח מפורש או הבעת שביעות רצון: "הספה מדהימה", "שירות מעולה", "מרוצים מאוד", "הגיעו בדיוק בזמן", "המוביל היה מקצועי". "תודה" / "תודה רבה" / "מעולה תודה" לבד, בלי תוכן — זה נימוס, לא thanks: סווג neutral. תודה בסוף בקשה או תלונה — neutral.
- complaint_product — טענה על המוצר עצמו: פגם, שבר, קרע, קילוף, לא נוח, רעש, ריח, לא כמו בתצוגה, איכות ירודה.
- complaint_delay — טענה על זמן: איחור, "מתי מגיע", עיכוב, לא הגיעו במועד, אספקה חלקית, ממתין.
- complaint_service — טענה על יחס/מענה/תיאום/הרכבה/טעות בהזמנה: לא חזרו אליי, לא ענו, נציג לא נעים, שעות לא מתאימות, טעות במה שסופק.
- complaint_money — טענה כספית: חיוב, זיכוי, החזר, מחיר, פיצוי.
- neutral — כל השאר: שאלה, תיאום, אישור, "בוקר טוב", מידע, בקשה רגילה בלי טענה.

sent — סנטימנט: -2 כועס/מאוכזב מאוד, -1 לא מרוצה, 0 ניטרלי, 1 מרוצה, 2 נלהב.
prod — המוצר שהוזכר, מילה-שתיים בעברית (ספה, פינת אוכל, כיסאות, מיטה, מזרן, ארון, כורסה, שולחן, מזנון) או ריק.
q — ציטוט מילולי מהלקוח, המשפט המייצג ביותר, עד 100 תווים, בלי טלפונים ובלי שמות של הלקוח או בני משפחתו (שמות של עובדי החנות ומובילים מותר — חשוב לדעת מי זכה לשבח). ריק אם ניטרלי.
conf — ביטחון 0 עד 1.

החזר JSON בלבד: מערך של אובייקטים {"i":<מספר היחידה>,"kind":"...","sent":<int>,"prod":"...","q":"...","conf":<num>} — לכל יחידה שקיבלת, באותו סדר. בלי טקסט נוסף."""


_FB_PRAISE = re.compile("שירות|מקצוע|אדיב|מרוצ|מהיר|יפה|איכות|נהנ|ממליצ|מדהי|מעל המצופה|בזמן|מצוי[ןנ]|מושלם|יחס|נחמד|סבלנ|אכפת|אלופ|תותח|כיף|מצוין|נפלא|מעולה")


def _fb_call(units: list) -> list:
    """One API call for up to FB_PER_CALL units. Returns list of dicts keyed by unit index."""
    parts = []
    for i, u in enumerate(units):
        ctx = (u.get("ctx") or "").strip()
        parts.append(f"### יחידה {i}\n" + (f"[נציג לפני כן]: {ctx}\n" if ctx else "") +
                     f"[לקוח]: {(u.get('txt') or '').strip()}")
    body = json.dumps({
        "model": FB_MODEL, "max_tokens": 200 * len(units) + 100,
        "system": [{"type": "text", "text": FB_SYSTEM, "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": "\n\n".join(parts)}]}, ensure_ascii=False).encode("utf-8")
    r = json.loads(_http("https://api.anthropic.com/v1/messages",
                         {"x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01",
                          "Content-Type": "application/json"}, data=body, timeout=120).decode("utf-8"))
    text = "".join(b.get("text", "") for b in (r.get("content") or []) if b.get("type") == "text")
    m = re.search(r"\[.*\]", text, re.S)
    if not m:
        raise RuntimeError("classifier returned no JSON array")
    out = json.loads(m.group(0))
    u = r.get("usage") or {}
    return out, (u.get("input_tokens") or 0), (u.get("output_tokens") or 0)


def classify_feedback(limit: int = FB_BATCH) -> int:
    """Classify up to `limit` unclassified customer-day units. Returns rows written."""
    if not ANTHROPIC_KEY:
        return 0
    units = sb_rpc("bi_feedback_units", {"p_limit": limit}) or []
    if not units:
        return 0
    rows, tin, tout = [], 0, 0
    for i in range(0, len(units), FB_PER_CALL):
        chunk = units[i:i + FB_PER_CALL]
        try:
            res, a, b = _fb_call(chunk)
            tin += a
            tout += b
        except Exception as e:
            print("feedback classify failed:", repr(e)[:200], flush=True)
            continue
        by_i = {int(x.get("i", -1)): x for x in res if isinstance(x, dict)}
        for j, u in enumerate(chunk):
            x = by_i.get(j)
            if not x:
                continue
            kind = x.get("kind") or "neutral"
            # Haiku still files a bare "תודה" / "תודה רבה" as thanks despite the prompt
            # (7 of 23 in the first batch). A thank-you with no praise word in the whole
            # unit is courtesy, not satisfaction — Doron asked for customers who praised
            # on their own initiative, so this is downgraded deterministically.
            if kind == "thanks" and not _FB_PRAISE.search(u.get("txt") or ""):
                kind = "neutral"
            rows.append({"src": "glassix", "ref": u["ref_id"], "cn": u.get("custname") or "",
                         "o": u.get("ordname") or "", "b": "", "dt": u["first_dt"],
                         "kind": kind, "sent": x.get("sent") or 0,
                         "prod": x.get("prod") or "", "q": x.get("q") or "",
                         "conf": x.get("conf"), "model": FB_MODEL})
    n = 0
    for i in range(0, len(rows), 500):
        n += int(sb_rpc("bi_feedback_upsert", {"p_rows": rows[i:i + 500]}) or 0)
    if n:
        print(f"feedback: {n} units classified ({tin} in / {tout} out tokens)", flush=True)
    return n


# ---------- היסטוריה: ינואר–13.6.2026 מהייבוא הישן (glassix_messages) ----------
# דורון 20.9.2026: רשימת המרוצים צריכה לכסות מתחילת השנה. הוובהוק מתחיל ב-14.6;
# לפני כן יש 50,245 הודעות לקוח ב-glassix_messages (12,450 יחידות כרטיס×יום).
# רץ פעם אחת בחוט משלו (סמן bi_job 'fb_legacy'), בלי SQL חדש — קורא דרך REST.
def _fb_legacy_units():
    rows, off = [], 0
    while True:
        page = sb_select("glassix_messages?select=ticket_id,customer_id,dt,body&role=eq.c"
                         "&dt=gte.2026-01-01&dt=lt.2026-06-14&order=dt.asc&limit=1000&offset=%d" % off)
        rows += page
        off += 1000
        if len(page) < 1000:
            break
    units = {}
    for m in rows:
        body = (m.get("body") or "").strip()
        if len(body) < 2:
            continue
        # יום מקומי (UTC+3 בקיץ, +2 בחורף) — קירוב מספיק ליחידת יום
        ts = dt.datetime.fromisoformat(m["dt"].replace("Z", "+00:00")).astimezone(IL)
        key = "%s|%s" % (m["ticket_id"], ts.date().isoformat())
        u = units.setdefault(key, {"ref_id": key, "custname": m.get("customer_id") or "", "ordname": "",
                                   "first_dt": ts.isoformat(), "txt": "", "ctx": ""})
        u["txt"] = (u["txt"] + "\n" + body[:600]).strip()
    done = set()
    off = 0
    while True:
        page = sb_select("bi_feedback?select=ref_id&src=eq.glassix&limit=1000&offset=%d" % off)
        done |= {r["ref_id"] for r in page}
        off += 1000
        if len(page) < 1000:
            break
    return [u for k, u in sorted(units.items(), key=lambda kv: kv[1]["first_dt"])
            if k not in done and len(u["txt"]) >= 4]


def classify_feedback_legacy():
    if not ANTHROPIC_KEY:
        return
    today = dt.datetime.now(IL).date()
    if _job_last("fb_legacy"):
        return
    try:
        units = _fb_legacy_units()
    except Exception as e:
        print("fb-legacy units failed:", repr(e)[:200], flush=True)
        return
    print("fb-legacy: %d units to classify" % len(units), flush=True)
    n = 0
    for i in range(0, len(units), FB_PER_CALL):
        chunk = units[i:i + FB_PER_CALL]
        try:
            res, _, _ = _fb_call(chunk)
        except Exception as e:
            print("fb-legacy call failed:", repr(e)[:150], flush=True)
            time.sleep(5)
            continue
        by_i = {int(x.get("i", -1)): x for x in res if isinstance(x, dict)}
        rows = []
        for j, u in enumerate(chunk):
            x = by_i.get(j)
            if not x:
                continue
            kind = x.get("kind") or "neutral"
            if kind == "thanks" and not _FB_PRAISE.search(u.get("txt") or ""):
                kind = "neutral"
            rows.append({"src": "glassix", "ref": u["ref_id"], "cn": u["custname"], "o": "", "b": "",
                         "dt": u["first_dt"], "kind": kind, "sent": x.get("sent") or 0,
                         "prod": x.get("prod") or "", "q": x.get("q") or "", "conf": x.get("conf"),
                         "model": FB_MODEL})
        if rows:
            try:
                n += int(sb_rpc("bi_feedback_upsert", {"p_rows": rows}) or 0)
            except Exception as e:
                print("fb-legacy upsert failed:", repr(e)[:150], flush=True)
        if (i // FB_PER_CALL) % 50 == 0:
            print("fb-legacy progress: %d/%d" % (i, len(units)), flush=True)
    _job_mark("fb_legacy", today)
    print("fb-legacy done: %d units" % n, flush=True)


# ---------- website price snapshot (vdivani.co.il) → bi_web_prices ----------
# Price control compares every order line to the website price of that day. The site
# keeps NO price history: a day that was not captured can never be reconstructed
# afterwards. That is why the capture runs here, on the server, and not on a person's
# PC where a forgotten task or a shut-down laptop silently ends the whole record.
#
# Source: the public WooCommerce Store API. Site prices INCLUDE VAT and are stored as
# shown; bi_order_lines is before VAT, so any comparison must convert first.
# One row per product per day (PK snap_date+product_id) — a re-run overwrites the
# day's rows instead of duplicating them.
# Manual/local twin of this code: C:\Users\doron\divani_bi\cloud\capture_web_prices.py
# (keep the two in step — same API, same columns, same VAT rule).

WEB_API = "https://vdivani.co.il/wp-json/wc/store/v1/products"
WEB_PER_PAGE = 100
WEB_HOUR = 4          # 04:00 Israel — quiet on the site, and clear of the 03:00 nightly block


def _web_money(raw, minor_unit):
    """WooCommerce price string -> shekels. currency_minor_unit is 0 on this site,
    but the division stays generic so the code survives that changing."""
    if raw is None or raw == "":
        return None
    try:
        return round(int(raw) / (10 ** int(minor_unit or 0)), 2)
    except (TypeError, ValueError):
        return None


def web_fetch_catalogue():
    """The whole public catalogue, verified against the x-wp-total header.
    A partial read is NOT stored — it would look exactly like products that
    disappeared from the site, and price control would flag phantom variances.
    Uses urllib directly (not _http) because paging needs the response headers."""
    rows, page, total, pages = [], 1, None, 1
    while True:
        req = urllib.request.Request(
            f"{WEB_API}?per_page={WEB_PER_PAGE}&page={page}",
            headers={"User-Agent": "divani-bi-price-capture/1.0",
                     "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.loads(r.read().decode("utf-8"))
            hdr = {k.lower(): v for k, v in dict(r.headers).items()}
        if total is None:
            total = int(hdr.get("x-wp-total") or 0)
            pages = int(hdr.get("x-wp-totalpages") or 1)
        if not data:
            break
        rows += data
        if page >= pages:
            break
        page += 1
    ids = {r["id"] for r in rows}
    if total and len(rows) != total:
        raise RuntimeError(f"site declared {total} products but {len(rows)} were read — "
                           f"snapshot aborted rather than storing a partial day")
    if len(ids) != len(rows):
        raise RuntimeError(f"duplicate product ids ({len(rows)} rows, {len(ids)} ids)")
    return rows, total


def sync_web_prices():
    t0 = time.time()
    snap = dt.datetime.now(IL).date().isoformat()
    products, declared = web_fetch_catalogue()
    rows, ranged = [], 0
    for p in products:
        pr = p.get("prices") or {}
        mu = pr.get("currency_minor_unit", 0)
        # A price_range product means its variations differ and `price` is only the
        # cheapest one — half a truth that would raise a variance that is not real.
        # None exist today (16.8.26); if one appears it must be seen in the log.
        if pr.get("price_range"):
            ranged += 1
        on_sale = bool(p.get("on_sale"))
        rows.append({
            "snap_date":     snap,
            "product_id":    p["id"],
            "name":          p.get("name"),
            "slug":          p.get("slug"),
            "url":           p.get("permalink"),
            "sku":           (p.get("sku") or None),
            "product_type":  p.get("type"),
            "regular_price": _web_money(pr.get("regular_price"), mu),
            # WooCommerce echoes the catalogue price into sale_price even with no sale.
            # NULL when not on sale, so no discount is invented.
            "sale_price":    _web_money(pr.get("sale_price"), mu) if on_sale else None,
            "price":         _web_money(pr.get("price"), mu),
            "on_sale":       on_sale,
            "in_stock":      bool(p.get("is_in_stock")),
            "currency":      pr.get("currency_code"),
            # "מוצר שבור" (17.9.26): בלי תמונה / לא ניתן לרכישה נקראים מאותו צילום,
            # כדי שהבדיקה היומית לא תעלה קריאה נוספת לאתר.
            "image_count":   len(p.get("images") or []),
            "purchasable":   bool(p.get("is_purchasable", True)),
        })
    for i in range(0, len(rows), 200):
        sb_upsert("bi_web_prices?on_conflict=snap_date,product_id", rows[i:i + 200])
    took = int((time.time() - t0) * 1000)
    # Written LAST and only on success: bi_health measures this flow by the log row,
    # so a failed capture leaves no proof of life and is reported as a silent feed.
    sb_insert("bi_sync_log", {"kind": "web_prices", "d_from": snap, "d_to": snap,
                              "lines": len(rows), "took_ms": took})
    _state["last_web"] = dt.datetime.now(IL).strftime("%d.%m.%Y %H:%M")
    print(f"web-prices {snap}: {len(rows)} products (site declared {declared}), "
          f"{took} ms", flush=True)
    if ranged:
        print(f"web-prices WARNING: {ranged} product(s) have a price range — "
              f"only the lowest price was stored", flush=True)
    return len(rows)


# ---------- Priority price list snapshot (LOGPART) → bi_part_prices ----------
# The other half of price control. Priority holds TODAY's list price and nothing
# else: LOGPART is overwritten in place, so a price that changed this morning has
# erased what it was yesterday. Without a daily copy, "was this line sold at the
# list price of that day?" is unanswerable for every day not captured — which is
# why July 2026 shows 0 lines checked and 345 lines "no list price for the order
# date". Same rule as the website capture: a missed day is gone forever.
#
# BASEPLPRICE is before VAT and is the one to compare with; qprice is also before
# VAT. VATPRICE is stored alongside only because Priority publishes it — note that
# it still carries 17% on old rows, so it must never be used for a 2025+ figure.

PRICE_HOUR = 4          # alongside the website capture, before the working day
PRICE_FLOOR = 0.80      # see the guard below


def sync_part_prices():
    t0 = time.time()
    snap = dt.datetime.now(IL).date().isoformat()
    auth = "Basic " + base64.b64encode(f"{PRI_USER}:{PRI_PASS}".encode("utf-8")).decode("ascii")
    url = (f"{PRI_BASE}/LOGPART?$select=PARTNAME,PARTDES,FAMILYDES,"
           "BASEPLPRICE,VATPRICE,STATDES")

    rows, seen = [], set()
    for r in _pri_pages(url, auth, guard_max=400):
        pn = (r.get("PARTNAME") or "").strip()
        if not pn or pn in seen:
            continue
        seen.add(pn)
        rows.append({
            "snap_date":   snap,
            "partname":    pn,
            "pdes":        r.get("PARTDES") or "",
            "family":      r.get("FAMILYDES") or "",
            "base_price":  r.get("BASEPLPRICE") or 0,
            "vat_price":   r.get("VATPRICE") or 0,
            "part_status": r.get("STATDES") or "",
        })

    # A short read must never be stored. It looks exactly like parts that were
    # deleted from the catalogue, and every order line for a missing part would be
    # reported as "no list price" — a silent hole in the audit rather than an error.
    # The floor is 80% of the last snapshot: the catalogue moves by a handful of
    # parts a day, never by a fifth. Adjustable — this is an operational guard,
    # not a business rule.
    # Counted by RPC, not by selecting rows: PostgREST caps a plain select at 1,000
    # rows whatever limit is asked for, so counting client-side would report 1,000
    # for a 9,600-part snapshot and quietly disable the floor below.
    prev = 0
    try:
        r = sb_rpc("bi_part_prices_last", {"p_before": snap})
        if r:
            prev = int(r[0]["n"])
    except Exception as e:
        # No previous snapshot, or Supabase unreachable for the count: fall through
        # with prev=0 so the floor can never block the very first capture.
        print("part-prices: previous count unavailable:", repr(e)[:200], flush=True)
    if prev and len(rows) < prev * PRICE_FLOOR:
        raise RuntimeError(f"read {len(rows)} parts but the last snapshot had {prev} — "
                           f"below the {int(PRICE_FLOOR*100)}% floor, snapshot aborted "
                           f"rather than storing a partial day")
    if not rows:
        raise RuntimeError("LOGPART returned no rows — snapshot aborted")

    for i in range(0, len(rows), 500):
        sb_upsert("bi_part_prices?on_conflict=snap_date,partname", rows[i:i + 500])
    took = int((time.time() - t0) * 1000)
    # Written LAST and only on success — bi_health proves this flow by the log row.
    sb_insert("bi_sync_log", {"kind": "part_prices", "d_from": snap, "d_to": snap,
                              "lines": len(rows), "took_ms": took})
    _state["last_prices"] = dt.datetime.now(IL).strftime("%d.%m.%Y %H:%M")
    print(f"part-prices {snap}: {len(rows)} parts (previous snapshot {prev}), "
          f"{took} ms", flush=True)
    # Resolve every generator part to its base model, right after the fresh
    # catalogue lands. This is the expensive half of the base-price check —
    # 2,352 parts against 298 base parts by prefix, 35 s — and running it every
    # 15 minutes blew straight through service_role's 30 s statement timeout and
    # returned a 500. The catalogue moves by a handful of parts a day, so once a
    # day is right and the 15-minute check just reads the answer (0.4 s).
    try:
        r = sb_rpc("bi_resolve_part_models", {})
        if r:
            print(f"base-models: {r[0].get('resolved')} resolved, "
                  f"{r[0].get('confident')} confident", flush=True)
    except Exception as e:
        print("base-model resolve failed:", repr(e)[:300], flush=True)
    return len(rows)


# ---------- the price at the MOMENT of the sale ----------
# The two daily snapshots above answer "what was the list price on day D". That is
# a different question from the one price control exists for — "what was the list
# price when THIS line was written" — and the two come apart in two proven ways:
#
#   * a promotion lands at 10:00 and the 04:00 snapshot knows nothing about it;
#   * ord_date is the ORDER's date, not the line's. SO26RIS002047 is dated 14.8,
#     still a draft, and its sofa line was configured AFTER the 16.8 04:00 snapshot
#     — so no snapshot keyed to ord_date could ever have priced it.
#
# So the price is captured every cycle and stamped onto each order line the first
# time we ever see it. Exposure falls from up to 24 hours to one refresh cycle.
# Only prices that MOVED are stored; a normal day writes zero rows.
#
# Measured 17.8.26: Priority 9.1 s for 9,615 parts, the site 6.5 s for 438 products.
# At 15 minutes that is ~26 minutes of work a day on a server that is otherwise idle.

PULSE_CHUNK = 4000       # rows per RPC call — keeps the JSON body well under a MB


def _pri_price_rows():
    """LOGPART -> [{k: partname, p: price before VAT, d: description}]."""
    auth = "Basic " + base64.b64encode(f"{PRI_USER}:{PRI_PASS}".encode("utf-8")).decode("ascii")
    url = f"{PRI_BASE}/LOGPART?$select=PARTNAME,PARTDES,BASEPLPRICE"
    out, seen = [], set()
    for r in _pri_pages(url, auth, guard_max=400):
        pn = (r.get("PARTNAME") or "").strip()
        if not pn or pn in seen:
            continue
        seen.add(pn)
        out.append({"k": pn, "p": r.get("BASEPLPRICE"), "d": r.get("PARTDES") or ""})
    return out


def _web_price_rows():
    """The site -> [{k: product id, p: the price a shopper sees, d: name}].
    web_fetch_catalogue raises on a partial read, which is what we want: a short
    read here would look like hundreds of products changing price at once."""
    products, _ = web_fetch_catalogue()
    return [{"k": str(p["id"]),
             "p": _web_money((p.get("prices") or {}).get("price"),
                             (p.get("prices") or {}).get("currency_minor_unit", 0)),
             "d": p.get("name") or ""}
            for p in products]


def capture_price_moves():
    """One pulse over both sources. The diff is done in SQL, never here: PostgREST
    caps a plain select at 1,000 rows, so bi_price_now cannot be read back to
    compare client-side — a cap that has already caused one silent bug here."""
    t0, total = time.time(), 0
    for source, fetch in (("pri", _pri_price_rows), ("web", _web_price_rows)):
        try:
            rows = fetch()
        except Exception as e:
            print(f"price-pulse {source} read failed:", repr(e)[:300], flush=True)
            continue
        if not rows:
            # An empty read is a failed read, not a catalogue that emptied. Storing
            # it would leave every price unconfirmed and make the NEXT real read
            # look like thousands of price changes.
            print(f"price-pulse {source}: empty read, skipped", flush=True)
            continue
        changed = seen = 0
        for i in range(0, len(rows), PULSE_CHUNK):
            r = sb_rpc("bi_price_pulse", {"p_source": source,
                                          "p_rows": rows[i:i + PULSE_CHUNK]})
            if r:
                changed += int(r[0].get("changed") or 0)
                seen += int(r[0].get("seen") or 0)
        total += changed
        if changed:
            print(f"price-pulse {source}: {changed} of {seen} prices MOVED", flush=True)
    took = int((time.time() - t0) * 1000)
    # Logged only when something actually moved. bi_health proves this flow is
    # alive from bi_price_now.seen_at instead, which is overwritten every pulse —
    # so a quiet day stays quiet in the log without looking like a dead feed.
    if total:
        try:
            today = dt.datetime.now(IL).date().isoformat()
            sb_insert("bi_sync_log", {"kind": "price_moves", "d_from": today,
                                      "d_to": today, "lines": total, "took_ms": took})
        except Exception:
            pass
    _state["last_pulse"] = dt.datetime.now(IL).strftime("%d.%m.%Y %H:%M")
    return total


# ---------- website orders, and the bridge to Priority ----------
# Doron's rule, 17.8.26: THE WEBSITE IS THE PRICE LIST, not Priority. Priority
# holds a base price plus whatever was configured on top, so it is not the
# reference — the shop window is.
#
# For a website order both sides are already known: the site says what was bought
# and for how much, Priority says what was recorded, and ORDERS.REFERENCE joins
# them. No SKU mapping is needed for these at all — which is why this runs today
# while the mapping question is still open.
#
# Measured on 23 bridged orders before this was written: 21 agreed to the agora.
# The two that did not were both real — a delivery billed on a self-pickup order,
# and a different sofa model recorded against the sale.
#
# The site keeps only about three weeks of orders (checked in the admin: 104), so
# there is nothing to backfill. This is a forward-looking control by nature.

WOO_API = "https://vdivani.co.il/wp-json/wc/v3"
WOO_DAYS = 30            # how far back each pull reaches; the site holds ~3 weeks
WOO_TOL = 1.0            # rounding allowance in shekels, NOT a business threshold


def _woo_auth():
    """The key is Read-scoped. Absent on a machine without it — the caller skips."""
    ck, cs = os.environ.get("WOO_CK", ""), os.environ.get("WOO_CS", "")
    if not (ck and cs):
        return None
    return "Basic " + base64.b64encode(f"{ck}:{cs}".encode("utf-8")).decode("ascii")


def woo_fetch_orders(auth, days=WOO_DAYS):
    after = (dt.datetime.now(IL) - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
    rows, page = [], 1
    while page <= 40:
        url = (f"{WOO_API}/orders?per_page=100&page={page}&status=any"
               f"&after={urllib.parse.quote(after)}&orderby=id&order=asc")
        req = urllib.request.Request(url, headers={"Authorization": auth,
                                                   "User-Agent": "divani-bi/1.0",
                                                   "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=90) as r:
            data = json.loads(r.read().decode("utf-8"))
            pages = int({k.lower(): v for k, v in dict(r.headers).items()}
                        .get("x-wp-totalpages") or 1)
        rows += data
        if page >= pages:
            break
        page += 1
    return rows


def _money(x):
    try:
        return round(float(x or 0), 2)
    except (TypeError, ValueError):
        return 0.0


_AUTO_CANCEL = re.compile(r"unpaid order cancelled|time limit reached|לא שולמה|הגבלת הזמן|פג תוקף", re.I)


def classify_cancelled(auth, limit=20):
    """Was a cancelled website order abandoned at checkout, or cancelled by a person?

    WooCommerce writes a system note ("Unpaid order cancelled - time limit
    reached") when nobody paid; a person's cancellation carries a note added
    by a user. Read once per order (notes_at), at most `limit` orders a cycle.
    Unknown wording stays 'unknown' with the note text kept, so the rule can be
    tightened after seeing real notes instead of guessing. Abandonment screen:
    'unknown' counts as abandonment; only 'manual' is excluded.
    """
    todo = sb_select("bi_web_orders?select=wid,number&site=eq.new&status=eq.cancelled"
                     "&notes_at=is.null&order=date_created.desc&limit=%d" % limit)
    for o in todo:
        wid = o.get("wid")
        if not wid:
            continue
        req = urllib.request.Request(f"{WOO_API}/orders/{wid}/notes",
                                     headers={"Authorization": auth, "User-Agent": "divani-bi/1.0",
                                              "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            notes = json.loads(r.read().decode("utf-8")) or []
        kind, keep = "unknown", []
        for n in notes:
            txt = re.sub(r"<[^>]+>", "", n.get("note") or "").strip()
            if not txt:
                continue
            keep.append(txt[:120])
            if _AUTO_CANCEL.search(txt):
                kind = "auto"
            elif n.get("added_by_user") and re.search(r"cancel|בוטל|ביטול", txt, re.I):
                kind = "manual"
        sb_upsert("bi_web_orders?on_conflict=site,number",
                  [{"site": "new", "number": o.get("number"), "cancel_kind": kind,
                    "cancel_note": " | ".join(keep)[:300] or None,
                    "notes_at": dt.datetime.now(IL).isoformat()}])


def check_site_cert(host="vdivani.co.il"):
    """תוקף תעודת האבטחה (המנעול) של האתר — פעם ביום. מתחת ל-14 יום = התראה (bi_alerts_check)."""
    import socket
    import ssl
    row = {"host": host, "checked_at": dt.datetime.now(IL).isoformat()}
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((host, 443), timeout=20) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as ss:
                cert = ss.getpeercert()
        fmt = "%b %d %H:%M:%S %Y %Z"
        na = dt.datetime.strptime(cert["notAfter"], fmt).replace(tzinfo=dt.timezone.utc)
        nb = dt.datetime.strptime(cert["notBefore"], fmt).replace(tzinfo=dt.timezone.utc)
        issuer = " ".join(v for rdn in cert.get("issuer", ()) for k, v in rdn if k in ("organizationName", "commonName"))
        row.update({"issuer": issuer[:120], "not_before": nb.isoformat(), "not_after": na.isoformat(),
                    "days_left": (na - dt.datetime.now(dt.timezone.utc)).days, "ok": True, "err": None})
    except Exception as e:
        row.update({"ok": False, "err": repr(e)[:300]})
    sb_upsert("bi_site_cert?on_conflict=host", [row])
    print(f"site-cert {host}: {row.get('days_left', '?')} days left, ok={row['ok']}", flush=True)
    return row


def sync_web_orders():
    """Pull recent website orders, then let the database bridge and compare."""
    auth = _woo_auth()
    if not auth:
        return None
    t0 = time.time()
    orders = woo_fetch_orders(auth)
    if not orders:
        print("web-orders: nothing returned, skipped", flush=True)
        return None
    heads, lines = [], []
    for o in orders:
        num = str(o.get("number") or "").strip()
        if not num:
            continue
        b = o.get("billing") or {}
        heads.append({"site": "new", "number": num, "wid": o.get("id"), "status": o.get("status"),
                      "date_created": o.get("date_created"),
                      "date_modified": o.get("date_modified"),
                      "total": _money(o.get("total")),
                      "shipping_total": _money(o.get("shipping_total")),
                      "discount_total": _money(o.get("discount_total")),
                      "payment_method": o.get("payment_method_title"),
                      "customer_email": (b.get("email") or "").lower().strip() or None,
                      # לרשימת הנטישות בקופה: מי להתקשר אליו. מסך מאחורי סיסמה בלבד.
                      "billing_name": (" ".join(x for x in [b.get("first_name"), b.get("last_name")] if x) or None),
                      "billing_phone": (b.get("phone") or "").strip() or None,
                      "billing_city": (b.get("city") or "").strip() or None})
        for li in (o.get("line_items") or []):
            lines.append({"site": "new", "number": num, "line_id": li.get("id"),
                          "product_id": li.get("product_id"),
                          "variation_id": li.get("variation_id"),
                          "sku": (li.get("sku") or None), "name": li.get("name"),
                          "quantity": _money(li.get("quantity")),
                          "subtotal": _money(li.get("subtotal")),
                          "total": _money(li.get("total"))})
    for i in range(0, len(heads), 200):
        sb_upsert("bi_web_orders?on_conflict=site,number", heads[i:i + 200])
    for i in range(0, len(lines), 400):
        sb_upsert("bi_web_order_lines?on_conflict=site,number,line_id", lines[i:i + 400])
    try:
        classify_cancelled(auth)
    except Exception as e:
        print("cancel-notes failed:", repr(e)[:300], flush=True)

    linked = agreed = gaps = 0
    try:
        r = sb_rpc("bi_web_bridge", {"p_tol": WOO_TOL})
        if r:
            linked = int(r[0].get("linked") or 0)
            agreed = int(r[0].get("agreed") or 0)
            gaps = int(r[0].get("gaps") or 0)
    except Exception as e:
        print("web-bridge failed:", repr(e)[:300], flush=True)
    # Base price on the site against base price in Priority, on everything learned
    # so far. Generator models resolve to their base part; anything whose model
    # cannot be established with confidence is reported as "לא נקבע דגם" and NEVER
    # as a variance — a false alarm costs more than a missed one here.
    try:
        b = sb_rpc("bi_base_price_check", {"p_tol": WOO_TOL})
        if b:
            print(f"base-price: checked {b[0].get('checked')}, agreed {b[0].get('agreed')}, "
                  f"gaps {b[0].get('gaps')}, no price {b[0].get('no_price')}, "
                  f"no model {b[0].get('no_model')}, "
                  f"ambiguous {b[0].get('ambiguous')}", flush=True)
    except Exception as e:
        print("base-price check failed:", repr(e)[:300], flush=True)
    took = int((time.time() - t0) * 1000)
    try:
        today = dt.datetime.now(IL).date().isoformat()
        sb_insert("bi_sync_log", {"kind": "web_orders", "d_from": today, "d_to": today,
                                  "orders": len(heads), "lines": len(lines),
                                  "took_ms": took})
    except Exception:
        pass
    _state["last_weborders"] = dt.datetime.now(IL).strftime("%d.%m.%Y %H:%M")
    print(f"web-orders: {len(heads)} orders, {len(lines)} lines | bridged {linked}, "
          f"agreed {agreed}, gaps {gaps} | {took} ms", flush=True)
    return len(heads)


# ---------------------------------------------------------------------------
# מונה "נשארו" למבצע טירוף חול המועד (27–30.9.2026).
# רץ כל 15 דקות בתוך הרפרשר, אחרי משיכת ההזמנות והברידג'. לכל מק"ט במבצע (שולחן או כיסא):
# נשארו = הוקצה + נוסף − נמכר בפריוריטי (כל הערוצים) − הזמנות אתר שעדיין לא הגיעו
# לפריוריטי (לפי webref, בלי כפילות). החישוב ב-RPC bi_sale_sku_remaining() ו-bi_sale_set_remaining().
# מגודר: פועל רק אם SALE_STOCK_ON=1 ורק בחלון התאריכים. מצב יבש (ברירת מחדל) רק
# רושם ל-bi_sale_stock_log; מצב חי (SALE_STOCK_WRITE=1 + מפתח כתיבה) קובע את מלאי
# המוצר ב-WooCommerce — רק לפינות שב-bi_sale_sets, רק שדה המלאי, שום דבר אחר.
SALE_FROM = dt.date(2026, 9, 27)
SALE_TO = dt.date(2026, 9, 30)


def _woo_auth_write():
    ck, cs = os.environ.get("WOO_CK_WRITE", ""), os.environ.get("WOO_CS_WRITE", "")
    if not (ck and cs):
        return None
    return "Basic " + base64.b64encode(f"{ck}:{cs}".encode("utf-8")).decode("ascii")


def _woo_item_url(pid, vid=0):
    """מוצר רגיל או וריאציה מסוימת שלו."""
    return f"{WOO_API}/products/{pid}/variations/{vid}" if vid else f"{WOO_API}/products/{pid}"


def _woo_get_stock(auth, pid, vid=0):
    try:
        req = urllib.request.Request(_woo_item_url(pid, vid) + "?_fields=stock_quantity",
                                     headers={"Authorization": auth, "User-Agent": "divani-bi/1.0",
                                              "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            v = json.loads(r.read().decode("utf-8")).get("stock_quantity")
        return None if v is None else int(v)
    except Exception:
        return None


def _sale_alert(key, title, body):
    """התראה לדורון דרך bi_alerts (ה-cron דוחף ל-ntfy). best-effort — לא שובר את המונה."""
    try:
        now = dt.datetime.now(IL).isoformat()
        sb_upsert("bi_alerts?on_conflict=key", [{"key": key, "kind": "sale", "title": title,
                                                 "body": body, "opened_at": now, "last_seen_at": now}])
    except Exception as e:
        print("sale-alert failed:", repr(e)[:200], flush=True)


def sync_sale_stock():
    """מונה 'נשארו' + עדכון מלאי האתר למבצע טירוף חול המועד. אינרטי עד SALE_STOCK_ON=1.
    היתרה נספרת לכל מק"ט (שולחן או כיסא) ב-bi_sale_sku_remaining; פינה באתר מקבלת את
    המינימום בין השולחנות שנשארו לבין הכיסאות שנשארו חלקי מספר הכיסאות בפינה
    (bi_sale_set_remaining). כיסא משותף לכמה פינות יורד לכולן."""
    if os.environ.get("SALE_STOCK_ON", "") != "1":
        return
    today = dt.datetime.now(IL).date()
    if not (SALE_FROM <= today <= SALE_TO):
        return
    write = os.environ.get("SALE_STOCK_WRITE", "") == "1"
    wauth = _woo_auth_write() if write else None
    rauth = _woo_auth()
    try:
        skus = sb_rpc("bi_sale_sku_remaining", {"p_from": SALE_FROM.isoformat()}) or []
        sets = sb_rpc("bi_sale_set_remaining", {"p_from": SALE_FROM.isoformat()}) or []
    except Exception as e:
        print("sale-stock rpc failed:", repr(e)[:200], flush=True)
        return
    for r in skus:
        raw = float(r.get("raw_left") or 0)
        if raw < 0:
            sku = r.get("sku")
            _sale_alert(f"sale_neg_{sku}", f"מבצע: {sku} ירד מתחת ל-0",
                        f"חישוב {raw:.0f} → נקבע 0. נמכר {float(r.get('sold_pri') or 0):.0f}, "
                        f"אתר-ממתין {float(r.get('pending_web') or 0):.0f}.")
    changed = 0
    for r in sets:
        key = f"set{r.get('set_id')}"
        name, pid, vid, rem = r.get("name") or key, r.get("product_id"), int(r.get("variation_id") or 0), r.get("remaining")
        if r.get("missing_sku"):
            _sale_alert(f"sale_missing_{key}", f"מבצע: {name} — מק\"ט {r['missing_sku']} לא ברשימת הכמויות",
                        "אין כמות שהוקצתה למק\"ט הזה, ולכן הפינה נספרת כ-0. צריך להוסיף אותו ל-bi_sale_stock.")
        if not pid:
            _sale_alert(f"sale_unmapped_{key}", f"מבצע: {name} לא מקושרת למוצר באתר",
                        "אין קישור למוצר — המלאי באתר לא עודכן. צריך את כתובת המוצר.")
            sb_insert("bi_sale_stock_log", {"sku": key, "from_qty": None, "to_qty": rem,
                                            "applied": False, "note": "unmapped"})
            continue
        cur = _woo_get_stock(rauth, pid, vid) if rauth else None
        if cur is not None and cur == rem:
            continue
        applied = False
        if write and wauth:
            try:
                body = json.dumps({"manage_stock": True, "stock_quantity": int(rem)}).encode("utf-8")
                req = urllib.request.Request(_woo_item_url(pid, vid), data=body, method="PUT",
                                             headers={"Authorization": wauth, "User-Agent": "divani-bi/1.0",
                                                      "Content-Type": "application/json", "Accept": "application/json"})
                with urllib.request.urlopen(req, timeout=60) as rr:
                    rr.read()
                applied = True
            except Exception as e:
                _sale_alert(f"sale_write_{key}", f"מבצע: כתיבת מלאי נכשלה — {name}", repr(e)[:200])
        sb_insert("bi_sale_stock_log", {"sku": key, "from_qty": cur, "to_qty": rem, "applied": applied,
                                        "note": None if applied else ("dry-run" if not write else "write-skipped")})
        changed += 1
    print(f"sale-stock: {len(skus)} skus, {len(sets)} sets, {changed} change(s), write={write}", flush=True)


def freeze_new_lines():
    """Stamp today's list price on every line we have never seen before.
    Everything that existed on 17.8.26 was seeded as 'seed' with no price, so a
    line missing from bi_line_price_frozen is genuinely new — never history being
    back-dated with a price nobody captured at the time."""
    r = sb_rpc("bi_freeze_new_lines", {})
    try:
        return int(r if isinstance(r, (int, float)) else (r or [0])[0])
    except (TypeError, ValueError, IndexError):
        return 0


def _job_last(job):
    """The day this daily job last COMPLETED, straight from the database.
    The markers used to live in this thread's local variables, so every Render
    restart forgot them and the job ran again: the daily price snapshot was
    taken twice (04:13 and 15:12 on 18.8), and the nightly 120-day resync —
    which deletes its window before writing it — re-ran on every restart."""
    try:
        r = sb_rpc("bi_job_last", {"p_job": job})
        v = r if isinstance(r, str) else (r or [None])[0]
        return dt.date.fromisoformat(v) if v else None
    except Exception:
        return None      # unreadable marker: run the job. Wasteful, never wrong.


def _job_mark(job, day):
    """Only ever called after the job SUCCEEDED, so a failure still retries on
    the next cycle exactly as it did before."""
    try:
        sb_rpc("bi_job_mark", {"p_job": job, "p_day": day.isoformat()})
    except Exception as e:
        print("job-mark failed:", job, repr(e)[:200], flush=True)


def _due(local_marker, job, today):
    """True when the job still owes us today. Checks the local marker first, so
    the database is asked once a day at most — and once more after a restart."""
    if local_marker == today:
        return False
    return _job_last(job) != today


def _seed_state_from_markers():
    """המסך מציג מתי נלקח הצילום היומי האחרון, והנתון הזה ישב בזיכרון התהליך
    בלבד. מרגע שהסמנים עברו למסד, הפעלה מחדש כבר אינה מריצה את הצילום שוב —
    וזה הנכון — אבל המסך נשאר ריק עד הצילום של מחר. הנתון היה שם כל הזמן,
    פשוט לא נקרא. נקרא פעם אחת בעלייה, ואחר כך הזיכרון מתעדכן לבד."""
    try:
        j = sb_rpc("bi_job_runs_all", {}) or {}
        for job, key in (("web_prices", "last_web"), ("part_prices", "last_prices")):
            m = j.get(job) or {}
            at = m.get("at")
            if not at:
                continue
            ts = dt.datetime.fromisoformat(at.replace("Z", "+00:00"))
            _state[key] = ts.astimezone(IL).strftime("%d.%m.%Y %H:%M")
    except Exception as e:
        print("state-seed from markers failed:", repr(e)[:200], flush=True)


def _refresher():
    _seed_state_from_markers()
    last_nightly = None
    last_web = None
    last_prices = None
    last_cert = None
    last_costs = None     # עלויות המוצרים באתר (רווח לפי עלות האתר)
    last_ops = None       # רשימת הבוקר של ינשוף גיבור (07:30)
    while True:
        try:
            now = dt.datetime.now(IL)
            today = now.date()
            # Website price snapshot — once a day, 04:00 Israel time (quiet on the
            # site, clear of the 03:00 nightly block).
            # Placed FIRST on purpose, and not inside the nightly block: sync_window
            # below is unguarded, so a Priority failure aborts the whole cycle, and
            # the nightly block is skipped entirely until its own pull succeeds.
            # A day of Priority data can be re-pulled later; a missed day of website
            # prices is gone forever — the site keeps no history.
            # On failure last_web is left alone, so the next cycle (15 min) retries
            # until the day is captured.
            if now.hour >= WEB_HOUR and _due(last_web, "web_prices", today):
                try:
                    sync_web_prices()
                    last_web = today
                    _job_mark("web_prices", today)
                except Exception as e:
                    print("web-prices capture failed:", repr(e)[:300], flush=True)
            # Priority list price snapshot — the other half of price control, and
            # equally unrecoverable after the fact. Its own guard and its own marker
            # so a failure on one side never costs the other side its day.
            # עלויות המוצרים באתר — פעם ביום, לפני הסנכרון הלילי שמחשב את הרווח לפיהן.
            if now.hour >= 2 and _due(last_costs, "site_costs", today):
                try:
                    sync_site_costs()
                    last_costs = today
                    _job_mark("site_costs", today)
                except Exception as e:
                    print("site-costs read failed:", repr(e)[:300], flush=True)
            if now.hour >= WEB_HOUR and _due(last_cert, "site_cert", today):
                try:
                    check_site_cert()
                    last_cert = today
                    _job_mark("site_cert", today)
                except Exception as e:
                    print("site-cert check failed:", repr(e)[:300], flush=True)
            try:
                sync_clarity_daily()
            except Exception as e:
                print("clarity-daily failed:", repr(e)[:300], flush=True)
            if now.hour >= PRICE_HOUR and _due(last_prices, "part_prices", today):
                try:
                    sync_part_prices()
                    last_prices = today
                    _job_mark("part_prices", today)
                except Exception as e:
                    print("part-prices capture failed:", repr(e)[:300], flush=True)
            sync_window("auto", today - dt.timedelta(days=1), today)
            # Price pulse, then freeze — in that order and immediately after the
            # order pull. The price must be read AFTER the line is known to us, so
            # what gets stamped is the price as it stands now, not minutes stale.
            # Both are guarded: neither may cost the cycle its Priority sync.
            try:
                capture_price_moves()
            except Exception as e:
                print("price-pulse failed:", repr(e)[:300], flush=True)
            try:
                n_frozen = freeze_new_lines()
                if n_frozen:
                    print(f"line-freeze: {n_frozen} new line(s) stamped", flush=True)
            except Exception as e:
                print("line-freeze failed:", repr(e)[:300], flush=True)
            # Website orders and the bridge to Priority. AFTER the Priority pull,
            # so an order written minutes ago already has its lines here to join to.
            try:
                sync_web_orders()
            except Exception as e:
                print("web-orders failed:", repr(e)[:300], flush=True)
            # מונה "נשארו" למבצע עודפי יבוא — אחרי הברידג', כדי שהזמנות אתר שכבר
            # הגיעו לפריוריטי לא ייספרו פעמיים. אינרטי עד SALE_STOCK_ON=1.
            try:
                sync_sale_stock()
            except Exception as e:
                print("sale-stock failed:", repr(e)[:300], flush=True)
            try:
                # RC_AUTO_DAYS, not 1. The back office keys receipts in with an
                # EARLIER business date than the day it types them: on 23.8 it
                # entered 21 receipts dated 20-21.8, and 19 of them were bank
                # transfers worth 80,771 ₪. A two-day window cannot see those, so
                # the money stayed off the cash screen until the next nightly —
                # up to a full day of "המזומן לא תואם את הסניפים".
                # Cost of the wider window: ~280 rows re-written every cycle
                # instead of ~15. The nightly does 4,035 rows in 15 seconds.
                sync_receipts_window("auto", today - dt.timedelta(days=RC_AUTO_DAYS), today)
            except Exception as e:
                print("receipts auto-sync failed:", repr(e)[:300], flush=True)
            try:
                sync_customers_window(3)   # fresh dims for today's new customers
            except Exception as e:
                print("customers auto-sync failed:", repr(e)[:300], flush=True)
            try:
                sync_service_notes_window(3)   # today's service/activity records
            except Exception as e:
                print("service-notes auto-sync failed:", repr(e)[:300], flush=True)
            try:
                sync_delivery_window(3)        # אספקות: הזמנות חדשות + שינויי סטטוס
            except Exception as e:
                print("delivery auto-sync failed:", repr(e)[:300], flush=True)
            try:
                sync_stock()                   # מלאי חי → bi_stock (ינשוף גיבור, 2.11.2026)
            except Exception as e:
                print("stock auto-sync failed:", repr(e)[:300], flush=True)
            try:
                sync_calls()                   # שיחות טלפון מווייסנטר → bi_calls (2.12.2026); כבוי בלי קוד
            except Exception as e:
                print("calls auto-sync failed:", repr(e)[:300], flush=True)
            if (now.hour > 7 or (now.hour == 7 and now.minute >= 30)) and _due(last_ops, "ops_morning", today):
                try:
                    ops_morning_alert(today)   # רשימת הבוקר: הזמנות חסרות דחופות + מוצרים שנגמרים
                    last_ops = today
                    _job_mark("ops_morning", today)
                except Exception as e:
                    print("ops-morning alert failed:", repr(e)[:300], flush=True)
            try:
                sb_rpc("bi_feedback_from_notes", {})   # קודי תקלה → פידבק (בלי LLM)
            except Exception as e:
                print("feedback-from-notes failed:", repr(e)[:300], flush=True)
            if ANTHROPIC_KEY:
                try:
                    classify_feedback()                # הודעות לקוח חדשות → סיווג
                except Exception as e:
                    print("feedback classify failed:", repr(e)[:300], flush=True)
            if ANTHROPIC_KEY:  # without vision there are no slip amounts — nothing to show
                try:
                    _scan_pending_transfers()
                except Exception as e:
                    print("pending-transfers scan failed:", repr(e)[:300], flush=True)
            if now.hour >= 3 and _due(last_nightly, "nightly", today):
                sync_window("nightly", today - dt.timedelta(days=120), today)
                try:
                    sync_receipts_window("nightly", today - dt.timedelta(days=120), today)
                except Exception as e:
                    print("receipts nightly-sync failed:", repr(e)[:300], flush=True)
                # wide window: sector tags are edited on RETURNING customers'
                # cards, so re-pull ~3 years of customer creations nightly
                try:
                    sync_customers_window(1100)
                except Exception as e:
                    print("customers nightly-sync failed:", repr(e)[:300], flush=True)
                try:
                    sync_parts()                # catalog families
                except Exception as e:
                    print("parts nightly-sync failed:", repr(e)[:300], flush=True)
                # wide window: a note opened months ago gets CLOSED and gets its
                # fault reason typed in later, and the window is on the opening
                # date — so the whole rotation has to be re-read to catch that
                try:
                    sync_service_notes_window(DEEP_DAYS)
                except Exception as e:
                    print("service-notes nightly-sync failed:", repr(e)[:300], flush=True)
                try:
                    sync_delivery_window(120, by_status=False)   # כל האוכלוסייה הפתוחה
                except Exception as e:
                    print("delivery nightly-sync failed:", repr(e)[:300], flush=True)
                try:
                    sync_calls(nightly=True)       # שיחות: 3 ימים אחורה
                except Exception as e:
                    print("calls nightly-sync failed:", repr(e)[:300], flush=True)
                try:
                    sb_rpc("bi_refresh_firsts", {})  # first-purchase table
                except Exception as e:
                    print("firsts nightly-refresh failed:", repr(e)[:300], flush=True)
                try:
                    deep_rotate(today)   # one older window a night — late cancellations
                except Exception as e:
                    print("deep-rotate sync failed:", repr(e)[:300], flush=True)
                last_nightly = today
                _job_mark("nightly", today)
        except Exception:
            pass
        time.sleep(REFRESH_MINUTES * 60)


# 26.8.2026: מפתח השירות של סופאבייס נפסל אי שם בין 14:37 ל-15:03, וכל
# הלוח נפל — /api/meta החזיר 500 וכל מסך הראה "שגיאה בטעינה". /health באותו
# רגע החזיר בדיוק את מה שהוא מחזיר תמיד: ok:true, configured:true.
#
# הסיבה: הוא בדק שמשתני הסביבה *קיימים*, לא שהם *עובדים*. מפתח מבוטל הוא
# מחרוזת תקינה לגמרי. בדיקה שאומרת "תקין" כשהמערכת מתה גרועה מאין בדיקה,
# כי היא שולחת את מי שבודק לחפש במקום הלא נכון.
#
# עכשיו נשלחת קריאה אמיתית וזולה למסד. התוצאה נשמרת ל-60 שניות, כי רנדר
# דוגם את /health כל חמש שניות ואסור להפוך אותה למטח.
#
# הסטטוס נשאר 200 גם כשהמסד מת, ו-ok יורד ל-false: /health הוא גם בדיקת
# החיים של רנדר, ו-503 היה מפיל את השירות למעגל הפעלות מחדש בדיוק ברגע
# שבו הוא דווקא כן מסוגל להגיש את דף ההסבר.
_DB_PING = {"at": 0.0, "state": "unknown"}
_DB_PING_TTL = 60


def _db_ping() -> str:
    """'ok' · 'unauthorized' (המפתח נפסל) · 'unreachable: ...' · 'unconfigured'."""
    if not (SB_URL and SB_KEY):
        return "unconfigured"
    now = time.time()
    if now - _DB_PING["at"] < _DB_PING_TTL and _DB_PING["state"] != "unknown":
        return _DB_PING["state"]
    try:
        _http(f"{SB_URL}/rest/v1/bi_sync_log?select=kind&limit=1",
              {"apikey": SB_KEY, "Authorization": "Bearer " + SB_KEY},
              timeout=8)
        state = "ok"
    except urllib.error.HTTPError as e:
        state = "unauthorized" if e.code in (401, 403) else "http %d" % e.code
    except Exception as e:
        state = "unreachable: " + type(e).__name__
    _DB_PING["at"] = now
    _DB_PING["state"] = state
    return state


def _configured() -> bool:
    return bool(DASH_PASS and SB_URL and SB_KEY and PRI_USER and PRI_PASS and PRI_BASE)


# A password collision or a missing DASH_PASS_IDO used to be completely silent.
# Not added to _configured(): that gates the background refresher, and a missing
# personal password must never stop the data from syncing.
for _a, _b in _pass_collisions():
    print("WARNING: הסיסמה של %s זהה לזו של %s — אחד מהם מקבל את הזהות של השני" % (_a, _b),
          flush=True)
if not DASH_PASS_IDO:
    print("WARNING: DASH_PASS_IDO לא מוגדר — עידו לא יכול להתחבר והתפקיד ללא רווח מושבת", flush=True)

# DISABLE_REFRESH=1 stops the background writer (local test runs must not
# compete with production's refresher on the same Supabase windows)
if _configured() and os.environ.get("DISABLE_REFRESH") != "1":
    threading.Thread(target=_refresher, daemon=True).start()
    threading.Thread(target=classify_feedback_legacy, daemon=True).start()   # חד-פעמי, סמן fb_legacy
    if VOICENTER_API_CODE:
        threading.Thread(target=_calls_backfill, daemon=True).start()        # היסטוריית שיחות, יום-יום אחורה


# ---------- routes ----------

@app.get("/health")
def health():
    db = _db_ping()
    return JSONResponse({"ok": bool(_configured() and db == "ok"),
                         "configured": _configured(),
                         "db": db,
                         "last_sync": _state["last_sync"],
                         "last_web": _state["last_web"],
                         "last_prices": _state["last_prices"],
                         "last_pulse": _state["last_pulse"],
                         "last_weborders": _state["last_weborders"]})


@app.get("/login")
def login_get(request: Request):
    if _logged_in(request):
        return RedirectResponse("/", status_code=303)
    return HTMLResponse(_login_html())


def _is_https(request: Request) -> bool:
    return (request.headers.get("x-forwarded-proto", request.url.scheme) == "https")


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "?"


# brute-force guard: per-IP failed-attempt window (privacy-law hardening)
_fails = {}  # ip -> [timestamps]


def _too_many_fails(ip: str) -> bool:
    now = time.time()
    lst = [t for t in _fails.get(ip, []) if now - t < 600]
    _fails[ip] = lst
    return len(lst) >= 8


def _note_fail(ip: str):
    _fails.setdefault(ip, []).append(time.time())


def _log_login(request: Request, ok: bool, who: str = ""):
    try:
        sb_insert("bi_login_log", {"ip": _client_ip(request), "ok": ok, "who": who,
                                   "ua": request.headers.get("user-agent", "")[:200]})
    except Exception:
        pass


@app.post("/login")
async def login_post(request: Request):
    ip = _client_ip(request)
    if _too_many_fails(ip):
        return HTMLResponse(_login_html("יותר מדי ניסיונות — נסה שוב בעוד עשר דקות"),
                            status_code=429)
    body = (await request.body()).decode("utf-8", "replace")
    form = urllib.parse.parse_qs(body)
    p = form.get("p", [""])[0]
    if not _pass_ok(p):
        _note_fail(ip)
        _log_login(request, False, _who(p))
        return HTMLResponse(_login_html("סיסמה שגויה"), status_code=401)
    who, tok = _identity(p)          # one decision: the log and the cookie cannot disagree
    _log_login(request, True, who)
    resp = RedirectResponse("/", status_code=303)
    # שנה שלמה (דורון, שאלה 94, 18.9.2026): הכניסה נזכרת לזמן ארוך כדי שהינשוף
    # יבקש סיסמה לעתים רחוקות. העוגייה היא HMAC של הסיסמה — החלפת סיסמה עדיין
    # מבטלת אותה מיד, אורך החיים לא נוגע בזה.
    # ספק חיצוני (כפיר, אייל — הבקשה, 12.11.2026): 30 יום בלבד, ואז סיסמה מחדש.
    days = 30 if who in ("כפיר", "אייל") else 365
    resp.set_cookie(COOKIE_NAME, tok, max_age=60 * 60 * 24 * days,
                    httponly=True, secure=_is_https(request), samesite="lax")
    return resp


@app.get("/agent-report")
def agent_report(request: Request):
    # In-development preview of the agent-performance methodology (demo data) — open to all logged-in users
    if not _logged_in(request):
        return RedirectResponse("/login", status_code=303)
    try:
        with open(os.path.join(HERE, "agent_report_demo.html"), encoding="utf-8") as f:
            body = f.read()
    except Exception:
        return HTMLResponse("<div dir='rtl' style='font-family:sans-serif;padding:40px'>הדמו לא נמצא.</div>",
                            status_code=404)
    # ההסברים כבר הוסתרו כאן בצד הלקוח, אבל display:none הוא הסתרה ולא
    # מניעה: הטקסט נשלח בכל מקרה. בדיקה חיה בתור עידו הראתה שהמילה "רווחיות"
    # והסף "מעל 45 אחוז" — כלומר רווח באחוזים — מגיעים אליו בגוף התשובה.
    # עכשיו הבלוק נמחק בשרת, כמו בלוח התנועה.
    if not _is_admin(request):
        body = _OWNER_BLOCK.sub("", body)
    role = '<script>window.OWL_ROLE={"noprofit":%s,"owner":%s,"ops":%s};</script>' % (
        "true" if _is_noprofit(request) else "false",
        "true" if _is_admin(request) else "false",
        "true" if _can_ops(request) else "false")
    head = ('<!DOCTYPE html><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">\n'
            + role + '\n')
    return HTMLResponse(head + body, headers={"Cache-Control": "no-cache, must-revalidate"})


# הגושים מסומנים בקובץ עצמו, כדי שאפשר יהיה להוסיף עוד הסבר לבעלים
# בלי לגעת בשרת שוב.
_DORON_BLOCK = re.compile(r"<!--DORON-->.*?<!--/DORON-->", re.S)
_OPS_BLOCK = re.compile(r"<!--OPS-->.*?<!--/OPS-->", re.S)
_ORDERS_BLOCK = re.compile(r"<!--ORDERS-->.*?<!--/ORDERS-->", re.S)   # כפתור "חיפוש הזמנה": בעלים ורום
_REPORTS_BLOCK = re.compile(r"<!--REPORTS-->.*?<!--/REPORTS-->", re.S)
_CALLS_BLOCK = re.compile(r"<!--CALLS-->.*?<!--/CALLS-->", re.S)   # "וואטסאפ וטלפון לפי סניף" בתפריט: מי שרשאי למסך (3.12.2026)   # "דוחות להורדה" בתפריט ההמבורגר: בעלים ורום (4.11.2026)
_OWNER_BLOCK = re.compile(r"<!--OWNER-->.*?<!--/OWNER-->"
                          r"|/\*OWNER\*/.*?/\*ENDOWNER\*/", re.S)


@app.get("/conversion")
def conversion(request: Request):
    """מסך יחס ההמרה. אותה תבנית כמו לוח התנועה: מסמך שלם, תפריט OWL משלו.

    אין בו שום נתון רווח ולכן הוא פתוח לכל מי שמחובר. אבל הוא נושא את התפריט
    המשותף, ובו שמות של דוחות שעידו אינו רשאי לפתוח — ולכן הגוף שנשלח אליו
    עובר את אותו ניקוי כמו בכל מסך אחר.
    """
    if not _logged_in(request):
        return RedirectResponse("/login", status_code=303)
    try:
        with open(os.path.join(HERE, "conversion.html"), encoding="utf-8") as f:
            html = f.read()
    except Exception:
        return HTMLResponse("<div dir='rtl' style='font-family:sans-serif;padding:40px'>"
                            "המסך לא נמצא.</div>", status_code=404)
    if not _is_admin(request):
        html = _OWNER_BLOCK.sub("", html)
    if _is_noprofit(request):
        html = _NOPROFIT_BLOCK.sub("", html)
    role = '<script>window.OWL_ROLE={"noprofit":%s,"owner":%s,"ops":%s};</script>' % (
        "true" if _is_noprofit(request) else "false",
        "true" if _is_admin(request) else "false",
        "true" if _can_ops(request) else "false")
    html = html.replace("</head>", role + _role_reports(request) + _role_calls(request) + _owner_keren(request) + _ops_switch(request) + chr(10) + "</head>", 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache, must-revalidate"})


@app.get("/traffic")
def traffic(request: Request):
    """מערכת ניטור ואנליטיקת פרסום — תנועה לאתר מגוגל אנליטיקס.

    הקובץ הוא מסמך HTML שלם עם הנתונים מוטמעים בתוכו, ולכן הוא מוגש כמות שהוא
    בלי להוסיף לו head כמו ב-/agent-report.

    עידו חסום כאן במפורש: מחסום _np_gate מכסה רק מסלולי /api/, ומסלול HTML
    היה עובר אותו. החלטת דורון 24.8.2026 — פתוח לכולם חוץ מעידו.
    """
    if not _logged_in(request):
        return RedirectResponse("/login", status_code=303)
    if _is_noprofit(request):
        return RedirectResponse("/", status_code=303)
    try:
        with open(os.path.join(HERE, "traffic_dashboard.html"), encoding="utf-8") as f:
            html = f.read()
        # ההתדיינות עם דורון — למה ברירת מחדל היא ברירת מחדל, מה עוד פתוח,
        # ואזהרות הניסוח — נמחקת מהתשובה עצמה ולא מוסתרת ב-CSS. מחלקה מוסתרת
        # היא הסתרה ולא מניעה: כל אחד פותח כלי מפתחים ורואה אותה.
        # העובדה על הנתון (0.77 אחוז בלי מדיום) נשארת לכולם — בלעדיה קוראים
        # את הגרף לא נכון.
        if not _is_admin(request):
            html = _OWNER_BLOCK.sub("", html)
        # עידו מופנה מהמסך הזה ממילא. הניקוי כאן הוא שכבה שנייה: אם כלל
        # החסימה ישתנה אי־פעם, הגוף עדיין לא יישא את מה שאסור לו.
        if _is_noprofit(request):
            html = _NOPROFIT_BLOCK.sub("", html)
        # התפריט צריך לדעת מי מסתכל. הדף אינו מנחש ואינו שואל — התפקיד מוזרק
        # כאן, כדי שכלל הרווח יחול גם על ממשק שאינו המסך הראשי.
        role = '<script>window.OWL_ROLE={"noprofit":%s,"owner":%s,"ops":%s};</script>' % (
        "true" if _is_noprofit(request) else "false",
        "true" if _is_admin(request) else "false",
        "true" if _can_ops(request) else "false")
        html = html.replace("</head>", role + _role_reports(request) + _role_calls(request) + _owner_keren(request) + _ops_switch(request) + "\n</head>", 1)
        # בלי הכותרת הזו הדפדפן מחזיק את העמוד וממשיך להציג גרסה ישנה.
        # דורון דיווח על באנר שכבר נמחק מהקוד — זו היתה הסיבה.
        return HTMLResponse(html, headers={"Cache-Control": "no-cache, must-revalidate"})
    except Exception:
        return HTMLResponse("<div dir='rtl' style='font-family:sans-serif;padding:40px'>"
                            "לוח התנועה לא נמצא.</div>", status_code=404)


@app.get("/nav-preview")
def nav_preview(request: Request):
    # temporary: 4 candidate navigation designs for the owner to try and choose.
    # PUBLIC on purpose — dummy data only, no real numbers, so no login is needed to open the link.
    try:
        with open(os.path.join(HERE, "nav_preview.html"), encoding="utf-8") as f:
            return HTMLResponse(f.read())
    except Exception:
        return HTMLResponse("<div dir='rtl' style='font-family:sans-serif;padding:40px'>הדף לא נמצא.</div>",
                            status_code=404)


@app.get("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(COOKIE_NAME)
    resp.delete_cookie(PREVIEW_COOKIE)
    return resp


def _esc(s) -> str:
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


@app.get("/logins")
def logins_view(request: Request):
    # admin-only: who logged in and when (personal credentials, e.g. דב, are labelled)
    if not _is_admin(request):
        return RedirectResponse("/login", status_code=303)
    try:
        rows = sb_select("bi_login_log?select=at,who,ok,ip&order=at.desc&limit=150")
    except Exception:
        rows = []

    def fmt(iso):
        try:
            d = dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00")).astimezone(IL)
            return d.strftime("%d/%m/%Y %H:%M")
        except Exception:
            return _esc(iso)

    trs = []
    for r in rows:
        badge = ('<span class="ok">כניסה</span>' if r.get("ok")
                 else '<span class="bad">נכשל</span>')
        trs.append('<tr><td class="t">' + fmt(r.get("at")) + '</td><td class="w">'
                   + _esc(r.get("who") or "?") + '</td><td>' + badge
                   + '</td><td class="ip">' + _esc(r.get("ip")) + '</td></tr>')
    body = "".join(trs) or '<tr><td colspan="4" class="empty">אין רישומים עדיין</td></tr>'
    # owner-only warnings — a shared password silently hands one person another's view
    warn = []
    for a, b in _pass_collisions():
        warn.append("הסיסמה של " + _esc(a) + " זהה לזו של " + _esc(b)
                    + " — אחד מהם מקבל את הזהות של השני. צריך לשנות אחת מהן.")
    if not DASH_PASS_IDO:
        warn.append("הסיסמה של עידו לא מוגדרת בשרת — הוא לא יכול להתחבר.")
    warnhtml = ("".join('<div class="warn">' + w + "</div>" for w in warn)) if warn else ""
    html = ("""<!DOCTYPE html><html lang="he" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>יומן כניסות — Divani BI</title>
<style>
:root{--bg:#f4f8f6;--card:#fff;--ink:#12201b;--ink2:#53635c;--line:#e2e9e5;--bd:#0d9668;--ok:#0b6e4f;--okbg:#e3f3ec;--bad:#a3271f;--badbg:#fbe6e4}
@media(prefers-color-scheme:dark){:root{--bg:#0f1512;--card:#19211d;--ink:#e9efeb;--ink2:#a2b0a9;--line:#26302b;--bd:#2fbf8f;--ok:#63d3a6;--okbg:#12312765;--bad:#f0968f;--badbg:#2e161465}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font-family:system-ui,'Segoe UI',Arial;padding:16px}
.wrap{max-width:640px;margin:0 auto}
.top{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:4px}
h1{font-size:1.2rem;margin:0;font-weight:800}
.back{font-size:.85rem;color:var(--bd);text-decoration:none;font-weight:700;border:1px solid var(--line);padding:8px 14px;border-radius:999px;min-height:40px;display:inline-flex;align-items:center}
.sub{font-size:.8rem;color:var(--ink2);margin:0 0 14px}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:14px;overflow:hidden}
th,td{text-align:right;padding:10px 12px;font-size:.85rem;border-bottom:1px solid var(--line)}
th{font-size:.72rem;color:var(--ink2);font-weight:700;background:transparent}
tr:last-child td{border-bottom:none}
td.t{font-variant-numeric:tabular-nums;color:var(--ink2);white-space:nowrap}
td.w{font-weight:800}
td.ip{font-variant-numeric:tabular-nums;color:var(--ink2);direction:ltr;text-align:right;font-size:.78rem}
.ok{background:var(--okbg);color:var(--ok);font-size:.72rem;font-weight:700;padding:3px 9px;border-radius:6px}
.bad{background:var(--badbg);color:var(--bad);font-size:.72rem;font-weight:700;padding:3px 9px;border-radius:6px}
.empty{text-align:center;color:var(--ink2);padding:24px}
.warn{background:var(--badbg);color:var(--bad);border:1px solid var(--bad);border-radius:12px;padding:10px 12px;font-size:.82rem;font-weight:700;margin-bottom:10px}
</style></head><body><div class="wrap">
<div class="top"><h1>יומן כניסות</h1><a class="back" href="/">חזרה ללוח</a></div>
<p class="sub">מאה חמישים הכניסות האחרונות. עמודת "מי" מזהה את בעל הסיסמה.</p>
{WARN}<table><thead><tr><th>מתי</th><th>מי</th><th>תוצאה</th><th>כתובת</th></tr></thead><tbody>{ROWS}</tbody></table>
</div></body></html>""").replace("{ROWS}", body).replace("{WARN}", warnhtml)
    return HTMLResponse(html)


# שמות מסך שמזכירים רווח. אינם מספר ואינם אחוז, אבל הכלל הוא ללא יוצא מן
# הכלל, והסתרה ב-CSS אינה מניעה.
_NOPROFIT_BLOCK = re.compile(r"<!--NOPROFIT-->.*?<!--/NOPROFIT-->"
                             r"|/\*NOPROFIT\*/.*?/\*ENDNOPROFIT\*/", re.S)


@app.get("/")
def index(request: Request):
    if not _logged_in(request):
        return RedirectResponse("/login", status_code=303)
    hdr = {"Cache-Control": "no-cache, must-revalidate"}
    admin, np = _is_admin(request), _is_noprofit(request)
    if admin and not np and _is_doron(request):
        return FileResponse(INDEX, media_type="text/html; charset=utf-8", headers=hdr)
    with open(INDEX, encoding="utf-8") as f:
        html = f.read()
    # הכלי "רואה כמו" הוא של הבעלים בלבד. עד עכשיו הוא נשלח לכולם והוסתר
    # ב-style.display; הסתרה אינה מניעה.
    if not admin:
        html = _OWNER_BLOCK.sub("", html)
    if not _is_doron(request):
        html = _DORON_BLOCK.sub("", html)      # כפתור "קרן" — לדורון בלבד
    if not _can_search_orders(request):
        html = _ORDERS_BLOCK.sub("", html)     # "חיפוש הזמנה" — בעלים ורום
    if not _can_reports(request):
        html = _REPORTS_BLOCK.sub("", html)    # "דוחות להורדה" — בעלים ורום
    if not _can_ops(request):
        html = _OPS_BLOCK.sub("", html)        # "ינשוף גיבור" — בעלים ודב
    if not _can_calls(request):
        html = _CALLS_BLOCK.sub("", html)      # "וואטסאפ וטלפון לפי סניף" — בעלים בלבד בינתיים
    if np:
        html = _NOPROFIT_BLOCK.sub("", html)
    if _is_keren(request):
        html = html.replace("</head>", _keren_bar(request) + _keren_nav(request, "/") + "\n</head>", 1)
    elif _rom_preview(request) or _yoatz_preview(request) or _dov_preview(request) or _sharon_preview(request):
        html = html.replace("</head>", _keren_bar(request) + "\n</head>", 1)
    return HTMLResponse(html, headers=hdr)


def _parse_date(s: str):
    try:
        return dt.date.fromisoformat((s or "")[:10])
    except ValueError:
        return None


@app.get("/api/meta")
def api_meta(request: Request):
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    if not _state["minmax"] or time.time() - _state["minmax_at"] > 600:
        _state["minmax"] = sb_rpc("bi_minmax", {})
        _state["minmax_at"] = time.time()
    mm = _state["minmax"] or {}
    today = dt.datetime.now(IL).date().isoformat()
    # the window always reaches today: the refresher keeps today synced,
    # so an empty "today" is truthful (no orders yet), not missing data
    mx = mm.get("max")
    if mx and mx < today:
        mx = today
    # שעות הפתיחה החיות, כדי שמסך השעות לא יחזיק טבלה מודפסת שמתיישנת.
    # הן נקראות מהאתר כל לילה על ידי ingest_branch_hours.py.
    if not _state.get("hours") or time.time() - _state.get("hours_at", 0) > 3600:
        _state["hours"] = sb_rpc("bi_hours_now", {}) or {}
        _state["hours_at"] = time.time()
    return JSONResponse({"min": mm.get("min"), "max": mx,
                         "today": today,
                         "hours": _state["hours"],
                         "last_sync": _state["last_sync"],
                         "last_rc": _state["last_rc"],
                         "refresh_minutes": REFRESH_MINUTES,
                         "line_span_days": MAX_LINE_SPAN_DAYS,
                         "admin": _can_ask(request),
                         "owner": _is_admin(request),
                         "noprofit": _is_noprofit(request),
                         "yoatz": _is_yoatz(request),
                         "orders": _can_search_orders(request),
                         "likey": _can_see_likey(request),
                         "ops": _can_ops(request),
                         "gx": _can_gx(request),
                         "keren": _is_keren(request)})


@app.get("/api/range")
def api_range(request: Request, d_from: str = "", d_to: str = "", by: str = "a"):
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    if (t - f).days <= MAX_LINE_SPAN_DAYS:
        fn = "bi_range_lines_svc" if by == "s" else "bi_range_lines"
        rows = sb_rpc(fn, {"p_from": f.isoformat(), "p_to": t.isoformat()})
        return JSONResponse({"mode": "lines", "rows": rows or []})
    if by == "s":
        agg = sb_rpc("bi_range_agents_svc", {"p_from": f.isoformat(), "p_to": t.isoformat()})
        return JSONResponse({"mode": "agents", "agg": agg or {}})
    if by == "b":
        agg = sb_rpc("bi_range_branches", {"p_from": f.isoformat(), "p_to": t.isoformat()})
        return JSONResponse({"mode": "branches", "agg": agg or {}})
    agg = sb_rpc("bi_range_agents", {"p_from": f.isoformat(), "p_to": t.isoformat()})
    return JSONResponse({"mode": "agents", "agg": agg or {}})


_DIMS = {"fam", "part", "city", "region", "sector", "source"}

# insights panels: name -> (rpc, needs_dates, allowed dims or None)
_PANELS = {
    "pareto":    ("bi_pareto",     True,  None),
    "channels":  ("bi_channel_series", True, None),
    "contrib":   ("bi_branch_contribution", False, None),
    "trend":     ("bi_dim_series", True,  {"fam", "city", "sector", "source", "branch"}),
    "newret":    ("bi_new_ret",    True,  {"all", "sector", "source", "city"}),
    "basket":    ("bi_basket",     True,  {"all", "sector", "source", "city"}),
    "pairs":     ("bi_pairs",      True,  None),
    "pairdrill": ("bi_pair_drill", True,  None),
    "geo":       ("bi_geo_pen",    True,  None),
    "roi":       ("bi_source_roi", True,  None),
    "alerts":    ("bi_alerts",     False, None),
    "selfcheck": ("bi_selfcheck",  False, None),
}


@app.get("/api/panel")
def api_panel(request: Request, name: str = "", d_from: str = "", d_to: str = "",
              dim: str = "", a: str = "", b: str = ""):
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    spec = _PANELS.get(name)
    if not spec:
        return JSONResponse({"error": "bad panel"}, status_code=400)
    rpc, needs_dates, dims = spec
    if name == "contrib" and not _is_admin(request):
        return JSONResponse({"dev": True})  # owner-only feature; others get "בפיתוח"
    params = {}
    if needs_dates:
        f, t = _parse_date(d_from), _parse_date(d_to)
        if not f or not t:
            return JSONResponse({"error": "bad dates"}, status_code=400)
        if f > t:
            f, t = t, f
        params = {"p_from": f.isoformat(), "p_to": t.isoformat()}
    if dims is not None:
        if dim not in dims:
            return JSONResponse({"error": "bad dim"}, status_code=400)
        params["p_dim"] = dim
    if name == "pairdrill":
        if not (0 < len(a) <= 80 and 0 < len(b) <= 80):
            return JSONResponse({"error": "bad pair"}, status_code=400)
        params["p_anchor"], params["p_addon"] = a, b
    agg = sb_rpc(rpc, params)
    return JSONResponse({"mode": "panel", "panel": name, "agg": agg or {}})


@app.get("/api/pareto")
def api_pareto(request: Request, d_from: str = "", d_to: str = "", list_n: int = 25):
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    agg = sb_rpc("bi_pareto", {"p_from": f.isoformat(), "p_to": t.isoformat(),
                               "p_list": max(1, min(list_n, 800))})
    return JSONResponse({"mode": "panel", "panel": "pareto", "agg": agg or {}})


@app.get("/api/tree")
def api_tree(request: Request, d_from: str = "", d_to: str = "",
             grp: str = "", fam: str = "", model: str = ""):
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    if max(len(grp), len(fam), len(model)) > 120:
        return JSONResponse({"error": "bad key"}, status_code=400)
    agg = sb_rpc("bi_cat_tree", {"p_from": f.isoformat(), "p_to": t.isoformat(),
                                 "p_grp": grp or None, "p_fam": fam or None,
                                 "p_model": model or None})
    return JSONResponse({"mode": "tree", "agg": agg or {}})


# ערך הסינון שמסך המוצרים שולח כשבוחרים "ספות בלבד" — לא שם של משפחה בפריוריטי.
SOFAS_FAM = "__sofas__"


@app.get("/api/products")
def api_products(request: Request, d_from: str = "", d_to: str = "",
                 level: str = "model", q: str = "", fam: str = "",
                 model: str = "", sort: str = "s", lim: int = 300):
    """The product screen: every product, searchable and filterable.

    level='model' groups by the Priority model name, level='part' by SKU. Model is
    the default because a sofa made in Israel gets a fresh SKU on every sale — in
    2026, 1,516 of the 1,636 SKUs in the generator families sold exactly once, and
    they collapse to 71 real models. A SKU list for those families is a list of
    individual sales, not a list of products."""
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    if level not in ("model", "part"):
        level = "model"
    if sort not in ("s", "q", "n", "pm"):
        sort = "s"
    # "pm" הוא מיון לפי אחוז רווח. הסינון מוציא את המספר מהתשובה, אבל הסדר
    # עצמו עדיין מדרג לפי רווח — ודירוג הוא רווח, גם בלי להדפיס אותו.
    # החסימה כאן ולא רק בהסתרת השבב: כתובת שמורה עם sort=pm עוקפת כל הסתרה.
    if sort == "pm" and _is_noprofit(request):
        sort = "s"
    if max(len(q), len(fam), len(model)) > 120:
        return JSONResponse({"error": "bad key"}, status_code=400)
    lim = max(1, min(lim, 500))
    # "ספות בלבד" (3.9.2026): הספות מפוזרות על כמה משפחות בפריוריטי, ומסנן של
    # קטגוריה אחת לא עונה על "מה דגמי הספות שאני הכי הרבה מוכר".
    # "מה נחשב ספה" עבר ל-SQL (bi_is_sofa) — כלל על כל מק"ט בנפרד. הכרעת דורון
    # 24.9.2026: כל כריות המחולל בפנים (נעשו בבד הספה), "נוי" יוצא רק בקטגוריית
    # "כריות" הרגילה. קריאה אחת במקום אחת לכל משפחה, ואותו כלל לכל מסך שישאל.
    # התשובה כוללת sofa_fams — הקטגוריות שנספרו — לתווית שמתחת לטבלה.
    sofas = (fam == SOFAS_FAM)
    agg = sb_rpc("bi_products", {"p_from": f.isoformat(), "p_to": t.isoformat(),
                                 "p_level": level, "p_q": q or None,
                                 "p_fam": None if sofas else (fam or None),
                                 "p_model": model or None,
                                 "p_sort": sort, "p_limit": lim, "p_sofas": sofas})
    return JSONResponse({"mode": "products", "agg": agg or {}})


@app.get("/api/hours")
def api_hours(request: Request, d_from: str = "", d_to: str = "", branch: str = ""):
    """שעות חזקות וחלשות לפי סניף.

    המדד הוא כניסות לסניף ולא מכירות, ולא במקרה: פריוריטי אינה רושמת שעה על
    הזמנה. נסרקו כל 162 שדות ההזמנה על הזמנות מ-2017, 2020, 2023, 2025 ו-2026 —
    אין ולו שדה אחד עם שעת יום. שתי הישויות שיכולות להחזיק אותה,
    ORDERS_CHANGE_LOG ו-ORDSTATUSLOG, עונות "לא ניתן להפעיל API למסך זה".
    """
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    if len(branch) > 20:
        return JSONResponse({"error": "bad branch"}, status_code=400)
    agg = sb_rpc("bi_hours", {"p_from": f.isoformat(), "p_to": t.isoformat(),
                              "p_branch": branch or None})
    return JSONResponse({"mode": "hours", "agg": agg or {}})


@app.get("/api/segdrill")
def api_segdrill(request: Request, d_from: str = "", d_to: str = "",
                 seg: str = "", key: str = ""):
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    if seg not in ("city", "sector", "source") or not (0 < len(key) <= 120):
        return JSONResponse({"error": "bad seg"}, status_code=400)
    agg = sb_rpc("bi_seg_drill", {"p_from": f.isoformat(), "p_to": t.isoformat(),
                                  "p_seg": seg, "p_key": key})
    return JSONResponse({"mode": "segdrill", "seg": seg, "key": key, "agg": agg or {}})


@app.get("/api/dim")
def api_dim(request: Request, d_from: str = "", d_to: str = "", dim: str = "fam",
            rank: str = "s", lim: int = 80):
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    if dim not in _DIMS or rank not in ("s", "q") or not (1 <= lim <= 500):
        return JSONResponse({"error": "bad dim"}, status_code=400)
    if dim == "region":
        # אזורים (דורון, 4.11.2026: "כמה הזמנות לצפון מצומת גולני וצפונה"): אין מימד כזה
        # במסד — מושכים את כל הערים ומחברים אותן לאזורים ב-regions.py.
        agg = sb_rpc("bi_range_dim", {"p_from": f.isoformat(), "p_to": t.isoformat(),
                                      "p_dim": "city", "p_rank": rank, "p_limit": 500})
        return JSONResponse({"mode": "dim", "dim": dim, "rank": rank,
                             "agg": regions.group_cities(agg or {}, rank)})
    agg = sb_rpc("bi_range_dim", {"p_from": f.isoformat(), "p_to": t.isoformat(),
                                  "p_dim": dim, "p_rank": rank, "p_limit": lim})
    return JSONResponse({"mode": "dim", "dim": dim, "rank": rank, "agg": agg or {}})


@app.get("/api/flags")
def api_flags(request: Request, d_from: str = "", d_to: str = "", pct: float = 5.0):
    """Rows that need a human eye: out-of-proportion discounts, and money paid above the order."""
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    if not _is_admin(request):
        return JSONResponse({"dev": True})   # management review — owner only
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    return JSONResponse(sb_rpc("bi_flags", {"p_from": f.isoformat(), "p_to": t.isoformat(),
                                            "p_disc_pct": pct}) or {})


# ---------- טפסי אישור לגורם חיצוני (רום, מנהל הסחר) ----------
# דורון, 9.9.2026: "שימלא וזה יעודכן אצלך מבלי שיצטרך להעתיק ולשלוח לי סיכום".
# ארטיפקט של קלוד עם שמירה בענן פתוח רק למי שיש לו חשבון קלוד, ודף ארטיפקט
# אינו רשאי לפנות לשום שרת. לכן הטופס יושב כאן: כתובת ציבורית בלי סיסמה, והתשובות
# נכתבות ל-bi_attr_form_answers עם מפתח השירות. אין בטופס נתונים אישיים ואין
# מספרי מכירות מעבר לסכומי קטגוריה — לכן ציבורי. הקריאה חזרה ציבורית גם היא, כדי
# שמי שהתחיל בטלפון יוכל להמשיך במחשב.
ATTR_FORMS = {"sofa-attrs": "attr_form.html",
              "sofa-colors": "attr_form_colors.html"}   # משפחת צבע ל-177 צירופי בד וקוד (מדגם 300)
_form_hits = {}   # ip -> [timestamps]; מגן פשוט מפני הצפה


def _form_flood(ip: str) -> bool:
    now = time.time()
    lst = [t for t in _form_hits.get(ip, []) if now - t < 60]
    lst.append(now)
    _form_hits[ip] = lst
    return len(lst) > 120


@app.get("/form/{form}")
def attr_form_page(form: str):
    fn = ATTR_FORMS.get(form)
    if not fn:
        return HTMLResponse("<div dir='rtl' style='font-family:sans-serif;padding:40px'>הטופס לא נמצא.</div>",
                            status_code=404)
    with open(os.path.join(HERE, fn), encoding="utf-8") as f:
        return HTMLResponse(f.read(), headers={"Cache-Control": "no-cache, must-revalidate"})


@app.get("/api/form/{form}")
def attr_form_read(request: Request, form: str):
    if form not in ATTR_FORMS:
        return JSONResponse({"error": "no such form"}, status_code=404)
    if _form_flood(_client_ip(request)):
        return JSONResponse({"error": "slow down"}, status_code=429)
    rows = sb_select(f"bi_attr_form_answers?select=qid,ok,note,who,at&form=eq.{urllib.parse.quote(form)}"
                     "&order=at.asc&limit=2000") or []
    return JSONResponse({"form": form, "answers": rows})


@app.post("/api/form/{form}")
async def attr_form_write(request: Request, form: str):
    """שורה אחת לכל שאלה. ok=null עם clear=true מוחק את התשובה (ניקוי)."""
    if form not in ATTR_FORMS:
        return JSONResponse({"error": "no such form"}, status_code=404)
    ip = _client_ip(request)
    if _form_flood(ip):
        return JSONResponse({"error": "slow down"}, status_code=429)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad json"}, status_code=400)
    qid = str(body.get("qid") or "").strip()
    if not qid or len(qid) > 200:
        return JSONResponse({"error": "bad qid"}, status_code=400)
    if body.get("clear"):
        _http(f"{SB_URL}/rest/v1/bi_attr_form_answers?form=eq.{urllib.parse.quote(form)}"
              f"&qid=eq.{urllib.parse.quote(qid)}",
              {"apikey": SB_KEY, "Authorization": "Bearer " + SB_KEY, "Prefer": "return=minimal"},
              method="DELETE", timeout=60)
        return JSONResponse({"ok": True, "cleared": True})
    ok = body.get("ok")
    if ok not in (True, False, None):
        return JSONResponse({"error": "bad ok"}, status_code=400)
    sb_upsert("bi_attr_form_answers?on_conflict=form,qid", [{
        "form": form, "qid": qid, "ok": ok,
        "note": str(body.get("note") or "")[:2000],
        "who": str(body.get("who") or "")[:80],
        "at": dt.datetime.now(IL).isoformat(), "ip": ip[:64],
        "updated_at": dt.datetime.now(IL).isoformat()}])
    return JSONResponse({"ok": True})


@app.post("/api/flag")
async def api_flag(request: Request):
    """Approve a flagged row (with the reason) or take the approval back."""
    if not _logged_in(request) or not _is_admin(request):
        return JSONResponse({"error": "admin_only"}, status_code=403)
    body = await request.json()
    kind = (body.get("kind") or "").strip()
    ord_ = (body.get("ord") or "").strip()
    if kind not in ("disc", "overpaid") or not ord_:
        return JSONResponse({"error": "bad request"}, status_code=400)
    if body.get("undo"):
        sb_rpc("bi_flag_unapprove", {"p_kind": kind, "p_ord": ord_})
        return JSONResponse({"ok": True, "approved": False})
    note = (body.get("note") or "").strip()
    if not note:
        return JSONResponse({"error": "need_note"}, status_code=400)   # the reason is the point
    sb_rpc("bi_flag_approve", {"p_kind": kind, "p_ord": ord_, "p_note": note, "p_by": "דורון"})
    return JSONResponse({"ok": True, "approved": True})


@app.get("/api/branchsrc")
def api_branchsrc(request: Request, d_from: str = "", d_to: str = ""):
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    agg = sb_rpc("bi_branch_sources", {"p_from": f.isoformat(), "p_to": t.isoformat()})
    return JSONResponse({"mode": "branchsrc", "agg": agg or []})


@app.get("/api/moneydown")
def api_moneydown(request: Request, d_from: str = "", d_to: str = "",
                  des: str = "", scope: str = "sales"):
    """כל שורה בהזמנה שסכומה שלילי — כסף שיורד. הקיבוץ הוא לפי תיאור הפריט בקטלוג,
    והצלילה מחזירה את השורות עצמן עם הסיבה שנרשמה (אם נרשמה)."""
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    if scope not in ("sales", "all"):
        scope = "sales"
    agg = sb_rpc("bi_money_down", {"p_from": f.isoformat(), "p_to": t.isoformat(),
                                   "p_des": des or None, "p_scope": scope})
    return JSONResponse({"mode": "moneydown", "agg": agg or {}})


@app.get("/api/cancels")
def api_cancels(request: Request, d_from: str = "", d_to: str = ""):
    """אחוז ביטולים — הזמנות שבוטלו מול הזמנות פעילות, לפי סניף ולפי נציג.
    כל חוקי הברזל בתוקף חוץ מסינון הסטטוס — הוא עצמו הנמדד."""
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    agg = sb_rpc("bi_cancel_rate", {"p_from": f.isoformat(), "p_to": t.isoformat()})
    return JSONResponse({"mode": "cancels", "agg": agg or {}})


# ---------- one number, over time (the drill-down chart) ----------
# Every screen opens the SAME panel, so the series has to come out of one place.
# bi_series carries the iron rules and derives the bucket from the length of the
# period; this endpoint only decides who may ask and what may be asked for.
# The allow-list is here and not in the RPC on purpose: an unknown measure has to
# come back 400, not a 500 out of a raise inside plpgsql.

_SERIES_MEASURES = {
    "sales", "profit", "orders", "customers",
    "svc_sales", "svc_orders", "svc_customers",
    "cash_mz", "cash_hv", "cash_sk", "cash_ot", "cash_tot", "cash_receipts",
    # Cash as a share of turnover. A trend line on absolute shekels is unreadable
    # — the denominator moves too — so collection can only be judged as a ratio.
    # Served by bi_cash_pct_series, not bi_series: see _SERIES_PCT below.
    "cash_mzpct", "cash_hvpct", "cash_skpct", "cash_totpct",
    "collect_net", "collect_gross", "collect_paid", "collect_disc",
    "collect_ratio", "collect_discpct",
    "dim_sales", "dim_profit", "dim_qty", "dim_orders", "dim_customers",
    "md_total", "md_orders", "md_lines", "md_noreason",
    "md_total_all", "md_orders_all", "md_lines_all", "md_noreason_all",
    "cx_written", "cx_orders", "cx_live", "cx_money", "cx_sales",
    "cx_customers", "cx_pct", "cx_mpct",
}
# What the no-profit role may not ask this endpoint for. Refused here, before the RPC
# runs: the response stripper downstream only knows key NAMES, and in this payload the
# numbers sit in "total"/"rows"/"rows_sum" like every other measure's.
#   profit / dim_profit — the profit itself.
#   md_*                — the money-down family. /api/moneydown is in _NP_BLOCK and
#                         _np_compensation strips the same figures out of a second
#                         endpoint; without them here /api/series is a third door to
#                         the identical numbers, including the per-description drill.
_SERIES_NP_BLOCK = {"profit", "dim_profit",
                    "md_total", "md_orders", "md_lines", "md_noreason",
                    "md_total_all", "md_orders_all", "md_lines_all", "md_noreason_all"}
_SERIES_DIMS = {"agent", "branch", "branchp", "fam", "grp", "part",
                "city", "sector", "source", "des"}
# The only measures whose numerator and denominator come from two different tables
# bucketed on two different dates — receipts on iv_date, turnover on ord_date — so
# they live in their own RPC that returns the identical JSON shape.
_SERIES_PCT = {"cash_mzpct", "cash_hvpct", "cash_skpct", "cash_totpct"}


@app.get("/api/series")
def api_series(request: Request, d_from: str = "", d_to: str = "",
               measure: str = "", dim: str = "", key: str = "",
               bucket: str = ""):
    """סדרה בזמן של מדד אחד — הבסיס של הצלילה מכל מספר.
    הדלי (יום / שבוע / חודש) נגזר מאורך התקופה בתוך ה-RPC,
    ושם גם חלים כל חוקי הברזל. כאן רק העברה."""
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    m = (measure or "").strip()
    if m not in _SERIES_MEASURES:
        return JSONResponse({"error": "bad measure"}, status_code=400)
    if m in _SERIES_NP_BLOCK and _is_noprofit(request):
        return JSONResponse({"dev": True})
    d = (dim or "").strip() or None
    if d is not None and d not in _SERIES_DIMS:
        return JSONResponse({"error": "bad dim"}, status_code=400)
    # The ratio measures split by branch and by nothing else. Caught here, like the
    # measure allow-list above and for the same reason: the RPC would raise inside
    # plpgsql, PostgREST would answer 400, sb_rpc would turn that into an exception
    # and the caller would get a 500 for what is really a bad request.
    if m in _SERIES_PCT and d is not None and d != "branch":
        return JSONResponse({"error": "bad dim"}, status_code=400)
    if len(key or "") > 120:
        return JSONResponse({"error": "bad key"}, status_code=400)
    b = (bucket or "").strip().lower() or None
    if b is not None and b not in ("d", "w", "m"):
        return JSONResponse({"error": "bad bucket"}, status_code=400)
    fn = "bi_cash_pct_series" if m in _SERIES_PCT else "bi_series"
    agg = sb_rpc(fn, {"p_from": f.isoformat(), "p_to": t.isoformat(),
                      "p_measure": m, "p_dim": d,
                      "p_key": (key if d else None), "p_bucket": b})
    return JSONResponse({"mode": "series", "agg": agg or {}})


# סניף האתר בפריוריטי. קבוע ולא פרמטר: המסך הזה הוא על האתר, ופרמטר פתוח
# כאן היה הופך אותו לצלילה כללית שכבר קיימת במגירה.
SITE_BRANCH = "103"

# תקרות לייצוא. הן לא הגנה מפני זדון אלא מפני מסך אחד גדול מדי שינסה
# להיבנות בזיכרון של השרת בזמן שכולם עובדים עליו.
MAX_XLSX_SHEETS, MAX_XLSX_ROWS, MAX_XLSX_COLS = 24, 20000, 60


@app.get("/api/sitesales")
def api_sitesales(request: Request, d_from: str = "", d_to: str = "",
                  bucket: str = ""):
    """מכירות האתר, ולצידן כלל המכירות — כדי שהמסך יראה נתח ולא רק שקלים.

    שתי קריאות לאותה פונקציה בדיוק, אחת מסוננת לסניף האתר ואחת בלי סינון.
    אותה מדידה בשני הצדדים, ולכן חוקי הברזל והמע"מ מתקזזים ביחס עצמו.

    שתיהן באותו דלי מפורש. בלי זה די בכך שהשרת יגזור דלי אחר לסדרה אחת
    כדי שכל היחסים יזוזו, ואף אחד לא היה רואה את זה במסך.
    """
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    b = (bucket or "").strip().lower() or None
    if b is not None and b not in ("d", "w", "m"):
        return JSONResponse({"error": "bad bucket"}, status_code=400)
    base = {"p_from": f.isoformat(), "p_to": t.isoformat(),
            "p_measure": "sales", "p_bucket": b}
    site = sb_rpc("bi_series", dict(base, p_dim="branch", p_key=SITE_BRANCH))
    whole = sb_rpc("bi_series", dict(base, p_dim=None, p_key=None))
    return JSONResponse({"mode": "sitesales",
                         "agg": {"site": site or {}, "all": whole or {}}})


@app.post("/api/xlsx")
async def api_xlsx(request: Request):
    """המסך שעל המסך, כקובץ אקסל אמיתי.

    דורון, 2.9.2026: "תעשה לי כפתור הדפסת נתונים לאקסל מכל מסך ב-OWL".

    הלקוח שולח את הטבלאות שהוא כבר צייר, ולא שם של מסך שהשרת ישאל מחדש.
    כך הקובץ הוא בדיוק מה שנראה על המסך — אותם סינונים, אותה תקופה, אותה
    צלילה — ומסך חדש מקבל ייצוא בלי שורת קוד בשרת. וגם: מה שהתפקיד של
    המשתמש אינו רואה במסך אינו יכול להגיע לקובץ, כי הוא מעולם לא הגיע
    לדפדפן שלו.

    המספרים נשלחים כמספרים עם סוג, לא כטקסט מעוצב. זו כל הנקודה — בקובץ
    אפשר לסכום ולמיין.
    """
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    raw = await request.body()
    if len(raw) > 12_000_000:
        return JSONResponse({"error": "too big"}, status_code=413)
    try:
        d = json.loads(raw.decode("utf-8"))
    except Exception:
        return JSONResponse({"error": "bad json"}, status_code=400)
    if not isinstance(d, dict):
        return JSONResponse({"error": "bad json"}, status_code=400)

    title = str(d.get("title") or "OWL")[:120]
    sub = str(d.get("sub") or "")[:200]
    stamp = dt.datetime.now(IL).strftime("%d.%m.%Y %H:%M")

    sheets = []
    for si, sh in enumerate((d.get("sheets") or [])[:MAX_XLSX_SHEETS]):
        if not isinstance(sh, dict):
            continue
        rows = [[(title, "t")], [(sub + (" · הופק " + stamp), "s")]]
        # הכרטיסים שמעל הטבלה. רק בגיליון הראשון: הם מתארים את המסך כולו
        # ולא טבלה מסוימת, וחזרה שלהם בכל גיליון קוראת כאילו הם נמדדו שוב.
        if si == 0:
            kp = [k for k in (d.get("kpis") or [])[:24]
                  if isinstance(k, list) and len(k) >= 2]
            if kp:
                rows.append([])
                for k in kp:
                    rows.append([(str(k[0])[:120], "h"), (str(k[1])[:120], "s")])
        rows.append([])
        head = [str(x)[:120] for x in (sh.get("head") or [])][:MAX_XLSX_COLS]
        if head:
            rows.append([(h, "h") for h in head])
        n = 0
        for r in (sh.get("rows") or []):
            if not isinstance(r, list):
                continue
            n += 1
            if n > MAX_XLSX_ROWS:
                rows.append([("נקטע ב-%d שורות" % MAX_XLSX_ROWS, "s")])
                break
            out = []
            for c in r[:MAX_XLSX_COLS]:
                if isinstance(c, dict):
                    out.append((c.get("v"), str(c.get("t") or "s")[:1]))
                else:
                    out.append((c, "s"))
            rows.append(out)
        w = [max(9.0, min(34.0, 1.15 * len(h) + 4)) for h in head] or None
        # השם מנוקה בתוך build — שם פסול שם פותח קובץ פגום, ולכן זו אחריותו.
        sheets.append((sh.get("name") or title, rows, w))

    blob = xlsx.build(sheets)
    name = re.sub(r'[\\/:*?"<>|]', " ", "OWL " + title + " " + stamp).strip()
    return Response(
        blob, media_type="application/vnd.openxmlformats-officedocument."
                         "spreadsheetml.sheet",
        headers={"Content-Disposition":
                 "attachment; filename=owl.xlsx; filename*=UTF-8''"
                 + urllib.parse.quote(name + ".xlsx"),
                 "Cache-Control": "no-store"})


# ---------- דוחות (דורון, 4.11.2026) ----------
# "אני רוצה ממשק דוחות בינשוף. דו"ח ראשון — תוציא לי את כל קבלות חודש אוקטובר באקסל
# עם כל הנתונים שמופיעים בקבלה מאורגנים בטורים."
#
# דוח = פונקציה שמקבלת תקופה ומחזירה גיליונות ל-xlsx.build. הרשימה _REPORTS היא כל
# הממשק: המסך /reports מצייר אותה, ו-/api/report/<id>.xlsx מריץ אותה. דוח חדש =
# פונקציה אחת ושורה אחת ברשימה, בלי לגעת במסך.
#
# לבעלים ולרום (_can_reports; דורון 4.11 ערב: "תפתח את זה גם לרום"). דוח קבלות מכיל שמות
# לקוחות. קרן נחסמת ב-_kr_gate, היועצים ב-_yz_gate, עידו ב-_np_gate, ודב כאן.
#
# הקבלות נמשכות ישר מפריוריטי בזמן ההורדה, ולא מ-bi_receipt_pays: הטבלה אצלנו שומרת
# רק את מה שמסך המזומן צריך (סכום, אמצעי, תאריך), ודורון ביקש את כל השדות. כמו
# בחיפוש ההזמנות — שום דבר מהמשיכה לא נשמר במסד.

# כותרות בעברית לשדות פריוריטי שאנחנו מכירים. שדה שלא כאן יוצא עם השם המקורי שלו
# (למשל SPEC7) ולא נעלם: "כל הנתונים" פירושו גם מה שלא ידענו לתרגם.
_RP_LABELS = {
    "IVNUM": "מספר קבלה", "IVDATE": "תאריך", "STATDES": "סטטוס", "BRANCHNAME": "סניף",
    "BRANCHDES": "שם סניף", "AGENTNAME": "סוכן", "AGENTCODE": "קוד סוכן", "CUSTNAME": "מס' לקוח",
    "CDES": "שם לקוח", "CUSTDES": "שם לקוח", "ORDNAME": "הזמנה", "TOTPRICE": "סה\"כ",
    "QPRICE": "סכום", "CASHPAYMENT": "מזומן", "CODE": "מטבע", "DETAILS": "פרטים",
    "BOOKNUM": "אסמכתא", "DOCNO": "מס' מסמך", "FNCNUM": "מס' תנועה", "FNCPATNAME": "תבנית חשבונאית",
    "FNCPATDES": "תיאור תבנית", "IVTYPE": "סוג מסמך", "TYPEDES": "סוג", "DEBIT": "חובה/זכות",
    "PAYDATE": "תאריך פירעון", "PAYMENTNAME": "אמצעי תשלום", "PAYMENTCODE": "קוד אמצעי תשלום",
    "PAYMENTDES": "תיאור אמצעי תשלום", "BANKNAME": "בנק", "BANKDES": "שם בנק", "BRANCH": "סניף בנק",
    "PAYACCOUNT": "חשבון", "CHECKNUM": "מס' שיק", "CCUID": "מס' כרטיס", "CARDNUM": "מס' כרטיס",
    "VALIDMONTH": "תוקף", "PAYMENTS": "מס' תשלומים", "CONFNUM": "מס' אישור", "FIRSTPAY": "תשלום ראשון",
    "FINAL": "סופי", "PRINTED": "הודפס", "CREATEDDATE": "נוצר", "UDATE": "עודכן", "USERLOGIN": "משתמש",
    "OWNERLOGIN": "בעלים", "PHONE": "טלפון", "ADDRESS": "כתובת", "STATE": "עיר", "ZIP": "מיקוד",
    "VATNUM": "מס' עוסק", "WTAXNUM": "ת.ז./ח.פ.", "EMAIL": "מייל", "FNCIREF1": "חשבונית",
    "FNCIREF2": "אסמכתא 2", "CREDIT": "זכות", "FNCDATE": "תאריך תנועה", "CURDATE": "תאריך",
    "EXCHANGE": "שער", "ROTL_RECEIPTDES": "הערות", "PAYDES": "אופן תשלום", "CUSTVATNUM": "מס' עוסק לקוח",
}
# הסדר במסך: קודם מי ומתי, אחר כך הכסף. השדות האלה פותחים את הגיליון; השאר אחריהם,
# לפי הסדר שבו פריוריטי מחזיר אותם.
_RP_FIRST = ["IVNUM", "IVDATE", "STATDES", "BRANCHNAME", "AGENTNAME", "CUSTNAME", "CDES",
             "ORDNAME", "TOTPRICE", "CASHPAYMENT", "DETAILS", "BOOKNUM"]
_RP_MONEY = re.compile(r"PRICE|PAYMENT$|SUM|TOTAL|DEBIT|CREDIT|AMOUNT|BALANCE|VAT$", re.I)
_RP_SKIP = re.compile(r"_SUBFORM$|^IV$|^@|^KEY$|^TYPE$|^_")   # מצביעים פנימיים ושדות עזר שלנו — לא "נתון בקבלה"
_RP_KINDS = {"cash": "מזומן", "check": "שיקים", "card": "אשראי", "transfer": "העברה",
             "bit": "ביט", "other": "אחר"}
# סוג התא לפי השדה והערך. תאריך (מחרוזת ISO) -> תאריך אמיתי; מספר בשדה של כסף -> ₪
# עם אגורות; מספר אחר -> מספר; כל השאר טקסט.
_RP_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}")


def _rp_cell(key, v):
    if isinstance(v, bool):
        return ("כן" if v else "לא", "s")
    if isinstance(v, (int, float)):
        return (v, "c" if _RP_MONEY.search(key) else "n")
    if isinstance(v, str) and _RP_ISO.match(v):
        return (v[:10], "d")
    if isinstance(v, (dict, list)):
        return (json.dumps(v, ensure_ascii=False)[:200], "s")
    return (v, "s")


def _rp_empty(v):
    return v is None or v == "" or v == 0 or v is False


def _rp_table(recs, first, fixed=()):
    """טבלה מרשימת רשומות של פריוריטי: עמודה לכל שדה שיש בו ערך לפחות ברשומה אחת.
    first: שדות שפותחים את הגיליון, בסדר הזה. fixed: (כותרת, סוג, פונקציה) — עמודות
    מחושבות שבאות אחרי first ולפני השאר. מחזיר (כותרות, שורות, רוחבים)."""
    seen, nonempty = [], set()
    for r in recs:
        for k, v in r.items():
            if _RP_SKIP.search(k):
                continue
            if k not in nonempty and not _rp_empty(v):
                nonempty.add(k)
            if k not in seen:
                seen.append(k)
    head_keys = [k for k in first if k in nonempty] + [k for k in seen if k in nonempty and k not in first]
    keys_a = [k for k in head_keys if k in first]
    keys_b = [k for k in head_keys if k not in first]
    head = ([_RP_LABELS.get(k, k) for k in keys_a] + [f[0] for f in fixed]
            + [_RP_LABELS.get(k, k) for k in keys_b])
    rows = []
    for r in recs:
        row = [_rp_cell(k, r.get(k)) for k in keys_a]
        row += [(fn(r), kind) for _t, kind, fn in fixed]
        row += [_rp_cell(k, r.get(k)) for k in keys_b]
        rows.append(row)
    widths = [max(10.0, min(40.0, 1.15 * len(str(h)) + 6)) for h in head]
    return head, rows, widths


def _rp_sheet(name, title, sub, head, rows, widths):
    out = [[(title, "t")], [(sub, "s")], [], [(h, "h") for h in head]] + rows
    if not rows:
        out.append([("אין שורות בתקופה הזאת", "s")])
    return (name, out, widths)


def _rp_pull_receipts(d_from: dt.date, d_to: dt.date):
    """כל הקבלות (TINVOICES) בתקופה, עם כל השדות וכל תת-הטבלאות. $select אסור יחד עם
    $expand בקבלות (פריוריטי מחזיר שורות ריקות), ולכן מושכים כותרת מלאה — וזה בדיוק
    מה שהדוח רוצה. TFNCITEMS_SUBFORM (החשבוניות שהקבלה סוגרת) לא קיים בכל התקנה,
    ולכן מנסים איתו, ואם פריוריטי מחזיר 400 — בלעדיו. מחזיר (רשומות, רשימת תת-טבלאות)."""
    auth = "Basic " + base64.b64encode(f"{PRI_USER}:{PRI_PASS}".encode("utf-8")).decode("ascii")
    lo = (d_from - dt.timedelta(days=1)).isoformat() + "T00:00:00%2B02:00"
    hi = (d_to + dt.timedelta(days=2)).isoformat() + "T00:00:00%2B02:00"
    base = f"{PRI_BASE}/TINVOICES?$filter=IVDATE%20ge%20{lo}%20and%20IVDATE%20lt%20{hi}&$expand="
    subs_try = (["TPAYMENT_SUBFORM", "TPAYMENT2_SUBFORM", "TFNCITEMS_SUBFORM"],
                ["TPAYMENT_SUBFORM", "TPAYMENT2_SUBFORM"])
    recs, subs = None, subs_try[-1]
    for i, sl in enumerate(subs_try):
        try:
            recs, subs = list(_pri_pages(base + ",".join(sl), auth, guard_max=200)), sl
            break
        except urllib.error.HTTPError as e:
            if e.code != 400 or i == len(subs_try) - 1:
                raise
    lo_s, hi_s = d_from.isoformat(), d_to.isoformat()
    recs = [r for r in recs if lo_s <= (r.get("IVDATE") or "")[:10] <= hi_s]
    recs.sort(key=lambda r: ((r.get("IVDATE") or ""), str(r.get("IVNUM") or "")))
    return recs, subs


def _rp_receipts(d_from: dt.date, d_to: dt.date):
    """דוח קבלות: גיליון לקבלות (שורה לקבלה, כל השדות + סיכום לפי אמצעי תשלום), גיליון
    לשיקים, גיליון לאשראי ושאר האמצעים, וגיליון לחשבוניות שנסגרו אם פריוריטי מחזיר אותן."""
    if not (PRI_BASE and PRI_USER):
        raise RuntimeError("אין חיבור לפריוריטי (PRI_BASE/PRI_USER לא מוגדרים).")
    recs, subs = _rp_pull_receipts(d_from, d_to)
    per = "%s–%s" % (d_from.strftime("%d.%m.%Y"), d_to.strftime("%d.%m.%Y"))
    stamp = dt.datetime.now(IL).strftime("%d.%m.%Y %H:%M")
    sub = "%s · %d קבלות · הופק %s ישר מפריוריטי" % (per, len(recs), stamp)

    # סיכום אמצעי התשלום של כל קבלה, באותם מונחים של מסך המזומן (_pay_kind).
    def _sums(r):
        out = {k: 0.0 for k in _RP_KINDS}
        out["cash"] = float(r.get("CASHPAYMENT") or 0)
        for ln in (r.get("TPAYMENT_SUBFORM") or []):
            out["check"] += float(ln.get("QPRICE") or 0)
        for ln in (r.get("TPAYMENT2_SUBFORM") or []):
            out[_pay_kind(ln.get("PAYMENTNAME") or "")] += float(ln.get("QPRICE") or 0)
        out["n"] = (1 if out["cash"] else 0) + len(r.get("TPAYMENT_SUBFORM") or []) \
            + len(r.get("TPAYMENT2_SUBFORM") or [])
        out["tot"] = sum(out[k] for k in _RP_KINDS)
        return out
    for r in recs:
        r["_s"] = _sums(r)
    fixed = [("סה\"כ אמצעי תשלום", "c", lambda r: round(r["_s"]["tot"], 2)),
             ("מס' אמצעי תשלום", "n", lambda r: r["_s"]["n"])]
    fixed += [(lbl, "c", (lambda k: lambda r: round(r["_s"][k], 2))(k))
              for k, lbl in _RP_KINDS.items() if k != "cash"]
    head, rows, widths = _rp_table(recs, _RP_FIRST, fixed)
    sheets = [_rp_sheet("קבלות", "דוח קבלות", sub, head, rows, widths)]

    # תת-טבלאות: שורה לכל רכיב, ולפניה מי הקבלה. שם הגיליון לפי מה שיש בה.
    sub_names = {"TPAYMENT_SUBFORM": "שיקים", "TPAYMENT2_SUBFORM": "אשראי ואמצעים אחרים",
                 "TFNCITEMS_SUBFORM": "חשבוניות שנסגרו"}
    ids = ["IVNUM", "IVDATE", "CDES", "CUSTNAME"]
    for sf in subs:
        lines = []
        for r in recs:
            v = r.get(sf)
            if isinstance(v, dict):
                v = [v]
            for ln in v or []:
                row = {k: r.get(k) for k in ids}
                row.update({k: x for k, x in ln.items() if k not in ids})
                lines.append(row)
        h2, rows2, w2 = _rp_table(lines, ids + ["PAYDATE", "QPRICE", "PAYMENTNAME"])
        sheets.append(_rp_sheet(sub_names.get(sf, sf), sub_names.get(sf, sf) + " — פירוט",
                                "%s · %d שורות" % (per, len(lines)), h2, rows2, w2))
    return sheets


# הרשימה שהמסך מצייר. id = חלק מהכתובת; name ו-desc = מה שדורון רואה.
_REPORTS = [
    {"id": "receipts", "name": "קבלות",
     "desc": "כל הקבלות של התקופה, שורה לקבלה, עם כל השדות שמופיעים בקבלה בפריוריטי. "
             "גיליונות נוספים: שיקים, אשראי ואמצעים אחרים, וחשבוניות שנסגרו.",
     "build": _rp_receipts},
]
_REPORT_BY_ID = {r["id"]: r for r in _REPORTS}
_RP_MAX_DAYS = 366


def _rp_default_period(today: dt.date):
    """החודש שעבר: ב-4.11 זה אוקטובר. דוח על חודש שלם הוא הבקשה הראשונה."""
    first_this = today.replace(day=1)
    last_prev = first_this - dt.timedelta(days=1)
    return last_prev.replace(day=1), last_prev


@app.get("/api/report/{rid}.xlsx")
def api_report(request: Request, rid: str, f: str = "", t: str = ""):
    if not _can_reports(request):
        return JSONResponse({"error": "auth"}, status_code=403)
    rp = _REPORT_BY_ID.get(rid)
    if not rp:
        return JSONResponse({"error": "אין דוח כזה."}, status_code=404)
    today = dt.datetime.now(IL).date()
    d_from, d_to = _parse_date(f), _parse_date(t)
    if not d_from or not d_to:
        d_from, d_to = _rp_default_period(today)
    if d_from > d_to:
        d_from, d_to = d_to, d_from
    if (d_to - d_from).days > _RP_MAX_DAYS:
        return JSONResponse({"error": "תקופה ארוכה מדי — עד שנה בדוח אחד."}, status_code=400)
    t0 = time.time()
    try:
        sheets = rp["build"](d_from, d_to)
    except urllib.error.HTTPError as e:
        print("report failed:", rid, e.code, flush=True)
        return JSONResponse({"error": "פריוריטי החזיר שגיאה %d. נסה שוב בעוד דקה." % e.code},
                            status_code=502)
    except Exception as e:
        print("report failed:", rid, repr(e)[:300], flush=True)
        return JSONResponse({"error": "הדוח נכשל: " + type(e).__name__}, status_code=502)
    blob = xlsx.build(sheets)
    print("report %s %s..%s %d bytes %dms" % (rid, d_from, d_to, len(blob),
                                             int((time.time() - t0) * 1000)), flush=True)
    if (d_from.day == 1 and d_from.year == d_to.year and d_from.month == d_to.month
            and (d_to + dt.timedelta(days=1)).day == 1):
        per = d_from.strftime("%m.%Y")
    else:
        per = d_from.strftime("%d.%m.%Y") + "-" + d_to.strftime("%d.%m.%Y")
    name = re.sub(r'[\\/:*?"<>|]', " ", "דוח %s %s" % (rp["name"], per)).strip() + ".xlsx"
    return Response(
        blob, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=report.xlsx; filename*=UTF-8''"
                 + urllib.parse.quote(name),
                 "Cache-Control": "no-store"})


@app.get("/reports")
def reports_page(request: Request):
    """ממשק הדוחות — לבעלים ולרום."""
    if not _logged_in(request):
        return RedirectResponse("/login", status_code=303)
    if not _can_reports(request):
        return RedirectResponse("/", status_code=303)
    try:
        with open(os.path.join(HERE, "reports.html"), encoding="utf-8") as f:
            html = f.read()
    except Exception:
        return HTMLResponse("<div dir='rtl' style='font-family:sans-serif;padding:40px'>המסך לא נמצא.</div>",
                            status_code=404)
    d_from, d_to = _rp_default_period(dt.datetime.now(IL).date())
    cfg = {"reports": [{"id": r["id"], "name": r["name"], "desc": r["desc"]} for r in _REPORTS],
           "f": d_from.isoformat(), "t": d_to.isoformat()}
    html = html.replace("</head>", "<script>window.OWL_REPORTS=%s;</script>\n</head>"
                        % json.dumps(cfg, ensure_ascii=False), 1)
    html = html.replace("</head>", _owl_menu(request) + chr(10) + "</head>", 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache, must-revalidate"})


@app.get("/api/cancelorders")
def api_cancelorders(request: Request, d_from: str = "", d_to: str = "",
                     by: str = "", key: str = ""):
    """ההזמנות שבוטלו בתקופה — הכול, או רק של סניף אחד / נציג אחד.
    by=branch/agent + key. key ריק הוא ערך אמיתי (דלי "ללא שיוך סניף"), ולכן מה שקובע
    אם מסננים הוא by ולא השאלה אם key ריק — אחרת לחיצה על אותו דלי הייתה מחזירה הכול."""
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    agg = sb_rpc("bi_cancel_orders", {
        "p_from": f.isoformat(), "p_to": t.isoformat(),
        "p_branch": key if by == "branch" else None,
        "p_agent": key if by == "agent" else None})
    return JSONResponse({"mode": "cancelorders", "agg": agg or {}})


@app.get("/api/cancelcase")
def api_cancelcase(request: Request, ord: str = ""):
    """תיק הזמנה מבוטלת אחת — כותרת, שורות ההזמנה, ורשומות יומן הפעילות שלה."""
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    o = (ord or "").strip()
    if not o:
        return JSONResponse({"error": "bad request"}, status_code=400)
    agg = sb_rpc("bi_cancel_case", {"p_ord": o})
    return JSONResponse({"mode": "cancelcase", "agg": agg or {}})


@app.get("/api/compensation")
def api_compensation(request: Request, d_from: str = "", d_to: str = "",
                     reason: str = ""):
    """פיצויים ללקוחות — הכסף השלילי שרשום על מסמכים שיש עליהם דיווח תקלה,
    מול שווי אותם מסמכים. reason פותח את ההזמנות של סיבת תקלה אחת."""
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    agg = sb_rpc("bi_compensation", {"p_from": f.isoformat(), "p_to": t.isoformat(),
                                     "p_reason": reason or None})
    return JSONResponse({"mode": "compensation", "agg": agg or {}})


# ---------- לקוחות: אספקות ושביעות רצון (20.9.2026) ----------
# מסך נפרד (/customers) על אותו סגנון של /conversion. כל הנתונים כאן הם
# אספקות מול הבטחה — לא מכירות — ולכן אין בהם רווח, אבל התפריט המשותף עובר
# את אותו ניקוי. SQL: cloud/sql/bi_delivery_panels.sql
@app.get("/customers")
def customers_page(request: Request):
    if not _logged_in(request):
        return RedirectResponse("/login", status_code=303)
    try:
        with open(os.path.join(HERE, "customers.html"), encoding="utf-8") as f:
            html = f.read()
    except Exception:
        return HTMLResponse("<div dir='rtl' style='font-family:sans-serif;padding:40px'>"
                            "המסך לא נמצא.</div>", status_code=404)
    if not _is_admin(request):
        html = _OWNER_BLOCK.sub("", html)
    if _is_noprofit(request):
        html = _NOPROFIT_BLOCK.sub("", html)
    role = '<script>window.OWL_ROLE={"noprofit":%s,"owner":%s,"ops":%s};</script>' % (
        "true" if _is_noprofit(request) else "false",
        "true" if _is_admin(request) else "false",
        "true" if _can_ops(request) else "false")
    html = html.replace("</head>", role + _owl_menu(request) + _owner_keren(request) + _ops_switch(request) + chr(10) + "</head>", 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache, must-revalidate"})


@app.get("/api/cust/dlv")
def api_cust_dlv(request: Request, d_from: str = "", d_to: str = "", branch: str = "",
                 dim: str = "branch"):
    """אריחים + מגמה חודשית + פילוח + סיבות, בקריאה אחת. התקופה = תאריך האספקה."""
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    if dim not in ("branch", "otype", "supply", "supplier", "distr"):
        dim = "branch"
    args = {"p_from": f.isoformat(), "p_to": t.isoformat(), "p_branch": branch or ""}
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=4) as ex:
        fk = ex.submit(sb_rpc, "bi_dlv_kpi", args)
        fs = ex.submit(sb_rpc, "bi_dlv_series", args)
        fp = ex.submit(sb_rpc, "bi_dlv_split", dict(args, p_dim=dim))
        fc = ex.submit(sb_rpc, "bi_dlv_causes", args)
        out = {"kpi": fk.result() or {}, "series": fs.result() or [],
               "split": fp.result() or [], "causes": fc.result() or []}
    return JSONResponse(out)


@app.get("/api/cust/late")
def api_cust_late(request: Request, d_from: str = "", d_to: str = "", branch: str = "",
                  limit: int = 200):
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    rows = sb_rpc("bi_dlv_late_list", {"p_from": f.isoformat(), "p_to": t.isoformat(),
                                       "p_branch": branch or "", "p_limit": max(1, min(500, limit))})
    return JSONResponse({"rows": rows or []})


@app.get("/api/cust/sat")
def api_cust_sat(request: Request, d_from: str = "", d_to: str = "", branch: str = ""):
    """שביעות רצון: מונים (מרוצים/לא מרוצים/שקט) + פיד תודות + רשימת לא מרוצים."""
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    args = {"p_from": f.isoformat(), "p_to": t.isoformat(), "p_branch": branch or ""}
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=3) as ex:
        fk = ex.submit(sb_rpc, "bi_sat_kpi", args)
        ft = ex.submit(sb_rpc, "bi_sat_feed", dict(args, p_kind="thanks", p_limit=100))
        fc = ex.submit(sb_rpc, "bi_sat_feed", dict(args, p_kind="complaint", p_limit=200))
        out = {"kpi": fk.result() or {}, "thanks": ft.result() or [], "complaints": fc.result() or []}
    return JSONResponse(out)


@app.get("/api/cust/prod")
def api_cust_prod(request: Request, d_from: str = "", d_to: str = "", level: str = "family",
                  min_units: int = 30):
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    rows = sb_rpc("bi_prod_quality", {"p_from": f.isoformat(), "p_to": t.isoformat(),
                                      "p_level": "model" if level == "model" else "family",
                                      "p_min_units": max(1, min(500, min_units))})
    return JSONResponse({"rows": rows or []})


@app.get("/api/cust/proddrill")
def api_cust_proddrill(request: Request, d_from: str = "", d_to: str = "", level: str = "family",
                       k: str = ""):
    """פירוט התלונות על דגם / משפחה אחת (דורון, 22.11.2026: "דריל דאון לבעיה עצמה כי אז אפשר
    להבין דפוס ולמנוע"). אותה אוכלוסייה כמו /api/cust/prod — הסכום כאן שווה למספר בטבלה.
    SQL: cloud/sql/bi_prod_quality_drill.sql"""
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    kk = (k or "").strip()[:80]
    if not f or not t or not kk:
        return JSONResponse({"error": "bad params"}, status_code=400)
    if f > t:
        f, t = t, f
    j = sb_rpc("bi_prod_quality_drill", {"p_from": f.isoformat(), "p_to": t.isoformat(),
                                         "p_level": "model" if level == "model" else "family",
                                         "p_k": kk})
    return JSONResponse(j or {})


@app.get("/api/cust/card")
def api_cust_card(request: Request, cust: str = ""):
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    c = (cust or "").strip()[:20]
    if not c:
        return JSONResponse({"error": "bad cust"}, status_code=400)
    return JSONResponse(sb_rpc("bi_cust_card", {"p_cust": c}) or {})


@app.post("/api/cust/classify")
async def api_cust_classify(request: Request, n: int = 60):
    """הרצה ידנית של המסווג (בעלים בלבד) — לבדיקת איכות ולזירוז ההיסטוריה."""
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    if not _is_admin(request):
        return JSONResponse({"error": "admin_only"}, status_code=403)
    if not ANTHROPIC_KEY:
        return JSONResponse({"error": "no_key"}, status_code=503)
    try:
        done = classify_feedback(limit=max(1, min(400, n)))
    except Exception as e:
        return JSONResponse({"error": repr(e)[:200]}, status_code=500)
    return JSONResponse({"classified": done})


@app.get("/api/cust/timeline")
def api_cust_timeline(request: Request, ord: str = ""):
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    o = (ord or "").strip()[:24]
    if not o:
        return JSONResponse({"error": "bad order"}, status_code=400)
    return JSONResponse(sb_rpc("bi_dlv_timeline", {"p_ord": o}) or {})


@app.get("/api/dow")
def api_dow(request: Request, d_from: str = "", d_to: str = ""):
    """מחזור ומספר הזמנות לפי יום בשבוע (0=ראשון)."""
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    agg = sb_rpc("bi_dow", {"p_from": f.isoformat(), "p_to": t.isoformat()})
    return JSONResponse({"mode": "dow", "agg": agg or {}})


@app.get("/api/custcount")
def api_custcount(request: Request, d_from: str = "", d_to: str = "", cut: str = "month"):
    """מספר לקוחות לתקופה (דורון, 1.11.2026): כמה לקוחות קנו, כמה חדשים וחוזרים,
    לפי חודש/שבוע/רבעון, ופילוח לפי סניף/עיר/מגזר. אין בו שום שדה רווח."""
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    if cut not in ("month", "week", "quarter"):
        cut = "month"
    agg = sb_rpc("bi_cust_count", {"p_from": f.isoformat(), "p_to": t.isoformat(), "p_cut": cut})
    return JSONResponse({"mode": "custs", "agg": agg or {}})


@app.get("/api/agentreport")
def api_agentreport(request: Request, d_from: str = "", d_to: str = ""):
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    branches = sb_rpc("bi_agent_report", {"p_from": f.isoformat(), "p_to": t.isoformat()})
    baskets = sb_rpc("bi_agent_baskets", {"p_from": f.isoformat(), "p_to": t.isoformat()})
    return JSONResponse({"branches": branches or [], "baskets": baskets or []})


@app.get("/api/siteconv")
def api_siteconv(request: Request):
    """המרת האתר: הזמנות אתר חלקי סשנים, לפי חודש.

    הסשנים נקראים מלוח התנועה עצמו ולא מעותק שני, כדי שלא יהיו שני
    מספרים לאותו נתון. המכנה הוא רק ערוצים מסוג 'פלטפורמה' — 'מטא' היא
    צירוף של פייסבוק ואינסטגרם, וספירתה מכפילה את הסך.

    מגבלה שנאמרת בתשובה עצמה: הקובץ הוא ייצוא ידני מגוגל אנליטיקס, ולכן
    הוא נגמר איפה שהייצוא האחרון נגמר — לא היום.
    """
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    try:
        with open(os.path.join(HERE, "traffic_dashboard.html"), encoding="utf-8") as f:
            raw = f.read()
        m = re.search(r"^const DATA = (\{.*\});\s*$", raw, re.M)
        d = json.loads(m.group(1))
    except Exception:
        return JSONResponse({"months": [], "note": "לא ניתן לקרוא את נתוני התנועה"})

    names = [p["name"] for p in d["platforms"] if p.get("kind") == "פלטפורמה"]
    node = d["series"]["חודש"]["סהכ"]
    mons = d["periods"]["חודש"]
    # לכל ערוץ הסדרה שלו, כדי שכיבוי ערוץ יהיה חשבון על נתון שכבר בידיים
    # ולא בקשה חדשה לשרת בכל לחיצה.
    per = {}
    for n in names:
        arr = node.get(n) or []
        per[n] = [int((arr[i].get("s") or 0) if i < len(arr) else 0)
                  for i in range(len(mons))]
    sess = [sum(per[n][i] for n in names) for i in range(len(mons))]

    lo = mons[0]["period_start"]
    hi = mons[-1]["period_end"]
    rows = sb_rpc("bi_site_orders", {"p_from": lo, "p_to": hi}) or []
    by = {r["ym"]: r for r in rows}

    out = []
    for i, mo in enumerate(mons):
        ym = mo["period_start"][:7]
        r = by.get(ym) or {}
        o = int(r.get("orders") or 0)
        out.append({
            "ym": ym, "label": mo["period_label"], "sessions": sess[i],
            "orders": o, "sales": int(r.get("sales") or 0),
            "conv": round(o / sess[i] * 100, 4) if sess[i] else None,
            "partial": bool(mo.get("is_partial")), "note": mo.get("partial_note") or "",
        })
    return JSONResponse({
        "months": out,
        "measure": d["meta"].get("measure_short", "סשנים"),
        "source_to": hi,
        "channels": [{"name": n, "sessions": per[n]} for n in names],
        # קבוצות שאינן ערוץ בפני עצמו אלא צירוף של ערוצים קיימים. בלי זה
        # "מטא" הייתה נספרת גם היא וגם שני חלקיה, והתנועה הייתה מוכפלת.
        "groups": [{"name": p["name"], "of": ["פייסבוק", "אינסטגרם"]}
                   for p in d["platforms"] if p.get("kind") == "צירוף"],
        # ההזמנות אינן נושאות ערוץ: bi_site_orders סופרת את סניף 103 בלבד.
        # לכן כיבוי ערוץ מקטין את המכנה ולא את המונה, והמסך חייב לומר זאת.
        "orders_have_channel": False})




@app.get("/api/hygiene")
def api_hygiene(request: Request):
    """Zero-entry days that the weekly check could not explain.

    The screen shows a footfall-based conversion rate, so a day the counter
    missed is not a quiet gap - it is a denominator that never existed, silently
    dragging that day's rate toward zero. This is what lets the screen say so.

    Answers with what was checked and when, not only with findings, so an empty
    list reads as "checked, nothing open" rather than as silence.
    """
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    try:
        return JSONResponse(sb_rpc("bi_hygiene_open", {"p_days": 400}) or {})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)


@app.get("/api/conversion")
def api_conversion(request: Request, d_from: str = "", d_to: str = ""):
    """יחס המרה — כניסות בחלון הפתיחה מול לקוחות שקנו.

    הכרעות דורון, 31.8.2026:
      · קונה = לקוח שפתח הזמנה באותו יום.
      · כניסות חלקי 2 = קבוצות קנייה. רוב הלקוחות מגיעים בזוגות.
      · חלון הספירה = משעת הפתיחה עד שעתיים אחרי הסגירה.

    אין כאן שום שדה רווח, ולכן המסך פתוח לכל מי שמחובר.
    """
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    agg = sb_rpc("bi_conversion", {"p_from": f.isoformat(), "p_to": t.isoformat()})
    return JSONResponse(agg or {"days": [], "meta": {}})


@app.get("/api/baskets")
def api_baskets(request: Request, d_from: str = "", d_to: str = ""):
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    agg = sb_rpc("bi_agent_baskets", {"p_from": f.isoformat(), "p_to": t.isoformat()})
    return JSONResponse({"mode": "baskets", "agg": agg or []})


@app.get("/api/collect")
def api_collect(request: Request, d_from: str = "", d_to: str = ""):
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    agg = sb_rpc("bi_range_collect", {"p_from": f.isoformat(), "p_to": t.isoformat()})
    return JSONResponse({"mode": "collect", "agg": agg or {}})


@app.get("/api/cash")
def api_cash(request: Request, d_from: str = "", d_to: str = ""):
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    _pl, _pat = _pending_now()
    pend = {"pending": _pl, "pending_at": _pat, "slip_halt": _state.get("slip_halt")}
    # מה עלתה קריאת האסמכתאות בפועל — לדורון בלבד, ומהטוקנים שה-API החזיר,
    # לא מהערכה. שאלה מפורשת שלו: "מהי עלות קריאה של כל תמונה בכל הזמנה".
    if _is_admin(request):
        try:
            c = sb_rpc("bi_slip_cost", {"p_days": 30}) or {}
            usd = ((c.get("in_tok") or 0) / 1e6 * ASK_PRICE_IN
                   + (c.get("out_tok") or 0) / 1e6 * ASK_PRICE_OUT)
            files = int(c.get("files") or 0)
            pend["slipcost"] = {
                "files": files, "amounts": int(c.get("amounts") or 0),
                "errors": int(c.get("errors") or 0),
                "ils": round(usd * ASK_USD_ILS, 2),
                "per_img": round(usd * ASK_USD_ILS / files, 3) if files else None,
                "since": c.get("since")}
        except Exception as e:
            print("slip-cost failed:", repr(e)[:200], flush=True)
    # Turnover for the same period, VAT included, so the screen can show each cash
    # figure as a share of it. Absolute shekels cannot answer "is collection
    # improving" — the denominator moves as well. Guarded: the cash screen must
    # still open if this one call fails, just without the ratios.
    try:
        gross = sb_rpc("bi_turnover_gross", {"p_from": f.isoformat(), "p_to": t.isoformat()})
        gross = float(gross) if gross is not None else None
    except Exception as e:
        print("turnover-gross failed:", repr(e)[:200], flush=True)
        gross = None
    pend["gross"] = gross
    # ...ואותו מחזור מפוצל לסניפים, כדי שכל שורה בטבלה תישא את היחס שלה
    # ולא רק את השקלים. אותה שמירה: כישלון כאן אינו סוגר את המסך.
    try:
        pend["gross_by_branch"] = sb_rpc(
            "bi_turnover_gross_by_branch",
            {"p_from": f.isoformat(), "p_to": t.isoformat()}) or {}
    except Exception as e:
        print("turnover-by-branch failed:", repr(e)[:200], flush=True)
        pend["gross_by_branch"] = {}
    if (t - f).days <= MAX_LINE_SPAN_DAYS:
        rows = sb_rpc("bi_cash_lines", {"p_from": f.isoformat(), "p_to": t.isoformat()})
        return JSONResponse({"mode": "cashlines", "rows": rows or [], **pend})
    agg = sb_rpc("bi_cash_agg", {"p_from": f.isoformat(), "p_to": t.isoformat()})
    return JSONResponse({"mode": "cashagg", "agg": agg or {}, **pend})


@app.get("/api/pricecontrol")
def api_pricecontrol(request: Request):
    """בקרת מחירים — הזמנות אתר מול פריוריטי, מחיר בסיס, וזוגות שנלמדו.
    מוגבל לבעלים ולמנהלים בלבד כל עוד המסך חדש ולא נסקר: מסך שלא אושר מוצג
    לאחרים כ"בפיתוח" ולא בנתונים חלקיים."""
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    # דורון, 30.8.2026: "עידו אהרון לא צריך לראות. תנטרל את כל המסך הזה ממנו".
    # 404 ולא "בפיתוח": "בפיתוח" מסגיר שהמסך קיים ויעלה, וזו בדיוק הידיעה
    # שאין להעביר. אותה הכרעה כמו במסך הלייקי.
    if _is_noprofit(request):
        raise HTTPException(status_code=404)
    if not _is_admin(request):
        return JSONResponse({"dev": True})
    agg = sb_rpc("bi_price_control", {"p_limit": 40})
    return JSONResponse({"mode": "pricecontrol", "agg": agg or {}})


@app.get("/api/likeyactivity")
def api_likeyactivity(request: Request, d_from: str = "", d_to: str = "", bucket: int = 5):
    """מי באמת עובד עם לייקי — נוכחות מול עבודה, לפי משתמש.
    דורון ביקש 19.8.2026: "אין לי שליטה אם עובדים עם המערכת ואם לא".
    לבעלים בלבד. מי עבד ומי לא הוא נתון ניהולי על אנשים, ולא מסך שכל מי
    שנכנס ללוח אמור לראות — ובלייקי עצמה יש בין כה סיסמה אחת משותפת לכולם."""
    # דורון (19.8.2026): "אין להציג 'בפיתוח' ואין להציג את המסך הזה לאף אחד
    # חוץ ממני". גם 401 וגם "בפיתוח" מסגירים שהנתיב קיים, ולכן לכל מי שאינו
    # דורון הוא פשוט לא קיים — בדיוק כמו כתובת שמעולם לא נבנתה.
    # מ-2.11.2026 גם דב רואה את המסך (הבקשה). ניהול החשבונות נשאר לבעלים.
    if not _can_see_likey(request):
        raise HTTPException(status_code=404)
    f, t = _parse_date(d_from), _parse_date(d_to)
    if not f or not t:
        return JSONResponse({"error": "bad dates"}, status_code=400)
    if f > t:
        f, t = t, f
    agg = sb_rpc("pulse_activity", {"p_from": f.isoformat(), "p_to": t.isoformat(),
                                    "p_bucket_min": max(1, min(int(bucket or 5), 60))})
    return JSONResponse({"mode": "likey", "agg": agg or {}})


def _likey_pw_hash(pw: str) -> str:
    """אותו אלגוריתם בדיוק כמו בשרת לייקי (PBKDF2-SHA256, 200 אלף סיבובים).
    הסיסמה עצמה לא נשמרת ולא נרשמת ליומן — רק הגיבוב נכתב למסד."""
    import hashlib as _h
    salt = secrets.token_bytes(16)
    dk = _h.pbkdf2_hmac("sha256", (pw or "").encode("utf-8"), salt, 200_000)
    return "pbkdf2_sha256$%d$%s$%s" % (200_000, salt.hex(), dk.hex())


@app.get("/api/likeyusers")
def api_likeyusers(request: Request):
    """רשימת המשתמשים של לייקי לניהול. לבעלים בלבד, ובלי גיבובים —
    המסך מראה רק אם יש סיסמה, לא מה היא."""
    if not _is_admin(request):
        raise HTTPException(status_code=404)
    return JSONResponse({"users": sb_rpc("likey_users_list", {}) or []})


@app.post("/api/likeyusers/password")
async def api_likeyuser_password(request: Request):
    """קביעת סיסמה למשתמש לייקי. הסיסמה מגובבת כאן ונשלחת למסד כגיבוב בלבד;
    היא לעולם אינה נשמרת כטקסט ואינה מודפסת ליומן — גם לא בשגיאה."""
    if not _is_admin(request):
        raise HTTPException(status_code=404)
    try:
        body = json.loads((await request.body()).decode("utf-8", "replace") or "{}")
    except Exception:
        return JSONResponse({"error": "bad body"}, status_code=400)
    user = str(body.get("username") or "").strip().lower()
    pw = str(body.get("password") or "")
    if not user:
        return JSONResponse({"error": "no user"}, status_code=400)
    if len(pw) < 6:
        return JSONResponse({"error": "סיסמה חייבת להיות באורך שש תווים לפחות"},
                            status_code=400)
    try:
        sb_rpc("likey_user_set_hash", {"p_username": user, "p_hash": _likey_pw_hash(pw),
                                       "p_must_change": False})
    except Exception as e:
        # repr של החריגה בלבד, בלי הגוף — כדי שסיסמה לא תדלוף ליומן
        print("likey set-password failed for", user, ":", type(e).__name__, flush=True)
        return JSONResponse({"error": "failed"}, status_code=500)
    return JSONResponse({"ok": True, "username": user})


def _pending_db():
    """הרשימה כפי שהיא במסד. עד 24.8.26 היא חיה רק ב-_state של התהליך, ולכן כל
    אתחול של Render מחק אותה, לא הייתה היסטוריה, והבדיקה האוטומטית של סוף היום
    לא יכלה לקרוא אותה בכלל (אין לה סיסמה לאתר — /api/pending החזיר לה 401)."""
    # דרך RPC ולא בחירת עמודות ישירה, כי צריך גם את תאריך ההזמנה — והוא
    # אינו בטבלה אלא בשורות ההזמנה.
    rows = sb_rpc("bi_pending_open", {}) or []
    out, seen_at = [], ""
    for r in rows:
        out.append({"o": r.get("ordname"), "c": r.get("cust") or "",
                    "b": r.get("branch") or "",
                    "bal": float(r.get("balance") or 0),
                    # d = התאריך שהמסך סופר לפיו: ההזמנה, ובהיעדרה השובר.
                    # sd נשאר לתצוגה, כי הוא מה שכתוב על האסמכתא.
                    "d": ((r.get("ord_date") or r.get("slip_date") or "")[:10]),
                    "sd": (r.get("slip_date") or "")[:10],
                    "show": float(r.get("amount") or 0),
                    "n": int(r.get("n_slips") or 1)})
        if (r.get("last_seen") or "") > seen_at:
            seen_at = r.get("last_seen") or ""
    at = None
    if seen_at:
        try:
            at = (dt.datetime.fromisoformat(seen_at.replace("Z", "+00:00"))
                  .astimezone(IL).strftime("%d.%m.%Y %H:%M"))
        except ValueError:
            at = None
    return out, at


def _pending_now():
    """זיכרון קודם למסד: אם הסריקה כבר רצה במחזור הזה היא האמת העדכנית ביותר.
    pending_at ריק = עוד לא נסרק מאז העלייה, ואז דווקא המסד הוא שמחזיק את
    הרשימה. רשימה ריקה עם pending_at מלא היא תשובה אמיתית ולא נופלת למסד."""
    if _state.get("pending_at"):
        return _state.get("pending") or [], _state.get("pending_at")
    try:
        return _pending_db()
    except Exception as e:
        print("pending db read failed:", repr(e)[:200], flush=True)
        return [], None


@app.get("/api/pending")
def api_pending(request: Request):
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    pend, at = _pending_now()
    return JSONResponse({"pending": pend, "pending_at": at,
                         "slip_halt": _state.get("slip_halt")})


# ---------- pending bank transfers (העברות בהמתנה לקבלה) ----------
# A transfer is visible 1-2 days before its receipt: the confirmation screenshot
# is uploaded to the ORDER's attachments. Dedup is structural: issuing the
# receipt zeroes PRIO_BALANCE, so the item leaves this list exactly when the
# transfer enters the cash report.
#
# Detection is EVENT-DRIVEN (Doron approved 23.8.26): the trigger is a NEW IMAGE
# appearing on an order that still owes money — not the file's name.
#
# Why the name was dropped as the gate. It used to be a regex on EXTFILEDES
# ("העבר|אסמכ"). Measured over 9-23.8: 28 image files landed on open-balance
# orders and the name gate matched 8 — 29%. The other 71% arrive named
# "whatsapp image 2026-08-22", "file - 2026-08-23t113041", or a bare GUID,
# because the branch forwards the customer's WhatsApp screenshot straight in.
# That is exactly how ראשל"צ's 11,190 ₪ went missing: SO26RIS002105 (7,898)
# + SO26RIS002106 (3,292), both ציון נפשי, both named by WhatsApp and a GUID.
#
# What replaces it, and why it is not expensive:
#   1. SUFFIX + FILESIZE come free in the list scan. Only jpg/jpeg/png with a
#      real byte count are candidates — PDFs, the Pairzon URLs and the signed
#      order (all FILESIZE 0) never cost a thing.
#   2. Every candidate is read ONCE EVER. The memory is bi_slip_reads in the
#      database, keyed (ORDNAME, EXTFILENUM) — so a restart does not re-read and
#      re-pay, which the old in-process cache did on every deploy.
#   3. Only then does the image go to Claude. Measured volume: 1.9 images/day.
#
# > A second bug this fixes: the payload used to be pulled with a bare
# > $expand=EXTFILES_SUBFORM, which drags EVERY attachment's base64. On
# > SO26HAI000689 (four WhatsApp videos, 73 MB each) that blew Priority's
# > 350 MB response cap and returned HTTP 400 — so its 108 KB "העברה" slip was
# > unreadable no matter what the name was. Payloads are now pulled one file at
# > a time with a nested $filter on EXTFILENUM.
#
# PRIVACY (hard rule): only the amount, the date on the slip and the order
# number written on it are kept. The image is decoded in memory for the reading
# and is never written to disk or to the database.

PENDING_SCAN_DAYS = 14
SLIP_IMG_SUFFIX = {"jpg", "jpeg", "png"}
SLIP_MAX_BYTES = 4_500_000      # over this the API refuses the image anyway
# A file that keeps failing stops costing us. 6, not 3, from 24.9.2026: until then
# an Anthropic outage (the 400s of 23.9) was counted against the image, three
# 15-minute cycles used up every try, and the slips uploaded during the outage
# were never read again — their transfers never reached the cash screen. Outages
# no longer count (_read_slip returns kind='halt' and nothing is marked); the
# three extra tries let the files that were stranded before that fix be read
# once more.
SLIP_MAX_TRIES = 6
SLIP_MAX_READS = 60             # per cycle; a runaway can never empty the budget

SLIP_PROMPT = (
    'לפניך תמונה שצורפה להזמנת רהיטים. ייתכן שהיא אסמכתת תשלום (צילום מסך של העברה '
    'בנקאית, ביט, פייבוקס, קבלה מהבנק) וייתכן שהיא משהו אחר לגמרי — תמונה של ספה, '
    'צילום של פגם, מסמך, תעודת זהות. החזר JSON בלבד, בלי שום טקסט נוסף:\n'
    '{"is_payment": true אם ורק אם זו אסמכתת תשלום אחרת false, '
    '"amount": הסכום ששולם בשקלים כמספר, או null אם אין סכום ברור, '
    '"date": "תאריך התשלום כפי שמופיע בצילום בפורמט YYYY-MM-DD, אחרת null", '
    '"order": "מספר ההזמנה אם כתוב בפרטי ההעברה, אחרת null"}'
)


def _pri_get(path: str, timeout=90):
    auth = "Basic " + base64.b64encode(f"{PRI_USER}:{PRI_PASS}".encode("utf-8")).decode("ascii")
    out = _http(f"{PRI_BASE}/{path}", {"Authorization": auth, "Accept": "application/json"},
                timeout=timeout)
    return json.loads(out.decode("utf-8"))


def _same_stamp(a, b) -> bool:
    """Is this the same file timestamp, as told by two systems that write it
    differently? Priority answers 2026-08-23T11:27:00+03:00 and PostgREST
    answers the same instant as 08:27:00+00:00. Comparing the strings said "the
    file changed" every single cycle, so every image was re-read — and re-paid
    for — on every scan, which is precisely what this whole mechanism exists to
    prevent. Compare instants, never rendered text."""
    if not a or not b:
        return False
    try:
        pa = dt.datetime.fromisoformat(str(a).replace("Z", "+00:00"))
        pb = dt.datetime.fromisoformat(str(b).replace("Z", "+00:00"))
    except ValueError:
        return str(a) == str(b)
    if pa.tzinfo is None:
        pa = pa.replace(tzinfo=dt.timezone.utc)
    if pb.tzinfo is None:
        pb = pb.replace(tzinfo=dt.timezone.utc)
    return abs((pa - pb).total_seconds()) < 90   # Priority stamps to the minute


def _slip_payload(ordname: str, filenum: int):
    """The base64 bytes of ONE attachment. Nested $filter keeps the other
    attachments — which may be 70 MB videos — out of the response entirely."""
    j = _pri_get(f"ORDERS?$filter=ORDNAME%20eq%20'{ordname}'&$select=ORDNAME"
                 f"&$expand=EXTFILES_SUBFORM($filter=EXTFILENUM%20eq%20{int(filenum)})",
                 timeout=120)
    rows = j.get("value", [])
    if not rows:
        return None
    for f in (rows[0].get("EXTFILES_SUBFORM") or []):
        name = f.get("EXTFILENAME") or ""
        # embedded uploads only. An http:// value is a Pairzon marketing asset,
        # never a payment slip, and fetching it would cost a request for nothing.
        m = re.match(r"^data:image/[^;]+;base64,(.*)$", name, re.S)
        if not m:
            return None
        b64 = m.group(1)
        try:
            return base64.b64decode(b64 + "=" * (-len(b64) % 4), validate=False)
        except Exception:
            return None
    return None


def _read_slip(ordname: str, filenum: int):
    """Read one image once. Returns a dict for bi_slip_mark — always, including
    the failure shapes, so a file is never silently read twice."""
    out = {"amount": None, "slip_date": None, "ref": None,
           "kind": "error", "in_tok": None, "out_tok": None}
    data = _slip_payload(ordname, filenum)
    if not data:
        out["kind"] = "none"          # not an embedded image — settled, never retry
        return out
    if len(data) > SLIP_MAX_BYTES:
        out["kind"] = "none"
        return out
    if data[:3] == b"\xff\xd8\xff":
        media = "image/jpeg"
    elif data[:8] == b"\x89PNG\r\n\x1a\n":
        media = "image/png"
    else:
        out["kind"] = "none"
        return out
    # max_tokens was 200 and the model sometimes opened with a sentence, hit the
    # ceiling mid-answer and returned no closing brace — and a cut-off answer was
    # being filed as "not a payment slip". That silently lost SO26RIS002107, whose
    # attachment is named, in so many words, "העברה בנקאית". Fixed by room to
    # answer plus the stop_reason guard below.
    # > Do NOT try to force JSON by prefilling an assistant "{" turn: Sonnet 5
    # > rejects prefill outright — 400 "This model does not support assistant
    # > message prefill". The answer arrives fenced in ```json anyway and the
    # > brace-matching regex below reads it fine.
    body = json.dumps({"model": ASK_MODEL, "max_tokens": 400, "messages": [
        {"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": media,
                                         "data": base64.b64encode(data).decode("ascii")}},
            {"type": "text", "text": SLIP_PROMPT}]}]}).encode("utf-8")
    try:
        r = json.loads(_http("https://api.anthropic.com/v1/messages",
                             {"x-api-key": ANTHROPIC_KEY,
                              "anthropic-version": "2023-06-01",
                              "Content-Type": "application/json"},
                             data=body, timeout=120).decode("utf-8"))
    except Exception as e:
        # 12.10.2026: from 20.9 every read came back 400 and repr() only said
        # "Bad Request". The body said "credit balance is too low". Three such
        # failures burned a file's tries and it was never read again — so the
        # cash total quietly lost every bank transfer for three weeks. An
        # account-level failure (credit, key, rate) is not the file's fault:
        # stop the scan, keep the file unread, and tell the cash screen why.
        # A missing model (404), an overloaded server (5xx) and no network at
        # all are not the file's fault either.
        reason = _anthropic_err_text(e)
        code = getattr(e, "code", None)
        no_network = code is None and isinstance(e, OSError)
        if (code in (401, 403, 404, 429) or (code is not None and code >= 500)
                or no_network or "קרדיט" in reason or "credit" in reason.lower()):
            out["kind"] = "halt"
            out["why"] = ("אין חיבור ל-Anthropic כרגע — ננסה שוב בסבב הבא."
                          if no_network else reason)
            return out
        print("slip read failed:", ordname, filenum, reason[:150], flush=True)
        return out                     # kind='error' -> retried up to SLIP_MAX_TRIES
    u = r.get("usage") or {}
    out["in_tok"] = u.get("input_tokens")
    out["out_tok"] = u.get("output_tokens")
    if r.get("stop_reason") == "max_tokens":
        # cut off mid-answer. That is not evidence of anything — retry it,
        # never file it as "no payment here".
        print("slip read truncated:", ordname, filenum, flush=True)
        return out                     # kind='error'
    text = "".join(b.get("text", "") for b in (r.get("content") or [])
                   if b.get("type") == "text")
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        out["kind"] = "none"           # the model answered but not with JSON
        return out
    try:
        p = json.loads(m.group(0))
    except Exception:
        out["kind"] = "none"
        return out
    ref = p.get("order")
    out["ref"] = str(ref)[:40] if ref else None
    d = p.get("date")
    if isinstance(d, str) and re.match(r"^\d{4}-\d{2}-\d{2}$", d.strip()):
        out["slip_date"] = d.strip()
    if not p.get("is_payment") or p.get("amount") is None:
        out["kind"] = "none"           # a sofa photo. Settled — never read again.
        return out
    try:
        out["amount"] = round(float(p["amount"]), 2)
    except (TypeError, ValueError):
        out["kind"] = "none"
        return out
    # the slip names a DIFFERENT order — it is not evidence for this one
    if ref and ordname not in str(ref).replace(" ", ""):
        out["kind"] = "other"
        return out
    out["kind"] = "amount"
    return out


def _transfer_receipts(ords: list):
    """כמה כסף כבר קיבל קבלת העברה על כל הזמנה. מחזיר {ordname: סכום}.

    זה הלב של החישוב מאז 28.8.2026. עד אז הקוד השווה את האסמכתא ל־PRIO_BALANCE
    והניח שיתרה פתוחה פירושה שההעברה טרם נרשמה. ההנחה שגויה, וזו הדוגמה של דורון:
    לקוח קנה ב־10,000, העביר 5,000, וקיבל קבלה על ה־5,000. היתרה נשארת 5,000 —
    אבל אלה כסף שלא שולם, לא כסף שהגיע בלי קבלה. הרשימה הציגה אותו כהעברה ממתינה,
    וכך כל מקדמה תקינה נראתה כתקלה: ב־28.8.2026, 15 מתוך 17 השורות היו רעש.
    ההכרעה: משווים אסמכתאות מול קבלות, והיתרה אינה נכנסת לחישוב כלל.

    מחזיר None אם הקריאה נכשלה — אז אסור להמשיך: בלי הקבלות היינו חוזרים בדיוק
    להתנהגות השגויה ומציגים כל מקדמה כהעברה חסרה."""
    out = {}
    if not ords:
        return out
    fin = urllib.parse.quote("סופית")
    CH = 60                       # keep the URL inside any gateway limit
    for i in range(0, len(ords), CH):
        chunk = [o for o in ords[i:i + CH] if o]
        if not chunk:
            continue
        try:
            rows = sb_select("bi_receipt_pays?select=ordname,amount"
                             f"&kind=eq.transfer&status=eq.{fin}"
                             "&ordname=in.(" + ",".join(chunk) + ")")
        except Exception as e:
            print("transfer-receipt lookup failed:", repr(e)[:200], flush=True)
            return None
        for r in (rows or []):
            try:
                out[r["ordname"]] = out.get(r["ordname"], 0.0) + float(r["amount"] or 0)
            except (TypeError, ValueError):
                continue
    return out


def _scan_pending_transfers():
    today = dt.datetime.now(IL).date()
    orders = {}
    for d in range(PENDING_SCAN_DAYS):
        day = (today - dt.timedelta(days=d)).isoformat()
        nxt = (today - dt.timedelta(days=d - 1)).isoformat()
        # EXTFILENUM/SUFFIX/FILESIZE/UDATE only — never EXTFILENAME. The payload
        # is what blows the 350 MB cap, and here we only need to know what exists.
        path = (f"ORDERS?$filter=CURDATE%20ge%20{day}T00:00:00%2B03:00"
                f"%20and%20CURDATE%20lt%20{nxt}T00:00:00%2B03:00"
                "&$select=ORDNAME,CDES,CURDATE,BRANCHNAME,TOTPRICE,PRIO_BALANCE"
                "&$expand=EXTFILES_SUBFORM($select=EXTFILENUM,EXTFILEDES,SUFFIX,FILESIZE,UDATE)")
        try:
            rows = _pri_get(path).get("value", [])
        except Exception as e:
            print("pending scan day failed:", day, repr(e)[:120], flush=True)
            continue
        for o in rows:
            try:
                bal = float(o.get("PRIO_BALANCE") or 0)
            except (TypeError, ValueError):
                continue
            # דורון, 23.8.26: "כל אגורה להציג. אין סף תחתון." קודם היה כאן bal < 1,
            # וזה הסתיר יתרות של אגורות בודדות. רק אפס ומינוס יוצאים.
            if bal <= 0:
                continue
            cands = []
            for f in (o.get("EXTFILES_SUBFORM") or []):
                if (f.get("SUFFIX") or "").lower() not in SLIP_IMG_SUFFIX:
                    continue
                try:
                    size = int(f.get("FILESIZE") or 0)
                except (TypeError, ValueError):
                    size = 0
                if size <= 0 or size > SLIP_MAX_BYTES:
                    continue          # 0 = a URL, not an upload; too big = unreadable
                try:
                    num = int(f.get("EXTFILENUM"))
                except (TypeError, ValueError):
                    continue
                cands.append({"num": num, "udate": f.get("UDATE") or "", "size": size})
            if not cands:
                continue
            on = o.get("ORDNAME") or ""
            orders[on] = {"o": on, "c": o.get("CDES") or "",
                          "b": o.get("BRANCHNAME") or "", "bal": round(bal, 2),
                          "cands": cands}

    # once-ever memory: one round trip for everything already read
    seen = {}
    if orders:
        try:
            for r in (sb_rpc("bi_slip_seen", {"p_ords": list(orders)}) or []):
                seen[(r["ordname"], int(r["filenum"]))] = r
        except Exception as e:
            print("slip memory read failed:", repr(e)[:200], flush=True)
            return          # without the memory we would re-read and re-pay. Stop.

    if ANTHROPIC_KEY:
        budget, skipped = SLIP_MAX_READS, 0
        for on, item in orders.items():
            for c in item["cands"]:
                if budget <= 0:
                    skipped += 1        # never silently: the count is logged below
                    continue
                prev = seen.get((on, c["num"]))
                if prev:
                    if prev["kind"] != "error" and _same_stamp(prev.get("udate"), c["udate"]):
                        continue                       # read once, ever
                    if prev["kind"] == "error" and int(prev.get("tries") or 1) >= SLIP_MAX_TRIES:
                        continue
                budget -= 1
                res = _read_slip(on, c["num"])
                if res["kind"] == "halt":
                    # account problem, not a file problem: nothing is marked,
                    # every file stays unread, and the next cycle tries again.
                    _state["slip_halt"] = res.get("why") or "קריאת האסמכתאות נכשלה"
                    print("slip scan halted:", _state["slip_halt"][:200], flush=True)
                    break
                _state["slip_halt"] = None
                try:
                    sb_rpc("bi_slip_mark", {
                        "p_ordname": on, "p_filenum": c["num"],
                        "p_udate": c["udate"] or None, "p_amount": res["amount"],
                        "p_slip_date": res["slip_date"], "p_ref_order": res["ref"],
                        "p_kind": res["kind"], "p_in": res["in_tok"], "p_out": res["out_tok"]})
                    seen[(on, c["num"])] = {"ordname": on, "filenum": c["num"],
                                            "udate": c["udate"], "amount": res["amount"],
                                            "slip_date": res["slip_date"],
                                            "ref_order": res["ref"], "kind": res["kind"],
                                            "tries": 1}
                except Exception as e:
                    print("slip mark failed:", on, c["num"], repr(e)[:200], flush=True)
            if _state.get("slip_halt"):
                break
        if skipped:
            # a cap that hides what it dropped reads as "everything was covered"
            print(f"slip budget: {SLIP_MAX_READS} read, {skipped} left for the "
                  f"next cycle", flush=True)

    # ---- one transfer, credited once, however many orders it is filed under ----
    # SO26RIS002038 #10 and SO26RIS002039 #6 are the SAME 80,671-byte file: one
    # 5,003 ₪ transfer covering two orders of the same customer. Crediting each
    # order its own open balance would have put that money on the screen twice.
    # Grouping key = (amount, date on the slip, byte size). The size comes free
    # in the list scan and is what separates two different customers who happened
    # to transfer the same sum on the same day from two copies of one screenshot.
    # Each group is then allocated at most its own amount, biggest balance first.
    groups = {}
    for on, item in orders.items():
        for c in item["cands"]:
            r = seen.get((on, c["num"]))
            if not r or r.get("kind") != "amount" or r.get("amount") is None:
                continue
            amt = round(float(r["amount"]), 2)
            g = groups.setdefault((amt, r.get("slip_date") or "", c["size"]),
                                  {"amt": amt, "orders": {}, "up": ""})
            # an order takes a given transfer once, however many copies of the
            # same photo were uploaded to it
            g["orders"].setdefault(on, item["bal"])
            if (c["udate"] or "") > g["up"]:
                g["up"] = c["udate"] or ""

    # ---- אסמכתאות פחות קבלות (הכרעת דורון 28.8.2026) ----
    # התקרה לכל הזמנה היא כמה מהאסמכתאות שלה עוד לא קיבלו קבלת העברה — ולא
    # היתרה הפתוחה. יתרה פתוחה היא כסף שהלקוח לא שילם; היא לא מעידה דבר על
    # קבלות. ראה _transfer_receipts.
    slips_total = {}
    for g in groups.values():
        for on in g["orders"]:
            slips_total[on] = slips_total.get(on, 0.0) + g["amt"]
    rcpt = _transfer_receipts(list(slips_total))
    if rcpt is None:
        return                    # אין קבלות -> אין חישוב. הרשימה הקודמת נשארת.
    # אגורה בודדת אינה כסף: הפרשי עיגול בפריוריטי מגיעים עד 0.02 ש"ח, ואסמכתא
    # שנקראה כ־5,169 מול קבלה של 5,170 היא אותה העברה.
    EPS = 1.0
    cap = {}
    for on, tot in slips_total.items():
        left_over = round(tot - rcpt.get(on, 0.0), 2)
        if left_over <= EPS:
            cap[on] = 0.0
            continue
        # היתרה כבר אינה הקריטריון — אבל היא עדיין גבול עליון סביר לכמה מהעברה
        # אחת לזקוף להזמנה מסוימת, כששני צילומים תלויים על שתי הזמנות של אותו
        # לקוח (אלקובי אילנה, 27.8.2026: 2,948 + 4,586 על שתי הזמנות). בלי זה
        # כל הסכום נזקף לראשונה והשנייה יוצאת אפס.
        cap[on] = min(left_over, orders[on]["bal"])

    credit, lastup, nslips = {}, {}, {}
    for g in groups.values():
        left = g["amt"]
        for on in sorted(g["orders"], key=lambda o: -cap.get(o, 0.0)):
            if left <= 0:
                break
            # never more than what this order's slips still lack a receipt for
            take = min(cap.get(on, 0.0) - credit.get(on, 0), left)
            if take <= 0:
                continue
            credit[on] = credit.get(on, 0) + take
            left -= take
            nslips[on] = nslips.get(on, 0) + 1
            if g["up"] > lastup.get(on, ""):
                lastup[on] = g["up"]

    pending = []
    for on, amt in credit.items():
        show = round(amt, 2)
        if show <= 0:
            continue
        item = orders[on]
        pending.append({"o": on, "c": item["c"], "b": item["b"], "bal": item["bal"],
                        "d": lastup.get(on, "")[:10], "show": show,
                        "n": nslips.get(on, 1)})
    # Doron's rule: a transfer amount comes ONLY from reading the slip photo —
    # the open balance is NOT evidence (may be a pay-on-delivery remainder).
    # No amount read -> the item is not shown at all.
    _state["pending"] = pending
    _state["pending_at"] = dt.datetime.now(IL).strftime("%d.%m.%Y %H:%M")
    # ...ואל המסד, כדי שהרשימה תשרוד אתחול שרת, תיצבור היסטוריה (first_seen /
    # cleared_at) ותהיה קריאה לבדיקה האוטומטית. כשל כאן לא מפיל את הסריקה —
    # התצוגה בדשבורד עובדת מהזיכרון בכל מקרה.
    try:
        sb_rpc("bi_pending_sync", {"p_rows": pending})
    except Exception as e:
        print("pending db sync failed:", repr(e)[:200], flush=True)


# ---------- free-form questions (Ask) ----------

ASK_SYSTEM = """אתה עוזר נתונים של ויטוריו דיוואני (רשת רהיטים). ענה על שאלות חופשיות של מנהלים
על נתוני המכירות והתקבולים באמצעות שאילתות SQL (PostgreSQL) דרך הכלי run_sql.

הטבלאות (סכמה public):
1. bi_order_lines — שורת פריט בהזמנה. עמודות: ordname, ord_date (date), agent (שם סוכן),
   custname (מס' לקוח), cdes (שם לקוח), branch (קוד סניף), status, otype (סוג מסמך),
   partname (מק"ט), pdes (תיאור פריט), qprice (מכירה בש"ח לפני מע"מ), qprofit (רווח גולמי),
   tquant (כמות), line_no.

   ‼️ מוצר אחד שנמכר = שורה אחת עם מחיר, ועוד כמה שורות בלי מחיר שמתארות את
   הרכבו. סטארה למשל נמכרת כשורה אחת ב-4,974 ש"ח ועוד שתי שורות באפס ש"ח
   ("...-ספה" ו-"...-שזלונג"). לכן COUNT(*) הוא מספר השורות ולא מספר המוצרים,
   והוא מנפח פי שלושה. לשאלה "כמה נמכרו" תמיד:
       count(*) filter (where qprice > 0)     -- או sum(tquant) filter (where qprice > 0)
   שורה עם qprice שלילי היא החזרה או זיכוי — לספור בנפרד, לא כמכירה.
   הבדיקה שלך: אם המחיר הממוצע ליחידה יוצא נמוך בטירוף (ספה ב-1,600 ש"ח),
   ספרת שורות תצורה. תקן וספור שוב לפני שאתה עונה.

   כללי ברזל — כל ארבעתם, אלא אם נאמר אחרת:
       status <> 'מבוטלת'
       coalesce(cdes,'') <> 'משמש לתחזית מכירות'
       coalesce(cdes,'') not ilike 'דיוואני%'
       coalesce(cdes,'') not in ('תצוגה','חנות-תצוגה')
   בשאלה על נציגים בלבד להוסיף: agent not in (select agent from bi_service_agents).
   בשאלה על מוצר או סניף אין להחריג נציגים — הכסף אמיתי ונספר.
   קודי סניף: 101 נתניה · 102 ראשל"צ · 103 אתר דיוואני · 105 חיפה · 106 ירושלים · 107 בית שמש ·
   '' = ללא שיוך (לפני 2024 + הזמנות שירות). otype: מכיל 'טלפוני' = ערוץ טלפוני (מוצג כסניף נפרד);
   ערכים כמו 'תיקון במקום'/'שירות החלפה'/'איסוף לתיקון' = פעולות שירות; ערכים היסטוריים כמו
   'גרופון'/'וואלה שופס'/'ערוץ הקניות' = שוקי-משנה ישנים. הזמנה = distinct ordname.
2. bi_receipt_pays — רכיב תשלום בקבלה. עמודות: ivnum, iv_date (date), branch, agent, custname,
   cdes, ordname, status, kind, means, amount, pay_date. לספור רק status = 'סופית'.
   kind: cash מזומן · transfer העברה · bit ביט · check שיק (pay_date=פירעון; שיק מזומן כאשר
   pay_date <= iv_date או ריק) · card אשראי · other. הגדרת "מזומן" של ההנהלה = cash+transfer+bit+שיק מזומן.
3. bi_service_agents — רשימת אנשי השירות (עמודה: agent).
הנתונים: מסוף 2014 ועד היום, מתעדכנים כל רבע שעה מפריוריטי.

כללים: ענה בעברית, תמציתי וישר לעניין. סכומים בש"ח עם הפרדת אלפים. ציין תמיד לאיזו תקופה
הנתון מתייחס. אם השאלה דו-משמעית — בחר פרשנות סבירה וציין אותה במשפט. תוצאת שאילתה מוגבלת
ל-200 שורות — השתמש ב-GROUP BY וסכימות, אל תשלוף שורות גולמיות. לחיפוש שם השתמש ב-ILIKE עם %.
התאריך של היום מופיע בשאלת המשתמש. אל תמציא נתונים — כל מספר חייב להגיע משאילתה."""

ASK_TOOLS = [{
    "name": "run_sql",
    "description": "מריץ שאילתת SELECT יחידה על בסיס הנתונים ומחזיר עד 200 שורות כ-JSON.",
    "input_schema": {"type": "object", "required": ["sql"],
                     "properties": {"sql": {"type": "string",
                                            "description": "שאילתת SELECT אחת, בלי נקודה-פסיק"}}},
}]


def _anthropic_call(messages):
    body = json.dumps({"model": ASK_MODEL, "max_tokens": 1500, "system": ASK_SYSTEM,
                       "messages": messages, "tools": ASK_TOOLS}).encode("utf-8")
    out = _http("https://api.anthropic.com/v1/messages",
                {"x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01",
                 "Content-Type": "application/json"}, data=body, timeout=120)
    return json.loads(out.decode("utf-8"))


def _anthropic_err_text(e) -> str:
    """HTTPError מ-Anthropic -> הסיבה האמיתית, בעברית כשהיא מוכרת.
    repr(HTTPError) מראה רק "400 Bad Request" — הסיבה עצמה יושבת בגוף התשובה,
    ובלי לקרוא אותו אי אפשר לדעת אם נגמר הקרדיט, המודל לא קיים או הבקשה פסולה."""
    if not isinstance(e, urllib.error.HTTPError):
        return repr(e)[:200]
    try:
        raw = e.read().decode("utf-8", "replace")
    except Exception:
        raw = ""
    msg = raw
    try:
        msg = str(((json.loads(raw) or {}).get("error") or {}).get("message") or raw)
    except ValueError:
        pass
    print("anthropic http %d: %s" % (e.code, msg[:500]), flush=True)
    low = msg.lower()
    if "credit balance" in low:
        return ("נגמר הקרדיט בחשבון Anthropic — צריך לטעון ב-console.anthropic.com "
                "תחת Billing. (%d)" % e.code)
    if e.code in (401, 403):
        return "מפתח הבינה המלאכותית נפסל או בוטל — צריך מפתח חדש. (%d)" % e.code
    if e.code == 404 or "model" in low and "not" in low and "found" in low:
        return "המודל %s לא קיים יותר ב-Anthropic — צריך להחליף ב-ASK_MODEL. (%d)" % (ASK_MODEL, e.code)
    if e.code == 429:
        return "יותר מדי בקשות ל-Anthropic ברגע זה — נסה שוב בעוד דקה. (429)"
    if e.code in (500, 502, 503, 529):
        return "השרת של Anthropic עמוס או לא זמין כרגע — נסה שוב בעוד כמה דקות. (%d)" % e.code
    return "Anthropic %d: %s" % (e.code, msg[:200])


@app.post("/api/ask")
async def api_ask(request: Request):
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    if not _can_ask(request):
        return JSONResponse({"error": "admin_only"}, status_code=403)
    if not ANTHROPIC_KEY:
        return JSONResponse({"error": "no_key"})
    try:
        body = json.loads((await request.body()).decode("utf-8", "replace") or "{}")
    except ValueError:
        return JSONResponse({"error": "bad_request"}, status_code=400)
    q = (body.get("q") or "").strip()[:800]
    if not q:
        return JSONResponse({"error": "empty"}, status_code=400)
    if time.time() - _state.get("last_ask", 0) < 5:
        return JSONResponse({"error": "rate"}, status_code=429)
    _state["last_ask"] = time.time()
    t0 = time.time()
    today = dt.datetime.now(IL).date().isoformat()
    messages = [{"role": "user", "content": f"התאריך היום: {today}.\nשאלה: {q}"}]
    sqls = []
    tok_in, tok_out = 0, 0
    try:
        for _ in range(8):
            r = _anthropic_call(messages)
            if r.get("type") == "error" or r.get("error"):
                detail = str(r.get("error", {}).get("message", ""))[:200]
                return JSONResponse({"error": "api", "detail": detail})
            u = r.get("usage") or {}
            tok_in += int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0) \
                + int(u.get("cache_read_input_tokens") or 0)
            tok_out += int(u.get("output_tokens") or 0)
            content = r.get("content") or []
            if r.get("stop_reason") == "tool_use":
                messages.append({"role": "assistant", "content": content})
                results = []
                for blk in content:
                    if blk.get("type") == "tool_use":
                        sql = str((blk.get("input") or {}).get("sql", ""))
                        sqls.append(sql)
                        try:
                            out = sb_rpc("bi_ask_sql", {"p_sql": sql})
                        except Exception as e:
                            out = {"error": repr(e)[:200]}
                        results.append({"type": "tool_result", "tool_use_id": blk.get("id"),
                                        "content": json.dumps(out, ensure_ascii=False)[:30000]})
                messages.append({"role": "user", "content": results})
                continue
            text = "".join(b.get("text", "") for b in content if b.get("type") == "text").strip()
            ms = int((time.time() - t0) * 1000)
            cost_ils = round((tok_in * ASK_PRICE_IN + tok_out * ASK_PRICE_OUT) / 1e6 * ASK_USD_ILS, 4)
            try:
                sb_insert("bi_ask_log", {"q": q, "ok": True, "ms": ms, "sqls": sqls,
                                         "tok_in": tok_in, "tok_out": tok_out,
                                         "cost_ils": cost_ils})
            except Exception:
                pass
            return JSONResponse({"answer": text or "לא התקבלה תשובה.", "sqls": sqls,
                                 "cost_ils": cost_ils, "tok_in": tok_in,
                                 "tok_out": tok_out, "ms": ms})
        return JSONResponse({"error": "loop"})
    except Exception as e:
        try:
            sb_insert("bi_ask_log", {"q": q, "ok": False,
                                     "ms": int((time.time() - t0) * 1000), "sqls": sqls})
        except Exception:
            pass
        return JSONResponse({"error": "api", "detail": _anthropic_err_text(e)})


# ---------- ינשוף גיבור — אגף התפעול (דורון, שאלה 373 = א, 2.11.2026) ----------
# מלאי חי מפריוריטי (PARTBAL, נפתח 2.11.2026 אחרי שרז המקסטמת פתחה הרשאות) מול ההזמנות
# הפתוחות מהענן. לדורון בלבד בשלב זה (_is_doron). SQL: cloud/sql/bi_ops.sql.
# כלל 374 (דורון 2.11.2026): יחידות באולמות התצוגה לא נספרות כמלאי למכירה.
# כלל החלקים: שולחן/ספה — המלאי יושב על מק"טי הבן; סטים שלמים = המינימום בין החלקים.
# עודפים (Outl) נמכרים בנפרד, כעודפים (בית שמש, מרלוג) — מוצגים, לא נספרים כמלאי להזמנות רגילות (הבקשה, 2.11.2026 22:3x)
OPS_SELL = ("Main", "100", "MAR")
OPS_OUTLET = ("Outl",)
OPS_DISP = ("Show", "Rish", "HAIF", "JERU", "BSHE")
OPS_WH_NAME = {"Main": "מרלוג", "Show": "נתניה", "Rish": "ראשל\"צ", "HAIF": "חיפה", "JERU": "ירושלים",
               "BSHE": "בית שמש", "Outl": "עודפים", "REJ": "פגומים", "100": "אספקות ישירות",
               "MAR": "מרלוג חיצוני"}
OPS_NONSTOCK = {"הובלה", "שדרוגים", "שירות", "מוצרים כלליים", "רגל סלון יצור מיקומי"}
OPS_BR = {"101": "נתניה", "102": "ראשל\"צ", "103": "אתר", "104": "מוקד משרדים", "105": "חיפה",
          "106": "ירושלים", "107": "בית שמש"}
_ops_cache = {"all": None, "at": 0.0, "docs": None, "docs_at": 0.0, "stock_at": ""}
_ops_lock = threading.Lock()


def sync_stock() -> int:
    """PARTBAL → bi_stock. רק יתרות שונות מאפס; מה שלא חזר בסבב (ירד לאפס) נמחק לפי synced_at."""
    auth = "Basic " + base64.b64encode(f"{PRI_USER}:{PRI_PASS}".encode("utf-8")).decode("ascii")
    url = (f"{PRI_BASE}/PARTBAL?$select=WARHSNAME,PARTNAME,PARTDES,BALANCE,LASTDATE,PRIT_PARTCOSTNIS"
           "&$filter=BALANCE%20ne%200")
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")
    seen = {}
    for r in _pri_pages(url, auth, guard_max=60):
        p = (r.get("PARTNAME") or "").strip()
        w = (r.get("WARHSNAME") or "").strip()
        if not p or not w:
            continue
        k = (p, w)
        row = seen.get(k) or {"partname": p, "warhs": w, "balance": 0.0,
                              "lastdate": _d10(r.get("LASTDATE")) or None,
                              "cost": _num(r.get("PRIT_PARTCOSTNIS")),
                              "pdes": (r.get("PARTDES") or "")[:120], "synced_at": stamp}
        row["balance"] += _num(r.get("BALANCE")) or 0.0
        seen[k] = row
    rows = list(seen.values())
    if not rows:
        raise RuntimeError("PARTBAL returned no rows — bi_stock left untouched")
    for i in range(0, len(rows), 1000):
        sb_upsert("bi_stock?on_conflict=partname,warhs", rows[i:i + 1000])
    sb_delete("bi_stock?synced_at=lt." + urllib.parse.quote(stamp))
    with _ops_lock:
        _ops_cache["all"] = None
        _ops_cache["stock_at"] = dt.datetime.now(IL).strftime("%d.%m.%Y %H:%M")
    return len(rows)


def _ops_select_all(path: str, page: int = 1000):
    out, off = [], 0
    while True:
        chunk = sb_select(f"{path}&limit={page}&offset={off}") or []
        out += chunk
        if len(chunk) < page:
            return out
        off += page


def _ops_stock():
    stock, newest = {}, ""
    for r in _ops_select_all("bi_stock?select=partname,warhs,balance,pdes,cost,synced_at&order=partname.asc"):
        p = r["partname"]
        s = stock.setdefault(p, {"des": r.get("pdes") or "", "whd": {}, "sell": 0.0, "disp": 0.0, "kit": "", "cost": None})
        if r.get("cost") is not None:
            s["cost"] = max(float(r["cost"]), s["cost"] or 0.0)
        b = float(r.get("balance") or 0)
        s["whd"][r["warhs"]] = s["whd"].get(r["warhs"], 0.0) + b
        if r["warhs"] in OPS_SELL:
            s["sell"] += b
        elif r["warhs"] in OPS_DISP:
            s["disp"] += b
        newest = max(newest, r.get("synced_at") or "")
    return stock, newest


def _ops_family(p: str, f: str) -> str:
    if f:
        return f
    if p.startswith(("SS", "SY")):
        return "סט סלונים מחולל מק\"טים"
    if p.startswith(("SERV", "SHID")):
        return "שירות"
    return ""


def _ops_ddmm(d) -> str:
    d = (d or "")[:10]
    return f"{d[8:10]}.{d[5:7]}.{d[:4]}" if len(d) == 10 else ""


def _ops_build():
    """כל מה שהמסך צריך, בצורה אחת. מחושב פעם ב-15 דקות או אחרי סנכרון מלאי."""
    stock, newest = _ops_stock()
    lines = sb_rpc("bi_ops_open_lines_j", {}) or []
    by_ord = {}
    for l in lines:
        by_ord.setdefault(l["ordname"], []).append(l)
    # הרכב מוצר: בן שמופיע עם האב באותה הזמנה, או בן עם יתרה במלאי
    bom = {}
    for o, ls in by_ord.items():
        parts = {(l.get("partname") or "").strip() for l in ls}
        for p in parts:
            m = re.match(r"^(.*?)-(\d+)$", p)
            if m and m.group(1) in parts:
                bom.setdefault(m.group(1), set()).add(p)
    for k in list(stock):
        m = re.match(r"^(.*?)-(\d+)$", k)
        if m:
            bom.setdefault(m.group(1), set()).add(k)
    kit = {}
    for parent, kids in bom.items():
        if parent in stock or not kids:
            continue
        kids = sorted(kids)
        whd = {w: min((stock[c]["whd"].get(w, 0.0) if c in stock else 0.0) for c in kids) for w in OPS_WH_NAME}
        detail = " | ".join(f"{c}: {int(stock[c]['sell']) if c in stock else 0}" for c in kids)
        stock[parent] = {"des": next((stock[c]["des"] for c in kids if c in stock), ""), "whd": whd,
                         "cost": sum((stock[c].get("cost") or 0.0) for c in kids if c in stock) or None,
                         "sell": min(stock[c]["sell"] if c in stock else 0.0 for c in kids),
                         "disp": min(stock[c]["disp"] if c in stock else 0.0 for c in kids), "kit": detail}
        kit[parent] = detail
    # שורות
    L = []
    for o, ls in by_ord.items():
        parts = {(l.get("partname") or "").strip() for l in ls}
        h = ls[0]
        for l in ls:
            p = (l.get("partname") or "").strip()
            if not p:
                continue
            f = _ops_family(p, l.get("family") or "")
            q = float(l.get("tquant") or 0)
            m = re.match(r"^(.*?)-(\d+)$", p)
            is_child = bool(m)
            parent = m.group(1) if m else p
            src = p if p in stock else (parent if (is_child and parent in stock) else "")
            L.append({"ord": o, "date": _ops_ddmm(h.get("ord_date")), "status": h.get("status") or "",
                      "branch": OPS_BR.get(h.get("branch") or "", h.get("branch") or ""),
                      "due": _ops_ddmm(h.get("due_date")), "due_iso": (h.get("due_date") or "")[:10],
                      "cust": h.get("cdes") or "", "agent": h.get("agent") or "",
                      "part": p, "pdes": l.get("pdes") or "", "fam": f, "qty": q, "price": float(l.get("qprice") or 0),
                      "is_child": is_child, "parent": parent, "parent_in_order": is_child and parent in parts,
                      "src": src})
    dem = {}
    for x in L:
        if x["is_child"] or x["qty"] > 100 or x["qty"] <= 0 or "מחולל" in x["fam"] or x["fam"] in OPS_NONSTOCK \
                or x["part"].startswith(("SERV", "SHID")):
            continue
        k = x["src"] or x["part"]
        d = dem.setdefault(k, {"qty": 0.0, "orders": set(), "pdes": x["pdes"], "fam": x["fam"]})
        d["qty"] += x["qty"]
        d["orders"].add(x["ord"])

    def verdict(x):
        f = x["fam"]
        if "מחולל" in f:
            return "ייצור לפי הזמנה"
        if f in OPS_NONSTOCK or x["part"].startswith(("SERV", "SHID")):
            return "לא מוצר"
        if x["qty"] <= 0:
            return "שורת קיזוז"
        if x["qty"] > 100:
            return "כמות חריגה"
        if x["is_child"] and x["parent_in_order"]:
            return "חלק מהמוצר"
        if x["is_child"]:
            return "חלק בודד"
        s = stock.get(x["src"]) if x["src"] else None
        if not s or s["sell"] <= 0:
            return "אין במלאי"
        need = dem.get(x["src"], {}).get("qty", 0)
        return "יש במלאי" if s["sell"] >= need else "חלקי"
    for x in L:
        x["v"] = verdict(x)
    # לפי מוצר
    skus = []
    for k, d in dem.items():
        s = stock.get(k)
        sell = s["sell"] if s else 0.0
        st = "אין במלאי" if sell <= 0 else ("יש במלאי - מכסה הכל" if sell >= d["qty"] else "חלקי")
        whd = s["whd"] if s else {}
        skus.append({"sku": k, "des": d["pdes"] or (s["des"] if s else ""), "fam": d["fam"], "ordered": int(d["qty"]),
                     "orders": len(d["orders"]), "stock": int(sell), "disp": int(s["disp"]) if s else 0,
                     "status": st, "kit": kit.get(k, ""),
                     "wh": {OPS_WH_NAME.get(w, w): int(b) for w, b in whd.items() if b}})
    # לפי הזמנה
    orders = {}
    for x in L:
        o = orders.setdefault(x["ord"], {"ord": x["ord"], "status": x["status"], "branch": x["branch"],
                                         "due": x["due"], "due_iso": x["due_iso"], "date": x["date"],
                                         "cust": x["cust"], "agent": x["agent"], "lines": 0, "missing": [], "partial": []})
        o["lines"] += 1
        tag = f"{x['part']} {x['pdes']} ×{int(x['qty'])}"
        if x["v"] == "אין במלאי":
            o["missing"].append(tag)
        elif x["v"] == "חלקי":
            o["partial"].append(tag)
    blocked = sorted([o for o in orders.values() if o["missing"]], key=lambda o: o["due_iso"] or "9999")
    partial = sorted([o for o in orders.values() if o["partial"] and not o["missing"]], key=lambda o: o["due_iso"] or "9999")
    status_count = {}
    for o in orders.values():
        status_count[o["status"]] = status_count.get(o["status"], 0) + 1
    # כל ההזמנות הפתוחות בצורה קצרה — לדריל מהסטטוסים ומהאריחים (הבקשה, 2.11.2026)
    orders_all = sorted([{"ord": o["ord"], "status": o["status"], "branch": o["branch"], "due": o["due"],
                          "due_iso": o["due_iso"], "cust": o["cust"], "miss": len(o["missing"]), "part": len(o["partial"])}
                         for o in orders.values()], key=lambda o: o["due_iso"] or "9999")
    # מלאי לפי מחסן
    wh_tot = {}
    stock_rows = []
    for p, s in stock.items():
        if p in kit:
            continue
        for w, b in s["whd"].items():
            t = wh_tot.setdefault(w, {"skus": 0, "units": 0.0})
            t["skus"] += 1 if b else 0
            t["units"] += b
        stock_rows.append({"sku": p, "des": s["des"], "total": int(s["sell"]), "disp": int(s["disp"]),
                           "wh": {OPS_WH_NAME.get(w, w): int(b) for w, b in s["whd"].items() if b}})
    stock_rows.sort(key=lambda r: -(r["total"] + r["disp"]))
    warehouses = [{"code": w, "name": OPS_WH_NAME.get(w, w), "skus": t["skus"], "units": int(t["units"]),
                   "kind": "למכירה" if w in OPS_SELL else ("תצוגה" if w in OPS_DISP else ("עודפים" if w in OPS_OUTLET else "אחר"))}
                  for w, t in wh_tot.items() if w in OPS_WH_NAME]
    # מלאי איטי ומת: ברמת מוצר (אב), מכירות מהענן (הזמנות, לא אספקות), עלות מפריוריטי כאומדן אפור.
    # ספים (ברירת מחדל עד שדורון מכריע, שאלה 376): מת = בלי מכירה 180 יום; איטי = בלי מכירה 90 יום
    # או מלאי ליותר מ-12 חודשי מכירה.
    fam_of = {r["partname"]: (r.get("family") or "") for r in _ops_select_all("bi_parts?select=partname,family&order=partname.asc")}
    sales = {s["parent"]: s for s in (sb_rpc("bi_ops_sales_by_part_j", {}) or [])}
    today = dt.datetime.now(IL).date()
    slow = []
    for p, s in stock.items():
        m = re.match(r"^(.*?)-(\d+)$", p)
        if m and m.group(1) in stock:
            continue                      # חלק של מוצר — נספר דרך האב
        f = _ops_family(p, fam_of.get(p, ""))
        if "מחולל" in f or f in OPS_NONSTOCK or p.startswith(("SERV", "SHID")):
            continue
        units = s["sell"] + s["disp"]
        if units <= 0:
            continue
        sl = sales.get(p) or {}
        last = (sl.get("last_sale") or "")[:10]
        days = (today - dt.date.fromisoformat(last)).days if last else None
        q365 = float(sl.get("q365") or 0)
        cover = round(s["sell"] / (q365 / 12.0), 1) if q365 > 0 and s["sell"] > 0 else None
        q90 = float(sl.get("q90") or 0)
        cover_days = int(round(s["sell"] / (q90 / 90.0))) if q90 > 0 else None   # לכמה ימים מספיק המלאי בקצב 90 הימים
        if days is None or days > 180:
            cls = "מת"
        elif days > 90 or (cover is not None and cover > 12):
            cls = "איטי"
        else:
            cls = "זז"
        cost = s.get("cost")
        slow.append({"sku": p, "des": s["des"], "fam": f, "sell": int(s["sell"]), "disp": int(s["disp"]),
                     "cost": round(cost) if cost else None, "value": round(s["sell"] * cost) if cost else None,
                     "last": _ops_ddmm(last), "days": days, "q90": int(float(sl.get("q90") or 0)),
                     "q180": int(float(sl.get("q180") or 0)), "q365": int(q365), "cover": cover, "cls": cls,
                     "cover_days": cover_days})
    slow.sort(key=lambda r: -(r["value"] or 0))
    # התראות (הבקשה 2.11.2026): הזמנות חסרות עם אספקה תוך 7 ימים (כולל מה שכבר באיחור),
    # ומוצרים שנגמרים — המלאי למכירה מספיק לפחות מ-30 יום בקצב 90 הימים האחרונים (סף זמני, שאלה 379).
    soon_iso = (today + dt.timedelta(days=7)).isoformat()
    alert_soon = [o for o in blocked if o["due_iso"] and o["due_iso"] <= soon_iso]
    alert_runout = sorted([r for r in slow if r["cover_days"] is not None and r["cover_days"] < 30 and r["q90"] >= 3],
                          key=lambda r: r["cover_days"])
    alerts = {"soon": alert_soon, "runout": alert_runout, "n": len(alert_soon) + len(alert_runout)}
    # פרטים לדריל (לא נשלחים ב-/all): שורות כל הזמנה, ומלאי + הזמנות לכל מק"ט
    detail_orders = {}
    for x in L:
        s = stock.get(x["src"]) if x["src"] else None
        detail_orders.setdefault(x["ord"], []).append(
            {"part": x["part"], "pdes": x["pdes"], "fam": x["fam"], "qty": int(x["qty"]), "price": round(x["price"]),
             "v": x["v"], "src": x["src"], "sell": int(s["sell"]) if s else None, "disp": int(s["disp"]) if s else None,
             "wh": {OPS_WH_NAME.get(w, w): int(b) for w, b in (s["whd"] if s else {}).items() if b},
             "kit": (s.get("kit") or "") if s else ""})
    detail_skus = {}
    for x in L:
        k = x["src"] or x["part"]
        if x["is_child"] or x["v"] in ("ייצור לפי הזמנה", "לא מוצר", "שורת קיזוז"):
            continue
        d = detail_skus.setdefault(k, [])
        d.append({"ord": x["ord"], "status": x["status"], "branch": x["branch"], "due": x["due"], "due_iso": x["due_iso"],
                  "cust": x["cust"], "qty": int(x["qty"]), "v": x["v"]})
    with _ops_lock:
        _ops_cache["_orders"] = {k: {"h": orders.get(k), "lines": v} for k, v in detail_orders.items()}
        _ops_cache["_skus"] = {k: sorted(v, key=lambda r: r["due_iso"] or "9999") for k, v in detail_skus.items()}
        _ops_cache["_stock_all"] = {k: {"sell": int(s["sell"]), "disp": int(s["disp"]), "kit": s.get("kit") or "",
                                        "wh": {OPS_WH_NAME.get(w, w): int(b) for w, b in s["whd"].items() if b}}
                                    for k, s in stock.items()}
    as_of = _ops_cache.get("stock_at")
    if not as_of and newest:
        try:
            as_of = dt.datetime.fromisoformat(newest.replace("Z", "+00:00")).astimezone(IL).strftime("%d.%m.%Y %H:%M")
        except Exception:
            as_of = newest[:16].replace("T", " ")
    return {"as_of": as_of, "warehouses": sorted(warehouses, key=lambda w: -w["units"]),
            "skus": sorted(skus, key=lambda s: -(s["ordered"] - s["stock"])),
            "order_status": dict(sorted(status_count.items(), key=lambda kv: -kv[1])),
            "orders_total": len(orders), "orders_blocked": len(blocked), "orders_partial": len(partial),
            "blocked": blocked, "partial_orders": partial, "orders_all": orders_all, "stock": stock_rows, "stock_skus": len(stock_rows),
            "slow": slow, "alerts": alerts}


def _ops_docs(days: int = 7):
    lo = (dt.datetime.now(IL).date() - dt.timedelta(days=days)).isoformat()
    j = _pri_get("DOCUMENTS_T?$select=CURDATE,DOCNO,WARHSNAME,WARHSDES,TOWARHSNAME,TOWARHSDES,STATDES,TOTQUANT,UDATE,ORDNAME"
                 f"&$filter=CURDATE%20ge%20{lo}T00:00:00%2B02:00")
    return [{"date": _d10(d.get("CURDATE")), "doc": d.get("DOCNO") or "", "from": d.get("WARHSDES") or "",
             "to": d.get("TOWARHSDES") or "", "qty": int(_num(d.get("TOTQUANT")) or 0),
             "status": d.get("STATDES") or "", "ord": d.get("ORDNAME") or ""} for d in j.get("value", [])]


def _ops_all():
    now = time.time()
    with _ops_lock:
        fresh = _ops_cache["all"] is not None and now - _ops_cache["at"] < REFRESH_MINUTES * 60
        if fresh:
            return _ops_cache["all"]
    data = _ops_build()
    try:
        with _ops_lock:
            if _ops_cache["docs"] is None or now - _ops_cache["docs_at"] > 900:
                _ops_cache["docs"] = _ops_docs()
                _ops_cache["docs_at"] = now
            data["docs"] = _ops_cache["docs"]
    except Exception as e:
        data["docs"] = []
        data["docs_err"] = repr(e)[:200]
    with _ops_lock:
        _ops_cache["all"] = data
        _ops_cache["at"] = now
    return data


def ops_morning_alert(today) -> dict:
    """רשימת הבוקר של ינשוף גיבור: שורה אחת ב-bi_alerts (הפס האדום + דחיפה לטלפון דרך ה-cron),
    מפתח יומי כדי שתהיה דחיפה חדשה כל בוקר; של אתמול נסגרת."""
    d = _ops_all()
    a = d.get("alerts") or {}
    soon, run = a.get("soon") or [], a.get("runout") or []
    late = [o for o in soon if o["due_iso"] < today.isoformat()]
    body = (f"{len(soon)} הזמנות עם מוצר חסר ואספקה תוך 7 ימים ({len(late)} כבר באיחור) · "
            f"{len(run)} מוצרים שהמלאי שלהם נגמר תוך פחות מ-30 יום. הרשימה: /ops#alerts")
    now = dt.datetime.now(IL).isoformat()
    key = "ops_morning_" + today.isoformat()
    try:
        sb_patch("bi_alerts?key=eq.ops_morning_" + (today - dt.timedelta(days=1)).isoformat() + "&closed_at=is.null",
                 {"closed_at": now})
    except Exception as e:
        print("ops-morning close-yesterday failed:", repr(e)[:200], flush=True)
    # ל-bi_alerts אין מפתח ייחודי על key (אומת 2.11.2026: upsert on_conflict=key מחזיר 400) —
    # לכן: אם יש כבר שורה של היום, מעדכנים אותה; אחרת מוסיפים.
    have = sb_select("bi_alerts?select=id&key=eq." + urllib.parse.quote(key) + "&limit=1") or []
    row = {"kind": "ops", "title": "ינשוף גיבור — רשימת הבוקר", "body": body, "opened_at": now,
           "last_seen_at": now, "closed_at": None, "ack_at": None}
    if have:
        sb_patch("bi_alerts?id=eq." + str(have[0]["id"]), row)
    else:
        sb_insert("bi_alerts", dict(row, key=key))
    return {"key": key, "body": body}


@app.get("/ops")
def ops_page(request: Request):
    """ינשוף גיבור — הבעלים ודב (2.11.2026)."""
    if not _logged_in(request):
        return RedirectResponse("/login", status_code=303)
    if not _can_ops(request):
        return RedirectResponse("/", status_code=303)
    try:
        with open(os.path.join(HERE, "ops.html"), encoding="utf-8") as f:
            html = f.read()
    except Exception:
        return HTMLResponse("<div dir='rtl' style='font-family:sans-serif;padding:40px'>המסך לא נמצא.</div>",
                            status_code=404)
    if not _ops_owner(request):
        html = _OWNER_BLOCK.sub("", html)      # הסברים, אפיון ושאלות — לבעלים בלבד
    if _dov_preview(request):
        html = html.replace("</head>", _keren_bar(request) + "\n</head>", 1)
    html = html.replace("</head>", _owl_menu(request) + chr(10) + "</head>", 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache, must-revalidate"})


@app.get("/api/ops/all")
def api_ops_all(request: Request, fresh: int = 0):
    if not _logged_in(request) or not _can_ops(request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        if fresh:
            with _ops_lock:
                _ops_cache["all"] = None
        return JSONResponse(_ops_all())
    except Exception as e:
        return JSONResponse({"error": repr(e)[:300]}, status_code=500)


@app.get("/api/ops/order")
def api_ops_order(request: Request, ord: str = ""):
    """דריל להזמנה אחת: כותרת + כל השורות עם מצב המלאי של כל שורה."""
    if not _logged_in(request) or not _can_ops(request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        _ops_all()
        d = (_ops_cache.get("_orders") or {}).get(ord.strip())
        return JSONResponse(d or {"error": "ההזמנה לא נמצאה בין ההזמנות הפתוחות"})
    except Exception as e:
        return JSONResponse({"error": repr(e)[:300]}, status_code=500)


@app.get("/api/ops/sku")
def api_ops_sku(request: Request, sku: str = ""):
    """דריל למוצר אחד: מלאי לפי מחסן + ההזמנות הפתוחות שצריכות אותו."""
    if not _logged_in(request) or not _can_ops(request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        _ops_all()
        k = sku.strip()
        st = (_ops_cache.get("_stock_all") or {}).get(k)
        ords = (_ops_cache.get("_skus") or {}).get(k) or []
        if st is None and not ords:
            return JSONResponse({"error": "אין יתרה ואין הזמנות פתוחות למק\"ט הזה"})
        return JSONResponse({"stock": st, "orders": ords})
    except Exception as e:
        return JSONResponse({"error": repr(e)[:300]}, status_code=500)


@app.post("/api/ops/morning")
def api_ops_morning(request: Request):
    """רשימת הבוקר עכשיו (לבעלים): אותה התראה שה-07:30 שולח."""
    if not _logged_in(request) or not _ops_owner(request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        return JSONResponse(ops_morning_alert(dt.datetime.now(IL).date()))
    except Exception as e:
        return JSONResponse({"error": repr(e)[:300]}, status_code=500)


@app.post("/api/ops/sync")
def api_ops_sync(request: Request):
    """משיכת מלאי מפריוריטי עכשיו (לא מחכים לרבע השעה)."""
    if not _logged_in(request) or not _can_ops(request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        n = sync_stock()
        return JSONResponse({"ok": True, "rows": n, "at": _ops_cache.get("stock_at")})
    except Exception as e:
        return JSONResponse({"error": repr(e)[:300]}, status_code=500)


# ---------- /calls: וואטסאפ וטלפון לפי סניף (דורון, 3.12.2026) ----------
# הנתונים נבנים בשרת מ-bi_calls ומ-bi_glassix_sales (calls_board.build) ונשמרים בזיכרון 5 דקות.
# כשהעותק ישן המסך מקבל אותו מיד והבנייה רצה ברקע, כך שאף אחד לא מחכה לה חוץ מהראשון אחרי הפעלה.
_calls_board = {"body": None, "gz": None, "at": 0.0, "err": None, "hours": None, "hours_at": 0.0}
_calls_board_lock = threading.Lock()
CALLS_BOARD_TTL = 300
CALLS_HOURS_TTL = 3600


def _calls_hours():
    """שעות הסניפים נקראות מהאתר (דורון, 3.12.2026: לא לקבע בקוד), פעם בשעה לכל היותר. קריאה
    שנכשלה לא ממציאה שעות: נשארים עם הקריאה האחרונה שהצליחה (שמורה ב-bi_site_hours, כדי שתשרוד
    הפעלה מחדש), והתאריך שלה הוא זה שמוצג במסך."""
    c, now = _calls_board, time.time()
    if c["hours"] and now - c["hours_at"] < CALLS_HOURS_TTL:
        return c["hours"]
    try:
        h = cb.site_hours(IL)
        c["hours"], c["hours_at"] = h, now
        try:
            sb_upsert("bi_site_hours?on_conflict=id",
                      [{"id": 1, "data": h, "checked_at": dt.datetime.now(dt.timezone.utc).isoformat()}])
        except Exception as e:
            print("site-hours save failed:", repr(e)[:200], flush=True)
        return h
    except Exception as e:
        print("site-hours read failed:", repr(e)[:200], flush=True)
    if not c["hours"]:
        try:
            r = sb_select("bi_site_hours?select=data&id=eq.1")
            if r:
                c["hours"] = r[0]["data"]
        except Exception as e:
            print("site-hours load failed:", repr(e)[:200], flush=True)
    if c["hours"]:
        c["hours_at"] = now            # האתר לא נקרא: מנסים שוב בעוד שעה, לא בכל בנייה
    return c["hours"]


def _calls_board_fill():
    try:
        today = dt.datetime.now(IL).date()
        d0 = (today.replace(day=1) - dt.timedelta(days=1)).replace(day=1)   # מהראשון של החודש הקודם: כל מה שבורר התקופה מציע
        shift = _calls_hours()
        if not shift:
            raise RuntimeError("שעות הסניפים לא נקראו מהאתר ואין קריאה שמורה")
        src = sb_rpc("bi_calls_board_src", {"p_from": d0.isoformat()}) or {}
        data = cb.build(src, shift, IL, d0, today)
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        _calls_board.update(body=body, gz=gzip.compress(body, 6), at=time.time(), err=None)
    except Exception as e:
        _calls_board["err"] = repr(e)[:300]
        print("calls-board build failed:", repr(e)[:300], flush=True)
        if not _calls_board["body"]:
            raise


def _calls_board_get(force=False):
    c = _calls_board
    if c["body"] and not force:
        if time.time() - c["at"] < CALLS_BOARD_TTL:
            return c
        if _calls_board_lock.acquire(blocking=False):      # ישן: מחזירים מה שיש, ובונים ברקע
            def _bg():
                try:
                    _calls_board_fill()
                except Exception:
                    pass
                finally:
                    _calls_board_lock.release()
            threading.Thread(target=_bg, daemon=True).start()
        return c
    with _calls_board_lock:
        if force or not c["body"] or time.time() - c["at"] >= CALLS_BOARD_TTL:
            _calls_board_fill()
    return c


@app.get("/calls")
def calls_page(request: Request):
    """וואטסאפ וטלפון לפי סניף — מי שרשאי לפי _can_calls. ההסברים על שיטת הספירה: לדורון בלבד."""
    if not _logged_in(request):
        return RedirectResponse("/login", status_code=303)
    if not _can_calls(request):
        return RedirectResponse("/", status_code=303)
    try:
        with open(os.path.join(HERE, "calls.html"), encoding="utf-8") as f:
            html = f.read()
    except Exception:
        return HTMLResponse("<div dir='rtl' style='font-family:sans-serif;padding:40px'>המסך לא נמצא.</div>",
                            status_code=404)
    if not (_is_doron(request) and not request.cookies.get(PREVIEW_COOKIE, "")):   # גם לא כשדורון רואה כמו רום, דב או שרון
        html = _OWNER_BLOCK.sub("", html)
    html = html.replace("</head>", _owl_menu(request, rom=True) + chr(10) + "</head>", 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache, must-revalidate"})


@app.get("/api/calls/board")
def api_calls_board(request: Request, fresh: int = 0):
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    if not _can_calls(request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        c = _calls_board_get(force=bool(fresh) and _is_doron(request))
    except Exception as e:
        return JSONResponse({"error": "build", "detail": repr(e)[:200]}, status_code=503)
    hdr = {"Cache-Control": "no-store", "Vary": "Accept-Encoding"}
    if "gzip" in (request.headers.get("accept-encoding") or "").lower():
        hdr["Content-Encoding"] = "gzip"
        return Response(content=c["gz"], media_type="application/json", headers=hdr)
    return Response(content=c["body"], media_type="application/json", headers=hdr)


@app.get("/api/calls/status")
def api_calls_status(request: Request):
    """מצב משיכת השיחות מווייסנטר — לבעלים בלבד. משמש לבדיקה אחרי הקוד הראשון ולמוקאפ:
    כמה שיחות, מאיזה יום, אילו שלוחות קיימות ומי יושב עליהן (representative/department)."""
    if not _is_admin(request):
        return JSONResponse({"error": "auth"}, status_code=403)
    out = {"enabled": bool(VOICENTER_API_CODE), "last_calls": _state["last_calls"],
           "last_err": _calls_state["last_err"], "backfill": _calls_state["backfill"],
           "backfill_err": _calls_state["backfill_err"]}
    try:
        out["db"] = sb_rpc("bi_calls_status", {})
    except Exception as e:
        out["db_err"] = repr(e)[:200]
    return JSONResponse(out)


@app.post("/api/calls/pull")
def api_calls_pull(request: Request, hours: int = 24):
    """משיכה ידנית של השעות האחרונות (ברירת מחדל 24, עד 168) — לבדיקה הראשונה אחרי הקוד."""
    if not _is_admin(request):
        return JSONResponse({"error": "auth"}, status_code=403)
    if not VOICENTER_API_CODE:
        return JSONResponse({"ok": False, "reason": "אין קוד גישה (VOICENTER_API_CODE)"}, status_code=404)
    hours = max(1, min(int(hours or 24), 168))
    now = dt.datetime.now(dt.timezone.utc)
    try:
        n = sync_calls_window("manual", now - dt.timedelta(hours=hours), now + dt.timedelta(minutes=5))
        _state["last_calls"] = now.astimezone(IL).strftime("%d.%m.%Y %H:%M")
        return JSONResponse({"ok": True, "rows": n, "hours": hours})
    except vc.VoicenterError as e:
        return JSONResponse({"ok": False, "reason": "%s (%s)" % (e.desc, e.number)}, status_code=502)
    except Exception as e:
        return JSONResponse({"ok": False, "reason": repr(e)[:200]}, status_code=502)


@app.post("/api/refresh")
def api_refresh(request: Request):
    if not _logged_in(request):
        return JSONResponse({"error": "auth"}, status_code=401)
    if time.time() - _state["last_manual"] < 60:
        return JSONResponse({"ok": False, "reason": "rate"}, status_code=429)
    _state["last_manual"] = time.time()
    today = dt.datetime.now(IL).date()
    try:
        sync_window("manual", today - dt.timedelta(days=1), today)
        rc_ok = True
        try:
            sync_receipts_window("manual", today - dt.timedelta(days=1), today)
        except Exception as e:
            rc_ok = False
            print("receipts manual-sync failed:", repr(e)[:300], flush=True)
        if ANTHROPIC_KEY:
            try:
                _scan_pending_transfers()
            except Exception as e:
                print("pending-transfers manual scan failed:", repr(e)[:300], flush=True)
        return JSONResponse({"ok": True, "last_sync": _state["last_sync"],
                             "receipts_ok": rc_ok})
    except Exception as e:
        return JSONResponse({"ok": False, "reason": repr(e)[:200]}, status_code=502)
