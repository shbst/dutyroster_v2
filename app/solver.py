"""Monthly CP-SAT scheduling. Hard rules are shared with the editor validator."""
import calendar
import random
from collections import Counter
from math import gcd
from datetime import date, timedelta
from threading import Event, Thread
from ortools.sat.python import cp_model
from .rules import rotation_night_limits, generation_months, inherited
from .rules import YEAR2, dates, eligible, reasons, holiday, holiday_duty, category, rotation_on, anesthesia_groups, shifts_conflict, exact_month_members, validate

GAP_PENALTIES = {1:400,2:260,3:180,4:110,5:60,6:25,7:5}

class SearchInfeasible(ValueError):
    """Only proven infeasibility triggers a wider search."""


def solve_with_progress(solver, model, progress, *, require_solution=True, complete_coverage=False, **info):
    def run(search_model):
        done=Event(); errors=[]
        if progress: progress(**info,candidates=0)
        class Updates(cp_model.CpSolverSolutionCallback):
            def __init__(self):
                super().__init__(); self.count=0; self.last=-1
            def on_solution_callback(self):
                self.count+=1
                if progress and self.WallTime()-self.last>=0.5:
                    self.last=self.WallTime()
                    try: progress(**info,candidates=self.count)
                    except Exception as exc:
                        errors.append(exc); self.StopSearch()
        updates=Updates()
        def watch():
            while not done.wait(1):
                try: progress(**info,candidates=updates.count)
                except Exception as exc:
                    errors.append(exc); solver.stop_search(); return
        watcher=Thread(target=watch,daemon=True) if progress else None
        if watcher: watcher.start()
        try: status=solver.solve(search_model,updates)
        finally:
            done.set()
            if watcher: watcher.join()
        if errors: raise errors[0]
        if progress: progress(**info,candidates=updates.count,search_status=solver.status_name(status))
        return status
    status=run(model)
    if complete_coverage and (status==cp_model.UNKNOWN or
                              (status==cp_model.FEASIBLE and solver.objective_value>0)):
        # Coverage is not an optional quality improvement. Keep its objective
        # until all required slots are filled or the minimum deficit is proven.
        limit=solver.parameters.max_time_in_seconds
        first=solver.parameters.stop_after_first_solution
        solver.parameters.max_time_in_seconds=float('inf')
        solver.parameters.stop_after_first_solution=False
        info={**info,'stage':info.get('stage','探索中')+'（未割当を減らす探索を継続中）'}
        try: status=run(model)
        finally:
            solver.parameters.max_time_in_seconds=limit
            solver.parameters.stop_after_first_solution=first
        if status==cp_model.FEASIBLE and solver.objective_value>0:
            raise ValueError('未割当を減らす探索が完了していません。途中の結果は保存していません。')
    elif status==cp_model.UNKNOWN and require_solution:
        # Keep every constraint, including achieved objective bounds. Seek one
        # feasible assignment without spending unlimited time proving optimality.
        feasible=model.clone(); feasible.clear_objective()
        limit=solver.parameters.max_time_in_seconds
        first=solver.parameters.stop_after_first_solution
        solver.parameters.max_time_in_seconds=float('inf')
        solver.parameters.stop_after_first_solution=True
        info={**info,'stage':info.get('stage','探索中')+'（時間制限なしで配置案を探索中）'}
        try: status=run(feasible)
        finally:
            solver.parameters.max_time_in_seconds=limit
            solver.parameters.stop_after_first_solution=first
        # Optimality of the feasibility model says nothing about the objective.
        if status==cp_model.OPTIMAL: status=cp_model.FEASIBLE
    return status


def pinned(s, mid):
    return bool(s.get('locked') and s.get('member_id') == mid)


def check_pins(plan, slots, members, custom):
    # Search constraints below reserve the capacity occupied by these constants.
    # Only an explicitly approved conflict may use more than the normal limit.
    fixed = [s for s in slots if s.get('locked') and s.get('member_id')]
    errors = validate(fixed, members, custom, plan.get('approvals', ()))
    if errors:
        raise ValueError('固定勤務が勤務条件と矛盾しています。' + '、'.join(errors))


