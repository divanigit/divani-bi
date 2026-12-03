# -*- coding: utf-8 -*-
"""המסך "וואטסאפ וטלפון לפי סניף" (/calls) — בניית הנתונים. דורון, 3.12.2026: "תשריש את זה כבר אל תוך
הינשוף כדי שיוכלו להתחיל לעבוד עם זה".

הקובץ הזה הוא המקור היחיד לכללי הספירה של המסך. הוא הועתק מהסקריפט שבנה את הדף הנפרד
(cloud/mockups/calls_simple_src/build_calls_v2.py) ונבדק מולו מספר מול מספר לפני העלייה.

מה נספר, ומי קבע:
- "לקוחות כתבו בוואטסאפ" = פניות וואטסאפ בגלאסיקס שבהן הלקוח כתב לפחות הודעה אחת, לפי שעת ההודעה הראשונה.
- "נציג התקשר אליהם" = שיחה יוצאת כלשהי (מכל שלוחה) למספר של הלקוח אחרי ההודעה הראשונה שלו, בלי הגבלת זמן
  (דורון, 3.12.2026). המהירות = הדקות מההודעה הראשונה עד השיחה הראשונה.
- "לקוחות התקשרו לסניף" = שיחה נכנסת שהלקוח בחר בה סניף בנתב (התור הראשון בשרשרת השיחה).
- "לקוח חדש" = המספר לא הופיע בגלאסיקס אף פעם לפני כן, בשום ערוץ. ההגדרה עוד לא אושרה (שאלה 12).
- מי בגלאסיקס שייך לאיזה סניף (AGBR) נגזר ממי שחייג ללקוחות של כל חשבון. עוד לא אושר (שאלה 10).

אין כאן מספרי טלפון: רק גיבוב (phone_h) ו-4 ספרות אחרונות, כפי שאושר.
"""
import collections
import datetime as dt
import html as _html
import os
import re
import urllib.request

BR = ['ראשון', 'נתניה', 'ירושלים', 'בית שמש', 'חיפה']
QBR = {'חנות ראשון': 'ראשון', 'חנות נתניה': 'נתניה', 'סניף ירושליים': 'ירושלים',
       'סניף בית שמש': 'בית שמש', 'סניף חיפה': 'חיפה'}
AGBR = {'סניף ראשון לציון': 'ראשון', 'סניף ירושלים': 'ירושלים', 'דניאל בפיא': 'ירושלים',
        'סניף בית שמש': 'בית שמש', 'סניף חיפה': 'חיפה',
        'טל אנשר כהן': 'נתניה', 'עדן סיידוף': 'נתניה', 'עידן פרנקו': 'נתניה', 'עידו אהרון': 'נתניה',
        'אביב שירזי': 'נתניה', 'עמית טמיר': 'נתניה'}
CIRCLE = 'מעגל מכירות'

_CK = ('call_id', 'ts', 'direction', 'cdr_type', 'answered', 'target_h', 'caller_h', 'target_tail',
       'caller_tail', 'queue', 'representative', 'orig_id', 'talk_sec', 'record_url')
_GK = ('ticket', 'phone_h', 'opened', 'first_cust', 'agent', 'n_cust', 'n_agent', 'is_new')
_FRAC = re.compile(r'\.(\d+)')


def _ts(s):
    """ISO מהמסד. שברי שנייה מגיעים באורך משתנה, ופייתון ישן מ-3.11 לא קורא אותם."""
    s = s.replace('Z', '+00:00').replace(' ', 'T')
    m = _FRAC.search(s)
    if m:
        s = s[:m.start()] + '.' + (m.group(1) + '000000')[:6] + s[m.end():]
    return dt.datetime.fromisoformat(s)


def rep_branch(rep):
    r = rep or ''
    if not r.startswith('טלפון סניף'):
        return None
    for key, b in (('ראשלצ', 'ראשון'), ('נתניה', 'נתניה'), ('ירושלים', 'ירושלים'),
                   ('בית שמש', 'בית שמש'), ('חיפה', 'חיפה')):
        if key in r:
            return b
    return None


def short(rep):
    return ' '.join((rep or '').replace('טלפון סניף', '').split())


# ---------------------------------------------------------------- שעות הסניפים, מהאתר
HOURS_URL = 'https://vdivani.co.il/branches/'
_RNG = r'(\d{1,2}):(\d{2})\s*[-–]\s*(\d{1,2}):(\d{2})'
_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
       'Chrome/126.0 Safari/537.36')


class HoursError(Exception):
    pass


def _mm(m, i):
    return int(m.group(i)) * 60 + int(m.group(i + 1))


