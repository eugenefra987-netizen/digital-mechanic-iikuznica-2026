"""Multi-master continuity, attribution, authentication, and restart persistence."""

import sqlite3
from fastapi.testclient import TestClient
import pytest

from app import main
from app.workshop import WorkshopStore
from conftest import login_client


def new_case(client):
    response = client.post('/api/cases', json={'vehicle_id':'M333YK47','mileage':123456,'complaint':'Учебная жалоба'})
    assert response.status_code == 201, response.text
    return response.json()


def test_private_endpoints_require_master_login_and_cookie_is_not_js_readable(store):
    browser = TestClient(main.app, base_url='https://testserver')
    assert browser.get('/api/cases').status_code == 403
    assert browser.get('/api/vehicles').status_code == 403
    assert browser.get('/api/source/C-000001/S1/page').status_code == 403
    response = browser.post('/api/auth/login', json={'login':'ivanov','password':'123456'})
    cookie = response.headers['set-cookie'].lower()
    assert 'httponly' in cookie and 'secure' in cookie and 'samesite=strict' in cookie
    with store.db() as db:
        assert db.execute('SELECT password_hash FROM masters LIMIT 1').fetchone()[0] != '123456'
        assert db.execute('SELECT token_hash FROM master_sessions LIMIT 1').fetchone()[0] != browser.cookies['mechanic_session']


def test_master_auth_does_not_invalidate_outer_browser_basic_auth(store):
    browser = TestClient(main.app, base_url='https://testserver')
    me = browser.get('/api/auth/me')
    assert me.status_code == 200 and me.json() == {'authenticated':False}
    failed = browser.post('/api/auth/login',json={'login':'nechaev','password':'wrong'})
    assert failed.status_code == 403
    assert failed.json()['code'] == 'INVALID_MASTER_CREDENTIALS'
    protected = browser.get('/api/cases')
    assert protected.status_code == 403 and protected.json()['code'] == 'MASTER_AUTH_REQUIRED'
    assert all('www-authenticate' not in response.headers for response in (me,failed,protected))


def test_csrf_and_changed_shared_computer_login_cannot_misattribute_a_write(client):
    c = new_case(client)
    path = f"/api/cases/{c['case_id']}/notes"
    old_csrf = client.headers.pop('X-CSRF-Token')
    assert client.post(path,json={'kind':'comment','body':'No CSRF'}).status_code == 403
    switched = client.post('/api/auth/login',json={'login':'stepanov','password':'123456'}).json()
    client.headers['X-CSRF-Token'] = old_csrf
    assert client.post(path,json={'kind':'comment','body':'Stale tab'}).status_code == 403
    client.headers['X-CSRF-Token'] = switched['csrf_token']
    response = client.post(path,json={'kind':'comment','body':'New actor'})
    assert response.status_code == 201
    assert response.json()['events'][-1]['actor_login'] == 'stepanov'


def test_actor_cannot_be_spoofed_but_helpers_can_be_reported(client, store):
    c = new_case(client)
    second, third = [m for m in store.masters() if m['login'] in ('nechaev', 'stepanov')]
    path = f"/api/cases/{c['case_id']}/notes"
    assert client.post(path,json={'kind':'repair','body':'Work','actor_id':second['id']}).status_code == 422
    response = client.post(path,json={'kind':'repair','body':'Учебная работа','performer_id':second['id'],'helper_ids':[third['id']]})
    event = response.json()['events'][-1]
    assert event['actor_login'] == 'ivanov'
    assert event['payload']['performer']['login'] == 'nechaev'
    assert event['payload']['helpers'][0]['login'] == 'stepanov'
    assert event['payload']['attribution'] == 'reported_by_author'


