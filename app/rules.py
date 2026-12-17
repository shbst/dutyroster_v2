from datetime import date, timedelta
import calendar
import holidays

START = date(2026, 4, 1)
END = date(2028, 3, 31)
YEAR2 = date(2027, 4, 1)
JP = holidays.Japan(years=range(2026, 2029), language='ja')

HARD_RULES = [
 '麻酔科・内科Cの研修中は、同じ日の当直に各科1名までです。日直は対象外です。',
 '麻酔科研修中の当直で翌日が平日のものは、当直日を基準に1人につき月1回までです。',
 '対象は2026年4月入職の成人系メンバー。登録した当直対象期間内に割り当てます。',
 '同じ日の日直・当直の兼任、同じ人の2枠への配置は禁止します。当直の翌日は日直・当直とも不可。日直の翌日はどちらも可能です。',
 '1年目は月4回の上限を設けず、有効な枠をすべて埋めるよう配置します。2年目（2027年4月以降）は月4回ちょうどです。2年目の必須回数は1か月全体を含む表の対象者に適用します。',
 '精神科研修中は月曜当直不可。土曜カウンセリング日は日直・当直とも不可です。',
 '新阿武山病院研修中は平日当直と、各研修日の前日の当直が不可です。',
 'へき地医療研修期間は日直・当直とも不可です。',
 '有効な枠は1枠1名。2名配置は指定した2枠目がある勤務だけです。',
]
SOFT_RULES = [
 '土日祝は日直・当直各1枠を初期設定し、手動で無効化できます。有効な休日枠と指定した必要枠を優先して埋めます。',
 '1年目は有効な平日枠も維持して充足を優先します。2年目の月の一部だけの表は月4回を上限とし、3回以下も許容します。2年目の月全体の表では、4回に満たない下書きを編集でき、確定時に不足を確認します。',
 '同じ人の勤務間隔をできるだけ空け、短い間隔への集中を避けます。月をまたいでも評価します。',
 '対象メンバーが変わる前の月末と当直表の最終時点で、その月の対象者の累計回数差1回以内を必須とします。累計は常に当直表の開始から数え、退職者は離脱後の比較から外します。条件を満たせない案は保存しません。',
 '同じ当直表の開始から各月までの合計回数を、その月の対象メンバー間で最優先で均等にし、次に月内の合計、勤務種別ごとの累計（平日当直・休日日直・休日当直）を調整します。累計の偏りを月内の勤務種別の偏りより優先して補正します。',
 '麻酔科は平日当直2回と休日系2回を目標とし、金曜当直1回を優先します。金曜は両条件への重複計上可、実勤務は1回です。',
 '外来・地域・新阿武山病院研修中は、休日日直・明け休日当直を優先します。',
 '土日祝を優先し、2年目は月4回を守って空き枠を許容します。月〜金は祝日を含め原則週3日までとし、指定した追加枠・固定勤務は維持します。',
 '各当直表は独立した案です。同じ期間に複数作成でき、別の案との連続勤務や回数は合算しません。',
]

def dates(start, end):
    d = date.fromisoformat(start) if isinstance(start,str) else start
    e = date.fromisoformat(end) if isinstance(end,str) else end
    while d <= e:
        yield d
        d += timedelta(days=1)

def holiday(d, custom):
    if custom.get(d.isoformat()) is False: return False
    return d.weekday() >= 5 or d in JP or d.isoformat() in custom

def holiday_name(d, custom):
    if custom.get(d.isoformat()) is False: return '平日扱い'
    return custom.get(d.isoformat(), JP.get(d, ''))

def eligible(m, d):
    return any(p['start'] <= d.isoformat() <= p['end'] for p in m['periods'])


def exact_month_members(plan, members, month):
    """Four duties are mandatory only for complete second-year calendar months."""
    first = date.fromisoformat(month+'-01')
    last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
    if first < YEAR2 or plan['start'] > first.isoformat() or plan['end'] < last.isoformat():
        return []
    return [m for m in members if not m.get('archived')
            and any(eligible(m, d) for d in dates(first, last))]


