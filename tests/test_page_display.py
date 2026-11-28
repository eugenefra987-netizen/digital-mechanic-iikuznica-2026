"""A request to show cited text must deliver the original page, not just prose."""
from types import SimpleNamespace
from app import main
from app.page_display import cited_display_pages


def source(sid='S1', page=549, manual='536.01.02 РК', filename='synthetic.pdf', engine='ЯМЗ-536'):
    return {'id':sid,'pdf_page':page,'manual':manual,'filename':filename,'engine_model':engine,'text':'Учебный фрагмент'}


def test_show_where_uses_actual_citation_with_nonbreaking_hyphen():
    s=source()
    answer='**536.01.02 РК, PDF‑стр. 549** — установка трубки.'
    assert cited_display_pages('Покажи, где в инструкции описана установка',answer,[s],'ЯМЗ-536')==[s]
    assert cited_display_pages('Я её не вижу',answer,[s],'ЯМЗ-536')==[s]


def test_never_invents_a_page_or_uses_wrong_engine_or_ambiguous_document():
    s=source()
    assert cited_display_pages('Покажи страницу','PDF-стр. 999',[s],'ЯМЗ-536')==[]
    assert cited_display_pages('Покажи страницу','PDF-стр. 549',[s],'ЯМЗ-236М2')==[]
    other=source('S2',manual='536.3902150 РЭ',filename='second.pdf')
    assert cited_display_pages('Покажи страницу','PDF-стр. 549',[s,other],'ЯМЗ-536')==[]
    assert cited_display_pages('Покажи страницу','536.01.02 РК, PDF-стр. 549',[s,other],'ЯМЗ-536')==[s]
    assert cited_display_pages('Какие нужны проверки?','PDF-стр. 549',[s],'ЯМЗ-536')==[]
    assert cited_display_pages('Покажи страницу','В предоставленном руководстве сведения не найдены',[s],'ЯМЗ-536')==[]


def test_model_only_lists_citation_but_api_still_returns_page(monkeypatch,tmp_path):
    monkeypatch.setattr(main,'GATEWAY_URL','https://gateway.example')
    monkeypatch.setattr(main,'GATEWAY_TOKEN','test-token')
    monkeypatch.setattr(main,'STATE_DB',tmp_path/'tickets.sqlite3')
    state=main._state('page-display-fallback','M333YK47',None)
    state['engine_model']='ЯМЗ-536';state['sources']={'S1':source()}
    class FakeClient:
        def __init__(self,**kwargs):pass
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def post(self,*args,**kwargs):
            return SimpleNamespace(raise_for_status=lambda:None,json=lambda:{'status':'completed','output':[{'type':'message','content':[{'type':'output_text','text':'536.01.02 РК, PDF-стр. 549 — установка трубки рециркуляции.'}]}]})
    monkeypatch.setattr(main.httpx,'Client',FakeClient)
    req=main.AgentRequest(vehicle_id='M333YK47',message='Покажи, где в инструкции описана установка')
    result=main._agent_turn(req,state)
    assert result['pages']==[source()]
    assert result['figures']==[]
