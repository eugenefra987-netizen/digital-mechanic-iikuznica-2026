"""Accounting must survive errors, retries and restarts without double billing."""
from decimal import Decimal
from datetime import datetime, timezone
from app import costs
from uuid import uuid4

import httpx
import pytest

from app import main
from app.costs import CostMeter, quote, FX
from app.workshop import WorkshopStore
from test_workshop import new_case


@pytest.fixture(autouse=True)
def fixed_billing_date(monkeypatch):
    class FixedDate(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 27, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(costs, 'datetime', FixedDate)


def usage(input=12000, output=1000, cached=4000, w30=3000, w12=4000):
    return {'input_tokens':input,'output_tokens':output,'input_tokens_details':{
        'cached_tokens':cached,'cache_write_tokens':w30+w12,
        'cache_write_tokens_details':{'ttl_30m_tokens':w30,'ttl_12h_tokens':w12}},
        'output_tokens_details':{'reasoning_tokens':200 if output>=200 else 0}}


def test_cache_reads_and_two_write_lifetimes_are_disjoint_and_reasoning_is_not_double_charged():
    q=quote(usage(),'gpt-5.6-sol',at='2026-11-27')
    # 1k ordinary + 4k cached + 3k 30m writes + 4k 12h writes + 1k output.
    expected=Decimal(1000)*4+Decimal(4000)*Decimal('.4')+3000*5+4000*10+1000*20
    assert q['usd_nano']==int(expected*1000)
    assert q['reasoning_tokens']==200
    assert q['rub_nano']==int((Decimal(q['usd_nano'])*FX).quantize(Decimal(1)))
    assert q['pricing_reason'] is None


def test_long_context_is_priced_for_full_request():
    q=quote(usage(input=300000,cached=0,w30=0,w12=0),'gpt-5.6-sol',at='2026-11-27')
    assert q['usd_nano']==(300000*8+1000*30)*1000
    assert q['price']['long_context'] is True


@pytest.mark.parametrize('tokens,model,tier,date,reason',[
    (None,'gpt-5.6-sol',None,'2026-11-27','usage_missing'),
    ({'input_tokens':100,'output_tokens':20},'gpt-5.6-sol',None,'2026-11-27','cache_details_missing'),
    (usage(input=1),'gpt-5.6-sol',None,'2026-11-27','invalid_usage'),
    (usage(),'unknown',None,'2026-11-27','unknown_model'),
    (usage(),'gpt-5.6-sol','priority','2026-11-27','unknown_tier'),
    (usage(),'gpt-5.6-sol',None,'2026-12-01','expired_price'),
])
def test_missing_or_unknown_billing_is_not_reported_as_free(tokens,model,tier,date,reason):
    result=quote(tokens,model,tier,at=date)
    assert result['usd_nano'] is None and result['rub_nano'] is None
    assert result['pricing_reason']==reason


def test_accounting_is_durable_idempotent_and_excludes_duplicate_provider_response(client,store):
    case=new_case(client)
    meter=CostMeter(lambda:store)
    context={'case_id':case['case_id'],'actor_id':client.actor['id'],'turn_id':uuid4().hex,'message':'Учебный запрос'}
    first=meter.begin(context,'gpt-5.6-sol',1)
    body={'id':'resp-unique','model':'gpt-5.6-sol','usage':usage(),'status':'completed','output':[]}
    meter.finish(first,body,200)
    meter.finish(first,body,200)
    second=meter.begin(context,'gpt-5.6-sol',2)
    meter.finish(second,body,200)
    restarted=WorkshopStore(store.path,main.VEHICLES)
    report=CostMeter(lambda:restarted).report(case['case_id'])
    assert report['model_calls']==1 and report['assistant_requests']==1
    assert report['totals']['input_tokens']==12000
    assert report['totals']['usd_nano']==quote(usage(),'gpt-5.6-sol',at='2026-11-27')['usd_nano']
    assert report['calls'][0]['actor_name']==client.actor['full_name']


def test_incomplete_and_transport_failure_are_preserved_and_missing_usage_is_unknown(client,store):
    case=new_case(client)
    meter=CostMeter(lambda:store)
    context={'case_id':case['case_id'],'actor_id':client.actor['id'],'turn_id':uuid4().hex,'message':'Учебный запрос'}
    first=meter.begin(context,'gpt-5.6-sol',1)
    meter.finish(first,{'id':'resp-incomplete','usage':usage(),'status':'incomplete','output':None},200)
    second=meter.begin(context,'gpt-5.6-sol',2)
    meter.finish(second,error='transport_error')
    third=meter.begin(context,'gpt-5.6-sol',3)  # A process interruption leaves an observable pending attempt.
    report=meter.report(case['case_id'])
    assert report['model_calls']==3 and report['unpriced_calls']==2
    assert report['priced_requests']==0 and report['average_request_rub'] is None
    assert report['totals']['usd_nano']>0
    assert [r['status'] for r in report['calls']]==['incomplete','transport_error','pending']


def test_real_agent_tool_loop_records_each_http_call_and_its_author(client,store,monkeypatch):
    case=new_case(client);cid=case['case_id']
    client.post(f'/api/cases/{cid}/identity',json={'status':'confirmed'})
    client.post(f'/api/cases/{cid}/inspection',json={'status':'skipped'})
    monkeypatch.setattr(main,'GATEWAY_URL','https://example.test')
    monkeypatch.setattr(main,'GATEWAY_TOKEN','test')
    replies=iter([
        {'id':'resp-one','model':'gpt-5.6-sol','usage':usage(),'status':'completed','output':[{'type':'function_call','name':'search_manual','call_id':'c1','arguments':'{}'}]},
        {'id':'resp-two','model':'gpt-5.6-sol','usage':usage(),'status':'completed','output':[{'type':'message','role':'assistant','content':[{'type':'output_text','text':'Учебный ответ'}]}]},
    ])
    class FakeClient:
        def __init__(self,**kwargs):pass
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def post(self,url,**kwargs):return httpx.Response(200,json=next(replies),request=httpx.Request('POST',url))
    monkeypatch.setattr(main.httpx,'Client',FakeClient)
    monkeypatch.setattr(main,'_call_tool',lambda *args:{'sources':[]})
    response=client.post('/api/agent',json={'case_id':cid,'vehicle_id':case['vehicle_id'],'message':'Учебный запрос'})
    assert response.status_code==200,response.text
    report=main.METER.report(cid)
    assert report['assistant_requests']==1 and report['model_calls']==2
    assert report['totals']['input_tokens']==24000
    assert report['totals']['output_tokens']==2000
    assert report['legacy_requests']==0
    assert report['turns'][0]['actor_name']==client.actor['full_name']
    assert 'search_manual' in report['calls'][0]['step']
    assert 'meter_context' not in store.load_agent_state(cid,'')
    # The economic report and CSV are protected by the same master session.
    result=client.get(f'/api/cases/{cid}/costs/export.csv')
    assert result.status_code==200 and result.text.startswith('\ufeffОбращение;')
    assert result.headers['cache-control']=='no-store'
    assert client.get('/api/cases/C-999999/costs').status_code==404


def test_api_keeps_billed_incomplete_response_and_records_retry_as_a_new_turn(client,store,monkeypatch):
    case=new_case(client);cid=case['case_id']
    client.post(f'/api/cases/{cid}/identity',json={'status':'confirmed'})
    client.post(f'/api/cases/{cid}/inspection',json={'status':'skipped'})
    monkeypatch.setattr(main,'GATEWAY_URL','https://example.test')
    monkeypatch.setattr(main,'GATEWAY_TOKEN','test')
    class FakeClient:
        def __init__(self,**kwargs):pass
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def post(self,url,**kwargs):
            return httpx.Response(200,json={'id':'resp-'+uuid4().hex,'status':'incomplete','usage':usage(),'output':[]},request=httpx.Request('POST',url))
    monkeypatch.setattr(main.httpx,'Client',FakeClient)
    body={'case_id':cid,'vehicle_id':case['vehicle_id'],'message':'Повтор учебного запроса'}
    assert client.post('/api/agent',json=body).status_code==502
    assert client.post('/api/agent',json=body).status_code==502
    report=main.METER.report(cid)
    assert report['model_calls']==2 and report['assistant_requests']==2
    assert report['totals']['input_tokens']==24000 and report['unpriced_calls']==0
    assert report['legacy_requests']==0
    assert sum(e['kind']=='agent_error' for e in store.case(cid)['events'])==2


def test_gpt62_rates_include_cached_reads_writes_and_reasoning_once():
    result=quote(usage(),'gpt-6.2-sol',at='2026-11-27')
    expected=1000*Decimal('2')+4000*Decimal('.1')+3000*Decimal('2.5')+4000*5+1000*10
    assert result['usd_nano']==int(expected*1000)
    assert result['price']['model']=='gpt-6.2-sol'
    assert result['price']['input']=='2.00' and result['price']['output']=='10.00'
    assert quote(usage(),'gpt-6.2-sol-2026-11-18',at='2026-11-27')['usd_nano']==result['usd_nano']
    assert quote(usage(),'gpt-6.2-sol',at='2026-12-01')['pricing_reason'] is None


def test_switching_model_preserves_old_charges_and_forecasts_only_current_model(client,store):
    case=new_case(client)
    meter=CostMeter(lambda:store,lambda:'gpt-6.2-sol')
    context={'case_id':case['case_id'],'actor_id':client.actor['id'],'turn_id':uuid4().hex,'message':'Старый замер'}
    first=meter.begin(context,'gpt-5.6-sol',1)
    meter.finish(first,{'id':'resp-legacy-56','model':'gpt-5.6-sol','status':'completed','usage':usage(),'output':[]},200)
    old_charge=meter.report()['totals']['rub_nano']
    assert meter.report()['average_request_rub'] is None
    second=meter.begin({**context,'turn_id':uuid4().hex,'message':'Новый замер'},'gpt-6.2-sol',1)
    meter.finish(second,{'id':'resp-current-62','model':'gpt-6.2-sol','status':'completed','usage':usage(),'output':[]},200)
    report=meter.report()
    new_charge=quote(usage(),'gpt-6.2-sol',at='2026-11-27')['rub_nano']
    assert report['totals']['rub_nano']==old_charge+new_charge
    assert report['calls'][0]['rub_nano']==old_charge
    assert report['calls'][0]['price']['model']=='gpt-5.6-sol'
    assert report['price_card']['model']=='gpt-6.2-sol'
    assert report['average_request_rub']==new_charge/1e9
    assert report['projection_requests']==1 and report['priced_requests']==2
