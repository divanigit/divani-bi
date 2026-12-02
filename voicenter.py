"""ווייסנטר (Voicenter) — משיכת רשומות שיחות (CDR) לינשוף.

דורון, 2.12.2026: "חיבור של הינשוף למרכזייה — דשבורד שייתן חיווי כמה שיחות נכנסות
ויוצאות מכל סניף ולכל שלוחה."

הקובץ הזה מדבר רק עם ווייסנטר ומתרגם רשומה שלהם לשורה של bi_calls. הכתיבה למסד
נשארת ב-app.py (sync_calls_window), כדי שאפשר יהיה לבדוק את התרגום בלי מסד ובלי קוד.

תיעוד (נקרא 2.12.2026 מהעותק devwww.voicenter.com/API/Call-Log — האתר הראשי החזיר
שגיאת SSL): POST https://api.voicenter.com/hub/cdr/ עם code, fromdate/todate ב-GMT,
עד 10,000 רשומות לבקשה, עד 30 בקשות בדקה (מומלץ אחת ל-5 שניות), רק מכתובת IP
מאושרת. אין דפדוף: כשחלון מחזיר 10,000 — מפצלים אותו לשניים.

מספרי טלפון של לקוחות לא נשמרים גולמיים: md5 של 9 הספרות האחרונות (כמו
bi_customers.phones_h) + 4 ספרות אחרונות לזיהוי בעין. שלוחות פנימיות נשמרות כמו שהן.
"""
import datetime as dt
import hashlib
import json
import re
import time
import urllib.error
import urllib.request

CDR_URL = "https://api.voicenter.com/hub/cdr/"
MAX_HITS = 10000              # תקרת ווייסנטר לבקשה אחת
MIN_GAP_SEC = 2.2             # 30 בדקה מותר; 2.2 שניות = 27 בדקה, עם שוליים
MIN_SPLIT = dt.timedelta(minutes=5)

FIELDS = ["CallID", "Date", "DateEpoch", "Type", "CdrType", "DialStatus",
          "CallerNumber", "TargetNumber", "DID", "Callerextension", "Targetextension",
          "Duration", "RingTime", "QueueName", "RepresentativeName", "RepresentativeCode",
          "UserName", "UserId", "DepartmentName", "DepartmentId", "RecordURL", "Price",
          "TargetPrefixName", "CustomData"]

# CdrType → כיוון. לפי הרשימה בתיעוד:
#  1 Incoming Call · 8 Queue · 18 Click2IVR Incoming · 19 Click2Queue Incoming · 11 VoiceMail · 23 Auto forward
#  4 Extension Outgoing · 9/10 Click2Call · 14/15 ProductiveCall · 17 Click2IVR · 21/22 Attended
#  12 Callference · 13 XferCDR (העברה) · 2 CC · 16 Scrubber · 20 Fax
_IN = {1, 8, 11, 18, 19, 23}
_OUT = {4, 9, 10, 14, 15, 17, 21, 22}
ANSWERED = {"ANSWER", "VOICEMAIL"}   # VOICEMAIL = נענתה על ידי התא הקולי, לא על ידי אדם — נשמר בסטטוס

_last_call_at = 0.0


class VoicenterError(RuntimeError):
    def __init__(self, number, desc, http=None):
        super().__init__("voicenter error %s: %s" % (number, desc))
        self.number, self.desc, self.http = number, desc, http


def _throttle():
    global _last_call_at
    wait = MIN_GAP_SEC - (time.time() - _last_call_at)
    if wait > 0:
        time.sleep(wait)
    _last_call_at = time.time()


