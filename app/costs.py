"""Durable per-provider-call accounting; prices are estimates, never invoice data."""
from __future__ import annotations

import csv
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import io
import json
import re
from uuid import uuid4

PRICE_SOURCE = 'https://developers.openai.com/api/docs/models/gpt-6.2-sol'
CACHE_SOURCE = 'https://developers.openai.com/api/docs/guides/prompt-caching'
FX_SOURCE = 'https://www.cbr.ru/currency_base/daily/?UniDbQuery.Posted=True&UniDbQuery.To=26.11.2026'
# The organizer's XLSX explicitly requests the exchange rate for 26 November.
FX = Decimal('82.3130')
LEGACY_PRICE_CARD = {
    'version': 'openai-standard-2026-11-27', 'checked_at': '2026-11-27',
    'valid_until': '2026-11-30', 'source': 'https://developers.openai.com/api/docs/models/gpt-5.6-sol', 'cache_source': CACHE_SOURCE,
    'model': 'gpt-5.6-sol', 'currency': 'USD', 'per_tokens': 1000000,
    'input': '4.00', 'cached_input': '0.40', 'output': '20.00',
    'write_30m': '5.00', 'write_12h': '10.00', 'long_context_threshold': 272000,
    'long_input_multiplier': '2', 'long_output_multiplier': '1.5',
    'usd_rub': str(FX), 'fx_date': '2026-11-26', 'fx_source': FX_SOURCE,
}
# A routine review date, not a provider promise to keep prices unchanged.
PRICE_CARD = {**LEGACY_PRICE_CARD,
    'version': 'openai-gpt-6.2-sol-standard-2026-11-27', 'valid_until': '2026-12-27',
    'source': PRICE_SOURCE, 'model': 'gpt-6.2-sol',
    'input': '2.00', 'cached_input': '0.10', 'output': '10.00',
    'write_30m': '2.50', 'write_12h': '5.00',
}


def model_price_card(model):
    if model == 'gpt-5.6' or re.fullmatch(r'gpt-5\.6-sol(?:-\d{4}-\d{2}-\d{2})?', model or ''):
        return dict(LEGACY_PRICE_CARD)
    if re.fullmatch(r'gpt-6\.2-sol(?:-\d{4}-\d{2}-\d{2})?', model or ''):
        return dict(PRICE_CARD)
    return None


REASONS = {
    'usage_missing': 'Провайдер не вернул расход токенов',
    'cache_details_missing': 'Нет разбивки входных токенов по кэшу',
    'invalid_usage': 'Неполные или противоречивые данные расхода',
    'unknown_model': 'Для модели нет проверенного тарифа',
    'unknown_tier': 'Для режима обработки нет проверенного тарифа',
    'expired_price': 'Тариф требует повторной проверки',
    'pending': 'Ответ провайдера ещё не получен',
}


def create_schema(db):
    db.executescript('''
    CREATE TABLE IF NOT EXISTS meter_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS model_calls (
      id TEXT PRIMARY KEY, case_id INTEGER NOT NULL, turn_id TEXT NOT NULL,
      actor_id INTEGER NOT NULL, request_text TEXT NOT NULL, call_index INTEGER NOT NULL,
      created_at TEXT NOT NULL, finished_at TEXT, status TEXT NOT NULL DEFAULT 'pending',
      requested_model TEXT NOT NULL, model TEXT, response_id TEXT UNIQUE, duplicate_of TEXT,
      step TEXT, http_status INTEGER, latency_ms INTEGER,
      input_tokens INTEGER, cached_tokens INTEGER, write_30m_tokens INTEGER, write_12h_tokens INTEGER,
      output_tokens INTEGER, reasoning_tokens INTEGER, usd_nano INTEGER, rub_nano INTEGER,
      pricing_reason TEXT, usage_json TEXT, price_json TEXT NOT NULL,
      FOREIGN KEY(case_id) REFERENCES repair_cases(id), FOREIGN KEY(actor_id) REFERENCES masters(id));
    CREATE INDEX IF NOT EXISTS model_calls_case ON model_calls(case_id,created_at);
    CREATE INDEX IF NOT EXISTS model_calls_turn ON model_calls(turn_id);
    ''')
    db.execute("INSERT OR IGNORE INTO meter_meta VALUES('started_at',?)", (datetime.now(timezone.utc).isoformat(timespec='seconds'),))


def _count(value):
    return value if type(value) is int and value >= 0 else None


