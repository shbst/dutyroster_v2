import asyncio
import logging
from queue import Queue, Empty
from threading import Thread, Lock, Event as ThreadEvent
from time import monotonic
import json
import secrets
import calendar
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Literal
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, model_validator
from .db import initialize, connect, all_members, all_slots
from .approvals import (copy_approvals, diagnostics, is_manual, load_approvals, prior_plans, prior_scopes,
                        require_review, review, review_violations, save_approvals, total_violations)
from .rules import START, END, YEAR2, plan_summary, dates, holiday, holiday_name, validate, summary, reasons, anesthesia_checks, HARD_RULES, SOFT_RULES, exact_month_errors, exact_month_members, inherited
from .solver import generate, SearchInfeasible
from .rotations import ROTATION_SITES, normalize_legacy_rotation

ROOT=Path(__file__).resolve().parent.parent
_generation_jobs={}
_generation_jobs_lock=Lock()
_review_candidates={}

@asynccontextmanager
async def lifespan(app):
    initialize()
    yield

app=FastAPI(title='当直ノート',lifespan=lifespan)

@app.middleware('http')
async def same_origin(request:Request, call_next):
    # Reject cross-origin writes to the local/shared server.
    origin=request.headers.get('origin')
    if request.method not in ('GET','HEAD','OPTIONS') and origin and origin!=str(request.base_url).rstrip('/'):
        return JSONResponse({'detail':'別のサイトからの更新は許可されていません。'},status_code=403)
    response=await call_next(request)
    response.headers['X-Content-Type-Options']='nosniff'
    if request.url.path.startswith('/api/'):
        response.headers['Cache-Control']='no-store'
    elif request.url.path=='/' or request.url.path.startswith('/static/'):
        response.headers['Cache-Control']='no-cache'
    return response

class Period(BaseModel):
    start:date
    end:date
    @model_validator(mode='after')
    def check(self):
        if not START<=self.start<=self.end<=END: raise ValueError('期間は2026/4/1〜2028/3/31内で指定してください')
        return self

class Rotation(Period):
    kind:Literal['anesthesia','internal_c','psychiatry','outpatient','community','remote']
    hospital:str=Field(default='',max_length=80)

    @model_validator(mode='after')
    def check_placement(self):
        self.kind, self.hospital = normalize_legacy_rotation(self.kind, self.hospital)
        if self.hospital not in {value for value, label in ROTATION_SITES[self.kind]}:
            raise ValueError('研修科に対応する配属先を選択してください')
        return self

class Event(BaseModel):
    date:date
    kind:Literal['counseling','training','no_training']='counseling'
    @model_validator(mode='after')
    def check(self):
        if not START<=self.date<=END: raise ValueError('研修日は対象期間内にしてください')
        if self.kind=='counseling' and self.date.weekday()!=5: raise ValueError('カウンセリング研修は土曜日を指定してください')
        return self

class Confirmable(BaseModel):
    confirmations:list[str]=Field(default_factory=list)

class Member(Confirmable):
    name:str=Field(min_length=1,max_length=40)
    color:str=Field(default='#dce9fb',pattern=r'^#[0-9a-fA-F]{6}$')
    archived:bool=False
    periods:list[Period]=Field(min_length=1,max_length=30)
    rotations:list[Rotation]=Field(default_factory=list,max_length=100)
    events:list[Event]=Field(default_factory=list,max_length=200)
    @model_validator(mode='after')
    def check(self):
        self.name=self.name.strip()
        if not self.name: raise ValueError('名前を入力してください')
        for records in (self.periods,self.rotations):
            ordered=sorted(records,key=lambda p:p.start)
            if any(a.end>=b.start for a,b in zip(ordered,ordered[1:])): raise ValueError('同じ種類の期間を重複させないでください')
        return self

class NewPlan(Period):
    name:str=Field(default='当直表',min_length=1,max_length=80)

class ExtendPlan(BaseModel):
    version:int
    name:str=Field(min_length=1,max_length=80)
    end:date

