import json

import pytest

from app import db
from app.rules import validate
from app.solver import enforce_plan_fairness
from test_app import client, edit, member, plan


def slot(p, ds, kind='night', number=1):
    return next(s['id'] for s in p['slots'] if (s['date'], s['kind'], s['number']) == (ds, kind, number))


def saved(client, p):
    return client.get(f"/api/plans/{p['id']}").json()


def post(client, p, action='generate', **kw):
    return client.post(f"/api/plans/{p['id']}/{action}", json={'version': p['version'], **kw})


def confirmed(r, expected):
    assert r.status_code == 422, r.text
    detail = r.json()['detail']
    assert detail['code'] == 'confirmation_required'
    assert expected in str(detail['violations'])
    return [v['token'] for v in detail['violations']]


def ok(r):
    assert r.status_code == 200, r.text
    return r.json()


def legacy(p, assignments, source='auto', locked=False):
    with db.connect() as conn:
        conn.executemany('INSERT INTO assignments(slot_id,member_id,locked,source) VALUES(?,?,?,?)',
                         [(sid, mid, locked, source) for sid, mid in assignments])


def test_old_automatic_errors_do_not_block_changes_or_authorize_new_ones(client):
    period = dict(start='2026-06-01', end='2026-06-10')
    a = member(client, 'A', rotations=[dict(kind='anesthesia', **period)])
    p = plan(client, **period)
    legacy(p, [(slot(p, '2026-06-01'), a), (slot(p, '2026-06-03'), a)])
    b = member(client, 'B')
    member(client, 'C')
    ok(client.post('/api/holidays', json={'date': '2026-09-01', 'name': '休院'}))
    p = saved(client, p)
    assert not p['errors'] and not p['rule_warnings'][0]['approved']
    p = ok(edit(client, p, slot(p, '2026-06-05'), member_id=b))
    p = ok(post(client, p, 'undo'))
    assert len(p['rule_warnings']) == 1
    confirmed(edit(client, p, slot(p, '2026-06-08'), member_id=a), '月1回')
    assert saved(client, p) == p
    p = ok(post(client, p))
    assert not p['rule_warnings'] and not validate(p['slots'], p['members'], {})


def test_approved_monthly_rotation_does_not_permit_a_third_night(client):
    period = dict(start='2026-06-01', end='2026-06-10')
    a = member(client, 'A', rotations=[dict(kind='anesthesia', **period)])
    p = plan(client, **period)
    one, two, three = [slot(p, ds) for ds in ('2026-06-01', '2026-06-03', '2026-06-08')]
    p = ok(edit(client, p, one, member_id=a))
    tokens = confirmed(edit(client, p, two, member_id=a), '月1回')
    assert saved(client, p) == p
    confirmed(edit(client, p, three, member_id=a, confirmations=tokens), '月1回')
    p = ok(edit(client, p, two, member_id=a, locked=False, confirmations=tokens))
    assert {s['id'] for s in p['slots'] if s['locked']} == {one,two}
    assert p['rule_warnings'][0]['approved']
    db.initialize()
    p = ok(post(client, p))
    assert {s['id'] for s in p['slots'] if s['member_id'] and s['kind']=='night' and s['date'] in
            ('2026-06-01','2026-06-03','2026-06-07','2026-06-08','2026-06-10')} == {one,two}
    confirmed(edit(client, p, three, member_id=a), '月1回')
    p = ok(edit(client, p, two, locked=False))
    p = ok(edit(client, p, two, member_id=None))
    assert not p['rule_warnings']
    confirmed(edit(client, p, two, member_id=a), '月1回')
    p = ok(post(client, p, 'undo'))
    assert p['rule_warnings'][0]['approved']
    p = ok(post(client, p))
    assert not p['rule_warnings']  # The explicitly unlocked duty is replaced.


def test_stream_prompts_for_old_manual_conflict_and_saves_only_after_consent(client):
    ds = '2026-06-07'
    rotations = [dict(kind='internal_c', start=ds, end=ds)]
    a, b = [member(client, name, rotations=rotations) for name in ('A','B')]
    member(client, 'C')
    p = plan(client, ds, ds)
    first, second = slot(p, ds), slot(p, ds, number=2)
    p = ok(client.put(f"/api/plans/{p['id']}/slots/{second}", json={'version': p['version'], 'enabled': True}))
    legacy(p, [(first, a), (second, b)], 'manual', True)
    p = saved(client, p)
    tokens = confirmed(post(client, p), '内科C')
    def stream(**kw):
        r = post(client, p, 'generate-stream', **kw)
        return json.loads(r.text.splitlines()[-1])
    assert stream()['detail']['code'] == 'confirmation_required'
    assert saved(client, p) == p
    p = stream(confirmations=tokens)['plan']
    assert p['rule_warnings'][0]['approved']
    assert not p['unfilled']
    p = ok(post(client, p))
    assert ok(post(client, p, 'finalize'))['status'] == 'final'


