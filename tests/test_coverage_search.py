import math
import pytest
from ortools.sat.python import cp_model
from app.solver import generate, solve_with_progress
from test_backtracking import slot


@pytest.mark.parametrize('initial_status',[cp_model.UNKNOWN,cp_model.FEASIBLE])
def test_coverage_keeps_objective_after_timeout_or_empty_candidate(monkeypatch,initial_status):
    model=cp_model.CpModel(); assigned=model.new_bool_var('assigned')
    missing=model.new_bool_var('missing');model.add(missing+assigned==1);model.minimize(missing)
    solver=cp_model.CpSolver();solver.parameters.max_time_in_seconds=3
    real=cp_model.CpSolver.solve;calls=[]
    def solve(self,m,*args):
        calls.append((self.parameters.max_time_in_seconds,m.has_objective(),self.parameters.stop_after_first_solution))
        if len(calls)==1:
            if initial_status==cp_model.FEASIBLE:
                empty=m.clone();empty.add(assigned==0);real(self,empty,*args)
            return initial_status
        return real(self,m,*args)
    monkeypatch.setattr(cp_model.CpSolver,'solve',solve)
    assert solve_with_progress(solver,model,None,complete_coverage=True)==cp_model.OPTIMAL
    assert solver.value(assigned)==1
    assert len(calls)==2 and math.isinf(calls[1][0]) and calls[1][1] and not calls[1][2]
    assert solver.parameters.max_time_in_seconds==3


def test_coverage_can_prove_partial_assignment_is_best():
    model=cp_model.CpModel();a=model.new_bool_var('a');b=model.new_bool_var('b')
    model.add(a+b<=1);model.minimize(2-a-b)
    solver=cp_model.CpSolver();solver.parameters.max_time_in_seconds=0
    assert solve_with_progress(solver,model,None,complete_coverage=True)==cp_model.OPTIMAL
    assert solver.value(a)+solver.value(b)==1


def test_empty_month_is_rejected_even_when_other_month_is_filled():
    p=dict(start='2027-02-01',end='2027-03-31')
    ms=[dict(id=1,name='A',archived=False,periods=[dict(start='2027-02-01',end='2027-02-28')],rotations=[],events=[])]
    with pytest.raises(ValueError,match='配置できません'):
        generate(p,[slot(1,'2027-02-01'),slot(2,'2027-03-01')],[],ms,{},42)


def test_filled_coverage_survives_optional_improvement_timeouts(monkeypatch):
    real=cp_model.CpSolver.solve
    def solve(self,m,*args):
        limit=self.parameters.max_time_in_seconds
        if limit in (3,4,7):return cp_model.UNKNOWN
        return real(self,m,*args)
    monkeypatch.setattr(cp_model.CpSolver,'solve',solve)
    p=dict(start='2027-03-01',end='2027-03-31')
    ms=[dict(id=1,name='A',archived=False,periods=[p.copy()],rotations=[],events=[])]
    result,reports=generate(p,[slot(1,'2027-03-01'),slot(2,'2027-03-03')],[],ms,{},42)
    assert all(s['member_id']==1 for s in result)
    assert reports[0]['status']=='FEASIBLE' and reports[0]['improvement_status']=='UNKNOWN'