class Edit(Confirmable):
    version:int
    slot_id:int
    member_id:int|None=None
    target_id:int|None=None
    locked:bool|None=None

class SlotEdit(BaseModel):
    version:int
    enabled:bool

class Version(Confirmable):
    version:int
    candidate_id:str|None=None

class HolidayInput(Confirmable):
    date:date
    name:str=Field(min_length=1,max_length=40)

class WorkingDayInput(Confirmable):
    date:date
    enabled:bool=True

    @model_validator(mode='after')
    def check(self):
        if not START<=self.date<=END: raise ValueError('日付は2026/4/1〜2028/3/31内で指定してください')
        return self

def custom_holidays(db):
    # False is a weekday override; strings remain compatible with old snapshots.
    result={r['date']:r['name'] for r in db.execute('SELECT * FROM holidays')}
    result.update({r['date']:False for r in db.execute('SELECT * FROM working_days')})
    return result

def check_calendar_edit(db, d):
    previous=(d-timedelta(days=1)).isoformat()
    if db.execute("SELECT id FROM plans WHERE start<=? AND end>=? AND status='final'",(d.isoformat(),previous)).fetchone():
        raise HTTPException(409,'この日または前日を含む確定表の編集を再開してください')

def sync_calendar_day(db, d, previous, confirmations):
    ds=d.isoformat()
    if holiday(d,custom_holidays(db)):
        db.execute("UPDATE slots SET enabled=1 WHERE date=? AND number=1 AND origin='auto'",(ds,))
    else:
        if db.execute("SELECT 1 FROM assignments a JOIN slots s ON s.id=a.slot_id WHERE s.date=? AND s.kind='day'",(ds,)).fetchone():
            raise HTTPException(422,'この日の日直に割り当てがあります。日直の割り当てを解除してから平日扱いにしてください。')
        db.execute("UPDATE slots SET enabled=0 WHERE date=? AND kind='day'",(ds,))
    check_all(db, previous=previous, confirmations=confirmations)
    db.execute('UPDATE plans SET version=version+1')

@app.post('/api/working-days')
def set_working_day(data:WorkingDayInput):
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        check_calendar_edit(db,data.date)
        previous=prior_plans(db,all_members(db),custom_holidays(db))
        if data.enabled:
            db.execute('INSERT OR IGNORE INTO working_days(date) VALUES(?)',(data.date.isoformat(),))
        else:
            db.execute('DELETE FROM working_days WHERE date=?',(data.date.isoformat(),))
        sync_calendar_day(db,data.date,previous,data.confirmations)
    return {'ok':True}
def plan_row(db,pid):
    row=db.execute('SELECT * FROM plans WHERE id=?',(pid,)).fetchone()
    if not row: raise HTTPException(404,'当直表が見つかりません')
    return dict(row)
def writable(db,pid,version):
    p=plan_row(db,pid)
    if p['version']!=version: raise HTTPException(409,'別の操作で更新されています。再読み込みしてください。')
    if p['status']=='final': raise HTTPException(409,'確定済みです。「編集を再開」を押してください。')
    return p
def snapshot(db,pid,action):
    state={'plan':plan_row(db,pid),'slots':all_slots(db,pid),'members':all_members(db),'holidays':custom_holidays(db),
           'approvals':load_approvals(db,pid)}
    db.execute('INSERT INTO history(plan_id,action,snapshot) VALUES(?,?,?)',(pid,action,json.dumps(state,ensure_ascii=False)))
    return state
