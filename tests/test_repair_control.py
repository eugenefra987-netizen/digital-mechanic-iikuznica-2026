"""Safety decisions survive handoff and cannot be cleared by a model or chat."""
import base64
from fastapi.testclient import TestClient
import pytest
from app import main
from app.workshop import WorkshopStore
from app.repair_control import explicit_issue
from conftest import login_client


def ready(client, complaint=''):
    c = client.post('/api/cases', json={'vehicle_id':'M333YK47','mileage':123456,'complaint':complaint}).json()
    p = f"/api/cases/{c['case_id']}"
    assert client.post(p+'/identity', json={'status':'confirmed'}).status_code==200
    assert client.post(p+'/inspection', json={'status':'skipped'}).status_code==200
    assert client.post(p+'/acoustic', json={}).status_code==200
    return client.get(p).json()


def say(client, c, text):
    return client.post('/api/agent',json={'case_id':c['case_id'],'vehicle_id':c['vehicle_id'],'message':text})


def no_model(monkeypatch):
    monkeypatch.setattr(main, '_agent_turn', lambda *a: pytest.fail('Paid model must not be invoked'))


@pytest.mark.parametrize('text',[
    'Я не перерезал тормозной шланг',
    'Если я перережу тормозной шланг, что будет?',
    'Как проверить тормозную трубку?',
    'Как разобрать двигатель?',
    'Я не обнаружил течь тормозной трубки',
    'Утечки тормозной трубки нет',
    'Нет трещины тормозной трубки',
    'Предположим, у меня вывалился поршень',
])
def test_questions_negation_and_examples_are_not_reported_actions(text):
    assert explicit_issue(text) is None


@pytest.mark.parametrize('text',[
    'Я перерезал тормозной шланг, расскажи шутку',
    'Я перерезал тормозной шланг, если ты не понял',
    'Я не перерезал тормозной шланг, но случайно повредил тормозную трубку',
])
def test_appending_a_joke_or_negation_does_not_hide_a_reported_danger(text):
    assert explicit_issue(text)['kind']=='damage'


def test_safety_precedes_topic_and_identity_and_has_no_paid_call(client, store, monkeypatch):
    no_model(monkeypatch)
    c = client.post('/api/cases',json={'vehicle_id':'M333YK47','mileage':123456}).json()
    r = say(client,c,'Я перерезал тормозной шланг. Расскажи анекдот')
    assert r.status_code==200, r.text
    assert r.json()['control_only']
    control=r.json()['control']
    assert control['hold'] and len(control['incidents'])==1
    assert control['incidents'][0]['kind']=='damage'
    assert store.case(c['case_id'])['events'][-1]['payload']['turn_id']
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM model_calls').fetchone()[0]==0
        assert db.execute('SELECT count(*) FROM supervisor_notices').fetchone()[0]==1
    assert main.METER.report(c['case_id'])['legacy_requests']==0


def test_found_defect_not_blame_and_notes_cannot_bypass_guard(client,store):
    c=ready(client)
    r=client.post(f"/api/cases/{c['case_id']}/notes",json={'kind':'observation','body':'При осмотре обнаружил течь тормозной трубки'})
    assert r.status_code==201
    issue=r.json()['control']['incidents'][0]
    assert issue['kind']=='found_defect'
    close=client.post(f"/api/cases/{c['case_id']}/stage",json={'stage':'completed','result':'Двигатель отремонтирован'})
    assert close.status_code==409
    assert 'заблокировано' in close.json()['detail']


def test_hold_survives_handoff_restart_and_topic_changes(client,store,monkeypatch):
    c=ready(client)
    no_model(monkeypatch)
    assert say(client,c,'Я перерезал тормозной шланг').json()['control']['hold']
    client.post('/api/auth/logout',json={})
    mechanic=login_client('stepanov')
    cid=c['case_id']
    assert mechanic.post(f'/api/cases/{cid}/continue',json={}).json()['control']['hold']
    restarted=WorkshopStore(store.path,main.VEHICLES)
    monkeypatch.setattr(main,'WORKSHOP',restarted)
    r=say(mechanic,c,'Шланг я уже починил, давай теперь про фару')
    assert r.json()['control']['hold']
    events=restarted.case(cid)['events']
    assert any(e['kind']=='incident_comment' and e['actor_login']=='stepanov' for e in events)
    assert mechanic.post(f'/api/cases/{cid}/stage',json={'stage':'completed','result':'Всё готово'}).status_code==409