def test_handoff_keeps_reception_diagnosis_repair_and_completion_authorship(client, store):
    c = new_case(client)
    cid = c['case_id']
    mechanic = login_client('nechaev')
    assert mechanic.post(f'/api/cases/{cid}/continue',json={}).status_code == 200
    assert mechanic.post(f'/api/cases/{cid}/identity',json={'status':'confirmed'}).status_code == 200
    assert mechanic.post(f'/api/cases/{cid}/inspection',json={'status':'skipped'}).status_code == 200
    assert mechanic.post(f'/api/cases/{cid}/stage',json={'stage':'diagnostics'}).status_code == 200
    assert mechanic.post(f'/api/cases/{cid}/notes',json={'kind':'diagnostic','body':'Сохранил наблюдения при осмотре'}).status_code == 201
    assert mechanic.post('/api/auth/logout',json={}).status_code == 200
    assert mechanic.get('/api/cases').status_code == 403
    next_master = login_client('stepanov')
    continued = next_master.post(f'/api/cases/{cid}/continue',json={}).json()
    assert continued['opened_by_master']['login'] == 'ivanov'
    assert continued['assigned_master']['login'] == 'stepanov'
    assert next_master.post(f'/api/cases/{cid}/notes',json={'kind':'repair','body':'Выполнил учебную работу'}).status_code == 201
    work_id = next_master.get(f'/api/cases/{cid}').json()['control']['tasks'][0]['id']
    assert next_master.post(f'/api/cases/{cid}/plan/{work_id}',json={'action':'approve','result':'Учебный план согласован'}).status_code == 200
    assert next_master.post(f'/api/cases/{cid}/plan/{work_id}',json={'action':'done','result':'Учебная проверка выполнена'}).status_code == 200
    result = next_master.post(f'/api/cases/{cid}/stage',json={'stage':'completed','result':'Учебный ремонт и проверка завершены'})
    assert result.status_code == 200
    case = result.json()
    assert case['closed_by_master']['login'] == 'stepanov'
    assert next(e for e in case['events'] if e['kind']=='diagnostic')['actor_login'] == 'nechaev'
    assert next(e for e in case['events'] if e['kind']=='repair')['actor_login'] == 'stepanov'
    assert all(e['created_at'] and e['login_at'] for e in case['events'])
    assert 'reason' not in next(e for e in case['events'] if e['kind']=='continued')['payload']
    assert next_master.post(f'/api/cases/{cid}/notes',json={'kind':'comment','body':'Late edit'}).status_code == 409


def test_restart_preserves_case_reading_messages_sources_and_login(client, store, monkeypatch):
    c = new_case(client)
    cid = c['case_id']
    store.record(cid,client.actor,'chat_user','Учебный запрос',{'ml_session_id':'S-0005'})
    state = {'history':[{'role':'user','content':'Учебный запрос'}],'sources':{'S1':{'filename':'synthetic.pdf','pdf_page':2}}}
    store.save_agent_state(cid,'S-0005',state)
    restarted = WorkshopStore(store.path, main.VEHICLES)
    monkeypatch.setattr(main,'WORKSHOP',restarted)
    assert client.get('/api/auth/me').status_code == 200
    assert client.get(f'/api/cases/{cid}').json()['events'][-1]['body'] == 'Учебный запрос'
    assert restarted.load_agent_state(cid,'S-0005')['history'] == state['history']
    assert restarted.source(cid,'S1')['pdf_page'] == 2
    assert restarted.passport('M333YK47')['last_mileage'] == 123456


def test_identity_and_vehicle_gate_agent_before_any_paid_call(client, monkeypatch):
    c = new_case(client)
    monkeypatch.setattr(main,'_agent_turn',lambda *args: pytest.fail('must not call model'))
    payload={'case_id':c['case_id'],'vehicle_id':'M333YK47','session_id':'S-0005','message':'Проверка'}
    assert client.post('/api/agent',json=payload).status_code == 409
    client.post(f"/api/cases/{c['case_id']}/identity",json={'status':'confirmed'})
    client.post(f"/api/cases/{c['case_id']}/inspection",json={'status':'skipped'})
    assert client.post('/api/agent',json={**payload,'vehicle_id':'P456AT178'}).status_code == 409
    assert client.post('/api/agent',json={**payload,'session_id':'missing'}).status_code == 404


def test_agent_history_and_snapshot_are_persisted_under_authenticated_actor(client, store, monkeypatch):
    c = new_case(client)
    cid = c['case_id']
    client.post(f'/api/cases/{cid}/identity',json={'status':'confirmed'})
    client.post(f'/api/cases/{cid}/inspection',json={'status':'skipped'})
    def fake_turn(req,state):
        assert state['case_context']['current_master'] == client.actor['full_name']
        state['history'] = [{'role':'user','content':req.message},{'role':'assistant','content':'Учебный ответ'}]
        state['sources'] = {'S1':{'filename':'synthetic.pdf','pdf_page':7}}
        return {'answer':'Учебный ответ','figures':[],'sources':[]}
    monkeypatch.setattr(main,'_agent_turn',fake_turn)
    response=client.post('/api/agent',json={'case_id':cid,'vehicle_id':'M333YK47','session_id':'S-0005','message':'Учебный запрос'})
    assert response.status_code == 200, response.text
    assert response.json()['source_context'] == cid
    events=store.case(cid)['events']
    assert [e['kind'] for e in events][-2:] == ['chat_user','agent_reply']
    assert all(e['actor_login']=='ivanov' for e in events[-2:])
    assert store.source(cid,'S1')['pdf_page']==7