def bump(db,pid): db.execute('UPDATE plans SET version=version+1 WHERE id=?',(pid,))
def check_all(db,pid=None,*,previous=None,confirmations=(),touched=(),finalize=False):
    members=all_members(db); custom=custom_holidays(db)
    ids=[pid] if pid is not None else [r['id'] for r in db.execute('SELECT id FROM plans')]
    errors=[]; pending=[]
    for plan_id in ids:
        slots=all_slots(db,plan_id)
        unlocked={s['id'] for s in slots if not s['locked']}
        active, requests, invalid=review(plan_row(db,plan_id),slots,members,custom,
            load_approvals(db,plan_id),confirmations,previous=(previous or {}).get(plan_id,()),
            touched=touched,finalize=finalize,settings_edit=pid is None)
        errors.extend(f'当直表 #{plan_id}：{error}' for error in invalid)
        pending.extend(requests)
        save_approvals(db,plan_id,active)
        db.executemany('UPDATE assignments SET locked=1 WHERE slot_id=?',
                       [(s['id'],) for s in slots if s['locked'] and s['id'] in unlocked])
    require_review(pending,errors)

def persist_slots(db,slots):
    for s in slots:
        db.execute('UPDATE slots SET enabled=?,origin=? WHERE id=?',(s['enabled'],s['origin'],s['id']))
        db.execute('DELETE FROM assignments WHERE slot_id=?',(s['id'],))
        if s.get('member_id') is not None:
            db.execute('INSERT INTO assignments(slot_id,member_id,locked,source) VALUES(?,?,?,?)',(s['id'],s['member_id'],s.get('locked',0),s.get('source') or 'manual'))

@app.get('/api/bootstrap')
def bootstrap():
    with connect() as db:
        return {'api_version':3,'members':all_members(db),'plans':[dict(r) for r in db.execute('SELECT * FROM plans ORDER BY start DESC')],
                'hard_rules':HARD_RULES,'soft_rules':SOFT_RULES,'holidays':custom_holidays(db),'rotation_sites':ROTATION_SITES}

@app.post('/api/members')
def create_member(data:Member):
    return save_member(None,data)

@app.put('/api/members/{mid}')
def update_member(mid:int,data:Member):
    return save_member(mid,data)

def save_member(mid,data):
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        previous=prior_plans(db,all_members(db),custom_holidays(db))
        if mid is None:
            mid=db.execute('INSERT INTO members(name,color,archived) VALUES(?,?,?)',(data.name,data.color,data.archived)).lastrowid
        else:
            if not db.execute('SELECT id FROM members WHERE id=?',(mid,)).fetchone(): raise HTTPException(404,'メンバーが見つかりません')
            db.execute('UPDATE members SET name=?,color=?,archived=? WHERE id=?',(data.name,data.color,data.archived,mid))
        for table in ('eligibility','rotations','training_events'): db.execute(f'DELETE FROM {table} WHERE member_id=?',(mid,))
        for p in data.periods: db.execute('INSERT INTO eligibility(member_id,start,end) VALUES(?,?,?)',(mid,p.start.isoformat(),p.end.isoformat()))
        for r in data.rotations: db.execute('INSERT INTO rotations(member_id,kind,hospital,start,end) VALUES(?,?,?,?,?)',(mid,r.kind,r.hospital,r.start.isoformat(),r.end.isoformat()))
        for e in data.events: db.execute('INSERT OR IGNORE INTO training_events(member_id,date,kind) VALUES(?,?,?)',(mid,e.date.isoformat(),e.kind))
        check_all(db,previous=previous,confirmations=data.confirmations)
        db.execute('UPDATE plans SET version=version+1')
    return {'id':mid}

@app.post('/api/holidays')
def add_holiday(data:HolidayInput):
    ds=data.date.isoformat()
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        check_calendar_edit(db,data.date)
        previous=prior_plans(db,all_members(db),custom_holidays(db))
        db.execute('INSERT OR REPLACE INTO holidays(date,name) VALUES(?,?)',(ds,data.name))
        db.execute('DELETE FROM working_days WHERE date=?',(ds,))
        sync_calendar_day(db,data.date,previous,data.confirmations)
    return {'ok':True}