def add_rotation_night_limits(model, slots, members, custom, variables):
    groups = {}
    fixed = Counter()
    for m in members:
        if not m['rotations']:
            continue
        for s in slots:
            v = variables.get((s['id'], m['id']))
            if v is not None:
                for key in rotation_night_limits(m, s, custom):
                    groups.setdefault(key, []).append(v)
                    if pinned(s, m['id']):
                        fixed[key] += 1
    for key, group in groups.items():
        if fixed[key] > 1:
            model.add(sum(group) == fixed[key])
        elif len(group) > 1:
            model.add_at_most_one(group)


def generate(plan, slots, external, members, custom, seed, progress=None):
    # Preserve copied slots, including empty ones, in every solver pass. These
    # locks are local to the search and never overwrite the user's lock flags.
    prefix={s['id']:s for s in slots if inherited(plan,s)}
    if prefix:
        slots=[dict(s,locked=1) if s['id'] in prefix else s for s in slots]
    check_pins(plan, slots, members, custom)
    months=generation_months(plan)
    windows=[[month] for month in months]
    reports=[]; joint_fairness=False; coverage=None
    while True:
        try:
            result,summary=_generate(plan,slots,external,members,custom,seed,progress,
                                     windows,reports,joint_fairness,coverage)
            for s in result:
                if s['id'] in prefix:
                    s['locked']=prefix[s['id']]['locked']
            return result,summary
        except SearchInfeasible as exc:
            if joint_fairness and exc.fairness:
                raise
            # Internal failures carry the latest completed prefix; do not solve
            # unaffected earlier months again or modify the caller's input.
            slots=exc.slots; reports=exc.reports
            index=exc.window_index
            if exc.fairness:
                joint_fairness=True
                coverage={month:(sum(bool(s['enabled'] and s.get('member_id')) for s in slots if s['date'].startswith(month)),
                                 sum(bool(s['enabled'] and s.get('member_id')) for s in slots if s['date'].startswith(month) and holiday(date.fromisoformat(s['date']),custom))) for month in months}
            elif index==0:
                exc.fairness=joint_fairness
                raise
            if index>0:
                windows[index-1:index+1]=[windows[index-1]+windows[index]]
                index-=1
            start=windows[index][0]
            reports=[r for r in reports if r['month']<start]
            if progress:
                progress(stage=f"{start}〜{windows[index][-1]}の配置枠と担当者を再探索中",
                         month=None,completed_months=len(reports),total_months=len(months))


