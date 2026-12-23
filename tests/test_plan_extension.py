import json

import pytest

from app import db
from test_app import client, edit, member, plan


def ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def fetch(client, pid):
    return ok(client.get(f'/api/plans/{pid}'))


def post(client, p, action, **kw):
    return client.post(f"/api/plans/{p['id']}/{action}",json={'version':p['version'], **kw})


def extend(client, p, end):
    created=ok(post(client,p,'extend',name='続き',end=end))
    return fetch(client,created['id'])


def slot(p,ds,kind='night',number=1):
    return next(s for s in p['slots'] if (s['date'],s['kind'],s['number'])==(ds,kind,number))


def copied(p,end):
    return [{k:v for k,v in s.items() if k not in ('plan_id','id')} for s in p['slots'] if s['date']<=end]


def test_upgrade_saved_plan_keeps_original_dates_and_generation_range(tmp_path,monkeypatch):
    monkeypatch.setattr(db,'DB_PATH',tmp_path/'previous.sqlite3')
    with db.connect() as conn:
        conn.executescript(db.SCHEMA.replace('generation_start TEXT, ', ''))
        conn.execute("INSERT INTO plans(name,start,end,status) VALUES('元の表','2027-01-01','2027-02-28','final')")
    db.initialize()
    db.initialize()
    with db.connect() as conn:
        row=conn.execute('SELECT name,start,end,status,generation_start FROM plans').fetchone()
        assert tuple(row)==('元の表','2027-01-01','2027-02-28','final',None)


def test_approved_shortfall_with_mixed_locked_and_auto_duties_survives_extension(client):
    member(client)
    p=ok(post(client,plan(client),'generate'))
    assigned=[s for s in p['slots'] if s['member_id']]
    p=ok(edit(client,p,assigned[0]['id'],locked=True))
    p=ok(edit(client,p,assigned[-1]['id'],member_id=None))
    review=post(client,p,'finalize').json()['detail']
    p=ok(post(client,p,'finalize',confirmations=[v['token'] for v in review['violations']]))
    q=extend(client,p,'2027-05-02')
    assert len(q['rule_warnings'])==1 and q['rule_warnings'][0]['approved']
    q=ok(post(client,q,'generate'))
    q=ok(post(client,q,'finalize'))
    assert q['rule_warnings'][0]['approved']
    assert copied(p,p['end'])==copied(q,p['end'])


def test_extend_final_multiple_months_and_extend_copy_again(client):
    a=member(client,'A')
    b=member(client,'B')
    p=plan(client,'2027-02-28','2027-02-28')
    p=ok(edit(client,p,slot(p,p['end'],'day')['id'],member_id=b,locked=True))
    p=ok(edit(client,p,slot(p,p['end'])['id'],member_id=a))
    p=ok(post(client,p,'finalize'))
    q=extend(client,p,'2027-05-15')
    assert q['status']=='draft' and q['id']!=p['id'] and q['version']==1
    assert q['generation_start']=='2027-03-01' and q['start']==p['start']
    assert q['months']==['2027-02','2027-03','2027-04','2027-05']
    assert q['end']=='2027-05-15' and len(q['slots'])==(1+31+30+15)*4
    assert not q['history'] and q['last_run'] is None
    assert copied(p,p['end'])==copied(q,p['end'])
    assert not any(s['member_id'] for s in q['slots'] if s['date']>p['end'])
    assert sum(m['total'] for m in q['plan_summary'])==2
    assert fetch(client,p['id'])==p
    r=extend(client,q,'2027-06-30')
    assert r['generation_start']=='2027-05-16'
    assert copied(r,q['end'])==copied(q,q['end'])
    ok(client.request('DELETE',f"/api/plans/{q['id']}",json={'version':q['version']}))
    assert fetch(client,r['id'])==r and fetch(client,p['id'])==p


def test_stream_generates_only_added_months_and_preserves_empty_and_manual_slots(client):
    for name in ('A','B','C'): member(client,name)
    p=plan(client,'2027-03-30','2027-03-31')
    p=ok(post(client,p,'generate'))
    sid=slot(p,'2027-03-30')['id']
    p=ok(edit(client,p,sid,member_id=None))
    extra=slot(p,'2027-03-30',number=2)
    p=ok(client.put(f"/api/plans/{p['id']}/slots/{extra['id']}",json={'version':p['version'],'enabled':True}))
    q=extend(client,p,'2027-05-02')
    before=q['slots']
    response=post(client,q,'generate-stream')
    events=[json.loads(line) for line in response.text.splitlines()]
    assert events[-1]['type']=='result',events[-1]
    generated=events[-1]['plan']
    assert [r['month'] for r in generated['last_run']]==['2027-04','2027-05']
    assert {e['total_months'] for e in events if 'total_months' in e}=={2}
    assert generated['slots'][:8]==before[:8]
    assert all(r['total']==4 for r in generated['summaries']['2027-04'])
    assert any(s['member_id'] for s in generated['slots'] if s['date'].startswith('2027-05'))
    assert ok(post(client,generated,'undo'))['slots']==before
    assert fetch(client,p['id'])==p