def add_initial_slots(db, pid, start, end):
    custom=custom_holidays(db); chosen=set(); weeks={}
    for d in dates(start,end):
        if d.weekday()<5: weeks.setdefault(d-timedelta(days=d.weekday()),[]).append(d)
    for monday,week in weeks.items():
        # Only the first week can have weekdays in the copied period.
        used=0
        if monday<start:
            used=db.execute("""SELECT COUNT(*) FROM slots WHERE plan_id=? AND date>=? AND date<?
                               AND kind='night' AND number=1 AND enabled=1""",
                            (pid,monday.isoformat(),start.isoformat())).fetchone()[0]
        hs=sum(holiday(d,custom) for d in week)
        options=sorted([d for d in week if not holiday(d,custom)],key=lambda d:({4:0,0:1,2:2,1:3,3:4}[d.weekday()]))
        chosen.update(options[:max(0,3-used-hs)])
    for d in dates(start,end):
        for kind in ('day','night'):
            for number in (1,2):
                on=number==1 and (holiday(d,custom) or (kind=='night' and d in chosen))
                db.execute('INSERT INTO slots(plan_id,date,kind,number,enabled) VALUES(?,?,?,?,?)',(pid,d.isoformat(),kind,number,on))


@app.post('/api/plans')
def create_plan(data:NewPlan):
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        pid=db.execute('INSERT INTO plans(name,start,end) VALUES(?,?,?)',(data.name,data.start.isoformat(),data.end.isoformat())).lastrowid
        add_initial_slots(db,pid,data.start,data.end)
        return {'id':pid}


@app.post('/api/plans/{pid}/extend')
def extend_plan(pid:int,data:ExtendPlan):
    """Create an independent draft, including an exact copy of the prefix."""
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        source=plan_row(db,pid)
        if data.version!=source['version']:
            raise HTTPException(409,'元の当直表が更新されています。再読み込みしてください。')
        start=date.fromisoformat(source['end'])+timedelta(days=1)
        if not start<=data.end<=END:
            raise HTTPException(422,'新しい終了日は元の終了日より後、2028/3/31までで指定してください。')
        if not data.name.strip():
            raise HTTPException(422,'タイトルを入力してください。')
        new_id=db.execute('INSERT INTO plans(name,start,end,generation_start) VALUES(?,?,?,?)',
                          (data.name.strip(),source['start'],data.end.isoformat(),start.isoformat())).lastrowid
        ids={}
        slots=all_slots(db,pid)
        for s in slots:
            sid=db.execute('INSERT INTO slots(plan_id,date,kind,number,enabled,origin) VALUES(?,?,?,?,?,?)',
                           (new_id,s['date'],s['kind'],s['number'],s['enabled'],s['origin'])).lastrowid
            ids[s['id']]=sid
            if s['member_id'] is not None:
                db.execute('INSERT INTO assignments(slot_id,member_id,locked,source) VALUES(?,?,?,?)',
                           (sid,s['member_id'],s['locked'],s['source']))
        copy_approvals(db,source,slots,new_id,start.isoformat(),ids)
        add_initial_slots(db,new_id,start,data.end)
        return {'id':new_id,'generation_start':start.isoformat()}

@app.get('/api/plans/{pid}')
def get_plan(pid:int):
    with connect() as db:
        p=plan_row(db,pid); slots=all_slots(db,pid); members=all_members(db); custom=custom_holidays(db); all_s=slots
        months=sorted(set(d.strftime('%Y-%m') for d in dates(p['start'],p['end'])))
        unfilled=[]
        for s in slots:
            if s['enabled'] and not s.get('member_id'):
                candidates=[m for m in members if not m['archived'] and not reasons(m,s,custom)]
                reason='対象期間・研修条件に合うメンバーがいません' if not candidates else '現在の案では未充足です。月の上限・当直翌日の勤務禁止・固定勤務・枠数を確認してください'
                unfilled.append({'slot_id':s['id'],'date':s['date'],'kind':s['kind'],'number':s['number'],'reason':reason})
        run=db.execute('SELECT result FROM generation_runs WHERE plan_id=? ORDER BY id DESC LIMIT 1',(pid,)).fetchone()
        history=[dict(r) for r in db.execute('SELECT id,action,created_at FROM history WHERE plan_id=? ORDER BY id DESC LIMIT 10',(pid,))]
        errors,warnings=diagnostics(p,slots,members,custom,load_approvals(db,pid))
        return {**p,'slots':slots,'members':members,'months':months,'days':{d.isoformat():{'holiday':holiday(d,custom),'name':holiday_name(d,custom)} for d in dates(p['start'],p['end'])},
                'plan_summary':plan_summary(slots,members,custom,p['start'],p['end']),'summaries':{m:summary(all_s,members,custom,m) for m in months},'anesthesia_checks':{m:anesthesia_checks(slots,members,custom,m) for m in months},'errors':errors,'rule_warnings':warnings,'unfilled':unfilled,'last_run':json.loads(run['result']) if run else None,'history':history}