def exact_month_errors(plan, slots, members):
    errors = []
    for month in sorted({d.strftime('%Y-%m') for d in dates(plan['start'], plan['end'])}):
        for m in exact_month_members(plan, members, month):
            count = sum(s['enabled'] and s.get('member_id') == m['id']
                        and s['date'].startswith(month) for s in slots)
            if count != 4:
                errors.append(f"{month} {m['name']}：2年目は月4回ちょうどが必要です（現在{count}回）")
    return errors

def rotation_on(m, d):
    return [r for r in m['rotations'] if r['start'] <= d.isoformat() <= r['end']]

def category(s, custom):
    d = date.fromisoformat(s['date'])
    return 'weekday_night' if not holiday(d, custom) else ('holiday_day' if s['kind']=='day' else 'holiday_night')

def holiday_duty(s, custom):
    d = date.fromisoformat(s['date'])
    return (s['kind']=='day' and holiday(d,custom)) or (s['kind']=='night' and holiday(d+timedelta(days=1),custom))

def anesthesia_groups(period, custom):
    """Shared definitions for optimization and displayed progress (Friday may overlap)."""
    return [
        ('weekday_night',2,100,[s for s in period if category(s,custom)=='weekday_night']),
        ('holiday_duty',2,100,[s for s in period if holiday_duty(s,custom)]),
        ('friday_night',1,50,[s for s in period if date.fromisoformat(s['date']).weekday()==4 and s['kind']=='night']),
    ]

def anesthesia_checks(slots,members,custom,month):
    result=[]
    for m in members:
        for r in m['rotations']:
            if r['kind']!='anesthesia': continue
            period=[s for s in slots if s['date'].startswith(month) and r['start']<=s['date']<=r['end']]
            if not period: continue
            assigned=[s for s in period if s['enabled'] and s.get('member_id')==m['id']]
            if not assigned and (m.get('archived') or not any(eligible(m,date.fromisoformat(s['date'])) for s in period)): continue
            checks={key:{'count':len(subset),'target':target,'met':len(subset)>=target} for key,target,weight,subset in anesthesia_groups(assigned,custom)}
            result.append({'member_id':m['id'],'name':m['name'],'start':min(s['date'] for s in period),'end':max(s['date'] for s in period),
                           'checks':checks,'all_met':all(c['met'] for c in checks.values())})
    return result

def reasons(m, s, custom):
    d = date.fromisoformat(s['date'])
    errors = []
    if not eligible(m,d): errors.append('当直対象期間外')
    if s['kind']=='day' and not holiday(d,custom): errors.append('平日に日直は設定できません')
    if any(e['date']==s['date'] and e['kind']=='counseling' for e in m['events']):
        errors.append('カウンセリング研修日')
    for r in rotation_on(m,d):
        if r['kind']=='remote' or (r['kind']=='community' and r['hospital']=='remote'):
            errors.append('へき地医療研修中')
        if r['kind']=='psychiatry':
            if d.weekday()==0 and s['kind']=='night': errors.append('精神科の月曜当直不可')
            if r['hospital']=='shin_abuyama' and not holiday(d,custom) and s['kind']=='night':
                errors.append('新阿武山病院の平日当直不可')
    tomorrow = d+timedelta(days=1)
    for r in rotation_on(m,tomorrow):
        if r['kind']=='psychiatry' and r['hospital']=='shin_abuyama' and s['kind']=='night':
            exception = next((e['kind'] for e in m['events'] if e['date']==tomorrow.isoformat() and e['kind'] in ('training','no_training')),None)
            training = exception=='training' or (exception!='no_training' and not holiday(tomorrow,custom))
            if training: errors.append('新阿武山病院の研修日前夜')
    return list(dict.fromkeys(errors))

def shifts_conflict(a, b):
    """Same-day duties conflict; only a night duty blocks the following day."""
    if a['date'] > b['date']:
        a, b = b, a
    gap = (date.fromisoformat(b['date']) - date.fromisoformat(a['date'])).days
    return gap == 0 or (gap == 1 and a['kind'] == 'night')