def test_extension_uses_last_night_and_previous_totals(client):
    a=member(client,'A')
    b=member(client,'B')
    p=plan(client,'2027-02-28','2027-02-28')
    p=ok(edit(client,p,slot(p,p['end'])['id'],member_id=a))
    q=extend(client,p,'2027-03-01')
    for _ in range(2):
        q=ok(post(client,q,'generate'))
        assert slot(q,'2027-03-01')['member_id']==b
        assert sorted(r['total'] for r in q['plan_summary'])==[1,1]
        assert copied(p,p['end'])==copied(q,p['end'])
    assert fetch(client,p['id'])==p


def test_finishing_month_counts_duties_already_assigned_before_extension(client):
    a=member(client)
    p=plan(client,'2027-04-01','2027-04-15')
    p=ok(edit(client,p,slot(p,'2027-04-03','day')['id'],member_id=a))
    q=ok(post(client,extend(client,p,'2027-04-30'),'generate'))
    assert copied(p,p['end'])==copied(q,p['end'])
    assert sum(s['member_id']==a for s in q['slots'] if s['date']>p['end'])==3
    assert q['summaries']['2027-04'][0]['total']==4


def test_partial_week_counts_existing_enabled_dates_and_holidays(client):
    p=plan(client,'2027-03-29','2027-03-31')
    q=extend(client,p,'2027-04-02')
    assert [s['date'] for s in q['slots'] if s['enabled']]==['2027-03-29','2027-03-30','2027-03-31']
    ok(client.post('/api/holidays',json={'date':'2027-04-02','name':'追加の休日'}))
    r=extend(client,fetch(client,p['id']),'2027-04-02')
    assert slot(r,'2027-04-02','day')['enabled'] and slot(r,'2027-04-02')['enabled']
    assert not slot(r,'2027-04-01')['enabled']


def test_same_month_copy_keeps_empty_slots_and_approved_violations(client):
    a=member(client,'A',rotations=[dict(kind='anesthesia',start='2026-06-01',end='2026-06-30')])
    p=plan(client,'2026-06-01','2026-06-03')
    p=ok(edit(client,p,slot(p,'2026-06-01')['id'],member_id=a))
    sid=slot(p,'2026-06-03')['id']
    review=edit(client,p,sid,member_id=a).json()['detail']
    p=ok(edit(client,p,sid,member_id=a,confirmations=[v['token'] for v in review['violations']]))
    q=extend(client,p,'2026-06-10')
    assert q['rule_warnings'][0]['approved']
    q=ok(post(client,q,'generate'))
    assert q['rule_warnings'][0]['approved']
    assert copied(p,p['end'])==copied(q,p['end'])
    assert not slot(q,'2026-06-08')['member_id']
    assert fetch(client,p['id'])==p


def test_legacy_automatic_conflict_remains_a_warning_not_an_approval(client):
    a=member(client,'A',rotations=[dict(kind='anesthesia',start='2026-06-01',end='2026-06-30')])
    p=plan(client,'2026-06-01','2026-06-03')
    with db.connect() as conn:
        for ds in ('2026-06-01','2026-06-03'):
            conn.execute("INSERT INTO assignments(slot_id,member_id,source) VALUES(?,?,'auto')",
                         (slot(p,ds)['id'],a))
    p=fetch(client,p['id'])
    q=extend(client,p,'2026-06-10')
    q=ok(post(client,q,'generate'))
    assert q['rule_warnings']==p['rule_warnings'] and not q['rule_warnings'][0]['approved']
    assert copied(p,p['end'])==copied(q,p['end'])
    assert not slot(q,'2026-06-08')['member_id']


@pytest.mark.parametrize('end', ['2027-02-27','2027-02-28','2028-04-01'])
def test_bad_period_and_stale_source_do_not_create_plans(client,end):
    p=plan(client,'2027-02-01','2027-02-28')
    assert post(client,p,'extend',name='続き',end=end).status_code==422
    assert post(client,p,'extend',name='続き',end='2027-03-31',version=0).status_code==409
    assert post(client,p,'extend',name='  ',end='2027-03-31').status_code==422
    assert len(ok(client.get('/api/bootstrap'))['plans'])==1
    assert fetch(client,p['id'])==p
