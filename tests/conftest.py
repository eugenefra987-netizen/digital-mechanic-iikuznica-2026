import pytest
from fastapi.testclient import TestClient

from app import main
from app.workshop import WorkshopStore


@pytest.fixture
def store(tmp_path, monkeypatch):
    workshop = WorkshopStore(tmp_path / 'workshop.sqlite3', main.VEHICLES, '123456')
    workshop.initialize()
    monkeypatch.setattr(main, 'WORKSHOP', workshop)
    monkeypatch.setattr(main, 'STATE_DB', workshop.path)
    main.AGENT_SESSIONS.clear()
    return workshop


def login_client(login='ivanov'):
    client = TestClient(main.app, base_url='https://testserver')
    response = client.post('/api/auth/login', json={'login':login,'password':'123456'})
    assert response.status_code == 200, response.text
    client.actor = response.json()
    client.headers['X-CSRF-Token'] = client.actor['csrf_token']
    return client


@pytest.fixture
def client(store):
    client = login_client()
    yield client
    client.close()