@pytest.mark.parametrize('first,second,kind,reason', [
    ('2026-10-17','2026-10-17','day','同日に'),
    ('2027-07-31','2027-08-01','night','翌日'),
    ('2026-10-17','2026-10-18','day','翌日'),
])
def test_shift_waiver_preserves_only_the_pair(client, first, second, kind, reason):
    a = member(client)
    p = plan(client, first, second)
    one, two = slot(p, first), slot(p, second, kind)
    p = ok(edit(client, p, one, member_id=a, locked=True))
    tokens = confirmed(edit(client, p, two, member_id=a), reason)
    p = ok(edit(client, p, two, member_id=a, confirmations=tokens))
    p = ok(post(client, p))
    assert {s['id'] for s in p['slots'] if s['member_id']} == {one,two}
    assert all(v['approved'] for v in p['rule_warnings'])


def test_outside_period_and_training_require_both_approvals(client):
    ds = '2026-10-17'
    a = member(client, end='2026-09-30', events=[dict(date=ds,kind='counseling')])
    p = plan(client, ds, ds)
    sid = slot(p, ds)
    tokens = confirmed(edit(client, p, sid, member_id=a), '当直対象期間外')
    assert len(tokens)==2
    confirmed(edit(client, p, sid, member_id=a, confirmations=tokens[:1]), 'カウンセリング')
    assert saved(client, p) == p
    p = ok(edit(client, p, sid, member_id=a, confirmations=tokens))
    p = ok(post(client, p))
    assert [s['id'] for s in p['slots'] if s['member_id']] == [sid]
    assert len(p['rule_warnings']) == 2
    assert edit(client, p, sid, member_id=None, confirmations=tokens).status_code == 422
    assert edit(client, p, slot(p, ds, number=2), member_id=a, confirmations=tokens).status_code == 422


@pytest.mark.parametrize('end', ['2027-04-26', '2027-04-30'])
def test_year_two_five_duties_only_if_all_five_approved(client, end):
    a = member(client)
    p = plan(client, '2027-04-01', end)
    ids = [slot(p, f'2027-04-{day:02}', 'day') for day in (3,4,10,11,17,18)]
    for sid in ids[:4]:
        p = ok(edit(client, p, sid, member_id=a, locked=True))
    tokens = confirmed(edit(client, p, ids[4], member_id=a), '月4回')
    p = ok(edit(client, p, ids[4], member_id=a, confirmations=tokens))
    confirmed(edit(client, p, ids[5], member_id=a, confirmations=tokens), '月4回')
    p = ok(post(client, p))
    assert p['plan_summary'][0]['total'] == 5
    assert ok(post(client, p, 'finalize'))['status'] == 'final'


def test_configuration_review_is_atomic_and_scoped_to_one_plan(client):
    a = member(client)
    ds = '2026-06-07'
    p = plan(client, ds, ds)
    other = plan(client, ds, ds)
    p = ok(edit(client, p, slot(p, ds), member_id=a, locked=True))
    body = dict(name='A', periods=[dict(start=ds,end=ds)], rotations=[dict(kind='remote',start=ds,end=ds)])
    path = f'/api/members/{a}'
    tokens = confirmed(client.put(path,json=body), 'へき地')
    assert saved(client, p)==p
    ok(client.put(path,json={**body,'confirmations':tokens}))
    other = saved(client, other)
    confirmed(edit(client, other, slot(other,ds), member_id=a, confirmations=tokens), 'へき地')
    assert ok(post(client,saved(client,p)))['rule_warnings'][0]['approved']
    ok(client.request('DELETE', f"/api/plans/{p['id']}",json={'version':saved(client,p)['version']}))
    with db.connect() as conn:
        assert not conn.execute('SELECT * FROM plan_exceptions').fetchall()


def test_fairness_repair_keeps_approved_nights_and_does_not_add_more():
    period = dict(start='2026-06-01',end='2026-06-30')
    members = [dict(id=i,name=str(i),archived=False,periods=[period],events=[],rotations=[]) for i in (1,2)]
    members[0]['rotations']=[dict(kind='anesthesia', **period)]
    slots=[dict(id=i, date=f'2026-06-{d:02}', kind='night', number=1, enabled=1, member_id=1,locked=i<=2)
           for i,d in enumerate((1,3,8,10),1)]
    p={**period,'approvals':[{'rule':'before_weekday','assignments':[[1,1],[2,1]]}]}
    repaired=enforce_plan_fairness(p,slots,[],members,{},42)
    assert [s['member_id'] for s in repaired]==[1,1,2,2]


def test_excess_fixed_total_requires_separate_confirmation(client, monkeypatch):
    a = member(client, 'A')
    member(client, 'B')
    ds = '2026-10-17'
    p = plan(client, ds, ds)
    p = ok(edit(client, p, slot(p, ds), member_id=a))
    other = slot(p, ds, 'day')
    tokens = confirmed(edit(client, p, other, member_id=a), '同日に')
    p = ok(edit(client, p, other, member_id=a, confirmations=tokens))
    proposal = post(client,p)
    totals = confirmed(proposal, '2回以上の差')
    candidate_id = proposal.json()['detail']['candidate_id']
    assert saved(client, p) == p
    assert post(client,p,candidate_id='invalid',confirmations=totals).status_code == 409
    with monkeypatch.context() as patched:
        patched.setattr('app.main.generate',lambda *args,**kw: pytest.fail('unexpected second search'))
        p = ok(post(client, p, confirmations=totals, candidate_id=candidate_id))
    assert len(p['rule_warnings']) == 2
    assert ok(post(client,p))['plan_summary'][0]['total'] == 2


