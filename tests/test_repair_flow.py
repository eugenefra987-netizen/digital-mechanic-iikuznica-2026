"""Independent repair operations, complete material sets and uninterrupted cases."""
import pytest
from app import main
from conftest import login_client
from test_repair_control import ready, say


def plan(client):
    c=ready(client);p=f"/api/cases/{c['case_id']}"
    for component,text in [('Трубка EGR','На трубке EGR есть трещины'),('Левая фара','Не горит левая фара')]:
        r=client.post(p+'/observations',json={'component':component,'text':text});assert r.status_code==200,r.text
    r=client.post(p+'/stage',json={'stage':'repair'});assert r.status_code==200,r.text
    jobs=[j for j in r.json()['flow']['jobs'] if j['managed']]
    assert len(jobs)==2
    return c,p,jobs


def prepare(client,p,job,names):
    materials=[{'name':name,'designation':'','quantity':1,'kind':'consumable' if 'смаз' in name.lower() else 'part'} for name in names]
    r=client.post(p+f"/repair/{job['id']}/prepare",json={'title':job['title'],'steps':[{'text':'Выполнить согласованную операцию по подтверждённой инструкции','source_ids':[]}],'materials':materials})
    assert r.status_code==200,r.text
    r=client.post(p+f"/repair/{job['id']}/action",json={'action':'approve','result':'Механик подтвердил необходимую операцию и полный состав, включая расходники'})
    assert r.status_code==200,r.text
    return next(j for j in r.json()['flow']['jobs'] if j['id']==job['id'])


def test_waiting_tube_does_not_block_lamp_and_receipt_does_not_mean_repair(client,store):
    c,p,jobs=plan(client);tube=next(j for j in jobs if 'Трубка' in j['component']);lamp=next(j for j in jobs if j!=tube)
    tube=prepare(client,p,tube,['Трубка','Прокладка','Уплотнительное кольцо','Смазка Литол-24'])
    lamp=prepare(client,p,lamp,['Лампа по маркировке снятой детали'])
    assert tube['status']=='materials_check'
    assert client.post(p+f"/repair/{tube['id']}/action",json={'action':'start','result':'Начать без проверки'}).status_code==409
    for m in tube['materials']:
        client.post(p+f"/materials/{m['id']}",json={'availability':'missing' if m['name']=='Трубка' else 'in_stock'}).raise_for_status()
    client.post(p+f"/materials/{lamp['materials'][0]['id']}",json={'availability':'in_stock'}).raise_for_status()
    state=client.get(p).json();assert state['stage']=='repair'
    assert next(j for j in state['flow']['jobs'] if j['id']==tube['id'])['status']=='waiting_parts'
    assert not client.get('/api/parts-requests').json()
    draft=client.get(p+f"/repair/{tube['id']}/supply-draft").json();assert len(draft['items'])==1
    assert client.post(p+f"/repair/{tube['id']}/supply",json={'confirmed':False}).status_code==409
    order=client.post(p+f"/repair/{tube['id']}/supply",json={'confirmed':True}).json();rid=order['request_ids'][0]
    client.post(p+f"/repair/{lamp['id']}/action",json={'action':'start','result':'Выполнить доступную замену лампы'}).raise_for_status()
    client.post(p+f"/repair/{lamp['id']}/action",json={'action':'finish','result':'Лампа заменена','verification':'Свет проверен, замечание устранено'}).raise_for_status()
    assert client.get(p).json()['stage']=='waiting_parts'
    clerk=login_client('sklad')
    assert clerk.post(f'/api/parts-requests/{rid}',json={'status':'ordered','result':'Заказано'}).status_code==422
    clerk.post(f'/api/parts-requests/{rid}',json={'status':'ordered','result':'Нет на складе, заказана у поставщика','eta':'Через три дня'}).raise_for_status()
    assert 'Через три дня' in client.get(p).json()['flow']['updates'][0]['body']
    clerk.post(f'/api/parts-requests/{rid}',json={'status':'available','result':'Поступила на склад, можно получить'}).raise_for_status()
    assert client.post(p+f"/repair/{tube['id']}/action",json={'action':'start','result':'Она же на складе'}).status_code==409
    assert clerk.post(f'/api/parts-requests/{rid}',json={'status':'received','result':'Механик якобы получил'}).status_code==403
    material=tube['materials'][0]
    client.post(p+f"/materials/{material['id']}",json={'availability':'received'}).raise_for_status()
    state=client.get(p).json();assert next(f for f in state['control']['findings'] if f['id']==tube['finding_id'])['status']=='open'
    client.post(p+f"/repair/{tube['id']}/action",json={'action':'start','result':'Механик получил комплект и приступил'}).raise_for_status()
    client.post(p+f"/repair/{tube['id']}/action",json={'action':'finish','result':'Согласованная замена выполнена','verification':'Контрольная проверка пройдена'}).raise_for_status()
    r=client.post(p+'/stage',json={'stage':'completed','result':'Обе операции выполнены','verification':'Контрольные проверки записаны'})
    assert r.status_code==200,r.text