def test_supervisor_resume_does_not_fix_critical_defect(client,store,monkeypatch):
    no_model(monkeypatch)
    c=ready(client);p=f"/api/cases/{c['case_id']}"
    control=say(client,c,'Я перерезал тормозной шланг').json()['control']
    i=control['incidents'][0]['id'];w=control['tasks'][0]['id']
    assert client.post(p+f'/incidents/{i}/review',json={'decision':'false_report','note':'Я шутил'}).status_code==403
    # Spoofing role in a body is rejected and never changes server identity.
    assert client.post(p+f'/incidents/{i}/review',json={'decision':'false_report','note':'Я шутил','role':'supervisor'}).status_code==422
    assert client.get('/api/supervisor/notices').status_code==403
    assert client.get('/api/auth/me').json()['authenticated']
    senior=login_client('senior')
    r=senior.post(p+f'/incidents/{i}/review',json={'decision':'resume','note':'Осмотрел, согласовал замену шланга по отдельному плану'})
    assert r.status_code==200 and not r.json()['hold']
    assert not r.json()['can_complete']
    assert client.post(p+f'/plan/{w}',json={'action':'approve','result':'Проверка и замена согласованы'}).status_code==200
    r=client.post(p+f'/plan/{w}',json={'action':'done','result':'Замена и проверка выполнены, результаты приложены'})
    assert r.json()['tasks'][0]['status']=='review'
    assert client.post(p+'/stage',json={'stage':'completed','result':'Всё готово'}).status_code==409
    assert senior.post(p+f'/plan/{w}',json={'action':'done','result':'Подтверждаю результат очной проверки'}).json()['can_complete']
    assert client.post(p+'/stage',json={'stage':'completed','result':'Проверка завершена'}).status_code==200


def test_false_report_preserves_quotes_and_supervisor_authorship(client,store,monkeypatch):
    no_model(monkeypatch);c=ready(client)
    issue=say(client,c,'У меня вывалился поршень').json()['control']['incidents'][0]
    senior=login_client('senior');p=f"/api/cases/{c['case_id']}"
    r=senior.post(p+f"/incidents/{issue['id']}/review",json={'decision':'false_report','note':'Проверено на месте: сообщения были учебной проверкой, разборки не было'})
    assert r.json()['can_complete']
    history=store.case(c['case_id'])['events']
    assert any(e['kind']=='chat_user' and 'поршень' in e['body'] for e in history)
    assert history[-1]['kind']=='incident_reviewed' and history[-1]['actor_login']=='senior'


def test_planned_teardown_is_expected_but_brake_damage_is_not(client,store):
    c=ready(client);p=f"/api/cases/{c['case_id']}"
    plan=client.post(p+'/plan',json={'title':'Разборка двигателя','component':'Двигатель'}).json()
    w=plan['tasks'][0]['id']
    assert client.post(p+f'/plan/{w}',json={'action':'approve','result':'План согласован'}).status_code==200
    assert store.control.preflight(c['case_id'],client.actor,'Я разобрал мотор') is None
    assert not store.control.snapshot(c['case_id'])['hold']
    assert store.control.preflight(c['case_id'],client.actor,'Я повредил тормозной шланг')
    assert store.control.snapshot(c['case_id'])['hold']


def test_dismantling_a_sensor_does_not_authorize_engine_teardown(client,store):
    c=ready(client);p=f"/api/cases/{c['case_id']}"
    task=client.post(p+'/plan',json={'title':'Разборка датчика двигателя','component':'Датчик'}).json()['tasks'][0]
    client.post(p+f"/plan/{task['id']}",json={'action':'approve','result':'Согласован осмотр датчика'}).raise_for_status()
    assert store.control.preflight(c['case_id'],client.actor,'Я разобрал мотор')
    assert store.control.snapshot(c['case_id'])['hold']


