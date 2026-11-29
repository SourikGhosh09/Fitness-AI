import json,time,hashlib,threading
from collections import defaultdict,deque
from datetime import datetime,timezone
from zoneinfo import ZoneInfo
from fastapi import FastAPI,Header,HTTPException,Request,Query
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import select,insert,update,delete,func
from sqlalchemy.exc import IntegrityError
from . import cloud_coach,db,security,engine,weekly,tutorials,learning,contributions,knowledge,survey,notion_sync,logbook
from .contracts import *
from .learning_contracts import LearningConsent,TrainingBatch

def create_app(database=None):
    database=database or db.make_engine()
    app=FastAPI(title='Adaptive Fitness OS',version='0.3.1',description='Experimental adaptive training API. See release gates before real-world use.')
    app.state.database=database
    import os
    origins=[x for x in os.getenv('CORS_ORIGINS','').split(',') if x]
    app.add_middleware(CORSMiddleware,allow_origins=origins,allow_methods=['GET','POST','PUT','DELETE'],allow_headers=['Authorization','Content-Type'])
    buckets=defaultdict(deque);lock=threading.Lock()
    @app.middleware('http')
    async def guard(request:Request,call_next):
        from starlette.responses import JSONResponse
        # Single-process defense; production ingress MUST supply distributed limits.
        now=time.monotonic();key=request.client.host if request.client else 'unknown'
        with lock:
            if len(buckets)>10000:
                for ip in list(buckets):
                    if not buckets[ip] or buckets[ip][-1]<now-60: del buckets[ip]
            q=buckets[key]
            while q and q[0]<now-60:q.popleft()
            limited=len(q)>=120
            if not limited:q.append(now)
        if limited:return JSONResponse({'detail':'Rate limit exceeded'},429,headers={'Retry-After':'60'})
        response=await call_next(request)
        response.headers['Cache-Control']='no-store'
        response.headers['X-Content-Type-Options']='nosniff'
        return response
    def auth(c,a,scope=None,session=False):return security.authenticate(c,a,scope,session)
    def profile(c,u):
        row=c.execute(select(db.profiles.c.data).where(db.profiles.c.user_id==u)).scalar_one_or_none()
        if not row:raise HTTPException(409,'Complete your profile first')
        return Profile(**row)
    def ready(c,u):
        r=c.execute(select(db.readiness).where(db.readiness.c.user_id==u).order_by(db.readiness.c.created_at.desc())).mappings().first()
        if not r or time.time()-r['created_at']>18*3600:raise HTTPException(409,'Complete a fresh readiness check')
        return Readiness(**r['data'])
    def catalog(c):
        rows=c.execute(select(db.exercises,db.exercise_metadata.c.data.label('metadata'),db.exercise_metadata.c.status.label('review_status')).join(db.exercise_metadata,db.exercises.c.id==db.exercise_metadata.c.exercise_id)).mappings()
        return [dict(r) for r in rows]
    def history(c,u):
        rows=c.execute(select(db.logs,db.workouts.c.plan.label('prescription'),db.workouts.c.day.label('workout_day')).join(db.workouts,db.logs.c.workout_id==db.workouts.c.id).where(db.logs.c.user_id==u,db.workouts.c.status=='completed').order_by(db.logs.c.created_at)).mappings();groups={}
        for r in rows:
            item=next((i for i in r['prescription']['items'] if i['exercise_id']==r['exercise_id']),None)
            target=item.get('reps') if item else None
            value={**r['data'],'target_reps':target,'target_sets':item.get('sets') if item else None,'primary_muscles':item.get('primary_muscles',[]) if item else [],'secondary_muscles':item.get('secondary_muscles',[]) if item else []}
            session=groups.setdefault(r['exercise_id'],{}).setdefault(r['workout_id'],{'day':r['workout_day'],'values':[]})
            session['values'].append(value)
        out={}
        for e,sessions in groups.items():
            summaries=[];last=None;primary=[];secondary=[]
            for workout_id,session in sessions.items():
                values=session['values'];performed=[v for v in values if not v['skipped'] and v['rpe'] is not None]
                primary=values[-1].get('primary_muscles',primary);secondary=values[-1].get('secondary_muscles',secondary)
                summary={'workout_id':workout_id,'day':session['day'],'rpe':sum(v['rpe'] for v in performed)/len(performed) if performed else None,
                         'missed':any(v['skipped'] or v['target_reps'] is None or v['reps']<v['target_reps'] for v in values),
                         'completed_sets':sum(not v['skipped'] for v in values),'target_sets':values[-1].get('target_sets'),
                         'target_reps':values[-1].get('target_reps'),'avg_reps':round(sum(v['reps'] for v in performed)/len(performed),2) if performed else None,
                         'min_reps':min((v['reps'] for v in performed),default=None),'primary_muscles':primary,'secondary_muscles':secondary}
                summaries.append(summary)
                if performed:last=performed[-1]['load_kg']
            out[e]={'sessions':summaries,'last_load':last,'adherence':sum(not s['missed'] for s in summaries)/len(summaries),'primary_muscles':primary,'secondary_muscles':secondary}
        return out
    def owned_workout(c,u,w):
        row=c.execute(select(db.workouts).where(db.workouts.c.id==w,db.workouts.c.user_id==u).with_for_update()).mappings().first()
        if not row:raise HTTPException(404,'Workout not found')
        return row
    def recent_workouts(c,u,limit=40):
        return [dict(r) for r in c.execute(select(db.workouts).where(db.workouts.c.user_id==u).order_by(db.workouts.c.day.desc()).limit(limit)).mappings()]
    @app.post('/api/v1/survey/enroll')
    async def survey_enroll(request:Request):return await survey.endpoint(request,database,'enroll')
    @app.post('/api/v1/survey/events')
    async def survey_events(request:Request):return await survey.endpoint(request,database,'events')
    @app.post('/api/v1/survey/catalog')
    async def survey_catalog(request:Request):return await survey.endpoint(request,database,'catalog')
    @app.post('/api/v1/survey/status')
    async def survey_status(request:Request):return await survey.endpoint(request,database,'status')
    @app.get('/healthz')
    def health():
        with database.connect() as c:c.execute(select(1))
        return {'status':'ok','version':'0.3.1'}
    @app.post('/api/v1/auth/register',status_code=201)
    def register(data:Credentials):
        try:
            with database.begin() as c:
                u=db.uid();c.execute(insert(db.users).values(id=u,email=data.email.lower(),password_hash=security.passwords.hash(data.password)))
                return security.issue(c,u,'Sign-in session',['read','train','coach'],'session',30)
        except IntegrityError:raise HTTPException(409,'Account unavailable; sign in or use another email')
    @app.post('/api/v1/auth/login')
    def login(data:Credentials):
        with database.begin() as c:
            u=c.execute(select(db.users).where(db.users.c.email==data.email.lower())).mappings().first()
            try:security.passwords.verify(u['password_hash'] if u else security.DUMMY,data.password)
            except security.VerificationError:raise HTTPException(401,'Invalid credentials')
            if not u:raise HTTPException(401,'Invalid credentials')
            return security.issue(c,u['id'],'Sign-in session',['read','train','coach'],'session',30)
    @app.post('/api/v1/auth/logout',status_code=204)
    def logout(authorization:str|None=Header(default=None)):
        with database.begin() as c:
            k=auth(c,authorization);c.execute(update(db.keys).where(db.keys.c.id==k['id']).values(revoked=True))
    @app.post('/api/v1/api-keys',status_code=201)
    def create_key(data:KeyRequest,authorization:str|None=Header(default=None)):
        with database.begin() as c:
            k=auth(c,authorization,session=True);r=security.issue(c,k['user_id'],data.name,data.scopes,days=data.expires_days)
            c.execute(insert(db.audit).values(user_id=k['user_id'],action='api_key.created',resource_id=r['id']))
            return r
    @app.get('/api/v1/api-keys')
    def list_keys(authorization:str|None=Header(default=None)):
        with database.connect() as c:
            k=auth(c,authorization,session=True)
            return [dict(r) for r in c.execute(select(db.keys.c.id,db.keys.c.name,db.keys.c.scopes,db.keys.c.expires_at,db.keys.c.revoked).where(db.keys.c.user_id==k['user_id'],db.keys.c.kind=='api')).mappings()]
    @app.delete('/api/v1/api-keys/{key_id}',status_code=204)
    def revoke_key(key_id:str,authorization:str|None=Header(default=None)):
        with database.begin() as c:
            k=auth(c,authorization,session=True)
            c.execute(update(db.keys).where(db.keys.c.id==key_id,db.keys.c.user_id==k['user_id']).values(revoked=True))
    @app.put('/api/v1/profile')
    def save_profile(data:Profile,authorization:str|None=Header(default=None)):
        with database.begin() as c:
            u=auth(c,authorization,'train')['user_id']
            c.execute(select(db.users.c.id).where(db.users.c.id==u).with_for_update())
            old=c.execute(select(db.profiles.c.id).where(db.profiles.c.user_id==u)).scalar_one_or_none()
            if old:c.execute(update(db.profiles).where(db.profiles.c.id==old).values(data=data.model_dump(),version=db.profiles.c.version+1))
            else:c.execute(insert(db.profiles).values(user_id=u,data=data.model_dump()))
            c.execute(delete(db.goals).where(db.goals.c.user_id==u))
            for name,priority in data.goals.items():c.execute(insert(db.goals).values(user_id=u,name=name,priority=priority))
            c.execute(update(db.workouts).where(db.workouts.c.user_id==u,db.workouts.c.status=='planned').values(status='invalidated'))
            return data
    @app.get('/api/v1/profile')
    def get_profile(authorization:str|None=Header(default=None)):
        with database.connect() as c:return profile(c,auth(c,authorization,'read')['user_id'])
    @app.post('/api/v1/readiness')
    def readiness(data:Readiness,authorization:str|None=Header(default=None)):
        with database.begin() as c:
            u=auth(c,authorization,'train')['user_id'];c.execute(insert(db.readiness).values(user_id=u,data=data.model_dump()))
            if data.pain or data.red_flag:c.execute(update(db.workouts).where(db.workouts.c.user_id==u,db.workouts.c.status=='planned').values(status='paused'))
            return {'score':engine.readiness_score(data),'training_blocked':data.pain or data.red_flag}
    @app.get('/api/v1/exercises')
    def exercises(q:str='',limit:int=30,offset:int=0,authorization:str|None=Header(default=None)):
        if len(q)>100 or not 1<=limit<=100 or offset<0:raise HTTPException(422,'Invalid search bounds')
        with database.connect() as c:
            auth(c,authorization,'read')
            rows=c.execute(select(db.exercises.c.id,db.exercises.c.name,db.exercises.c.data).where(db.exercises.c.name.ilike('%'+q+'%')).order_by(db.exercises.c.name).offset(offset).limit(limit)).mappings()
            return [{'id':r['id'],'name':r['name'],'equipment':r['data']['equipment'],'instructions':r['data']['instruction_steps'].get('en',[]),'tutorial_path':'/exercises/'+r['id']+'/tutorial'} for r in rows]
    @app.get('/api/v1/exercises/{exercise_id}/tutorial')
    def exercise_tutorial(exercise_id:str,authorization:str|None=Header(default=None)):
        with database.connect() as c:
            auth(c,authorization,'read')
            tutorial=tutorials.descriptor(c,exercise_id)
            if tutorial is None:raise HTTPException(404,'Exercise not found')
            return tutorial
    @app.get('/api/v1/exercises/{exercise_id}/media/{kind}')
    def exercise_media(exercise_id:str,kind:str,authorization:str|None=Header(default=None)):
        from starlette.responses import FileResponse
        with database.connect() as c:
            auth(c,authorization,'read')
            path=tutorials.asset_for_request(c,exercise_id,kind)
            if path is None:raise HTTPException(404,'Tutorial media is unavailable')
            mime='image/gif' if kind=='gif' else ('image/png' if path.suffix=='.png' else 'image/jpeg')
            return FileResponse(path,media_type=mime,headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})
    @app.post('/api/v1/workouts/today')
    def today(authorization:str|None=Header(default=None)):
        try:
            with database.begin() as c:
                u=auth(c,authorization,'train')['user_id'];p=profile(c,u);r=ready(c,u);engine.safety(p,r)
                local_now=datetime.now(ZoneInfo(p.timezone))
                day=local_now.date().isoformat()
                c.execute(select(db.users.c.id).where(db.users.c.id==u).with_for_update())
                old=c.execute(select(db.workouts).where(db.workouts.c.user_id==u,db.workouts.c.day==day)).mappings().first()
                if old:
                    if old['status']=='paused':raise HTTPException(409,'Plan paused or outdated. Review restrictions and create a reviewed replacement plan.')
                    if old['status']!='invalidated':
                        if old['status']=='planned' and engine.readiness_score(r)<old['plan'].get('readiness',0)-15:
                            raise HTTPException(409,'Readiness has dropped. Pause and review this saved plan before training.')
                        return {'id':old['id'],'status':old['status'],**old['plan']}
                    # Invalidated (e.g. after a schedule change): rebuild below instead of trapping the day.
                past=history(c,u);recent=recent_workouts(c,u)
                week_plan=weekly.build_week(p,past,recent,day)
                day_context=next((d for d in week_plan['days'] if d['date']==day),None)
                template=day_context.get('template') if day_context and day_context.get('scheduled') else None
                if template is None:
                    plan={'kind':'recovery','readiness':engine.readiness_score(r),'minutes':0,'items':[],'preparation':[],'cooldown':['Planned rest day. Recovery supports progress.'],'engine_version':engine.VERSION,'session_template':None,'programming':{'policy':engine.VERSION,'weekly_policy':weekly.VERSION,'scheduled':False},'reason':'This date is outside your selected training days.'}
                else:
                    plan=engine.plan(p,r,catalog(c),past,day,patterns=template['patterns'],session_template=template)
                    plan['programming']['weekly_policy']=weekly.VERSION
                    learning.annotate_plan(c,u,plan,p,r,past,catalog(c))
                plan['schedule_context']=day_context
                if old and old['status']=='invalidated':
                    w=old['id'];c.execute(update(db.workouts).where(db.workouts.c.id==w).values(status='planned',plan=plan))
                else:
                    w=db.uid();c.execute(insert(db.workouts).values(id=w,user_id=u,day=day,status='planned',plan=plan))
                c.execute(insert(db.decisions).values(user_id=u,workout_id=w,engine_version=engine.VERSION,data=plan))
                return {'id':w,'status':'planned',**plan}
        except engine.SafetyStop as e:raise HTTPException(409,str(e))
    @app.get('/api/v1/workouts/week')
    def week(day:str|None=None,authorization:str|None=Header(default=None)):
        with database.connect() as c:
            u=auth(c,authorization,'read')['user_id'];p=profile(c,u)
            local_now=datetime.now(ZoneInfo(p.timezone))
            anchor=day or local_now.date().isoformat()
            try:datetime.strptime(anchor,'%Y-%m-%d')
            except ValueError:raise HTTPException(422,'day must be an ISO date in YYYY-MM-DD format')
            past=history(c,u);result=weekly.build_week(p,past,recent_workouts(c,u),anchor)
            latest=c.execute(select(db.readiness).where(db.readiness.c.user_id==u).order_by(db.readiness.c.created_at.desc())).mappings().first()
            result['current_readiness']=engine.readiness_score(Readiness(**latest['data'])) if latest and time.time()-latest['created_at']<=18*3600 else None
            result['engine_version']=engine.VERSION
            return result

    @app.get('/api/v1/workouts/recent')
    def recent(authorization:str|None=Header(default=None)):
        with database.connect() as c:
            u=auth(c,authorization,'read')['user_id']
            return [dict(r) for r in c.execute(select(db.workouts).where(db.workouts.c.user_id==u).order_by(db.workouts.c.day.desc()).limit(20)).mappings()]
    @app.post('/api/v1/sets',status_code=201)
    def record_set(data:SetLog,authorization:str|None=Header(default=None)):
        payload=data.model_dump();hashed=hashlib.sha256(json.dumps(payload,sort_keys=True).encode()).hexdigest()
        try:
            with database.begin() as c:
                u=auth(c,authorization,'train')['user_id'];w=owned_workout(c,u,data.workout_id)
                old=c.execute(select(db.logs).where(db.logs.c.user_id==u,db.logs.c.event_id==data.event_id)).mappings().first()
                if old:
                    if old['payload_hash']!=hashed:raise HTTPException(409,'Event ID reused with different payload')
                    return {'id':old['id'],'duplicate':True}
                if w['status']!='planned':raise HTTPException(409,'Workout does not accept new sets')
                item=next((x for x in w['plan']['items'] if x['exercise_id']==data.exercise_id),None)
                if not item or data.set_number>item['sets']:raise HTTPException(422,'Set is not part of this workout')
                i=db.uid();c.execute(insert(db.logs).values(id=i,user_id=u,workout_id=data.workout_id,exercise_id=data.exercise_id,event_id=data.event_id,set_number=data.set_number,payload_hash=hashed,data=payload))
                if data.pain:
                    c.execute(update(db.workouts).where(db.workouts.c.id==w['id']).values(status='paused'))
                    c.execute(insert(db.metadata.tables['pain_reports']).values(user_id=u,data={'exercise_id':data.exercise_id,'workout_id':w['id']}))
                return {'id':i,'duplicate':False,'paused':data.pain}
        except IntegrityError:raise HTTPException(409,'Set already recorded; fetch current workout before retrying')
    @app.post('/api/v1/workouts/{workout_id}/complete')
    def complete(workout_id:str,authorization:str|None=Header(default=None)):
        with database.begin() as c:
            u=auth(c,authorization,'train')['user_id'];w=owned_workout(c,u,workout_id)
            if w['status']=='completed':return {'status':'completed','duplicate':True}
            if w['status']!='planned':raise HTTPException(409,'Workout is paused or outdated')
            count=c.execute(select(func.count()).select_from(db.logs).where(db.logs.c.workout_id==workout_id)).scalar_one()
            if count!=sum(i['sets'] for i in w['plan']['items']):raise HTTPException(409,'Log or explicitly skip each prescribed set first')
            c.execute(update(db.workouts).where(db.workouts.c.id==workout_id).values(status='completed'))
            collected=learning.collect_completed(c,u,w)
            if profile(c,u).gamification:c.execute(insert(db.xp).values(user_id=u,event='workout:'+workout_id,amount=50 if w['plan']['kind']=='recovery' else 200))
            return {'status':'completed','duplicate':False,'learning_examples_collected':collected}
    @app.post('/api/v1/workouts/{workout_id}/regenerate')
    def regenerate(workout_id:str,data:RegenerateWorkout,authorization:str|None=Header(default=None)):
        try:
            with database.begin() as c:
                u=auth(c,authorization,'train')['user_id'];w=owned_workout(c,u,workout_id)
                if w['status']!='planned':raise HTTPException(409,'Only an active planned workout can be regenerated')
                if c.execute(select(func.count()).select_from(db.logs).where(db.logs.c.workout_id==workout_id)).scalar_one():raise HTTPException(409,'Regenerate before logging starts; use exercise replacement after reviewing a started session')
                p=profile(c,u);r=ready(c,u);past=history(c,u);recent=recent_workouts(c,u)
                template=(w['plan'] or {}).get('session_template') or weekly.session_for_day(p,past,recent,w['day'])
                if template is None:raise HTTPException(409,'Rest days are not regenerated into training days')
                effective=p.model_copy(update={'minutes':max(15,p.minutes-15)}) if data.reason=='time' else p
                exclude={i['exercise_id'] for i in (w['plan'] or {}).get('items',[])} if data.reason in {'variety','equipment'} else set()
                plan=engine.plan(effective,r,catalog(c),past,w['day'],patterns=template['patterns'],session_template=template,exclude_exercise_ids=exclude,conservative=data.reason=='fatigue')
                plan['programming']['weekly_policy']=weekly.VERSION;plan['programming']['regenerated_for']=data.reason
                learning.annotate_plan(c,u,plan,p,r,past,catalog(c))
                c.execute(update(db.workouts).where(db.workouts.c.id==workout_id).values(plan=plan,version=w['version']+1))
                c.execute(insert(db.decisions).values(user_id=u,workout_id=workout_id,engine_version=engine.VERSION,data={'event':'regenerate','reason':data.reason,'plan':plan}))
                return {'id':workout_id,'status':'planned','version':w['version']+1,**plan}
        except engine.SafetyStop as e:raise HTTPException(409,str(e))

    @app.post('/api/v1/workouts/{workout_id}/substitute')
    def substitute(workout_id:str,data:Substitute,authorization:str|None=Header(default=None)):
        try:
            with database.begin() as c:
                u=auth(c,authorization,'train')['user_id'];w=owned_workout(c,u,workout_id)
                if w['status']!='planned':raise HTTPException(409,'Workout is not active')
                if data.reason=='uncomfortable':
                    c.execute(update(db.workouts).where(db.workouts.c.id==workout_id).values(status='paused'))
                    return {'status':'paused','message':'Pause and clarify discomfort before replacing the movement.'}
                if c.execute(select(func.count()).select_from(db.logs).where(db.logs.c.workout_id==workout_id)).scalar_one():raise HTTPException(409,'Substitution is available before logging starts')
                p=profile(c,u);r=ready(c,u);plan=dict(w['plan']);items=[dict(i) for i in plan['items']]
                target=next((i for i in items if i['exercise_id']==data.exercise_id),None)
                if not target:raise HTTPException(404,'Exercise not found')
                used={i['exercise_id'] for i in items}
                choices=engine.rank(p,r,[e for e in catalog(c) if e['id'] not in used],target['pattern'])
                if not choices:raise HTTPException(409,'No approved compatible alternative')
                e=choices[0];target['order_reason']={'policy':'substitution-preserve-slot-1','reason':'Reviewed replacement retains the original movement slot; prior exercise-specific ordering scores are discarded.'};target.pop('learning_input',None);target.update(exercise_id=e['id'],name=e['name'],load_kg=None,instructions=e['data']['instruction_steps'].get('en',[]),reasoning=e['reasoning'],primary_muscles=[e['data']['target']],secondary_muscles=e['data'].get('secondary_muscles',[]))
                plan['items']=items;plan['preparation']=['3 minutes of easy movement.']+[f"Rehearse {i['name']} and perform easy ramp-up sets." for i in items]
                learning.annotate_plan(c,u,plan,p,r,history(c,u),catalog(c),{target['exercise_id']})
                c.execute(update(db.workouts).where(db.workouts.c.id==workout_id).values(plan=plan,version=w['version']+1))
                c.execute(insert(db.decisions).values(user_id=u,workout_id=workout_id,engine_version=engine.VERSION,data={'reason':data.reason,'replacement':target}))
                return {'id':workout_id,**plan}
        except engine.SafetyStop as e:raise HTTPException(409,str(e))
    def log_day(day):
        try:return logbook.parse_day(day) and day
        except ValueError as e:raise HTTPException(422,str(e))
    def log_view(c,u,row,with_previous=True):
        out={'date':row['day'],'version':row['version'],'updated_at':row['updated_at'],**row['data']}
        if with_previous:
            ids={e.get('exercise_id') for e in row['data'].get('exercises',[]) if e.get('exercise_id')}
            previous={}
            if ids:
                older=c.execute(select(db.workout_logs).where(db.workout_logs.c.user_id==u,db.workout_logs.c.day<row['day']).order_by(db.workout_logs.c.day.desc()).limit(120)).mappings()
                for old in older:
                    for e in old['data'].get('exercises',[]):
                        i=e.get('exercise_id')
                        done=[x for x in e.get('sets',[]) if x.get('done')]
                        if i in ids and i not in previous and done:previous[i]={'date':old['day'],'sets':[{'kind':x.get('kind','reps'),'weight_kg':x.get('weight_kg'),'reps':x.get('reps')} for x in done]}
                    if len(previous)==len(ids):break
            out['previous']=previous
        return out
    @app.get('/api/v1/logs')
    def log_range(start:str|None=None,end:str|None=None,authorization:str|None=Header(default=None)):
        with database.connect() as c:
            u=auth(c,authorization,'read')['user_id']
            try:
                if start is None and end is None:start,end=logbook.week_bounds(datetime.now(ZoneInfo(profile(c,u).timezone)).date().isoformat())
                elif start is None or end is None:raise ValueError('start and end must be provided together')
                a,b=logbook.parse_day(start),logbook.parse_day(end)
                if b<a or (b-a).days>92:raise ValueError('Choose a range of at most 93 days')
            except ValueError as e:raise HTTPException(422,str(e))
            rows=c.execute(select(db.workout_logs).where(db.workout_logs.c.user_id==u,db.workout_logs.c.day>=start,db.workout_logs.c.day<=end).order_by(db.workout_logs.c.day)).mappings()
            return {'start':start,'end':end,'logs':[logbook.summarize(r) for r in rows]}
    @app.get('/api/v1/logs/{day}')
    def log_get(day:str,authorization:str|None=Header(default=None)):
        log_day(day)
        with database.connect() as c:
            u=auth(c,authorization,'read')['user_id']
            row=c.execute(select(db.workout_logs).where(db.workout_logs.c.user_id==u,db.workout_logs.c.day==day)).mappings().first()
            if not row:raise HTTPException(404,'No workout log for this date')
            return log_view(c,u,row)
    @app.put('/api/v1/logs/{day}')
    def log_put(day:str,data:logbook.LogSession,authorization:str|None=Header(default=None)):
        log_day(day)
        known={e.exercise_id for e in data.exercises if e.exercise_id}
        try:
            with database.begin() as c:
                u=auth(c,authorization,'train')['user_id']
                if known and c.execute(select(func.count()).select_from(db.exercises).where(db.exercises.c.id.in_(known))).scalar_one()!=len(known):raise HTTPException(422,'Unknown exercise in log')
                row=c.execute(select(db.workout_logs).where(db.workout_logs.c.user_id==u,db.workout_logs.c.day==day).with_for_update()).mappings().first()
                payload=logbook.data_of(data)
                if row is None:
                    if data.version!=0:raise HTTPException(409,'This log no longer exists. Reload before saving.')
                    c.execute(insert(db.workout_logs).values(id=db.uid(),user_id=u,day=day,version=1,data=payload,updated_at=time.time()))
                else:
                    if data.version!=row['version']:raise HTTPException(409,'This log changed on another device. Reload before saving.')
                    c.execute(update(db.workout_logs).where(db.workout_logs.c.id==row['id']).values(version=row['version']+1,data=payload,updated_at=time.time()))
                c.execute(insert(db.audit).values(user_id=u,action='workout_log:'+('create' if row is None else 'update'),resource_id=day))
                fresh=c.execute(select(db.workout_logs).where(db.workout_logs.c.user_id==u,db.workout_logs.c.day==day)).mappings().one()
                return log_view(c,u,fresh,False)
        except IntegrityError:raise HTTPException(409,'This log changed on another device. Reload before saving.')
    @app.delete('/api/v1/logs/{day}',status_code=204)
    def log_delete(day:str,authorization:str|None=Header(default=None)):
        log_day(day)
        with database.begin() as c:
            u=auth(c,authorization,'train')['user_id']
            if not c.execute(delete(db.workout_logs).where(db.workout_logs.c.user_id==u,db.workout_logs.c.day==day)).rowcount:raise HTTPException(404,'No workout log for this date')
            c.execute(insert(db.audit).values(user_id=u,action='workout_log:delete',resource_id=day))
    @app.post('/api/v1/logs/{day}/from-plan',status_code=201)
    def log_from_plan(day:str,authorization:str|None=Header(default=None)):
        log_day(day)
        with database.begin() as c:
            u=auth(c,authorization,'train')['user_id']
            if c.execute(select(db.workout_logs.c.id).where(db.workout_logs.c.user_id==u,db.workout_logs.c.day==day)).first():raise HTTPException(409,'A log already exists for this date')
            w=c.execute(select(db.workouts).where(db.workouts.c.user_id==u,db.workouts.c.day==day)).mappings().first()
            if not w or not (w['plan'] or {}).get('items'):raise HTTPException(404,'No planned training session for this date. Open Today to generate it first.')
            plan=w['plan'];exercises=[]
            for i in plan['items']:
                rep=i.get('reps');rep=rep if isinstance(rep,int) and 0<=rep<=3600 else None
                load=i.get('load_kg');load=float(load) if isinstance(load,(int,float)) and 0<=load<=1000 else None
                exercises.append(logbook.LogExercise(exercise_id=i['exercise_id'],name=i['name'][:120],target=f"{i.get('sets')} sets · {i.get('reps')} reps · target RIR {i.get('rir')}"[:200],rest_seconds=min(900,int(i.get('rest_seconds') or 90)),sets=[logbook.LogSet(weight_kg=load,reps=rep) for _ in range(max(1,min(int(i.get('sets') or 1),30)))]))
            session=logbook.LogSession(title=(((plan.get('session_template') or {}).get('title')) or 'Planned session')[:120],exercises=exercises,warmup=[logbook.LogCheck(text=str(x)[:200]) for x in plan.get('preparation',[])[:30]],cooldown=[logbook.LogCheck(text=str(x)[:200]) for x in plan.get('cooldown',[])[:30]])
            c.execute(insert(db.workout_logs).values(id=db.uid(),user_id=u,day=day,version=1,data=logbook.data_of(session),updated_at=time.time()))
            c.execute(insert(db.audit).values(user_id=u,action='workout_log:from_plan',resource_id=day))
            row=c.execute(select(db.workout_logs).where(db.workout_logs.c.user_id==u,db.workout_logs.c.day==day)).mappings().one()
            return log_view(c,u,row)
    @app.get('/api/v1/progress')
    def progress(authorization:str|None=Header(default=None)):
        with database.connect() as c:
            u=auth(c,authorization,'read')['user_id'];points=c.execute(select(func.coalesce(func.sum(db.xp.c.amount),0)).where(db.xp.c.user_id==u)).scalar_one()
            past=history(c,u);latest=c.execute(select(db.readiness.c.data).where(db.readiness.c.user_id==u).order_by(db.readiness.c.created_at.desc())).scalar();score=engine.readiness_score(Readiness(**latest)) if latest else 100;return {'xp':points,'level':1+points//1000,'exercise_history':past,'model':learning.status(c,u)['mode'],'adaptive_summary':{'engine_version':engine.VERSION,'recent_fatigue':engine.fatigue_state(past,score),'trailing_7d_workload':engine.weekly_workload(past),'weekly_set_cap':engine.weekly_set_cap(profile(c,u))}}
    @app.get('/api/v1/integrations/notion')
    def notion_status(authorization:str|None=Header(default=None)):
        with database.connect() as c:return notion_sync.status(c,auth(c,authorization,session=True)['user_id'])
    @app.put('/api/v1/integrations/notion/consent')
    def notion_consent(data:notion_sync.Consent,authorization:str|None=Header(default=None)):
        try:
            with database.begin() as c:return notion_sync.set_consent(c,auth(c,authorization,session=True)['user_id'],data)
        except ValueError as exc:raise HTTPException(409,str(exc))
    @app.get('/api/v1/learning/status')
    def learning_status(authorization:str|None=Header(default=None)):
        with database.connect() as c:return learning.status(c,auth(c,authorization,'read')['user_id'])
    @app.post('/api/v1/contributions',status_code=201)
    def contribute(data:contributions.Contribution,authorization:str|None=Header(default=None)):
        try:
            with database.begin() as c:return contributions.submit(c,auth(c,authorization,'train')['user_id'],data)
        except (ValueError,IntegrityError) as e:raise HTTPException(409,str(e) if isinstance(e,ValueError) else 'This exercise is already saved in this workout; refresh your contributions')
    @app.get('/api/v1/contributions')
    def list_contributions(limit:int=20,offset:int=0,authorization:str|None=Header(default=None)):
        if not 1<=limit<=100 or offset<0:raise HTTPException(422,'Invalid pagination')
        with database.connect() as c:
            u=auth(c,authorization,'read')['user_id']
            rows=c.execute(select(db.contributions.c.id,db.contributions.c.session_id,db.contributions.c.occurred_at,db.contributions.c.status,db.contributions.c.report,db.exercises.c.name).join(db.exercises,db.exercises.c.id==db.contributions.c.exercise_id).where(db.contributions.c.user_id==u).order_by(db.contributions.c.created_at.desc(),db.contributions.c.id).offset(offset).limit(limit)).mappings()
            return [dict(r) for r in rows]
    @app.put('/api/v1/learning/consent')
    def learning_consent(data:LearningConsent,authorization:str|None=Header(default=None)):
        with database.begin() as c:
            u=auth(c,authorization,session=True)['user_id'];learning.set_consent(c,u,data.enabled)
            return learning.status(c,u)
    @app.post('/api/v1/learning/examples',status_code=201)
    def learning_import(data:TrainingBatch,authorization:str|None=Header(default=None)):
        try:
            with database.begin() as c:
                u=auth(c,authorization,'train')['user_id']
                added=sum(learning.add_record(c,u,r) for r in data.records)
                return {'added':added,'duplicates':len(data.records)-added,'quality':'pending_operator_review'}
        except (ValueError,IntegrityError) as e:raise HTTPException(409,str(e) if isinstance(e,ValueError) else 'Concurrent import conflict; retry the same event IDs')
    @app.post('/api/v1/nutrition/target')
    def nutrition(data:NutritionInput,authorization:str|None=Header(default=None)):
        with database.begin() as c:
            u=auth(c,authorization,'train')['user_id'];p=profile(c,u)
            if not p.nutrition:raise HTTPException(409,'Enable optional nutrition in your profile first')
            if p.restrictions:raise HTTPException(409,'Individual dietary restrictions require professional review')
            target={'calories_estimate':max(1500,data.maintenance_estimate+data.adjustment),'protein_g':round(data.weight_kg*1.6),'fat_g':round(data.weight_kg*0.8),'meals':data.meals,'allergies':data.allergies,'note':'Approximate planning values for generally healthy adults; individual needs vary. No medical diet support.'}
            if 4*target['protein_g']+9*target['fat_g']>target['calories_estimate']:raise HTTPException(422,'Energy estimate is too low for these macro targets; seek an individualized target')
            target['carbohydrate_g']=max(0,round((target['calories_estimate']-4*target['protein_g']-9*target['fat_g'])/4))
            c.execute(insert(db.metadata.tables['nutrition_targets']).values(user_id=u,data=target));return target
    @app.get('/api/v1/knowledge/status')
    def knowledge_status(authorization:str|None=Header(default=None)):
        with database.connect() as c:auth(c,authorization,'read')
        return knowledge.model_status()
    @app.get('/api/v1/knowledge/muscles')
    def knowledge_muscles(q:str=Query(default='',max_length=100),authorization:str|None=Header(default=None)):
        with database.connect() as c:auth(c,authorization,'read')
        if q:
            result=knowledge.muscle(q)
            if not result:raise HTTPException(404,'Muscle category not found; try the category list')
            return result
        return [{'id':m['id'],'aliases':m['aliases'],'kind':m['kind']} for m in knowledge.knowledge()['muscles']]
    @app.get('/api/v1/knowledge/order')
    def knowledge_order(authorization:str|None=Header(default=None)):
        with database.connect() as c:
            u=auth(c,authorization,'read')['user_id']
            plan=c.execute(select(db.workouts.c.plan).where(db.workouts.c.user_id==u).order_by(db.workouts.c.created_at.desc())).scalar()
        return knowledge.order(plan.get('items',[]) if plan else [])
    @app.get('/api/v1/knowledge/classify')
    def knowledge_classify(name:str=Query(min_length=2,max_length=200),authorization:str|None=Header(default=None)):
        with database.connect() as c:auth(c,authorization,'read')
        return knowledge.classify(name)
    @app.get('/api/v1/exercises/{exercise_id}/knowledge')
    def exercise_knowledge(exercise_id:str,authorization:str|None=Header(default=None)):
        with database.connect() as c:
            auth(c,authorization,'read')
            row=c.execute(select(db.exercises).where(db.exercises.c.id==exercise_id)).mappings().first()
            if not row:raise HTTPException(404,'Exercise not found')
            return knowledge.exercise(dict(row))
    @app.post('/api/v1/coach')
    def coach(data:CoachRequest,authorization:str|None=Header(default=None)):
        import re
        with database.begin() as c:
            u=auth(c,authorization,'coach')['user_id'];text=data.message.lower();result=None
            if re.search(r'\b(chest pain|chest pressure|fainting|severe breathlessness)\b',text):
                reply='Stop training and seek urgent medical help for chest pain, chest pressure, fainting or severe breathlessness.'
            elif re.search(r'\b(pain|painful|hurt|hurts|sore|soreness|dizzy|injury|injured)\b',text):
                reply='Pause if you have pain or alarming symptoms. Update readiness so the safety layer can review your session.'
            elif any(w in text for w in ['replace','occupied','travel']):
                reply='Use Replace in your workout. Alternatives pass the same safety and equipment filters.'
            else:
                plan=None
                if re.search(r'\b(first|order|sequence|then)\b',text):
                    plan=c.execute(select(db.workouts.c.plan).where(db.workouts.c.user_id==u).order_by(db.workouts.c.created_at.desc())).scalar()
                rows=[dict(r) for r in c.execute(select(db.exercises)).mappings()]
                result=knowledge.answer(text,rows,plan.get('items',[]) if plan else [])
                if result:reply=result['reply']
                elif 'why' in text:
                    decision=c.execute(select(db.decisions.c.data).where(db.decisions.c.user_id==u).order_by(db.decisions.c.created_at.desc())).scalar()
                    reply=json.dumps(decision) if decision else 'There is no saved programming decision yet.'
                else:reply='Try: What do biceps do? What does barbell bench press target? Which exercise comes first? For exercise variants, choose the exact name in Library. General conversational AI is not connected.'
            mode=result['mode'] if result else 'rules'
            c.execute(insert(db.metadata.tables['ai_interactions']).values(user_id=u,data={'intent_length':len(data.message),'mode':mode,'reply':reply}))
            return {**(result or {}),'reply':reply,'mode':mode,'state_changed':False}
    @app.get('/api/v1/coach/cloud/status')
    def cloud_status(authorization:str|None=Header(default=None)):
        with database.connect() as c:
            auth(c,authorization,'coach')
            return {'available':cloud_coach.configured() is not None,'daily_limit':cloud_coach.DAILY_LIMIT}
    @app.post('/api/v1/coach/cloud')
    def coach_cloud(data:CloudCoachRequest,authorization:str|None=Header(default=None)):
        """Optional free-tier cloud answer. The client sends only what the user chose to share for this question."""
        with database.begin() as c:
            u=auth(c,authorization,'coach')['user_id']
            ai=db.metadata.tables['ai_interactions']
            safe=cloud_coach.safety_reply(data.message)
            if safe:
                c.execute(insert(ai).values(user_id=u,data={'intent_length':len(data.message),'mode':'cloud-safety','reply':safe}))
                return {'reply':safe,'mode':'safety','state_changed':False}
            if cloud_coach.configured() is None:raise HTTPException(503,'Cloud coach is not configured on the server.')
            since=time.time()-24*3600
            used=sum(1 for r in c.execute(select(ai.c.data).where(ai.c.user_id==u,ai.c.created_at>since)).scalars() if isinstance(r,dict) and r.get('mode')=='cloud')
            if used>=cloud_coach.DAILY_LIMIT:raise HTTPException(429,'Daily cloud coach limit reached. The on-device coach still works.')
            try:reply,provider=cloud_coach.complete(data.system,[t.model_dump() for t in data.history],data.message)
            except cloud_coach.CloudUnavailable as e:raise HTTPException(503,str(e))
            c.execute(insert(ai).values(user_id=u,data={'intent_length':len(data.message),'mode':'cloud','provider':provider}))
            return {'reply':reply,'mode':'cloud','provider':provider,'state_changed':False}
    @app.get('/api/v1/integrations')
    def integrations(authorization:str|None=Header(default=None)):
        with database.connect() as c:auth(c,authorization,'read')
        return {'camera':{'enabled':False,'status':'not implemented'},'wearables':{'enabled':False,'status':'native adapters required'},'llm':{'enabled':False,'status':'provider integration required'}}
    @app.get('/api/v1/account/export')
    def export(authorization:str|None=Header(default=None)):
        with database.connect() as c:
            u=auth(c,authorization,session=True)['user_id']
            return {t.name:[dict(r) for r in c.execute(select(t).where(t.c.user_id==u)).mappings()] for t in db.metadata.tables.values() if 'user_id' in t.c and t.name!='api_keys'}
    @app.delete('/api/v1/account',status_code=204)
    def erase(authorization:str|None=Header(default=None)):
        with database.begin() as c:
            u=auth(c,authorization,session=True)['user_id'];learning.forget(c,u);c.execute(delete(db.users).where(db.users.c.id==u))
    return app
app=create_app()
