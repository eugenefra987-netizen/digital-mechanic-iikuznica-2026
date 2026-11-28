"""A reported cracked tube survives incident dismissal and unpaid closure."""
import json
import sqlite3
import pytest
from app import main
from app.findings import observed_defect, negative_result
from app.workshop import WorkshopStore
from conftest import login_client
from test_repair_control import ready, say, no_model


def report(client,store,c,text='На трубке EGR есть трещины и сажа в месте соединения'):
    r=say(client,c,text);assert r.status_code==200,r.text
    return r.json(), store.case(c['case_id'])['control']['findings'][0]


def test_tube_report_is_saved_and_asks_stock_without_paid_model(client,store,monkeypatch):
    no_model(monkeypatch);c=ready(client)
    answer,f=report(client,store,c)
    assert f['status']=='open' and f['author']==client.actor['full_name']
    assert answer['pending_finding_id']==f['id']
    assert 'наличии' in answer['answer']
    assert len(f['sources'])==1
    # A no-op closing report cannot override the physical finding.
    p=f"/api/cases/{c['case_id']}"
    for result in ['Ничего. Всё осталось как и было','Неисправность не устранена','Завершено']:
        assert client.post(p+'/stage',json={'stage':'completed','result':result,'verification':'Проверил'}).status_code==409


def test_dismissed_incident_does_not_dispose_of_the_cracked_tube(client,store,monkeypatch):
    no_model(monkeypatch);c=ready(client)
    _,f=report(client,store,c)
    danger=say(client,c,'Я перерезал тормозной шланг').json();i=danger['control']['incidents'][0]['id']
    senior=login_client('senior');p=f"/api/cases/{c['case_id']}"
    r=senior.post(p+f'/incidents/{i}/review',json={'decision':'false_report','note':'Шутка относилась к тормозному шлангу, трубка EGR действительно треснула'})
    assert r.status_code==200 and not r.json()['hold']
    assert r.json()['findings'][0]['status']=='open'
    assert client.post(p+'/stage',json={'stage':'completed','result':'Завершено','verification':'Проверка'}).status_code==409


def test_no_stock_creates_one_internal_request_and_waits_without_purchasing(client,store,monkeypatch):
    no_model(monkeypatch);c=ready(client)
    report(client,store,c)
    r=say(client,c,'нет');assert r.status_code==200,r.text
    assert r.json()['parts_draft']
    draft=r.json()['parts_draft']
    assert not store.findings.requests(client.actor)
    client.post(f"/api/cases/{c['case_id']}/findings/{draft['finding_id']}/parts",json={'availability':'missing','part_name':draft['part_name'],'quantity':1,'submit':True}).raise_for_status()
    updated=store.case(c['case_id']);assert updated['stage']=='waiting_parts'
    f=updated['control']['findings'][0];req=f['requests'][0]
    assert req['status']=='requested' and req['part_name']=='Трубка рециркуляции (EGR)'
    p=f"/api/cases/{c['case_id']}/findings/{f['id']}/parts"
    for _ in range(2):assert client.post(p,json={'availability':'missing','part_name':req['part_name'],'submit':True}).status_code==200
    assert len(store.findings.requests(client.actor))==1
    assert client.post('/api/parts-requests/'+str(req['id']),json={'status':'received','result':'Сам себе подтвердил'}).status_code==403
    senior=login_client('senior')
    assert senior.post('/api/parts-requests/'+str(req['id']),json={'status':'received','result':'Проверено получение комплектовщиком'}).status_code==200
    assert store.case(c['case_id'])['control']['findings'][0]['status']=='open'
    with store.db() as db:assert db.execute('SELECT count(*) FROM model_calls').fetchone()[0]==0


def test_part_receipt_not_repair_and_resolution_needs_work_and_check(client,store,monkeypatch):
    no_model(monkeypatch);c=ready(client);_,f=report(client,store,c)
    p=f"/api/cases/{c['case_id']}";fid=f['id']
    assert client.post(p+f'/findings/{fid}',json={'action':'resolved','result':'Ничего. Всё осталось как было','verification':'Проверено'}).status_code==409
    assert client.post(p+f'/findings/{fid}',json={'action':'resolved','result':'Заменил трубку'}).status_code==409
    r=client.post(p+f'/findings/{fid}',json={'action':'resolved','result':'Учебная замена трубки выполнена','verification':'Проверка после замены: замечание отсутствует'})
    assert r.status_code==200,r.text
    assert client.post(p+'/stage',json={'stage':'completed','result':'Трубка заменена'}).status_code==409
    r=client.post(p+'/stage',json={'stage':'completed','result':'Трубка заменена','verification':'Контрольная проверка выполнена'})
    assert r.status_code==200 and r.json()['completion_outcome']=='repaired'