def test_history_is_append_only(client,store):
    c=new_case(client)
    with pytest.raises(sqlite3.IntegrityError):
        with store.db(write=True) as db:
            db.execute('UPDATE case_events SET actor_id=2 WHERE case_id=?',(c['id'],))
    with pytest.raises(sqlite3.IntegrityError):
        with store.db(write=True) as db:
            db.execute('DELETE FROM case_events WHERE case_id=?',(c['id'],))


def test_login_attempts_are_limited(store):
    browser=TestClient(main.app,base_url='https://testserver')
    for _ in range(6):
        assert browser.post('/api/auth/login',json={'login':'ivanov','password':'wrong'}).status_code == 403
    assert browser.post('/api/auth/login',json={'login':'ivanov','password':'wrong'}).status_code == 429


def test_deactivated_master_keeps_historical_authorship(client,store):
    c=new_case(client)
    with store.db(write=True) as db:
        db.execute('UPDATE masters SET active=0 WHERE login=?',('ivanov',))
    assert client.get('/api/cases').status_code == 403
    colleague=login_client('nechaev')
    history=colleague.get(f"/api/cases/{c['case_id']}")
    assert history.status_code == 200
    assert history.json()['opened_by_master']['login']=='ivanov'
    assert history.json()['events'][0]['actor_login']=='ivanov'


def test_unknown_engine_cannot_be_confirmed_or_use_another_models_manual(client, monkeypatch):
    c = new_case(client)
    path = f"/api/cases/{c['case_id']}"
    corrected = client.post(path+'/identity', json={'status':'confirmed','engine_model':'ЯМЗ-53699'}).json()
    assert corrected['identity_status'] == 'discrepancy'
    assert corrected['manual_supported'] is False
    assert corrected['engine_model'] == 'ЯМЗ-53699'
    assert client.post(path+'/identity', json={'status':'confirmed'}).status_code == 409
    assert client.post(path+'/inspection', json={'status':'skipped'}).status_code == 409
    for stage in ('diagnostics','repair','waiting_parts'):
        assert client.post(path+'/stage', json={'stage':stage}).status_code == 409
    monkeypatch.setattr(main,'_agent_turn',lambda *args: pytest.fail('unidentified engine must not call model'))
    assert client.post('/api/agent',json={'case_id':c['case_id'],'vehicle_id':c['vehicle_id'],'message':'Покажи схему'}).status_code == 409


def test_corrected_engine_controls_text_figure_and_prompt_and_invalidates_memory(client, store, monkeypatch):
    c = new_case(client)
    cid = c['case_id']
    store.save_agent_state(cid,'S-0005',{'history':[{'role':'assistant','content':'OLD ENGINE'}], 'sources': {'S-old':{'filename':'old.pdf','pdf_page':1}}})
    result = client.post(f'/api/cases/{cid}/identity',json={'status':'confirmed','engine_model':' змз — 40904.10 '})
    assert result.status_code == 200, result.text
    corrected = result.json()
    assert corrected['engine_model'] == 'ЗМЗ-40904.10' and corrected['fuel'] == 'бензин'
    assert corrected['identity_status'] == 'confirmed' and corrected['ml_compatible'] is False
    assert corrected['engine_revision'] == 2
    assert store.passport(c['vehicle_id'])['engine_model'] == c['engine_model']
    assert store.load_agent_state(cid,'S-0005') is None
    assert store.source(cid,'S-old')['pdf_page'] == 1  # Historical citations remain readable.
    client.post(f'/api/cases/{cid}/inspection',json={'status':'skipped'})
    assert client.post('/api/agent',json={'case_id':cid,'vehicle_id':c['vehicle_id'],'session_id':'S-0005','message':'Проверка'}).status_code == 409
    observed = []
    monkeypatch.setattr(main.MANUAL_INDEX,'search',lambda engine,*a,**kw: observed.append(('text',engine)) or [])
    monkeypatch.setattr(main.FIGURE_INDEX,'search',lambda engine,*a,**kw: observed.append(('figure',engine)) or [])
    def fake_turn(req,state):
        assert 'OLD ENGINE' not in str(state)
        assert state['fuel'] == 'бензин'
        assert 'ЗМЗ-40904.10' in main._system(state,False)
        main._search(state,'коленвал')
        main._search_figures(state,'коленвал')
        assert 'error' in main._diagnose({**state,'session_id':'S-0005'})
        assert 'error' in main._inspect_figure({**state,'sources':{'old':{'kind':'figure','engines':['ЯМЗ-236М2']}}},'old')
        return {'answer':'Найдено для подтверждённого двигателя','sources':[],'figures':[]}
    monkeypatch.setattr(main,'_agent_turn',fake_turn)
    response = client.post('/api/agent',json={'case_id':cid,'vehicle_id':c['vehicle_id'],'message':'Покажи схему'})
    assert response.status_code == 200, response.text
    assert observed == [('text','ЗМЗ-40904.10'),('figure','ЗМЗ-40904.10')]