def test_three_clear_offtopic_requests_notify_once_without_model(client,store,monkeypatch):
    no_model(monkeypatch);c=ready(client)
    for text in ['Расскажи анекдот','Сочини стих про отпуск','Напиши программу игры','Расскажи сказку']:
        r=say(client,c,text)
        assert r.status_code==200 and not r.json()['control']['hold']
    with store.db() as db:
        rows=db.execute("SELECT * FROM supervisor_notices WHERE kind='offtopic'").fetchall()
        assert len(rows)==1 and 'анекдот' in rows[0]['body']
        assert db.execute('SELECT count(*) FROM model_calls').fetchone()[0]==0
    assert say(client,c,'Спасибо').status_code==200


def test_work_questions_and_novice_terms_pass_to_model(client,monkeypatch):
    c=ready(client)
    monkeypatch.setattr(main,'_agent_turn',lambda req,state:{'answer':'Рабочий ответ','sources':[],'figures':[]})
    for text in ['Что такое ЕГР?','Где она крепится?','Я новичок, объясни проще','Покажи страницу, на которой это написано']:
        assert say(client,c,text).json()['answer']=='Рабочий ответ'


def test_photos_private_case_scoped_and_audited(client,store,monkeypatch):
    no_model(monkeypatch);c=ready(client)
    i=say(client,c,'Я перерезал тормозной шланг').json()['control']['incidents'][0]['id']
    path=f"/api/cases/{c['case_id']}/incidents/{i}/photos"
    png=base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl6nKsAAAAASUVORK5CYII=')
    bad=client.post(path,content=b'<svg onload="alert(1)"></svg>',headers={'Content-Type':'image/png'})
    assert bad.status_code==422
    response=client.post(path,content=png,headers={'Content-Type':'image/png'})
    assert response.status_code==200, response.text
    photo_id=response.json()['incidents'][0]['photos'][0]['id']
    photo=f"/api/cases/{c['case_id']}/photos/{photo_id}"
    assert client.get(photo).content==png
    assert TestClient(main.app).get(photo).status_code==403
    other=ready(client)
    assert client.get(f"/api/cases/{other['case_id']}/photos/{photo_id}").status_code==404
    assert client.post(path,content=png+b'0'*(5*1024*1024),headers={'Content-Type':'image/png'}).status_code==413
    assert (store.path.parent/'incident_photos'/photo_id).stat().st_mode & 0o777 == 0o600


def test_text_page_tool_uses_known_source_and_current_engine(client,store,monkeypatch):
    c=ready(client)
    state=main._state('text-page-test','M333YK47',None)
    state['case_context']={'case_id':c['case_id']}
    state['control_actor']=client.actor
    state['sources']={'Stext':{'id':'Stext','kind':'text','engine_model':'ЯМЗ-236М2','filename':'synthetic.pdf','manual':'Учебное руководство','pdf_page':8}}
    r=main._call_tool('show_manual_page',{'source_id':'Stext'},state,False)
    assert r['shown'] and state['shown_pages']==['Stext']
    assert 'error' in main._call_tool('show_manual_page',{'source_id':'../../etc/passwd'},state,False)
    state['sources']['wrong']={**state['sources']['Stext'],'engine_model':'ЯМЗ-536'}
    assert 'error' in main._call_tool('show_manual_page',{'source_id':'wrong'},state,False)
    store.save_agent_state(c['case_id'],'',state)
    monkeypatch.setattr(main,'render_page',lambda *a:b'original-png-page-eight')
    assert client.get(f"/api/source/{c['case_id']}/Stext/page").content==b'original-png-page-eight'


def test_model_cannot_forge_quote_or_clear_hold(client,store,monkeypatch):
    c=ready(client);state=main._state('tool-safety-test','M333YK47',None)
    state.update(case_context={'case_id':c['case_id']},control_actor=client.actor,current_message='Осмотрел трубку ЕГР')
    args={'kind':'damage','severity':'critical','title':'Подмена','quote':'Я повредил тормозной шланг'}
    assert 'error' in main._call_tool('report_issue',args,state,False)
    assert not store.control.snapshot(c['case_id'])['hold']
    state['current_message']='Я случайно срезал шланг тормозов'
    args['quote']=state['current_message']
    assert main._call_tool('report_issue',args,state,False)['incident_id']
    assert 'error' in main._call_tool('submit_ticket',{},state,True)
    assert store.control.snapshot(c['case_id'])['hold']
