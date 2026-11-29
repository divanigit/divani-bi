"""התאמת מק"ט של פריוריטי למוצר באתר, כדי לחשב רווח גולמי לפי עלות האתר.

דורון, 29–30.11.2026: מחירון העלות שבאתר (מטא raw_price_-_base) מייצג את עלות המוצר בכל הערוצים,
גם בסניפים — ולכן הרווח בינשוף מחושב לפיו, ולא לפי העלות שבפריוריטי.

אין מפתח משותף בין מק"ט של פריוריטי למוצר באתר. ההתאמה היא לפי סוג המוצר (שולחן אוכל / כיסא /
פינתית / 3+2 / תלת / שולחן סלון / מזנון / מיטה / כורסה / מזרן / ארון) + שם הדגם (גם השם שבסוגריים),
ולפי גמר רק כשהעלות שונה בין הגמרים. כשאין התאמה חד-משמעית — אין התאמה, והשורה נשארת על הרווח
של פריוריטי. הקובץ טהור (בלי רשת ובלי מסד), כדי שאותו קוד ירוץ בשרת ובבדיקה.
"""
import re

FIN = ['אגוז אמריקאי', 'אלון טבעי', 'עץ טבעי', 'טבעי פישבון', 'דמוי בטון', 'שיש שחור', 'שיש לבן',
       'אבן אפור', 'ברונזה', 'בטון', 'שחור', 'אפור', 'בז', 'טרוונטין', 'לבן']
ALIAS = {'אסטרד': 'אסטריד', 'פירלו': 'פרלו'}
# מילים כלליות שמופיעות בשדה הדגם של פריוריטי ואינן שם דגם — לעולם לא מתאימים לפיהן
GENERIC = {'פינתי', 'פינתית', 'תלת', 'דו', 'סלון', 'ספה', 'ספות', 'שולחן', 'שולחנות', 'שולחנות סלון',
           'שולחן סלון', 'שולחן אוכל', 'כיסא', 'כסא', 'כיסאות', 'מיטה', 'מיטות', 'מזנון', 'ארון',
           'כורסה', 'כורסא', 'מזרן', 'הדום', 'נפתח', 'נפתחת', 'מעוצב', 'מעוצבת', 'דגם', 'בד', 'עור',
           'ימין', 'שמאל', 'זוגית', 'יחיד', 'רביצה', 'מושבית'}


def norm(s):
    return re.sub(r"[\"'׳`]", '', s or '').replace('־', '-')


def stype(name):
    """סוג המוצר לפי שם המוצר באתר."""
    n = norm(name)
    if 'פינת אוכל' in n: return 'set'
    if 'נפתחת למיטה' in n or 'נפתח למיטה' in n: return 'sofabed'
    if 'שולחן אוכל' in n: return 'dtable'
    if 'כיסא בר' in n or 'כסא בר' in n: return 'barchair'
    if 'כיסא' in n or 'כסא' in n: return 'chair'
    if '3+2' in n: return 's32'
    if 'פינתי' in n or 'רביצה' in n: return 'corner'
    if 'תלת' in n: return 's3'
    if 'שולחן סלון' in n or 'שולחנות' in n or 'שולחן קפה' in n: return 'ctable'
    if 'מזנון' in n: return 'buffet'
    if 'מיטה' in n or 'מיטת' in n: return 'bed'
    if 'כורס' in n: return 'armchair'
    if 'מזרן' in n: return 'mattress'
    if 'ארון' in n: return 'closet'
    if 'הדום' in n: return 'ottoman'
    return 'other'


def is_component(pn, fam):
    """מק"ט בן (פלטה, רגל) — מחיר 0 ועלות 0 בפריוריטי; העלות יושבת על שורת האב."""
    return (fam or '') == 'מק"ט בן' or (pn or '').startswith('LEG')


def ptype(pn, pdes, fam):
    """סוג המוצר לפי המק"ט, התיאור והמשפחה בפריוריטי. None = לא מנסים להתאים."""
    d = norm(pdes); fam = fam or ''
    if is_component(pn, fam): return None
    if pn.startswith('TC'): return 'dtable'
    if pn.startswith('CHR'): return 'barchair' if 'כיסא-בר' in d else 'chair'
    if 'מחולל' in fam or fam in ('ספות פינתיות', 'ספות 3+2'):
        if 'הדום' in d: return 'ottoman'
        if 'נפתח' in d: return 'sofabed'
        if '3+2' in d: return 's32'
        if 'פינתי' in d: return 'corner'
        if 'תלת' in d: return 's3'
        return None
    return {'שולחן': 'ctable', 'מזנון': 'buffet', 'מיטות': 'bed', 'כורסאות': 'armchair',
            'מזרנים': 'mattress', 'ארונות': 'closet'}.get(fam)


def models(part):
    out = []
    for m in ((part.get('pri_model') or ''), (part.get('model') or '')):
        m = norm(m).split('/')[0] if '/' in m and len(m.split('/')[0]) > 1 else norm(m).split('/')[-1]
        for x in re.split(r'[()]', m):
            x = x.strip(' -')
            if len(x) >= 3 and x not in out and not x.startswith('2 דגם') and x not in ('ישן - מושב רחב', 'ישן'):
                out.append(x)
    for x in re.findall(r'\(([^)]+)\)', norm(part.get('pdes'))):
        x = x.strip()
        if len(x) >= 3 and x not in out and 'ישן' not in x and not re.search(r'\d', x):
            out.append(x)
    out = [x for x in out if x not in GENERIC]
    return out + [ALIAS[x] for x in out if x in ALIAS]


def prep_site(products):
    """products: [{id, name, cost}] (cost כולל מע"מ, כמו באתר). מחזיר רק מוצרים עם עלות, עם הסוג."""
    out = []
    for p in products:
        try:
            c = float(p.get('cost')) if p.get('cost') not in (None, '') else None
        except (TypeError, ValueError):
            c = None
        if c and c > 0:
            n = norm(p.get('name'))
            out.append({'id': int(p['id']), 'name': n, 't': stype(n), 'cost': c})
    return out


def match(part, site):
    """part: {partname, pdes, family, model, pri_model}. מחזיר (מוצר או None, הסבר)."""
    pn = (part.get('partname') or '').strip()
    t = ptype(pn, part.get('pdes'), part.get('family'))
    if not t:
        return None, 'no type'
    d = norm(part.get('pdes')).replace('-', ' ')
    cands = []
    for m in models(part):
        rx = re.compile(r'(?<![א-ת])' + re.escape(m) + r'(?![א-ת])')
        cands = [s for s in site if s['t'] == t and rx.search(s['name'])]
        if not cands and t == 'sofabed':      # ספה נפתחת שמופיעה באתר כפינתית רגילה
            cands = [s for s in site if s['t'] == 'corner' and rx.search(s['name'])]
        if cands:
            break
    if not cands:
        return None, 'no model on site'
    if len({s['cost'] for s in cands}) == 1:
        return cands[0], 'one cost for the model'
    fin = next((f for f in FIN if f in d), None)
    c2 = [s for s in cands if fin and fin in s['name'].replace('-', ' ')]
    if len({s['cost'] for s in c2}) == 1:
        return c2[0], 'by finish ' + fin
    return None, 'ambiguous'
