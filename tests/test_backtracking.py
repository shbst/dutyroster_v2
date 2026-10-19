import copy
import math
import pytest
from ortools.sat.python import cp_model
from app.solver import generate, solve_with_progress
from app.rules import validate, exact_month_errors


def slot(i, ds):
    return dict(id=i,date=ds,kind='night',number=1,enabled=1,
                origin='manual',member_id=None,locked=False)


def test_backtracking_expands_one_month_at_a_time_and_preserves_prefix():
    p=dict(start='2027-02-01',end='2027-05-31')
    ms=[dict(id=1,name='A',archived=False,periods=[p.copy()],rotations=[],events=[])]
    ds=['2027-02-10','2027-03-29','2027-03-31','2027-04-01','2027-04-08',
        '2027-04-15','2027-04-22','2027-04-30','2027-05-01',
        '2027-05-08','2027-05-15','2027-05-22']
    ss=[slot(i,d) for i,d in enumerate(ds,1)]
    ss[0].update(locked=True,member_id=1)
    original=copy.deepcopy(ss); events=[]
    result,reports=generate(p,ss,[],ms,{},42,progress=lambda **e:events.append(e))
    retries=[e['stage'] for e in events if '再探索中' in e.get('stage','')]
    assert retries==['2027-04〜2027-05の配置枠と担当者を再探索中',
                     '2027-03〜2027-05の配置枠と担当者を再探索中']
    assert result[0]['member_id']==1 and result[0]['locked']
    assert result[1]['member_id']==1
    assert not result[2]['member_id']  # March 31 must give way to April 1.
    assert result[3]['member_id']==1
    assert not validate(result,ms,{})
    assert not exact_month_errors(p,result,ms)
    assert [r['month'] for r in reports]==['2027-02','2027-03','2027-04','2027-05']
    assert ss==original
    assert sum(e.get('stage')=='月の配置完了' and e.get('month')=='2027-02' for e in events)==1


def test_unknown_retries_without_deadline_and_preserves_constraints(monkeypatch):
    model=cp_model.CpModel(); x=model.new_int_var(0,5,'x')
    model.add(x>=3); model.minimize(x)
    solver=cp_model.CpSolver(); solver.parameters.max_time_in_seconds=0.01
    real=cp_model.CpSolver.solve; calls=[]
    def solve(self,m,*args):
        calls.append(self.parameters.max_time_in_seconds)
        if len(calls)==1: return cp_model.UNKNOWN
        return real(self,m,*args)
    monkeypatch.setattr(cp_model.CpSolver,'solve',solve)
    assert solve_with_progress(solver,model,None)==cp_model.FEASIBLE
    assert solver.value(x)>=3
    assert len(calls)==2 and math.isinf(calls[1])
    assert solver.parameters.max_time_in_seconds==0.01
    assert model.has_objective()


def test_proven_infeasible_does_not_retry_forever():
    model=cp_model.CpModel(); model.add(False)
    solver=cp_model.CpSolver()
    assert solve_with_progress(solver,model,None)==cp_model.INFEASIBLE


def test_progress_disconnect_interrupts_search_without_a_candidate(monkeypatch):
    from threading import Event
    stopped=Event()
    monkeypatch.setattr(cp_model.CpSolver,'solve',lambda *args: (stopped.wait(5),cp_model.UNKNOWN)[1])
    monkeypatch.setattr(cp_model.CpSolver,'stop_search',lambda self:stopped.set())
    calls=[]
    def progress(**event):
        calls.append(event)
        if len(calls)>1: raise ValueError('接続が終了')
    with pytest.raises(ValueError,match='接続が終了'):
        solve_with_progress(cp_model.CpSolver(),cp_model.CpModel(),progress)
    assert stopped.is_set()


def test_fairness_failure_can_reopen_automatic_slots():
    p=dict(start='2027-04-27',end='2027-05-03')
    ms=[dict(id=i,name=str(i),archived=False,periods=[p.copy()],rotations=[],events=[]) for i in (1,2)]
    ms[0]['events']=[dict(date=d,kind='counseling') for d in ('2027-04-28','2027-04-30')]
    ms[1]['events']=[dict(date=d,kind='counseling') for d in ('2027-04-27','2027-05-01','2027-05-03')]
    ss=[slot(i,d) for i,d in enumerate(('2027-04-27','2027-04-28','2027-04-30','2027-05-01','2027-05-03'),1)]
    for s in ss[3:]: s['kind']='day'
    ss[2].update(kind='night',origin='auto',enabled=0)
    events=[]
    result,_=generate(p,ss,[],ms,{},42,progress=lambda **e:events.append(e))
    assert any('再探索中' in e.get('stage','') for e in events)
    assert result[2]['enabled'] and result[2]['member_id']==2
    assert [sum(s['member_id']==i for s in result) for i in (1,2)]==[3,2]
    assert not validate(result,ms,{})


def test_optional_improvement_keeps_its_time_limit(monkeypatch):
    calls=[]
    def unknown(*args):
        calls.append(1)
        return cp_model.UNKNOWN
    monkeypatch.setattr(cp_model.CpSolver,'solve',unknown)
    assert solve_with_progress(cp_model.CpSolver(),cp_model.CpModel(),None,require_solution=False)==cp_model.UNKNOWN
    assert len(calls)==1