def test_shortfall_is_reviewed_for_specific_month_member_count_and_locks(client):
    ds = '2027-04-03'
    a = member(client, rotations=[dict(kind='remote',start='2027-04-01',end='2027-04-30')])
    p = plan(client)
    sid = slot(p, ds, 'day')
    tokens = confirmed(edit(client,p,sid,member_id=a), 'へき地')
    p = ok(edit(client,p,sid,member_id=a,confirmations=tokens))
    totals = confirmed(post(client,p), '現在1回')
    assert saved(client,p) == p
    p = ok(post(client,p,confirmations=totals))
    assert len(p['rule_warnings']) == 2
    assert [s['id'] for s in p['slots'] if s['member_id']] == [sid]
    assert ok(post(client,p,'finalize'))['status'] == 'final'


def test_swap_approval_keeps_auto_counterpart_replaceable(client):
    period = dict(start='2026-06-01', end='2026-06-05')
    a = member(client, 'A', rotations=[dict(kind='anesthesia', **period)])
    b = member(client, 'B')
    p = plan(client, **period)
    one, two, three = [slot(p, ds) for ds in ('2026-06-01', '2026-06-03', '2026-06-05')]
    legacy(p, [(one,a), (two,b), (three,a)])
    p = saved(client,p)
    tokens = confirmed(edit(client,p,three,target_id=two),'月1回')
    p = ok(edit(client,p,three,target_id=two,confirmations=tokens))
    assert {s['id'] for s in p['slots'] if s['locked']} == {two}
    p = ok(post(client,p))
    assert not p['rule_warnings']
    assert next(s for s in p['slots'] if s['id']==one)['member_id'] == b


def test_new_rotation_affecting_old_automatic_duties_does_not_pin_them(client):
    a = member(client, 'A')
    b = member(client, 'B')
    ds = '2026-06-01'
    p = plan(client,ds,ds)
    sid = slot(p,ds)
    legacy(p,[(sid,a)])
    path=f'/api/members/{a}'
    body=dict(name='A', periods=[dict(start=ds,end=ds)], rotations=[dict(kind='remote',start=ds,end=ds)])
    tokens=confirmed(client.put(path,json=body),'へき地')
    ok(client.put(path,json={**body,'confirmations':tokens}))
    p=saved(client,p)
    assert not any(s['locked'] for s in p['slots'])
    p=ok(post(client,p))
    assert not p['rule_warnings']
    assert next(s for s in p['slots'] if s['id']==sid)['member_id']==b


def test_monthly_shortfall_does_not_cancel_another_members_required_four(client):
    ds='2027-04-03'
    a=member(client,'A',rotations=[dict(kind='remote',start='2027-04-01',end='2027-04-30')])
    member(client,'B')
    p=plan(client)
    sid=slot(p,ds,'day')
    tokens=confirmed(edit(client,p,sid,member_id=a),'へき地')
    p=ok(edit(client,p,sid,member_id=a,confirmations=tokens))
    totals=confirmed(post(client,p),'現在1回')
    assert len(totals)==2
    p=ok(post(client,p,confirmations=totals))
    assert [m['total'] for m in p['plan_summary']]==[1,4]


def test_new_working_day_requires_review_and_removing_it_expires_consent(client):
    period=dict(start='2026-06-01', end='2026-06-05')
    a=member(client,rotations=[dict(kind='anesthesia',**period)])
    p=plan(client,**period)
    for ds in ('2026-06-01','2026-06-05'):
        p=ok(edit(client,p,slot(p,ds),member_id=a,locked=True))
    day='2026-06-06'
    def change(**kw):
        return client.post('/api/working-days',json={'date':day,**kw})
    tokens=confirmed(change(),'月1回')
    assert saved(client,p)==p
    ok(change(confirmations=tokens))
    assert saved(client,p)['rule_warnings'][0]['approved']
    ok(change(enabled=False))
    assert not saved(client,p)['rule_warnings']
    confirmed(change(confirmations=tokens),'月1回')


def test_an_approved_conflict_does_not_hide_other_pairs(client):
    a=member(client)
    p=plan(client,'2026-10-17','2026-10-18')
    p=ok(edit(client,p,slot(p,'2026-10-17'),member_id=a))
    day=slot(p,'2026-10-18','day')
    tokens=confirmed(edit(client,p,day,member_id=a),'翌日')
    p=ok(edit(client,p,day,member_id=a,confirmations=tokens))
    night=slot(p,'2026-10-18')
    response=edit(client,p,night,member_id=a)
    assert len(confirmed(response,'同日に'))==2
    assert '翌日' in response.text
    assert saved(client,p)==p
