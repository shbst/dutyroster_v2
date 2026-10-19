import pytest
from ortools.sat.python import cp_model
from app.solver import (fairness_checkpoints,cumulative_fairness_ok,
                        enforce_plan_fairness,add_cumulative_fairness)
from app.rules import validate,exact_month_errors


def people(plan):
    return [dict(id=i,name=str(i),archived=False,
                 periods=[dict(start=plan['start'],end='2027-03-28' if i==3 else plan['end'])],
                 rotations=[],events=[]) for i in (1,2,3)]


def assignments(month,owners,start_id=1):
    return [dict(id=start_id+j,date=f'2027-{month:02}-{1+j*4:02}',kind='night',number=1,
                 enabled=1,origin='manual',member_id=mid,locked=False)
            for j,mid in enumerate(owners)]


def test_repair_enforces_march_and_surviving_members_cumulative_totals():
    p=dict(start='2027-03-01',end='2027-04-30');ms=people(p)
    ss=assignments(3,[1,1,1,1,2,2])+assignments(4,[1,2]*4,7)
    ss[0]['locked']=True
    result=enforce_plan_fairness(p,ss,[],ms,{},42)
    assert [sum(s['member_id']==i for s in result if s['date']<'2027-04-01') for i in (1,2,3)]==[2,2,2]
    assert [sum(s['member_id']==i for s in result) for i in (1,2,3)]==[6,6,2]
    assert result[0]['member_id']==1
    assert cumulative_fairness_ok(p,result,ms)
    assert not validate(result,ms,{}) and not exact_month_errors(p,result,ms)


def test_later_months_cannot_hide_an_unbalanced_departure_checkpoint():
    p=dict(start='2027-03-01',end='2027-04-10');ms=people(p)
    ss=assignments(3,[1,1,1,2,3,3])+assignments(4,[2,2],7)
    assert [sum(s['member_id']==i for s in ss) for i in (1,2)]==[3,3]
    assert not cumulative_fairness_ok(p,ss,ms)
    for s in ss:s['locked']=True
    with pytest.raises(ValueError,match='公平な回数配分を満たせません'):
        enforce_plan_fairness(p,ss,[],ms,{},42)


def test_survivors_use_plan_start_not_april_only():
    p=dict(start='2027-03-01',end='2027-04-10');ms=people(p)
    ss=assignments(3,[1,1,2,3,3])+assignments(4,[2,2],6)
    # April alone differs by two, but cumulative survivor totals are 2 and 3.
    assert cumulative_fairness_ok(p,ss,ms)


def test_joint_search_cannot_undo_past_checkpoint():
    p=dict(start='2027-03-01',end='2027-04-10');ms=people(p)
    past=assignments(3,[1,1,1,2,3,3]);future=assignments(4,[None,None],7)
    model=cp_model.CpModel();variables={}
    for s in future:
        for i in (1,2):variables[s['id'],i]=model.new_bool_var(f"{s['id']}_{i}")
        model.add(sum(variables[s['id'],i] for i in (1,2))==1)
    add_cumulative_fairness(model,p,ms,future,variables,fixed=past)
    assert cp_model.CpSolver().solve(model)==cp_model.INFEASIBLE


def test_checkpoints_follow_membership_changes_and_partial_end():
    p=dict(start='2027-02-15',end='2027-05-10');ms=people(p)
    assert fairness_checkpoints(p,ms)==[
        {'end':'2027-03-31','members':(1,2,3)},
        {'end':'2027-05-10','members':(1,2)},
    ]