@app.post('/api/plans/{pid}/generate')
def generate_plan(pid:int,data:Version):
    return run_generation(pid,data)


def generate_candidate(p, slots, members, custom, seed, progress):
    """Try strict totals first. Only proven infeasibility with fixed duties
    warrants proposing a specific exception, which is reviewed before saving."""
    fixed_months={s['date'][:7] for s in slots if s['member_id'] and (s['locked'] or inherited(p,s))}
    p['short_months']=set()
    while True:
        try:
            return generate(p,slots,[],members,custom,seed,**({'progress':progress} if progress else {}))
        except SearchInfeasible as exc:
            if exc.fairness and fixed_months and not p.get('fixed_imbalance'):
                p['fixed_imbalance']=True
            elif (not exc.fairness and exc.month in fixed_months - p['short_months']
                  and exact_month_members(p,members,exc.month)):
                p['short_months'].add(exc.month)
            else:
                raise
            if progress: progress(stage='固定勤務を維持できる案を再確認中',month=None)


def review_candidate(pid, version, candidate_id=None, candidate=None):
    """Keep a bounded set of unsaved results for the confirmation round trip.

    Re-running a randomized search could give a different shortfall. No member
    records are cached. A resumed result still passes every check before commit.
    """
    with _generation_jobs_lock:
        now=monotonic()
        for key, (created, _) in list(_review_candidates.items()):
            if now-created>900:
                del _review_candidates[key]
        if candidate is not None:
            if len(_review_candidates)>=8:
                del _review_candidates[next(iter(_review_candidates))]
            candidate_id=secrets.token_urlsafe(24)
            _review_candidates[pid,version,candidate_id]=(now,candidate)
            return candidate_id
        entry=_review_candidates.pop((pid,version,candidate_id),None)
        if not entry:
            raise HTTPException(409,'確認中の候補が失効しました。自動生成をやり直してください。')
        return entry[1]


