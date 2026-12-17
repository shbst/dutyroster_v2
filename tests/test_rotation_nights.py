import pytest
from app.rules import validate
from test_app import client, member, plan, edit


@pytest.mark.parametrize('kind,other,label', [
    ('anesthesia', 'internal_c', '麻酔科'),
    ('internal_c', 'anesthesia', '内科C'),
])
def test_department_limit_in_editor_and_generator(client, kind, other, label):
    ds = '2026-06-07'
    def register(name, department):
        return member(client, name, rotations=[dict(kind=department, start=ds, end=ds)])
    a, b, c = register('A', kind), register('B', kind), register('C', other)
    p = plan(client, ds, ds)
    first, second = [s['id'] for s in p['slots'] if s['kind']=='night']
    url = f"/api/plans/{p['id']}"
    p = client.put(f'{url}/slots/{second}', json=dict(version=p['version'], enabled=True)).json()
    p = edit(client, p, first, member_id=a).json()
    response = edit(client, p, second, member_id=b)
    assert response.status_code == 422 and label in response.text
    assert edit(client, p, second, member_id=c).status_code == 200
    p = client.get(url).json()
    p = edit(client, p, first, locked=True).json()
    response = client.post(url+'/generate', json=dict(version=p['version']))
    assert response.status_code == 200, response.text
    assigned = {s['id']:s['member_id'] for s in response.json()['slots']}
    assert assigned[first] == a and assigned[second] == c
    assert b in assigned.values()  # Same department on day duty is allowed.


def test_anesthesia_limit_uses_next_day_and_duty_month():
    period = dict(start='2026-06-01', end='2026-07-31')
    m = dict(id=1, name='A', periods=[period], events=[],
             rotations=[dict(kind='anesthesia', **period)])
    def errors(ds, custom=None):
        return validate([dict(date=d, kind='night', enabled=True, member_id=1)
                         for d in ('2026-06-07', ds)], [m], custom or {})
    assert '月1回' in errors('2026-06-30')[0]
    assert not errors('2026-07-01')
    assert not errors('2026-06-30', {'2026-07-01':'休院'})
    assert not errors('2026-06-12')
    assert errors('2026-06-12', {'2026-06-13':False})
    m['rotations'][0]['end'] = '2026-06-10'
    assert not errors('2026-06-30')


def test_generator_respects_monthly_limit(client):
    period = dict(start='2026-06-01', end='2026-06-03')
    mid = member(client, rotations=[dict(kind='anesthesia', **period)])
    p = plan(client, **period)
    response = client.post(f"/api/plans/{p['id']}/generate", json=dict(version=p['version']))
    assert response.status_code == 200, response.text
    assert sum(s['member_id']==mid for s in response.json()['slots']) == 1
