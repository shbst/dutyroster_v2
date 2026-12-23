"""Review concrete scheduling conflicts without exempting a person or month."""
import json

from fastapi import HTTPException

from .db import all_members, all_slots
from .rules import Violation, inspect_assignments, monthly_shortfalls, generation_period, inherited
from .solver import fairness_checkpoints


def load_approvals(db, pid):
    row = db.execute('SELECT approvals FROM plan_exceptions WHERE plan_id=?', (pid,)).fetchone()
    return json.loads(row['approvals']) if row else []


def save_approvals(db, pid, approvals):
    if approvals:
        db.execute('INSERT OR REPLACE INTO plan_exceptions(plan_id,approvals) VALUES(?,?)',
                   (pid, json.dumps(approvals, ensure_ascii=False)))
    else:
        db.execute('DELETE FROM plan_exceptions WHERE plan_id=?', (pid,))


def copy_approvals(db, source, slots, new_id, generation_start, ids):
    approvals = load_approvals(db, source['id'])
    if any(a['rule'].startswith('shortfall:') for a in approvals):
        # In the copy, even unlocked assignments are fixed for generation.
        # Rebind only still-valid deficits to those same, now preserved duties.
        members = all_members(db)
        approved = {v.rule for v in monthly_shortfalls(source, slots, members) if v.covered_by(approvals)}
        preserved = {**source, 'generation_start': generation_start}
        approvals = [a for a in approvals if not a['rule'].startswith('shortfall:')]
        approvals.extend(v.scope() for v in monthly_shortfalls(preserved, slots, members) if v.rule in approved)
    for scope in approvals:
        scope['assignments'] = sorted([ids[sid], mid] for sid, mid in scope['assignments'])
    save_approvals(db, new_id, approvals)


def is_manual(s):
    return s.get('locked') or s.get('source') == 'manual'


def describe(violation, names):
    duties = []
    for s in violation.slots:
        kind = '日直' if s['kind'] == 'day' else '当直'
        source = '固定' if s.get('locked') else '手動' if is_manual(s) else '自動'
        duties.append(f"{s['date']} {kind}{s['number']}枠目　{names[s['member_id']]}（{source}）")
    return {'message': violation.message, 'duties': duties}


def total_violations(plan, slots, members, *, generating=False):
    yield from monthly_shortfalls(generation_period(plan) if generating else plan, slots, members)
    locked_ids={s['member_id'] for s in slots if s.get('locked') or inherited(plan,s)}
    members=[m for m in members if not m.get('archived') or m['id'] in locked_ids]
    for checkpoint in fairness_checkpoints(plan, members):
        end = checkpoint['end']
        period = [s for s in slots if s['enabled'] and s.get('member_id') and plan['start'] <= s['date'] <= end]
        minimum = min(sum(s['member_id']==mid for s in period) for mid in checkpoint['members'])
        for m in members:
            if m['id'] not in checkpoint['members']: continue
            duties = [s for s in period if s['member_id']==m['id']]
            if len(duties)>minimum+1:
                fixed=[s for s in period if s.get('locked') or inherited(plan,s)]
                yield Violation(f"balance:{end}:{m['id']}:{len(duties)}:{minimum}",
                                f"{end}時点で{m['name']}の勤務は累計{len(duties)}回です。"
                                f"最少の{minimum}回と2回以上の差があります。", fixed)


def approved_totals(plan, slots, members, approvals):
    if not any(a['rule'].startswith(('shortfall:', 'balance:')) for a in approvals):
        return []
    return [v for v in total_violations(plan, slots, members) if v.covered_by(approvals)]


def diagnostics(plan, slots, members, custom, approvals):
    errors, violations = inspect_assignments(slots, members, custom)
    violations.extend(approved_totals(plan, slots, members, approvals))
    names = {m['id']: m['name'] for m in members}
    warnings = [{**describe(v, names), 'approved': v.covered_by(approvals)} for v in violations]
    return errors, warnings


def prior_scopes(slots, members, custom, *, automatic_only=False):
    return [v.scope() for v in inspect_assignments(slots, members, custom)[1]
            if not automatic_only or not any(is_manual(s) for s in v.slots)]


def prior_plans(db, members, custom):
    return {r['id']: prior_scopes(all_slots(db, r['id']), members, custom)
            for r in db.execute('SELECT id FROM plans')}


def review(plan, slots, members, custom, approvals, confirmations, *, previous=(), touched=(),
           finalize=False, settings_edit=False):
    """Check a proposed change. Only the server's own list can be approved.

    Return the still-applicable scopes, including any newly confirmed ones.
    The caller commits the approvals and locks together with the edit.
    """
    errors, violations = inspect_assignments(slots, members, custom)
    violations.extend(approved_totals(plan, slots, members, approvals))
    if finalize:
        violations.extend(v for v in monthly_shortfalls(plan, slots, members) if not v.covered_by(approvals))
    return review_violations(plan, members, violations, approvals, confirmations, errors,
                             previous=previous, touched=touched, settings_edit=settings_edit)


def review_violations(plan, members, violations, approvals, confirmations, errors, *,
                      previous=(), touched=(), settings_edit=False):
    pending, active = [], []
    names = {m['id']: m['name'] for m in members}
    for v in violations:
        if v.covered_by(approvals):
            active.append(v.scope())
            continue
        if v.covered_by(previous) and not any(s['id'] in touched for s in v.slots):
            continue
        manual = [s for s in v.slots if is_manual(s)]
        # A manual calendar or rotation edit can make a previously valid
        # automatic duty invalid. It stays unlocked and is replaced on generation.
        if not manual and not settings_edit and not any(inherited(plan,s) for s in v.slots):
            errors.append(v.message)
            continue
        token = json.dumps([plan['id'], plan['version'], v.scope()], separators=(',', ':'))
        if token not in confirmations:
            pending.append({'token': token, 'plan': f"#{plan['id']} {plan['name']}", **describe(v, names)})
            continue
        for s in manual:
            if not inherited(plan,s):
                s['locked'] = 1
        active.append(v.scope())
    return active, pending, errors


def require_review(pending, errors):
    if errors:
        raise HTTPException(422, errors)
    if pending:
        raise HTTPException(422, {'code': 'confirmation_required', 'violations': pending})