def run_generation(pid, data, progress=None):
    with connect() as db:
        p=writable(db,pid,data.version); slots=all_slots(db,pid); external=[]; members=all_members(db); custom=custom_holidays(db)
        # Inherited automatic conflicts remain visible as historical warnings.
        # They cannot waive a conflict involving even one newly assigned slot.
        prefix=[s for s in slots if inherited(p,s)]
        retained=[s for s in slots if s.get('member_id') and (is_manual(s) or inherited(p,s))]
        saved=load_approvals(db,pid)
        legacy=[scope for scope in prior_scopes(prefix,members,custom,automatic_only=True) if scope not in saved]
        approvals,pending,errors=review(p,retained,members,custom,saved,data.confirmations,previous=legacy)
        require_review(pending,errors)
    fixed=[s for s in retained if s.get('locked') or inherited(p,s)]
    # An unlocked former exception must not be available to a new automatic
    # assignment, even if the search returns the same person in the same slot.
    errors=validate(fixed,members,custom,approvals+legacy)
    if errors: raise HTTPException(422,errors)
    approvals=prior_scopes(fixed,members,custom)
    p['approvals']=approvals
    if data.candidate_id:
        seed,result,report=review_candidate(pid,data.version,candidate_id=data.candidate_id)
    else:
        seed=secrets.randbelow(1000000)
        try: result,report=generate_candidate(p,slots,members,custom,seed,progress)
        except ValueError as e: raise HTTPException(422,str(e))
    if progress: progress(stage='勤務条件を最終確認中',month=None)
    if [s for s in result if inherited(p,s)]!=prefix:
        raise HTTPException(422,'引き継いだ期間に変更があるため、生成結果を保存しませんでした。')
    if {(s['id'],s['member_id']) for s in result if s['locked']} != {(s['id'],s['member_id']) for s in fixed if s['locked']}:
        raise HTTPException(422,'固定勤務が変更されたため、生成結果を保存しませんでした。')
    totals,pending,errors=review_violations(p,members,total_violations(p,result,members,generating=True),saved,data.confirmations,[])
    if pending and not errors:
        candidate_id=review_candidate(pid,data.version,candidate=(seed,result,report))
        raise HTTPException(422,{'code':'confirmation_required','violations':pending,'candidate_id':candidate_id})
    require_review(pending,errors)
    approvals=approvals+totals
    errors=validate(result+external,members,custom,approvals)+exact_month_errors(p,result+external,members,approvals,generating=True)
    if errors: raise HTTPException(422,errors)
    if progress: progress(stage='配置結果を保存中',month=None)
    with connect() as db:
        db.execute('BEGIN IMMEDIATE'); writable(db,pid,data.version)
        snapshot(db,pid,'追加期間の自動生成' if prefix else '自動生成')
        persist_slots(db,[s for s in result if not inherited(p,s)])
        bump(db,pid)
        carried=[a for a in saved if a['rule'].startswith('shortfall:') and a['rule'].split(':')[1]<(p.get('generation_start') or p['start'])[:7]]
        save_approvals(db,pid,carried+[a for a in approvals if a not in legacy])
        db.execute('INSERT INTO generation_runs(plan_id,seed,result,inputs) VALUES(?,?,?,?)',(pid,seed,json.dumps(report),json.dumps({'members':members,'holidays':custom,'external':external,'approvals':approvals,'generation_start':p.get('generation_start'),'rule_version':8},ensure_ascii=False)))
    return get_plan(pid)

@app.post('/api/plans/{pid}/generation/{generation_id}/cancel')
def cancel_generation(pid:int,generation_id:str):
    with _generation_jobs_lock:
        job=_generation_jobs.get(generation_id)
        if job is None: return {'requested':False}
        if job['pid']!=pid: raise HTTPException(404,'生成処理が見つかりません')
        job['stopped'].set()
    return {'requested':True}


@app.post('/api/plans/{pid}/generate-stream')
def generate_stream(pid:int,data:Version):
    # Validate before opening the stream so ordinary HTTP errors stay actionable.
    with connect() as db: writable(db,pid,data.version)
    async def events():
        queue=Queue(); stopped=ThreadEvent(); generation_id=secrets.token_urlsafe(24)
        with _generation_jobs_lock:
            _generation_jobs[generation_id]={'pid':pid,'stopped':stopped}
        def progress(**info):
            if stopped.is_set(): raise ValueError('進捗画面との接続が終了したため生成を中止しました。')
            queue.put({'type':'progress',**info})
        def worker():
            try:
                result=run_generation(pid,data,progress)
                queue.put({'type':'result','plan':result})
            except HTTPException as exc:
                queue.put({'type':'cancelled'} if stopped.is_set() else {'type':'error','detail':exc.detail})
            except ValueError as exc:
                queue.put({'type':'cancelled'} if stopped.is_set() else {'type':'error','detail':str(exc)})
            except Exception:
                logging.exception('Streaming generation failed')
                queue.put({'type':'error','detail':'生成処理でエラーが発生しました。画面を再読み込みして状態を確認してください。'})
            finally:
                with _generation_jobs_lock: _generation_jobs.pop(generation_id,None)
        Thread(target=worker,daemon=True).start()
        try:
            yield json.dumps({'type':'progress','stage':'生成を開始しています','completed_months':0,'generation_id':generation_id},ensure_ascii=False)+'\n'
            while True:
                try: event=await asyncio.to_thread(queue.get,True,1)
                except Empty: event={'type':'heartbeat'}
                yield json.dumps(event,ensure_ascii=False)+'\n'
                if event['type'] in ('result','error','cancelled'): break
        finally:
            stopped.set()
    return StreamingResponse(events(),media_type='application/x-ndjson',headers={'X-Accel-Buffering':'no'})