def site_hours(tz, timeout=30):
    """שעות הפתיחה מ-vdivani.co.il/branches (דורון, 3.12.2026: לא לקבע בקוד). תום משמרת = הסניף
    שנסגר הכי מאוחר, תחילת משמרת = הסניף שנפתח הכי מוקדם. דף שהשתנה מרים שגיאה — לא מנחשים."""
    req = urllib.request.Request(HOURS_URL, headers={'User-Agent': _UA})
    raw = urllib.request.urlopen(req, timeout=timeout).read().decode('utf-8', 'replace')
    t = re.sub(r'<script.*?</script>|<style.*?</style>', ' ', raw, flags=re.S)
    t = ' '.join(_html.unescape(re.sub(r'<[^>]+>', ' ', t)).split())
    br = {}
    for m in re.finditer(r'סניף\s+([^:]{2,40}?)\s+טלפון:.{0,40}?שעות פעילות:\s*(.{0,160}?)כתובת', t):
        name, body = m.group(1).strip(), m.group(2)
        wk = re.search(r"א['׳]?\s*-\s*ה['׳]?\s*" + _RNG, body)
        fr = re.search(r"(?:ימי ו['׳]|ימי שישי)[^0-9]*" + _RNG, body)
        sa = re.search(r'מוצ"ש\s*' + _RNG, body)
        if wk and fr and sa:
            br[name] = {'wk': [_mm(wk, 1), _mm(wk, 3)], 'fri': [_mm(fr, 1), _mm(fr, 3)],
                        'sat': [_mm(sa, 1), _mm(sa, 3)]}
    if len(br) < 5:
        raise HoursError('site hours: only %d branches with full hours on %s (expected 5)' % (len(br), HOURS_URL))
    out = {k: [min(b[k][0] for b in br.values()), max(b[k][1] for b in br.values())] for k in ('wk', 'fri', 'sat')}
    out['branches'] = br
    out['checked'] = dt.datetime.now(tz).strftime('%d.%m.%Y %H:%M')
    out['src'] = HOURS_URL
    return out