def test_unrepaired_closure_preserves_findings_and_alerts_supervisor(client,store,monkeypatch):
    no_model(monkeypatch);c=ready(client);_,f=report(client,store,c)
    p=f"/api/cases/{c['case_id']}"
    body={'stage':'completed','outcome':'unrepaired','result':'Нет запасной трубки, ремонт не выполнен'}
    assert client.post(p+'/stage',json=body).status_code==409
    r=client.post(p+'/stage',json={**body,'acknowledge_unrepaired':True})
    assert r.status_code==200,r.text
    assert r.json()['stage_title']=='Закрыто без ремонта' and r.json()['control']['findings'][0]['status']=='open'
    assert any(n['kind']=='unrepaired' for n in login_client('senior').get('/api/supervisor/notices').json())
    # A new case for the same vehicle cannot hide the unresolved finding.
    other=ready(client)
    assert other['control']['findings'][0]['id']==f['id']
    assert not other['control']['can_complete']
    r=client.post(f"/api/cases/{other['case_id']}/stage",json={'stage':'completed','result':'Готово','verification':'Проверил'})
    assert r.status_code==409


def test_historical_report_is_recovered_with_source_and_negative_closure_is_honest(client,store,monkeypatch):
    c=ready(client);cid=c['case_id']
    store.record(cid,client.actor,'chat_user','На трубке есть трещины и сажа в месте соединения')
    # Simulate legacy storage: a chat report existed before the findings registry.
    with store.db(write=True) as db:
        db.execute('DELETE FROM finding_sources');db.execute('DELETE FROM repair_findings')
        db.execute("UPDATE repair_cases SET stage='completed',closed_at=created_at,result='Ничего. Всё осталось как и было' WHERE id=?",(c['id'],))
    restarted=WorkshopStore(store.path,main.VEHICLES);monkeypatch.setattr(main,'WORKSHOP',restarted)
    case=restarted.case(cid);f=case['control']['findings'][0]
    assert case['completion_outcome']=='unrepaired' and case['outcome_source']=='closing_comment'
    assert f['quote']=='На трубке есть трещины и сажа в месте соединения'
    assert f['author']==client.actor['full_name'] and f['sources']
    assert client.post(f'/api/cases/{cid}/reopen',json={'text':'Продолжить'}).status_code==403
    r=login_client('senior').post(f'/api/cases/{cid}/reopen',json={'text':'Продолжить устранение зарегистрированного дефекта'})
    assert r.status_code==200 and not r.json()['closed_at']
    assert r.json()['events'][-1]['kind']=='reopened'
    assert r.json()['events'][-1]['payload']['previous_result']=='Ничего. Всё осталось как и было'


@pytest.mark.parametrize('text',['Если на трубке есть трещины','Есть ли на трубке трещины?','Как найти трещины на трубке?','Трубка не повреждена, трещин нет','Проверь трубку на трещины'])
def test_questions_and_negated_observations_are_not_physical_findings(text):
    assert observed_defect(text) is None


def test_unknown_stock_can_be_checked_later_without_charging_the_model(client,store,monkeypatch):
    no_model(monkeypatch);c=ready(client);report(client,store,c)
    r=say(client,c,'не проверено');assert r.json()['pending_finding_id']
    assert say(client,c,'нет').json()['parts_draft']


def test_new_case_does_not_hide_old_critical_work_after_unrepaired_closure(client,store):
    c=ready(client);p=f"/api/cases/{c['case_id']}"
    plan=client.post(p+'/plan',json={'title':'Критическая проверка','severity':'critical'}).json()
    assert client.post(p+'/stage',json={'stage':'completed','outcome':'unrepaired','result':'Ремонт не выполнен, передано старшему','acknowledge_unrepaired':True}).status_code==200
    other=ready(client)
    assert not other['control']['can_complete']
    assert c['case_id'] in ' '.join(other['control']['closure_blockers'])


def test_resumed_stock_question_from_model_binds_existing_finding(client,store,monkeypatch):
    c=ready(client);report(client,store,c)
    monkeypatch.setattr(main,'_agent_turn',lambda req,state:{'answer':'Есть ли в наличии трубка EGR для этой машины?','sources':[],'pages':[],'figures':[]})
    response=say(client,c,'Что нужно для продолжения ремонта?')
    assert response.json()['pending_finding_id']
    no_model(monkeypatch)
    assert say(client,c,'нет').json()['parts_draft']


def test_reported_repair_requests_verification_instead_of_stock(client,store,monkeypatch):
    no_model(monkeypatch);c=ready(client)
    response=say(client,c,'Я заменил треснувшую трубку EGR')
    assert response.status_code==200
    assert 'контрольной проверки' in response.json()['answer']
    assert not response.json().get('pending_finding_id')
    assert store.case(c['case_id'])['control']['findings'][0]['status']=='open'