def test_end_work_keeps_repair_open_and_handoff_resumes_it(client,store,monkeypatch):
    c,p,jobs=plan(client)
    r=client.post(p+'/pause-work',json={'text':'Диагностика выполнена, подготовка ремонта продолжится в следующую смену'})
    assert r.status_code==200 and r.json()['closed_at'] is None and r.json()['work_paused']
    monkeypatch.setattr(main,'_agent_turn',lambda *a:pytest.fail('no paid call while paused'))
    assert say(client,c,'Как продолжить ремонт?').status_code==409
    other=login_client('stepanov');r=other.post(p+'/continue',json={})
    assert r.status_code==200 and not r.json()['work_paused']
    assert any(e['kind']=='work_paused' and e['actor_login']=='ivanov' for e in r.json()['events'])
    with store.db() as db:assert db.execute('SELECT count(*) FROM case_work_periods WHERE case_id=?',(c['id'],)).fetchone()[0]>=2


def test_multiple_selected_records_reviewed_separately_history_not_forced(client,store):
    v=next(v for v in main.VEHICLES if any(s['status']=='check_failed' for s in v['sessions']) and any(s['status']!='check_failed' for s in v['sessions']))
    c=client.post('/api/cases',json={'vehicle_id':v['vehicle_id'],'mileage':123456}).json();p=f"/api/cases/{c['case_id']}"
    client.post(p+'/identity',json={'status':'confirmed'}).raise_for_status();client.post(p+'/inspection',json={'status':'skipped'}).raise_for_status();client.post(p+'/acoustic',json={}).raise_for_status()
    sessions=v['sessions']
    good=next(s for s in sessions if s['status']!='check_failed');bad=next(s for s in sessions if s['status']=='check_failed')
    for s in [good,bad]:client.post(p+'/diagnostics/'+s['session_id'],json={'action':'include'}).raise_for_status()
    assert client.get(p).json()['flow']['pending_diagnostics']==2
    assert client.post(p+'/stage',json={'stage':'repair'}).status_code==409
    store.flow.diagnostic(c['case_id'],client.actor,good['session_id'],'analyzed',result=good)
    store.flow.diagnostic(c['case_id'],client.actor,bad['session_id'],'analyzed',result=bad)
    client.post(p+'/diagnostics/'+good['session_id'],json={'action':'reviewed','review':'Разобрана с учётом даты и наблюдений'}).raise_for_status()
    assert client.post(p+'/diagnostics/'+bad['session_id'],json={'action':'reviewed','review':'Приравнять к норме'}).status_code==409
    client.post(p+'/diagnostics/'+bad['session_id'],json={'action':'not_applicable','review':'Запись непригодна; результат о двигателе не получен, требуется новая запись'}).raise_for_status()
    state=client.get(p).json();assert state['flow']['pending_diagnostics']==0
    assert len(state['flow']['history'])==len(sessions)-2
    assert client.post(p+'/stage',json={'stage':'repair'}).status_code==200


def test_completed_inspection_is_not_rewritten_new_observation_is_added(client):
    c=ready(client);p=f"/api/cases/{c['case_id']}"
    assert client.post(p+'/inspection',json={'status':'confirmed','items':['Другая версия осмотра']}).status_code==409
    r=client.post(p+'/observations',json={'component':'Левая фара','text':'Не горит ближний свет'})
    assert r.status_code==200 and r.json()['inspection_status']=='skipped'
    assert r.json()['control']['findings']
    assert any(j['task_type']=='diagnostic' for j in r.json()['flow']['jobs'])