@app.post('/api/plans/{pid}/assignment')
def edit_assignment(pid:int,data:Edit):
    with connect() as db:
        db.execute('BEGIN IMMEDIATE'); writable(db,pid,data.version)
        slots=all_slots(db,pid); byid={s['id']:s for s in slots}; s=byid.get(data.slot_id)
        if not s: raise HTTPException(404,'枠が見つかりません')
        state=snapshot(db,pid,'担当者の変更')
        previous=prior_scopes(state['slots'],state['members'],state['holidays'])
        touched=set()
        if data.locked is not None and 'member_id' not in data.model_fields_set and data.target_id is None:
            if not s.get('member_id'): raise HTTPException(422,'担当者を入れてから固定してください')
            s['locked']=int(data.locked)
            if data.locked: touched.add(s['id'])
        else:
            if s['locked']: raise HTTPException(422,'固定を解除してから変更してください')
            if data.target_id is not None:
                if data.locked is not None: raise HTTPException(422,'移動・交換と固定は別々に行ってください')
                t=byid.get(data.target_id)
                if not t or not t['enabled']: raise HTTPException(422,'移動先は有効な枠を指定してください')
                if t['locked']: raise HTTPException(422,'移動先が固定されています')
                s['member_id'],t['member_id']=t['member_id'],s['member_id']; t['source']='manual'
                touched.add(t['id'])
            else:
                if data.member_id is not None and not db.execute('SELECT id FROM members WHERE id=?',(data.member_id,)).fetchone():
                    raise HTTPException(422,'メンバーが見つかりません')
                s['member_id']=data.member_id
            if data.locked is not None:
                if not s.get('member_id'): raise HTTPException(422,'担当者を入れてから固定してください')
                s['locked']=int(data.locked)
            s['source']='manual'
            touched.add(s['id'])
            if not s['enabled']: raise HTTPException(422,'この枠を有効にしてください')
        persist_slots(db,slots)
        check_all(db,pid,previous={pid:previous},confirmations=data.confirmations,touched=touched)
        bump(db,pid)
    return get_plan(pid)

@app.put('/api/plans/{pid}/slots/{sid}')
def edit_slot(pid:int,sid:int,data:SlotEdit):
    with connect() as db:
        db.execute('BEGIN IMMEDIATE'); writable(db,pid,data.version)
        slots=all_slots(db,pid); s=next((s for s in slots if s['id']==sid),None)
        if not s: raise HTTPException(404,'枠が見つかりません')
        if s['locked'] or s.get('member_id'): raise HTTPException(422,'担当者を解除してから枠を変更してください')
        d=date.fromisoformat(s['date']); custom=custom_holidays(db)
        if s['kind']=='day' and not holiday(d,custom): raise HTTPException(422,'平日の日直は作成できません')
        if s['number']==2 and data.enabled:
            first=next(t for t in slots if t['date']==s['date'] and t['kind']==s['kind'] and t['number']==1)
            if not first['enabled']: raise HTTPException(422,'先に1枠目を有効にしてください')
        if s['number']==1 and not data.enabled and any(t['date']==s['date'] and t['kind']==s['kind'] and t['number']==2 and t['enabled'] for t in slots): raise HTTPException(422,'先に2枠目を解除してください')
        snapshot(db,pid,'必要枠の変更'); s['enabled']=int(data.enabled); s['origin']='manual'; persist_slots(db,slots); bump(db,pid)
    return get_plan(pid)