def test_inspection_skip_is_explicit_attributed_and_does_not_claim_no_damage(client, store, monkeypatch):
    c = new_case(client)
    path = f"/api/cases/{c['case_id']}"
    assert client.post(path+'/inspection',json={'status':'skipped'}).status_code == 409
    client.post(path+'/identity',json={'status':'confirmed'})
    assert client.post(path+'/stage',json={'stage':'repair'}).status_code == 409
    assert client.post(path+'/inspection',json={'status':'confirmed','items':[]}).status_code == 422
    result = client.post(path+'/inspection',json={'status':'skipped','items':['not inspected']}).json()
    assert result['inspection_status'] == 'skipped' and result['inspection_items'] == []
    assert result['stage'] == 'diagnostics'
    event = next(e for e in result['events'] if e['kind']=='inspection')
    assert event['kind'] == 'inspection' and event['actor_login'] == 'ivanov'
    assert event['created_at'] and event['payload']['status'] == 'skipped'
    restarted = WorkshopStore(store.path, main.VEHICLES)
    assert restarted.case(c['case_id'])['inspection_status'] == 'skipped'


def test_acoustic_selection_and_inspection_list_survive_handoff(client, store):
    c = new_case(client)
    path = f"/api/cases/{c['case_id']}"
    client.post(path+'/identity',json={'status':'confirmed'})
    result = client.post(path+'/inspection',json={'status':'confirmed','items':[' Не работает фара ','Повреждено крыло']}).json()
    assert result['inspection_items'] == ['Не работает фара','Повреждено крыло']
    assert client.post(path+'/acoustic',json={'session_id':'missing'}).status_code == 404
    result = client.post(path+'/acoustic',json={'session_id':'S-0005'}).json()
    assert result['acoustic_status'] == 'selected' and result['selected_ml_session'] == 'S-0005'
    other = login_client('stepanov')
    result = other.post(path+'/continue',json={}).json()
    assert result['inspection_items'] == ['Не работает фара','Повреждено крыло']
    assert result['selected_ml_session'] == 'S-0005'
    assert next(e for e in result['events'] if e['kind']=='inspection')['actor_login'] == 'ivanov'
    result = other.post(path+'/acoustic',json={}).json()
    assert result['acoustic_status'] == 'skipped' and result['selected_ml_session'] is None


def test_additive_workflow_migration_keeps_existing_case_and_authorship(client, store):
    c = new_case(client)
    with store.db(write=True) as db:
        for column in ('inspection_status','inspection_items','acoustic_status','selected_ml_session','engine_revision'):
            db.execute(f'ALTER TABLE repair_cases DROP COLUMN {column}')
    restarted = WorkshopStore(store.path, main.VEHICLES)
    migrated = restarted.case(c['case_id'])
    assert migrated['case_id'] == c['case_id'] and migrated['mileage'] == c['mileage']
    assert migrated['events'] == c['events']
    assert migrated['inspection_status'] == 'pending' and migrated['engine_revision'] == 1
    assert restarted.authenticate(client.cookies['mechanic_session'])['login'] == 'ivanov'