# ---------------------------------------------------------------- הנתונים של המסך
def build(src, shift, tz, d0, today):
    """src = תשובת bi_calls_board_src (שיחות ופניות כמערכים). d0 = היום הראשון שמוצג.
    מחזיר את אותו מבנה שהדף הנפרד קיבל: אירועים ברמת שיחה ופנייה, והסינון נעשה בדפדפן."""
    calls = [dict(zip(_CK, r)) for r in (src.get('calls') or [])]
    glx = [dict(zip(_GK, r)) for r in (src.get('glx') or [])]
    for c in calls:
        c['_t'] = _ts(c['ts'])
    days = [(d0 + dt.timedelta(days=i)).isoformat() for i in range((today - d0).days + 1)]
    didx = {d: i for i, d in enumerate(days)}

    def dm(t):
        tl = t.astimezone(tz)
        return didx.get(tl.date().isoformat()), tl.hour * 60 + tl.minute

    def iv(d):
        w = d.weekday()
        return shift['fri'] if w == 4 else shift['sat'] if w == 5 else shift['wk']

    def count_from(t0):
        """הודעה שהגיעה כשכל הסניפים סגורים: הפתיחה הבאה (הכלל החלופי, עוד לא נשאל)."""
        tl = t0.astimezone(tz)
        d = tl.date()
        m = tl.hour * 60 + tl.minute
        o, c = iv(d)
        if o <= m < c:
            return t0
        if m >= c:
            d += dt.timedelta(days=1)
            o, c = iv(d)
        return dt.datetime(d.year, d.month, d.day, tzinfo=tz) + dt.timedelta(minutes=o)

    recs = [c['record_url'] for c in calls if c['record_url']]
    recp = os.path.commonprefix(recs) if recs else ''

    def rec(c):
        return c['record_url'][len(recp):] if c and c.get('record_url') else 0

    tail_of = {}
    for c in calls:
        h, t = ((c['target_h'], c['target_tail']) if c['direction'] == 'out'
                else (c['caller_h'], c['caller_tail']))
        if h and t:
            tail_of.setdefault(h, t)
    pids = {}

    def pid(h):
        if not h:
            return -1
        if h not in pids:
            pids[h] = len(pids)
        return pids[h]

    CR, cridx = [], {}

    def cr(rep):
        if not rep:
            return -1
        if rep not in cridx:
            cridx[rep] = len(CR)
            CR.append(short(rep) if rep_branch(rep) else ' '.join(rep.split()))
        return cridx[rep]

    AG, agidx = [], {}

    def ag(a):
        a = a or ''
        if a not in agidx:
            agidx[a] = len(AG)
            AG.append(a)
        return agidx[a]

    repnames = sorted({c['representative'] for c in calls if rep_branch(c['representative'])},
                      key=lambda r: (BR.index(rep_branch(r)), short(r)))
    ridx = {r: i for i, r in enumerate(repnames)}
    E_out, E_ain, E_inc, E_cir, E_glx = [], [], [], [], []
    for c in calls:
        ri = ridx.get(c['representative'])
        if ri is None:
            continue
        d, m = dm(c['_t'])
        if d is None:
            continue
        if c['direction'] == 'out':
            E_out.append([ri, d, m, 1 if c['answered'] else 0, pid(c['target_h']), c['talk_sec'] or 0, rec(c)])
        elif c['cdr_type'] == 8 and c['answered'] and (c['queue'] == CIRCLE or c['queue'] in QBR):
            E_ain.append([ri, d, m])
    chains = collections.defaultdict(list)
    for c in calls:
        if c['cdr_type'] == 8:
            chains[c['orig_id'] or c['call_id']].append(c)
    CH = []          # כל שיחה נכנסת שהגיעה לתור, שורה אחת לכל שיחה של לקוח
    for ch in chains.values():
        ch.sort(key=lambda r: r['_t'])
        first = ch[0]
        d, m = dm(first['_t'])
        if d is None:
            continue
        ans = [r for r in ch if r['answered']]
        a0 = ans[0] if ans else None
        h = next((r['caller_h'] for r in ch if r['caller_h']), None)
        CH.append((h, d, m, a0))
        b = QBR.get(first['queue'])
        if b:
            if not a0:
                o = 0                                   # אף שלוחה לא ענתה
            else:
                who = rep_branch(a0['representative'])
                o = 1 if who == b else 2 if who else 3   # 1 נציג מהסניף · 2 נציג מסניף אחר · 3 שלוחה שאינה של סניף
            E_inc.append([BR.index(b), d, m, o, pid(h), cr(a0['representative']) if a0 else -1,
                          (a0['talk_sec'] or 0) if a0 else 0, rec(a0)])
        else:
            E_cir.append([d, m, 1 if a0 else 0])
    outs = collections.defaultdict(list)
    for c in calls:
        if c['direction'] == 'out' and c['target_h']:
            outs[c['target_h']].append(c)
    center = collections.Counter()
    for t in glx:
        t0 = _ts(t['first_cust'] or t['opened'])
        d, m = dm(t0)
        if d is None:
            continue
        b = AGBR.get(t['agent'] or '')
        bi = BR.index(b) if b else len(BR)
        if not b:
            center[t['agent'] or 'בלי נציג'] += 1
        cs = [c for c in outs.get(t['phone_h'], []) if c['_t'] >= t0]      # כל שיחה אחרי ההודעה הראשונה, בלי הגבלת זמן
        o = 2 if cs else 1 if (t['n_agent'] or 0) > 0 else 0               # 2 נציג התקשר · 1 נציג ענה רק בכתב · 0 לא קיבלו מענה
        if cs:
            f = min(cs, key=lambda c: c['_t'])                               # השיחה הראשונה אחרי ההודעה
            sp = [int((f['_t'] - t0).total_seconds() // 60),
                  max(0, int((f['_t'] - count_from(t0)).total_seconds() // 60)),
                  cr(f['representative']), 1 if f['answered'] else 0, f['talk_sec'] or 0, rec(f)]
        else:
            sp = [-1, -1, -1, 0, 0, 0]
        # 10 דקות מההודעה עד השיחה הראשונה · 11 אותו דבר מהפתיחה הבאה · 12 מי חייג · 13 הלקוח ענה · 14 משך · 15 הקלטה
        E_glx.append([bi, d, m, o, 1 if t['is_new'] else 0, pid(t['phone_h']), t['ticket'], ag(t['agent']),
                      t['n_cust'] or 0, t['n_agent'] or 0] + sp)

    PC = []          # כל שיחה עם לקוח שמופיע ברשימה כלשהי: יוצאות (מכל שלוחה) ונכנסות שהגיעו לתור
    for h, lst in outs.items():
        p = pids.get(h)
        if p is None:
            continue
        for c in lst:
            d, m = dm(c['_t'])
            if d is not None:
                PC.append([p, d, m, 1, cr(c['representative']), 1 if c['answered'] else 0, c['talk_sec'] or 0, rec(c)])
    for h, d, m, a0 in CH:
        p = pids.get(h)
        if p is None:
            continue
        PC.append([p, d, m, 0, cr(a0['representative']) if a0 else -1, 1 if a0 else 0,
                   (a0['talk_sec'] or 0) if a0 else 0, rec(a0)])
    tails = [''] * len(pids)
    for h, i in pids.items():
        tails[i] = tail_of.get(h, '')

    last = max(c['_t'] for c in calls).astimezone(tz).strftime('%d.%m.%Y %H:%M') if calls else ''
    glast = _ts(src['glast']).astimezone(tz).strftime('%d.%m.%Y %H:%M') if src.get('glast') else ''
    return {'days': days, 'last': last, 'glast': glast, 'shift': shift, 'branches': BR,
            'hasq': sorted({e[0] for e in E_inc}),
            'reps': [{'s': short(r), 'b': BR.index(rep_branch(r))} for r in repnames],
            'center': center.most_common(), 'out': E_out, 'ain': E_ain, 'inc': E_inc, 'cir': E_cir, 'glx': E_glx,
            'pc': PC, 'tails': tails, 'cr': CR, 'ag': AG, 'recp': recp, 'agbr': AGBR}