@app.post('/api/plans/{pid}/undo')
def undo(pid:int,data:Version):
    with connect() as db:
        db.execute('BEGIN IMMEDIATE'); writable(db,pid,data.version)
        row=db.execute("SELECT * FROM history WHERE plan_id=? AND action!='確定' ORDER BY id DESC LIMIT 1",(pid,)).fetchone()
        if not row: raise HTTPException(422,'取り消せる操作がありません')
        snap=json.loads(row['snapshot']); persist_slots(db,snap['slots'])
        save_approvals(db,pid,snap.get('approvals',[]))
        previous=prior_scopes(snap['slots'],snap['members'],snap['holidays'])
        check_all(db,pid,previous={pid:previous},confirmations=data.confirmations)
        db.execute('DELETE FROM history WHERE id=?',(row['id'],)); bump(db,pid)
    return get_plan(pid)

@app.post('/api/plans/{pid}/finalize')
def finalize(pid:int,data:Version):
    with connect() as db:
        db.execute('BEGIN IMMEDIATE'); p=writable(db,pid,data.version)
        slots=all_slots(db,pid); members=all_members(db)
        previous=prior_scopes(slots,members,custom_holidays(db))
        check_all(db,pid,previous={pid:previous},confirmations=data.confirmations,finalize=True,
                  touched={s['id'] for s in slots if is_manual(s)})
        errors=exact_month_errors(p,slots,members,load_approvals(db,pid))
        if errors: raise HTTPException(422,errors)
        if any(s['date'] < YEAR2.isoformat() and s['enabled'] and not s.get('member_id') for s in all_slots(db,pid)): raise HTTPException(422,'未割り当ての枠があります')
        snapshot(db,pid,'確定'); db.execute("UPDATE plans SET status='final',version=version+1 WHERE id=?",(pid,))
    return get_plan(pid)

@app.post('/api/plans/{pid}/reopen')
def reopen(pid:int,data:Version):
    with connect() as db:
        p=plan_row(db,pid)
        if p['version']!=data.version: raise HTTPException(409,'再読み込みしてください')
        db.execute("UPDATE plans SET status='draft',version=version+1 WHERE id=?",(pid,))
    return get_plan(pid)

@app.get('/api/plans/{pid}/pdf')
def pdf(pid:int):
    from .pdf import make_pdf
    data=get_plan(pid)
    with connect() as db:
        if data['status']=='final':
            r=db.execute("SELECT snapshot FROM history WHERE plan_id=? AND action='確定' ORDER BY id DESC LIMIT 1",(pid,)).fetchone()
            if r:
                saved=json.loads(r['snapshot']); data['members']=saved['members']; data['slots']=saved['slots']
                data['summaries']={m:summary(saved['slots'],saved['members'],saved['holidays'],m) for m in data['months']}
                data['plan_summary']=plan_summary(saved['slots'],saved['members'],saved['holidays'],data['start'],data['end'])
    return Response(make_pdf(data),media_type='application/pdf',headers={'Content-Disposition':f'inline; filename="duty-{data["start"]}.pdf"'})

@app.delete('/api/plans/{pid}')
def delete_plan(pid:int,data:Version):
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        p=plan_row(db,pid)
        if p['version']!=data.version: raise HTTPException(409,'別の操作で更新されています。再読み込みしてください。')
        db.execute('DELETE FROM assignments WHERE slot_id IN (SELECT id FROM slots WHERE plan_id=?)',(pid,))
        for table in ('slots','history','generation_runs'):
            db.execute(f'DELETE FROM {table} WHERE plan_id=?',(pid,))
        db.execute('DELETE FROM plans WHERE id=?',(pid,))
    return {'ok':True}

app.mount('/static',StaticFiles(directory=ROOT/'static'),name='static')
@app.get('/')
def index(): return FileResponse(ROOT/'static/index.html')