def quote(usage, model, tier=None, at=None):
    card = model_price_card(model)
    result = {'price': card or {**PRICE_CARD, 'model':model}, 'usd_nano': None, 'rub_nano': None,
              'input_tokens': None, 'output_tokens': None, 'reasoning_tokens': None,
              'cached_tokens': None, 'write_30m_tokens': None, 'write_12h_tokens': None}
    def unknown(reason):
        return {**result, 'pricing_reason': reason}
    if not isinstance(usage, dict):
        return unknown('usage_missing')
    result['input_tokens'] = _count(usage.get('input_tokens'))
    result['output_tokens'] = _count(usage.get('output_tokens'))
    if result['input_tokens'] is None or result['output_tokens'] is None:
        return unknown('invalid_usage')
    details = usage.get('input_tokens_details')
    if not isinstance(details, dict) or 'cached_tokens' not in details:
        return unknown('cache_details_missing')
    cached = _count(details.get('cached_tokens'))
    writes = _count(details.get('cache_write_tokens', 0))
    if cached is None or writes is None:
        return unknown('invalid_usage')
    split = details.get('cache_write_tokens_details')
    if split is None:
        # This app does not request a 12-hour cache; legacy usage reports only 30m writes.
        w30, w12 = writes, 0
    elif isinstance(split, dict):
        w30, w12 = _count(split.get('ttl_30m_tokens')), _count(split.get('ttl_12h_tokens'))
        if w30 is None or w12 is None or w30 + w12 != writes:
            return unknown('invalid_usage')
    else:
        return unknown('invalid_usage')
    fresh = result['input_tokens'] - cached - writes
    output_details = usage.get('output_tokens_details') or {}
    if not isinstance(output_details, dict):
        return unknown('invalid_usage')
    reasoning = _count(output_details.get('reasoning_tokens', 0))
    if fresh < 0 or reasoning is None or reasoning > result['output_tokens']:
        return unknown('invalid_usage')
    result.update(cached_tokens=cached, write_30m_tokens=w30, write_12h_tokens=w12, reasoning_tokens=reasoning)
    if card is None:
        return unknown('unknown_model')
    if tier not in (None, 'default', 'standard', 'auto'):
        return unknown('unknown_tier')
    date = (at or datetime.now(timezone.utc).isoformat())[:10]
    if date > card['valid_until']:
        return unknown('expired_price')
    long = result['input_tokens'] > card['long_context_threshold']
    im = Decimal(card['long_input_multiplier']) if long else Decimal(1)
    om = Decimal(card['long_output_multiplier']) if long else Decimal(1)
    units = im * (fresh * Decimal(card['input']) + cached * Decimal(card['cached_input'])
                  + w30 * Decimal(card['write_30m']) + w12 * Decimal(card['write_12h']))
    units += result['output_tokens'] * Decimal(card['output']) * om
    # A reasoning token is already part of output_tokens; do not bill it twice.
    usd_nano = int((units * 1000).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    result.update(usd_nano=usd_nano, rub_nano=int((Decimal(usd_nano) * FX).quantize(Decimal(1), rounding=ROUND_HALF_UP)), pricing_reason=None)
    result['price']['long_context'] = long
    return result


class CostMeter:
    def __init__(self, get_store, get_model=None):
        self.get_store = get_store
        self.get_model = get_model or (lambda: PRICE_CARD['model'])

    def begin(self, context, model, index):
        store = self.get_store()
        call_id = uuid4().hex
        with store.db(write=True) as db:
            db.execute('''INSERT INTO model_calls
              (id,case_id,turn_id,actor_id,request_text,call_index,created_at,requested_model,price_json,pricing_reason)
              VALUES(?,?,?,?,?,?,?,?,?,?)''',
              (call_id, store.case_pk(context['case_id']), context['turn_id'], context['actor_id'],
               context['message'][:500], index, datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
               model, json.dumps(model_price_card(model) or {**PRICE_CARD, 'model':model}), 'pending'))
        return call_id

    def finish(self, call_id, result=None, http_status=None, latency_ms=0, error=None):
        store = self.get_store()
        body = result if isinstance(result, dict) else {}
        with store.db(write=True) as db:
            row = db.execute('SELECT * FROM model_calls WHERE id=?', (call_id,)).fetchone()
            if not row or row['finished_at']:
                return
            response_id = body.get('id') if isinstance(body.get('id'), str) and body['id'] else None
            previous = db.execute('SELECT id FROM model_calls WHERE response_id=?', (response_id,)).fetchone() if response_id else None
            if previous:
                db.execute("UPDATE model_calls SET status='duplicate',duplicate_of=?,finished_at=?,pricing_reason=NULL WHERE id=?",
                           (previous['id'], datetime.now(timezone.utc).isoformat(), call_id))
                return
            model = body.get('model') if isinstance(body.get('model'), str) else row['requested_model']
            calculated = quote(body.get('usage'), model, body.get('service_tier'), row['created_at'])
            output = body.get('output') if isinstance(body.get('output'), list) else []
            calls = [str(item.get('name', '')) for item in output if isinstance(item, dict) and item.get('type') == 'function_call']
            step = 'Инструменты: ' + ', '.join(calls) if calls else 'Ответ помощника'
            status = error or ('http_error' if http_status and http_status >= 400 else str(body.get('status', 'invalid_response')))
            db.execute('''UPDATE model_calls SET finished_at=?,status=?,model=?,response_id=?,step=?,http_status=?,latency_ms=?,
                input_tokens=?,cached_tokens=?,write_30m_tokens=?,write_12h_tokens=?,output_tokens=?,reasoning_tokens=?,
                usd_nano=?,rub_nano=?,pricing_reason=?,usage_json=?,price_json=? WHERE id=?''',
                (datetime.now(timezone.utc).isoformat(timespec='milliseconds'), status, model, response_id, step, http_status, latency_ms,
                 calculated['input_tokens'], calculated['cached_tokens'], calculated['write_30m_tokens'], calculated['write_12h_tokens'],
                 calculated['output_tokens'], calculated['reasoning_tokens'], calculated['usd_nano'], calculated['rub_nano'],
                 calculated['pricing_reason'], json.dumps(body.get('usage')), json.dumps(calculated['price']), call_id))

    def report(self, case_id=None):
        store = self.get_store()
        if case_id:
            store.case(case_id)
        with store.db() as db:
            rows = [dict(r) for r in db.execute('''SELECT c.*,m.full_name AS actor_name FROM model_calls c
                JOIN masters m ON m.id=c.actor_id WHERE c.status!='duplicate' ''' + (' AND c.case_id=? ' if case_id else '') + 'ORDER BY c.created_at,c.call_index',
                (store.case_pk(case_id),) if case_id else ())]
            started = db.execute("SELECT value FROM meter_meta WHERE key='started_at'").fetchone()[0]
            legacy = db.execute("SELECT COUNT(*) FROM case_events WHERE kind IN ('agent_reply','agent_error') AND json_extract(payload,'$.turn_id') IS NULL" + (' AND case_id=?' if case_id else ''),
                                (store.case_pk(case_id),) if case_id else ()).fetchone()[0]
        fields = ('input_tokens','cached_tokens','write_30m_tokens','write_12h_tokens','output_tokens','reasoning_tokens','usd_nano','rub_nano')
        totals = {f: sum(r[f] or 0 for r in rows) for f in fields}
        turns = {}
        for r in rows:
            r['case_id'] = store.case_number(r['case_id'])
            r['pricing_note'] = REASONS.get(r['pricing_reason'], r['pricing_reason'])
            r['price'] = json.loads(r.pop('price_json'))
            r.pop('usage_json')
            turn = turns.setdefault(r['turn_id'], {'turn_id':r['turn_id'],'case_id':r['case_id'], 'created_at':r['created_at'],
                'message':r['request_text'],'actor_name':r['actor_name'],'models':[],'model_calls':0,'usd_nano':0,'rub_nano':0,'complete':True})
            call_model = r['model'] or r['requested_model']
            if call_model not in turn['models']: turn['models'].append(call_model)
            turn['model_calls'] += 1
            turn['usd_nano'] += r['usd_nano'] or 0
            turn['rub_nano'] += r['rub_nano'] or 0
            turn['complete'] &= r['rub_nano'] is not None
        complete = [t for t in turns.values() if t['complete']]
        active_card = model_price_card(self.get_model())
        projection = [t for t in complete if active_card and all((model_price_card(m) or {}).get('model') == active_card['model'] for m in t['models'])]
        return {'case_id':case_id,'started_at':started,'price_card':model_price_card(self.get_model()) or {**PRICE_CARD, 'model':self.get_model()},'totals':totals,
            'model_calls':len(rows),'assistant_requests':len(turns),'cases':len({r['case_id'] for r in rows}),
            'unpriced_calls':sum(r['rub_nano'] is None for r in rows), 'legacy_requests':legacy,
            'priced_requests':len(complete), 'projection_requests':len(projection), 'projection_model':self.get_model(),
            'average_request_rub':sum(t['rub_nano'] for t in projection)/len(projection)/1e9 if projection else None,
            'turns':list(turns.values()),'calls':rows,
            'indexing':{'paid_model_calls':0,'embedding_calls':0,'note':'Индекс TF-IDF строится локально; расходы CPU, сервера и труда указываются отдельно.'}}

    def csv(self, case_id=None):
        report = self.report(case_id)
        out = io.StringIO(newline='')
        writer = csv.writer(out, delimiter=';')
        writer.writerow(['Обращение','Запрос помощнику','Вызов','Дата UTC','Мастер','Модель','Шаг','Вход всего','Кэш чтение','Кэш запись 30м','Кэш запись 12ч','Выход (включая reasoning)','Стоимость USD','Стоимость RUB','Статус','Примечание','Версия тарифа','Курс USD/RUB'])
        def safe(value):
            text = str(value) if value is not None else ''
            return "'"+text if text.startswith(('=','+','-','@','\t','\r','\n')) else text
        for r in report['calls']:
            writer.writerow([safe(v) for v in (r['case_id'],r['turn_id'],r['call_index'],r['created_at'],r['actor_name'],r['model'] or r['requested_model'],r['step'],r['input_tokens'],r['cached_tokens'],r['write_30m_tokens'],r['write_12h_tokens'],r['output_tokens'],
                str(Decimal(r['usd_nano'])/Decimal(1e9)) if r['usd_nano'] is not None else '',
                str(Decimal(r['rub_nano'])/Decimal(1e9)) if r['rub_nano'] is not None else '',r['status'],r['pricing_note'],r['price']['version'],r['price']['usd_rub'])])
        return '\ufeff'+out.getvalue()