def test_agent_materials_require_engine_quote_and_exact_designation(client,store):
    c,p,jobs=plan(client);j=jobs[0]
    text='Установить трубку. Прокладка и кольцо одноразовые. Смазать кольцо консистентной смазкой Литол-24 ГОСТ 21150-87.'
    src={'id':'S-proof','engine_model':c['engine_model'],'manual':'Учебное руководство','pdf_page':549,'filename':'synthetic.pdf','text':text}
    args=dict(case_id=c['case_id'],actor=client.actor,work_id=j['id'],title='Согласуемая операция',steps=[{'text':'Выполнить операцию по руководству','source_ids':['S-proof']}],materials=[{'name':'Смазка','designation':'Литол-24 ГОСТ 21150-87','quantity':1,'kind':'consumable','source_id':'S-proof','source_quote':text}],sources={'S-proof':src},agent=True)
    out=store.flow.prepare(**args);assert any(m['designation']=='Литол-24 ГОСТ 21150-87' for job in out['flow']['jobs'] for m in job['materials'])
    args['materials'][0]['designation']='Произвольная смазка X99'
    with pytest.raises(Exception) as e:store.flow.prepare(**args)
    assert getattr(e.value,'status_code',None)==422
    args['materials'][0]['designation']='';args['sources']['S-proof']['engine_model']='другой двигатель'
    with pytest.raises(Exception) as e:store.flow.prepare(**args)
    assert getattr(e.value,'status_code',None)==422


def test_clerk_can_report_supply_but_cannot_repair_or_spend_llm(client,store):
    c=ready(client);clerk=login_client('sklad');p=f"/api/cases/{c['case_id']}"
    assert clerk.get('/api/parts-requests').status_code==200
    assert clerk.post(p+'/pause-work',json={'text':'Чужая роль'}).status_code==403
    assert clerk.post('/api/agent',json={'case_id':c['case_id'],'vehicle_id':c['vehicle_id'],'message':'Проверка'}).status_code==403
    assert clerk.get('/api/auth/me').json()['authenticated']


def test_engine_change_blocks_operation_prepared_for_previous_engine(client,store):
    c,p,jobs=plan(client);j=prepare(client,p,jobs[0],['Материал по прежней комплектации'])
    for m in j['materials']:client.post(p+f"/materials/{m['id']}",json={'availability':'in_stock'}).raise_for_status()
    original=c['engine_model'];other=next(model for model in main.WORKSHOP.vehicles.values() if model['engine_model']!=original)['engine_model']
    client.post(p+'/identity',json={'status':'confirmed','engine_model':other}).raise_for_status()
    r=client.post(p+f"/repair/{j['id']}/action",json={'action':'start','result':'Продолжить старую инструкцию'})
    assert r.status_code==409 and 'прежнего двигателя' in r.json()['detail']


def test_agent_reminds_about_other_included_records_after_result(client,store,monkeypatch):
    c=ready(client);p=f"/api/cases/{c['case_id']}";sessions=main.VEHICLE_BY_ID[c['vehicle_id']]['sessions']
    for s in sessions[:2]:client.post(p+'/diagnostics/'+s['session_id'],json={'action':'include'}).raise_for_status()
    monkeypatch.setattr(main,'_agent_turn',lambda req,state:{'answer':'Результат текущей записи получен','diagnosed_this_turn':True,'sources':[],'figures':[],'pages':[]})
    r=client.post('/api/agent',json={'case_id':c['case_id'],'vehicle_id':c['vehicle_id'],'session_id':sessions[0]['session_id'],'message':'Получи результат'})
    assert r.status_code==200 and sessions[1]['session_id'] in r.json()['answer']


def test_legacy_recipe_without_engine_proof_cannot_be_assumed_current(client,store):
    from app.workshop import WorkshopStore
    c,p,jobs=plan(client);j=prepare(client,p,jobs[0],['Материал, записанный человеком'])
    with store.db(write=True) as db:
        db.execute("UPDATE work_items SET engine_model='',status='ready' WHERE id=?",(j['id'],))
        before=db.execute('SELECT count(*) FROM case_events').fetchone()[0]
    restarted=WorkshopStore(store.path,main.VEHICLES)
    state=restarted.case(c['case_id']);job=next(w for w in state['flow']['jobs'] if w['id']==j['id'])
    assert job['engine_model']=='legacy-unverified' and job['status']=='materials_check'
    with restarted.db() as db:assert db.execute('SELECT count(*) FROM case_events').fetchone()[0]==before