def _generate(plan, slots, external, members, custom, seed, progress, windows, initial_reports, joint_fairness, coverage):
    rng=random.Random(seed)
    slots=[dict(s) for s in slots]
    members=[m for m in members if not m['archived'] or any(s.get('member_id')==m['id'] and s.get('locked') for s in slots)]
    if not members: raise ValueError('当直対象のメンバーを登録してください。')
    reports=list(initial_reports)
    months=generation_months(plan)
    for window_index,window in enumerate(windows):
        if reports and window[-1]<=reports[-1]['month']: continue
        month=window[-1]; start_month=window[0]
        def fail(message):
            exc=SearchInfeasible(message)
            exc.slots=slots; exc.reports=reports; exc.window_index=window_index; exc.fairness=False
            exc.month=month
            raise exc
        def update(**info):
            if progress: progress(month=month,completed_months=len(reports),total_months=len(months),**info)
        if progress: update(stage='勤務条件と固定枠を確認中')
        group=[s for s in slots if s['date'][:7] in window]
        exact_by_month={ym:{m['id'] for m in exact_month_members(plan,members,ym)}
                        if ym not in plan.get('short_months',()) else set() for ym in window}
        exact_ids=set().union(*exact_by_month.values())
        # Later unlocked assignments will be regenerated; earlier solved months and all locks are fixed context.
        context=external+[s for s in slots if s['date'][:7] not in window and (s['date'][:7]<start_month or s.get('locked')) and s.get('member_id')]
        for m in members:
            if len(window)>1 or m['id'] not in exact_ids: continue
            fixed_dates=[s['date'] for s in group if pinned(s,m['id'])]
            possible_dates={s['date'] for s in group
                            if (s['enabled'] or (s['origin']=='auto' and s['kind']=='night' and s['number']==1 and not s.get('locked') and not holiday(date.fromisoformat(s['date']),custom)))
                            and not reasons(m,s,custom)
                            and not (s.get('locked') and s.get('member_id')!=m['id'])
                            and not any(t.get('member_id')==m['id'] and shifts_conflict(t,s) for t in context)}
            capacity=len(fixed_dates)+len(possible_dates.difference(fixed_dates))
            if capacity<4:
                days=len(possible_dates.union(fixed_dates))
                fail(f"{month} {m['name']}：2年目の月4回ちょうどを満たせません。対象期間・研修条件・有効な枠・固定勤務を考慮すると勤務可能日は{days}日です（固定分を含め最大{capacity}回）。")
        model=cp_model.CpModel(); x={}; used={}; enabled={}; soft=[]; missing=[]; missing_holiday=[]; total_fair=[]; category_fair=[]
        for s in group:
            d=date.fromisoformat(s['date']); sid=s['id']
            y=model.new_bool_var(f'on_{sid}'); enabled[sid]=y
            variable=d>=YEAR2 and s['origin']=='auto' and s['kind']=='night' and s['number']==1 and not holiday(d,custom) and not s.get('locked')
            if not variable: model.add(y==int(s['enabled']))
            else: soft.append(160*y)
            candidates=[]
            for m in members:
                mid=m['id']
                v=model.new_bool_var(f'x_{sid}_{mid}'); x[sid,mid]=v
                blocked=not pinned(s,mid) and (m['archived'] or reasons(m,s,custom) or any(t.get('member_id')==mid and shifts_conflict(t,s) for t in context))
                if blocked: model.add(v==0)
                if s.get('locked'):
                    model.add(v==int(mid==s.get('member_id')))
                candidates.append(v)
                # Seed only breaks otherwise similar choices.
                soft.append(rng.randrange(4)*v)
                for r in rotation_on(m,d):
                    prefers=r['kind'] in ('outpatient','community') or (r['kind']=='psychiatry' and r['hospital']=='shin_abuyama')
                    if prefers and not holiday_duty(s,custom): soft.append(100*v)
            model.add(sum(candidates)<=y)
            miss=model.new_bool_var(f'missing_{sid}'); model.add(miss==y-sum(candidates)); missing.append(miss)
            if holiday(d,custom): missing_holiday.append(miss)
        add_rotation_night_limits(model, group, members, custom, x)
        for s in group:
            if s['number']==2:
                first=next(t for t in group if t['date']==s['date'] and t['kind']==s['kind'] and t['number']==1)
                model.add(enabled[s['id']]<=enabled[first['id']])
        # Expose the required capacity directly so insufficient weekly budgets
        # are detected before searching individual member assignments.
        if exact_ids: model.add(sum(enabled.values())>=4*sum(map(len,exact_by_month.values())))
        # Only this plan participates. Cap automatic weekdays at three per week,
        # counting weekday holidays; explicit extra slots and locks are retained.
        weeks={}
        for s in group:
            d=date.fromisoformat(s['date'])
            if d.weekday()<5 and s['kind']=='night' and s['number']==1:
                monday=d-timedelta(days=d.weekday()); weeks.setdefault(monday,[]).append(s)
        for monday,week in weeks.items():
            # First-year enabled slots are fixed too: preserve them even when
            # added slots/holidays exceed the automatic three-day baseline.
            # Reserve room for forced future days when a week crosses a month.
            outside_dates={t['date'] for t in slots if t['date'][:7]<start_month and t['kind']=='night' and t['number']==1 and t['enabled'] and monday<=date.fromisoformat(t['date'])<=monday+timedelta(days=4)}
            future_slots=[t for t in slots if t['date'][:7]>month and t['kind']=='night' and t['number']==1 and monday<=date.fromisoformat(t['date'])<=monday+timedelta(days=4)]
            def forced(t):
                return t['enabled'] and (date.fromisoformat(t['date'])<YEAR2 or t['origin']=='manual' or t.get('locked') or holiday(date.fromisoformat(t['date']),custom) or any(u['date']==t['date'] and u['kind']=='night' and u['number']==2 and u['enabled'] for u in slots))
            limit=max(0,sum(bool(forced(s)) for s in week),3-len(outside_dates)-sum(bool(forced(s)) for s in future_slots))
            model.add(sum(enabled[s['id']] for s in week)<=limit)
        for m in members:
            mid=m['id']; bydate={}
            fixed=[s for s in group if pinned(s,mid)]
            fixed_days=Counter(s['date'] for s in fixed)
            fixed_nights=Counter(s['date'] for s in fixed if s['kind']=='night')
            for s in group: bydate.setdefault(s['date'],[]).append(x[s['id'],mid])
            for ds,vs in bydate.items():
                u=model.new_bool_var(f'used_{mid}_{ds}')
                model.add(sum(vs)==max(1,fixed_days[ds])*u)
                used[mid,ds]=u
            ordered=sorted(bydate)
            for i,ds in enumerate(ordered):
                d=date.fromisoformat(ds)
                for other in ordered[i+1:]:
                    gap=(date.fromisoformat(other)-d).days
                    if gap>7: break
                    a=used[mid,ds]; b=used[mid,other]
                    if gap==1:
                        nights=sum(x[s['id'],mid] for s in group if s['date']==ds and s['kind']=='night')
                        model.add(nights+b<=max(1,fixed_nights[ds]+int(fixed_days[other]>0)))
                    pair=model.new_bool_var(f'near_{mid}_{ds}_{other}')
                    model.add(pair>=a+b-1)
                    soft.append(GAP_PENALTIES[gap]*pair)
                for t in context:
                    if t.get('member_id')==mid:
                        gap=abs((date.fromisoformat(t['date'])-d).days)
                        if 1<=gap<=7: soft.append(GAP_PENALTIES[gap]*used[mid,ds])
            for ym in window:
                count=sum(x[s['id'],mid] for s in group if s['date'].startswith(ym))+sum(t.get('member_id')==mid and t['date'].startswith(ym) for t in context)
                limit=max(4,sum(s['date'].startswith(ym) for s in fixed))
                if ym>=YEAR2.strftime('%Y-%m'): model.add(count<=limit)
                if mid in exact_by_month[ym]: model.add(count==limit)
            for ym in window:
                first=date.fromisoformat(ym+'-01'); last=first.replace(day=calendar.monthrange(first.year,first.month)[1])
                for r in m['rotations']:
                    if r['kind']!='anesthesia' or r['start']>last.isoformat() or r['end']<first.isoformat(): continue
                    period=[s for s in group if s['date'].startswith(ym) and r['start']<=s['date']<=r['end']]
                    if not period: continue
                    for key,target,weight,subset in anesthesia_groups(period,custom):
                        deficit=model.new_int_var(0,target,'anesthesia_deficit')
                        model.add(deficit>=target-sum(x[s['id'],mid] for s in subset)); soft.append(weight*deficit)
        # Preserve monthly and cumulative objectives when a window expands.
        cumulative_fair=[]; cumulative_total_fair=[]
        past=[s for s in slots if s['date'][:7]<start_month and s['enabled'] and s.get('member_id')]
        for ym in window:
            first=date.fromisoformat(ym+'-01'); last=first.replace(day=calendar.monthrange(first.year,first.month)[1])
            active_start=max(first,date.fromisoformat(plan['start'])); active_end=min(last,date.fromisoformat(plan['end']))
            for cumulative in (False,True):
                activity={m['id']:(int(any(eligible(m,d) for d in dates(active_start,active_end))) if cumulative
                                   else sum(eligible(m,d) for d in dates(active_start,active_end))) for m in members}
                divisor=gcd(*activity.values()) or 1
                weights={mid:days//divisor for mid,days in activity.items()}
                total_weight=sum(weights.values())
                for cat in (None,'weekday_night','holiday_day','holiday_night'):
                    subset=[s for s in group if (s['date'][:7]<=ym if cumulative else s['date'].startswith(ym)) and (cat is None or category(s,custom)==cat)]
                    counts={m['id']:sum(x[s['id'],m['id']] for s in subset)
                            + (sum(s['member_id']==m['id'] and (cat is None or category(s,custom)==cat) for s in past) if cumulative else 0) for m in members if weights[m['id']]}
                    total_count=sum(counts.values())
                    for mid,days in weights.items():
                        if not days: continue
                        dev=model.new_int_var(0,max(1,2*len(slots)*total_weight),'fair')
                        model.add_abs_equality(dev,counts[mid]*total_weight-total_count*days)
                        target=(cumulative_total_fair if cat is None else cumulative_fair) if cumulative else (total_fair if cat is None else category_fair)
                        target.append(dev)
        if joint_fairness and window_index==len(windows)-1:
            add_cumulative_fairness(model,plan,members,group,x,fixed=past)
            if coverage:
                for ym in window:
                    monthly=[s for s in group if s['date'].startswith(ym)]
                    for holiday_only,minimum in enumerate(coverage[ym]):
                        model.add(sum(x[s['id'],m['id']] for s in monthly for m in members
                                      if not holiday_only or holiday(date.fromisoformat(s['date']),custom))>=minimum)
        # A month with requested slots must never be accepted as an empty plan.
        # Keep this constraint even when several months are searched together.
        for ym in window:
            monthly=[s for s in group if s['date'].startswith(ym)]
            count=sum(x[s['id'],m['id']] for s in monthly for m in members)
            for s in monthly:
                model.add(count>=enabled[s['id']])
        solver=cp_model.CpSolver(); solver.parameters.max_time_in_seconds=3; solver.parameters.num_search_workers=4; solver.parameters.random_seed=seed
        # In a month blocked by fixed duties, minimize the actual shortfall
        # before distributing coverage. Never exceed the upper limit.
        targets=[(ym,m['id']) for ym in window if ym in plan.get('short_months',())
                 for m in exact_month_members(plan,members,ym)]
        stages=[]
        if targets:
            shortage=sum(max(4,sum(pinned(s,mid) for s in group if s['date'].startswith(ym)))
                         - sum(x[s['id'],mid] for s in group if s['date'].startswith(ym))
                         for ym,mid in targets)
            stages.append(('月4回に足りない勤務を最小化中',shortage))
        stages.extend([('休日枠を充足中',sum(missing_holiday)),('有効枠を充足中',sum(missing))])
        for label,objective in stages:
            model.minimize(objective); status=solve_with_progress(solver,model,update if progress else None,complete_coverage=True,stage=label)
            if status not in (cp_model.OPTIMAL,cp_model.FEASIBLE):
                if status==cp_model.INFEASIBLE and exact_ids:
                    fail(f'{month}：2年目の対象者全員を月4回ちょうどに配置できません。必要回数は{sum(map(len,exact_by_month.values()))*4}回です。週3日までの自動枠・手動指定枠の数、当直対象期間、研修条件、当直翌日の勤務禁止、固定勤務を確認してください。必要に応じて追加枠を指定してください。')
                if status==cp_model.INFEASIBLE: fail(f'{month}：現在の枠・固定勤務・研修条件・月4回・公平性の条件が矛盾しているため配置できません。')
                raise ValueError(f'{month}：有効な枠または固定勤務が配置条件と矛盾しています。枠の設定・研修条件・当直翌日の勤務禁止・固定勤務を確認してください。' if status==cp_model.INFEASIBLE else f'{month}：配置案の探索を完了できませんでした。結果は保存していません。')
            model.add(objective<=int(solver.value(objective)))
        def capture():
            saved={s['id']:(int(solver.value(enabled[s['id']])),next((m['id'] for m in members if solver.value(x[s['id'],m['id']])),None)) for s in group}
            model.clear_hints()
            for v in [*x.values(),*enabled.values()]: model.add_hint(v,solver.value(v))
            return saved
        fallback=capture()
        # Prioritize cumulative totals, then monthly totals and categories; then
        # improve spacing and rotation preferences without undoing those gains.
        solver.parameters.max_time_in_seconds=4
        for label,objective in (('全期間の合計回数を調整中',sum(cumulative_total_fair)),('月内の合計回数を調整中',sum(total_fair)),('全期間の勤務種別を調整中',sum(cumulative_fair)),('月内の勤務種別を調整中',sum(category_fair))):
            model.minimize(objective); status=solve_with_progress(solver,model,update if progress else None,require_solution=False,stage=label)
            if status in (cp_model.OPTIMAL,cp_model.FEASIBLE):
                model.add(objective<=int(solver.value(objective)))
                fallback=capture()
        model.minimize(sum(soft)); solver.parameters.max_time_in_seconds=7; status=solve_with_progress(solver,model,update if progress else None,require_solution=False,stage='勤務間隔と研修の希望条件を調整中')
        solved=status in (cp_model.OPTIMAL,cp_model.FEASIBLE)
        for s in group:
            on,mid=(int(solver.value(enabled[s['id']])),next((m['id'] for m in members if solver.value(x[s['id'],m['id']])),None)) if solved else fallback[s['id']]
            s.update(enabled=on,member_id=mid)
            if not s.get('locked'): s['source']='auto'
        for ym in window:
            reports.append({'month':ym,'status':solver.status_name(status) if solved else 'FEASIBLE','improvement_status':solver.status_name(status),'unfilled':sum(s['enabled'] and not s.get('member_id') for s in group if s['date'].startswith(ym))})
        if progress: progress(stage='月の配置完了',month=month,completed_months=len(reports),total_months=len(months))
    if progress: progress(stage='全期間の公平性を検証中',month=None,completed_months=len(months),total_months=len(months))
    try:
        slots=enforce_plan_fairness(plan,slots,external,members,custom,seed,progress=progress)
    except SearchInfeasible as exc:
        if joint_fairness:
            exc.fairness=True
            raise
        exc.slots=slots; exc.reports=reports; exc.window_index=len(windows)-1; exc.fairness=True
        raise
    return slots,reports


def fairness_checkpoints(plan, members):
    """Cumulative checkpoints before cohort changes, plus the plan's end."""
    checkpoints=[]
    for month in generation_months(plan):
        first=date.fromisoformat(month+'-01')
        last=first.replace(day=calendar.monthrange(first.year,first.month)[1])
        start=max(first,date.fromisoformat(plan['start']))
        end=min(last,date.fromisoformat(plan['end']))
        ids=tuple(m['id'] for m in members if any(eligible(m,d) for d in dates(start,end)))
        if checkpoints and checkpoints[-1]['members']==ids:
            checkpoints[-1]['end']=end.isoformat()
        else:
            checkpoints.append({'end':end.isoformat(),'members':ids})
    return [c for c in checkpoints if c['members']]


def fixed_totals(plan, period, members):
    """The minimum imposed by locks, counting mandatory months only once.

    A member with six fixed duties in May and four mandatory in April has
    ten unavoidable duties. No discretionary assignment may add to that excess.
    """
    locks=Counter((s['date'][:7],s['member_id']) for s in period if s.get('locked'))
    totals=Counter()
    if not locks:
        return totals
    for month in {s['date'][:7] for s in period if not inherited(plan,s)}:
        for m in exact_month_members(plan,members,month):
            key=(month,m['id'])
            locks[key]=max(4,locks[key])
    for (_,mid),count in locks.items():
        totals[mid]+=count
    return totals


def cumulative_fairness_ok(plan, slots, members):
    for checkpoint in fairness_checkpoints(plan,members):
        period=[s for s in slots if plan['start']<=s['date']<=checkpoint['end'] and s['enabled']]
        counts=Counter(s.get('member_id') for s in period)
        minimum=min(counts[mid] for mid in checkpoint['members'])
        forced=fixed_totals(plan,period,members) if plan.get('fixed_imbalance') else Counter()
        if any(counts[mid]>max(minimum+1,forced[mid]) for mid in checkpoint['members']):
            return False
    return True


def add_cumulative_fairness(model, plan, members, slots, variables, fixed=()):
    for checkpoint in fairness_checkpoints(plan,members):
        minimum=model.new_int_var(0,len(slots)+len(fixed),'cumulative_min')
        period=[s for s in (*slots,*fixed) if plan['start']<=s['date']<=checkpoint['end']]
        forced=fixed_totals(plan,period,members) if plan.get('fixed_imbalance') else Counter()
        for mid in checkpoint['members']:
            count=sum(variables.get((s['id'],mid),0) for s in slots
                      if plan['start']<=s['date']<=checkpoint['end'])
            count+=sum(bool(s['enabled'] and s.get('member_id')==mid) for s in fixed
                       if plan['start']<=s['date']<=checkpoint['end'])
            model.add(count>=minimum)
            if forced[mid]>1:
                upper=model.new_int_var(0,len(slots)+len(fixed)+1,'cumulative_upper')
                model.add_max_equality(upper,[minimum+1,forced[mid]])
                model.add(count<=upper)
            else:
                model.add(count<=minimum+1)


def enforce_plan_fairness(plan, slots, external, members, custom, seed, progress=None):
    """Repair all months jointly with hard quotas; never return an unverified fallback.

    Keep the selected slots and coverage unchanged. Only unlocked assignees may move.
    Monthly optimization alone can stop at FEASIBLE or freeze an unfortunate earlier
    month, so its objective value is not a whole-plan fairness guarantee.
    """
    check_pins(plan, slots, members, custom)
    filled=[s for s in slots if s['enabled'] and s.get('member_id')]
    def balanced(result):
        return cumulative_fairness_ok(plan,result,members)
    if balanced(slots): return slots
    model=cp_model.CpModel(); variables={}; changes=[]
    for s in filled:
        candidates=[]
        for m in members:
            mid=m['id']
            if not pinned(s,mid) and (m['archived'] or reasons(m,s,custom)): continue
            if s.get('locked') and s['member_id']!=mid: continue
            if any(t.get('member_id')==mid and shifts_conflict(s,t) for t in external): continue
            v=model.new_bool_var(f"repair_{s['id']}_{mid}")
            variables[s['id'],mid]=v; candidates.append(v)
            model.add_hint(v,int(s['member_id']==mid))
            if s['member_id']!=mid: changes.append(v)
        model.add(sum(candidates)==1)
    months=generation_months(plan)
    exact={month:{m['id'] for m in exact_month_members(plan,members,month)} for month in months}
    ordered=sorted(filled,key=lambda s:s['date'])
    add_cumulative_fairness(model,plan,members,filled,variables)
    add_rotation_night_limits(model, filled, members, custom, variables)
    for m in members:
        mid=m['id']
        for month in months:
            count=sum(variables.get((s['id'],mid),0) for s in filled if s['date'].startswith(month))
            limit=max(4,sum(pinned(s,mid) and s['date'].startswith(month) for s in filled))
            if month>=YEAR2.strftime('%Y-%m'): model.add(count<=limit)
            if mid in exact[month]:
                if month in plan.get('short_months',()):
                    # Repair must not create a shortage for somebody else.
                    model.add(count==sum(s['member_id']==mid for s in filled if s['date'].startswith(month)))
                else:
                    model.add(count==limit)
        for i,a in enumerate(ordered):
            for b in ordered[i+1:]:
                if (date.fromisoformat(b['date'])-date.fromisoformat(a['date'])).days>1: break
                if shifts_conflict(a,b) and not (pinned(a,mid) and pinned(b,mid)):
                    model.add(variables.get((a['id'],mid),0)+variables.get((b['id'],mid),0)<=1)
    # Preserve as much of the category/spacing optimization as possible while
    # satisfying the strict total quotas. A feasible solution already guarantees them.
    model.minimize(sum(changes))
    solver=cp_model.CpSolver()
    solver.parameters.max_time_in_seconds=30
    solver.parameters.num_search_workers=4
    solver.parameters.random_seed=seed
    status=solve_with_progress(solver,model,progress,stage='全月をまとめて回数差を調整中',month=None)
    if status not in (cp_model.OPTIMAL,cp_model.FEASIBLE):
        detail=('現在の配置枠・固定勤務・研修条件では全期間の公平な回数配分を満たせません。'
                if status==cp_model.INFEASIBLE else '全期間の公平な回数配分を確認できませんでした。')
        error=SearchInfeasible if status==cp_model.INFEASIBLE else ValueError
        raise error(detail+'対象者が変わる前の月末と表の最終時点で、その時点の対象者の累計差1回以内を必須としています。偏りのある案は保存していません。固定勤務や条件を確認してください。')
    result=[dict(s) for s in slots]
    filled_ids={s['id'] for s in filled}
    for s in result:
        if s['id'] in filled_ids:
            s['member_id']=next(m['id'] for m in members if (s['id'],m['id']) in variables
                                and solver.value(variables[s['id'],m['id']]))
    if not balanced(result) or validate(result+external,members,custom,plan.get('approvals',())):
        raise ValueError('全期間の公平性または勤務条件の検証に失敗しました。変更は保存していません。')
    return result