NIGHT_LIMIT_DEPARTMENTS = {'anesthesia': '麻酔科', 'internal_c': '内科C'}


def rotation_night_limits(m, s, custom):
    """Each key groups assignments that may occur at most once in a plan."""
    if s['kind'] != 'night':
        return
    d = date.fromisoformat(s['date'])
    for r in rotation_on(m, d):
        department = NIGHT_LIMIT_DEPARTMENTS.get(r['kind'])
        if department:
            yield ('department', s['date'], department)
        if r['kind'] == 'anesthesia' and not holiday_duty(s, custom):
            yield ('before_weekday', s['date'][:7], m['id'])


def validate(slots, members, custom):
    by_id = {m['id']:m for m in members}
    errors = []
    grouped = {}
    seen_limits = set()
    for s in slots:
        if s['enabled'] and s['kind']=='day' and not holiday(date.fromisoformat(s['date']),custom):
            errors.append(f"{s['date']}：平日に日直枠は設定できません")
        if s.get('member_id') is None: continue
        m = by_id.get(s['member_id'])
        if not m:
            errors.append('未登録のメンバーです'); continue
        for reason in reasons(m,s,custom): errors.append(f"{s['date']} {m['name']}：{reason}")
        if not s['enabled']: errors.append(f"{s['date']}：無効な枠に割り当てがあります")
        if s['enabled']:
            for key in rotation_night_limits(m, s, custom):
                if key in seen_limits:
                    rule, period, subject = key
                    if rule == 'department':
                        errors.append(f"{period}：{subject}研修中の当直は同日に1名までです")
                    else:
                        errors.append(f"{period} {m['name']}：麻酔科研修中の翌日が平日の当直は月1回までです")
                seen_limits.add(key)
        grouped.setdefault(m['id'],[]).append(s)
    for mid, assigned in grouped.items():
        ordered = sorted(assigned,key=lambda s:s['date'])
        counts = {}
        for s in ordered:
            month=s['date'][:7]; counts[month]=counts.get(month,0)+1
        for month,count in counts.items():
            if month >= YEAR2.strftime('%Y-%m') and count>4: errors.append(f"{month} {by_id[mid]['name']}：月4回上限を超えています")
        for a,b in zip(ordered,ordered[1:]):
            if shifts_conflict(a,b):
                detail='同日に複数の勤務があります' if a['date']==b['date'] else '当直の翌日に勤務があります'
                errors.append(f"{by_id[mid]['name']}：{a['date']} と {b['date']} は{detail}")
    return list(dict.fromkeys(errors))

def summary(slots,members,custom,month):
    result=[]
    first=date.fromisoformat(month+'-01'); last=first.replace(day=calendar.monthrange(first.year,first.month)[1])
    for m in members:
        selected=[s for s in slots if s.get('member_id')==m['id'] and s['date'].startswith(month)]
        active=sum(eligible(m,d) for d in dates(first,last))
        if not active and not selected: continue
        row={'id':m['id'],'name':m['name'],'color':m['color'],'weekday_night':0,'holiday_day':0,'holiday_night':0,'total':len(selected),'active_days':active,'min_gap':None}
        for s in selected: row[category(s,custom)]+=1
        all_dates=sorted(date.fromisoformat(s['date']) for s in slots if s.get('member_id')==m['id'])
        gaps=[(b-a).days for a,b in zip(all_dates,all_dates[1:]) if a.strftime('%Y-%m')==month or b.strftime('%Y-%m')==month]
        if gaps: row['min_gap']=min(gaps)
        result.append(row)
    return result


def plan_summary(slots, members, custom, start, end):
    """Counts for this entire plan, including members who left during it."""
    result=[]
    for m in members:
        selected=[s for s in slots if s['enabled'] and s.get('member_id')==m['id']]
        active=sum(eligible(m,d) for d in dates(start,end))
        if not active and not selected: continue
        row={'id':m['id'],'name':m['name'],'color':m['color'],'weekday_night':0,'holiday_day':0,'holiday_night':0,'total':len(selected),'active_days':active}
        for s in selected: row[category(s,custom)]+=1
        result.append(row)
    return result