def _iso_utc(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_once(code: str, t_from: dt.datetime, t_to: dt.datetime, http=None) -> dict:
    """בקשה אחת. מחזירה את גוף התשובה (dict). זורקת VoicenterError על ERROR_NUMBER != 0."""
    body = json.dumps({"code": code, "fromdate": _iso_utc(t_from), "todate": _iso_utc(t_to),
                       "fields": FIELDS, "sort": [{"field": "Date", "order": "asc"}]}).encode("utf-8")
    _throttle()
    if http is None:
        req = urllib.request.Request(CDR_URL, data=body, method="POST",
                                     headers={"Content-Type": "application/json", "Accept": "application/json",
                                              # קלאודפלייר שלפני ה-API מחזיר 403 ריק ל-User-Agent של urllib
                                              # (נבדק 2.12.2026: curl עבר, urllib נחסם). שם ברור במקום.
                                              "User-Agent": "divani-owl/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                j = json.loads(raw.decode("utf-8"))
            except Exception:
                raise VoicenterError(e.code, raw[:200].decode("utf-8", "replace"), http=e.code)
            raise VoicenterError(j.get("ERROR_NUMBER", e.code), j.get("ERROR_DESCRIPTION", ""), http=e.code)
    else:
        raw = http(body)
    j = json.loads(raw.decode("utf-8")) if isinstance(raw, (bytes, bytearray)) else raw
    if int(j.get("ERROR_NUMBER", 0) or 0) != 0:
        raise VoicenterError(j.get("ERROR_NUMBER"), j.get("ERROR_DESCRIPTION", ""))
    return j


def fetch_range(code: str, t_from: dt.datetime, t_to: dt.datetime, http=None, log=print) -> list:
    """כל הרשומות בחלון. חלון שמחזיר את התקרה מתפצל לשניים, עד 5 דקות."""
    j = fetch_once(code, t_from, t_to, http=http)
    rows = j.get("CDR_LIST") or []
    total = int(j.get("TOTAL_HITS") or len(rows))
    # מפצלים רק כשהגענו לתקרה הקשה. לא לפי TOTAL_HITS לבדו: אם ווייסנטר סופרים שם
    # משהו שלא חוזר ברשימה, פיצול לפי זה היה יורד עד 5 דקות על כל חלון — אלפי בקשות.
    if len(rows) >= MAX_HITS:
        if t_to - t_from <= MIN_SPLIT:
            log("voicenter: window %s..%s has %d > %d rows and cannot split further — keeping first %d"
                % (_iso_utc(t_from), _iso_utc(t_to), total, MAX_HITS, len(rows)))
            return rows
        mid = t_from + (t_to - t_from) / 2
        return fetch_range(code, t_from, mid, http=http, log=log) + fetch_range(code, mid, t_to, http=http, log=log)
    return rows


# ---------- תרגום רשומה ----------

def phone_h(num) -> str:
    d = re.sub(r"\D", "", str(num or ""))
    return hashlib.md5(d[-9:].encode()).hexdigest() if len(d) >= 7 else ""


def _tail(num) -> str:
    d = re.sub(r"\D", "", str(num or ""))
    return d[-4:] if len(d) >= 7 else ""


def _is_ext(s) -> bool:
    """שלוחה = מזהה SIP קצר (לא מספר טלפון). ווייסנטר שמים שם קוד SIP, לא ספרות בלבד."""
    s = str(s or "")
    d = re.sub(r"\D", "", s)
    return bool(s) and (len(d) < 7 or not d.isdigit() or len(s) != len(d))


def direction(cdr) -> str:
    try:
        t = int(cdr.get("CdrType") or 0)
    except Exception:
        t = 0
    ce, te = cdr.get("Callerextension") or "", cdr.get("Targetextension") or ""
    if ce and te:
        return "internal"
    if t in _IN:
        return "in"
    if t in _OUT:
        return "out"
    if t == 13:
        return "transfer"
    return "other"


def _ts(cdr):
    e = cdr.get("DateEpoch")
    if e:
        try:
            return dt.datetime.fromtimestamp(int(e), tz=dt.timezone.utc)
        except Exception:
            pass
    s = str(cdr.get("Date") or "").strip()
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return dt.datetime.strptime(s, fmt).replace(tzinfo=dt.timezone.utc)
        except Exception:
            continue
    return None


def to_row(cdr: dict, il_tz) -> dict | None:
    """רשומת ווייסנטר → שורת bi_calls. None אם אין מזהה או זמן."""
    cid = str(cdr.get("CallID") or "").strip()
    ts = _ts(cdr)
    if not cid or ts is None:
        return None
    dirn = direction(cdr)
    ce, te = cdr.get("Callerextension") or "", cdr.get("Targetextension") or ""
    ext = ce if dirn in ("out", "internal") else te      # השלוחה "שלנו" בשיחה
    caller, target = cdr.get("CallerNumber"), cdr.get("TargetNumber")
    status = str(cdr.get("DialStatus") or "").upper()

    def _n(v):
        try:
            return int(float(v))
        except Exception:
            return None

    local = ts.astimezone(il_tz)
    return {
        "call_id": cid,
        "ts": ts.isoformat(),
        "day": local.date().isoformat(),
        "hour": local.hour,
        "direction": dirn,
        "cdr_type": _n(cdr.get("CdrType")),
        "type_name": cdr.get("Type") or None,
        "status": status or None,
        "answered": status in ANSWERED,
        "ext": ext or None,
        "caller_ext": ce or None,
        "target_ext": te or None,
        "caller_h": None if _is_ext(caller) else (phone_h(caller) or None),
        "caller_tail": None if _is_ext(caller) else (_tail(caller) or None),
        "target_h": None if _is_ext(target) else (phone_h(target) or None),
        "target_tail": None if _is_ext(target) else (_tail(target) or None),
        "did": cdr.get("DID") or None,
        "queue": cdr.get("QueueName") or None,
        "representative": cdr.get("RepresentativeName") or cdr.get("UserName") or None,
        "department": cdr.get("DepartmentName") or None,
        "ring_sec": _n(cdr.get("RingTime")),
        "talk_sec": _n(cdr.get("Duration")),
        "price_agorot": _n(cdr.get("Price")),
        "record_url": cdr.get("RecordURL") or None,
        "country": cdr.get("TargetPrefixName") or None,
        # שרשרת: שיחה אחת של לקוח = כמה רשומות (כניסה ל-IVR → "מעגל מכירות" → תור הסניף).
        # נבדק 2.12.2026 על 72 שעות: 358 רשומות תור מצביעות על תור קודם שפג (TIMEOUT).
        "orig_id": ((cdr.get("CustomData") or {}).get("OriginalIvrUniqueID") or None)
                   if isinstance(cdr.get("CustomData"), dict) else None,
    }
