"""Repair operations, complete material lists, reviewable ML records and work pauses."""
import json
import re
from uuid import uuid4
from fastapi import HTTPException
from app.findings import capture, negative_result, now


def create_schema(db):
    for table, fields in {
        "repair_cases": [("work_paused", "INTEGER NOT NULL DEFAULT 0")],
        "work_items": [("managed", "INTEGER NOT NULL DEFAULT 0"), ("task_type", "TEXT NOT NULL DEFAULT 'repair'"),
                       ("finding_id", "INTEGER"), ("scope_confirmed", "INTEGER NOT NULL DEFAULT 0"),
                       ("materials_confirmed", "INTEGER NOT NULL DEFAULT 0"), ("steps", "TEXT NOT NULL DEFAULT '[]'"),
                       ("engine_model", "TEXT NOT NULL DEFAULT ''")],
        "parts_requests": [("work_id", "INTEGER"), ("material_id", "INTEGER"), ("batch_id", "TEXT"),
                           ("eta", "TEXT NOT NULL DEFAULT ''")],
    }.items():
        columns = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
        for name, declaration in fields:
            if name not in columns:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS repair_materials (
      id INTEGER PRIMARY KEY,case_id INTEGER NOT NULL,work_id INTEGER NOT NULL REFERENCES work_items(id),
      name TEXT NOT NULL,designation TEXT NOT NULL,quantity INTEGER NOT NULL,kind TEXT NOT NULL,
      availability TEXT NOT NULL DEFAULT 'unknown',source TEXT NOT NULL,source_quote TEXT NOT NULL,
      source_kind TEXT NOT NULL,updated_by INTEGER NOT NULL,updated_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS case_diagnostics (
      case_id INTEGER NOT NULL,session_id TEXT NOT NULL,engine_model TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'pending',result TEXT NOT NULL DEFAULT '{}',
      review TEXT NOT NULL DEFAULT '',updated_by INTEGER NOT NULL,updated_at TEXT NOT NULL,
      PRIMARY KEY(case_id,session_id));
    CREATE TABLE IF NOT EXISTS case_work_periods (
      id INTEGER PRIMARY KEY,case_id INTEGER NOT NULL,actor_id INTEGER NOT NULL,auth_session_id TEXT NOT NULL,
      started_at TEXT NOT NULL,ended_at TEXT,summary TEXT NOT NULL DEFAULT '');
    DROP INDEX IF EXISTS active_parts_finding;
    CREATE UNIQUE INDEX IF NOT EXISTS active_legacy_parts ON parts_requests(finding_id)
      WHERE material_id IS NULL AND status IN ('requested','available','ordered');
    CREATE UNIQUE INDEX IF NOT EXISTS active_material_parts ON parts_requests(material_id)
      WHERE material_id IS NOT NULL AND status IN ('requested','available','ordered');
    UPDATE work_items SET task_type='diagnostic' WHERE origin='reception' AND managed=0;
    UPDATE work_items SET engine_model=COALESCE((SELECT json_extract(source,'$.engine_model') FROM repair_materials WHERE work_id=work_items.id AND source_kind='manual' LIMIT 1),'legacy-unverified') WHERE managed=1 AND engine_model='';
    UPDATE work_items SET status='materials_check',scope_confirmed=0,materials_confirmed=0 WHERE managed=1 AND status NOT IN ('done','cancelled') AND engine_model!=(SELECT engine_model FROM repair_cases WHERE repair_cases.id=work_items.case_id);
    """)
    for row in db.execute("SELECT id,selected_ml_session,engine_model,assigned_to FROM repair_cases WHERE closed_at IS NULL AND selected_ml_session IS NOT NULL").fetchall():
        db.execute("INSERT OR IGNORE INTO case_diagnostics VALUES(?,?,?,'pending','{}','',?,?)", (row[0],row[1],row[2],row[3],now()))


def normalized(text):
    return re.sub(r"[\s‐‑–—−-]+", "", text.casefold())


class RepairFlow:
    def __init__(self, store):
        self.store = store

    def _row(self, db, case_id, work_id):
        case = self.store._case(db, case_id, True)
        work = db.execute("SELECT * FROM work_items WHERE case_id=? AND id=? AND managed=1", (case["id"], work_id)).fetchone()
        if not work:
            raise HTTPException(404, "Пункт ремонта не найден")
        return case, work

    def _guard(self, db, row):
        if row["identity_status"] != "confirmed":
            raise HTTPException(409, "Сначала подтвердите фактическую комплектацию")
        if row["work_paused"]:
            raise HTTPException(409, "Возобновите текущую работу с обращением")
        if db.execute("SELECT 1 FROM repair_incidents WHERE case_id=? AND status='open'", (row["id"],)).fetchone():
            raise HTTPException(409, "Работы остановлены до разбора инцидента")

    def snapshot(self, case_id, db):
        row = self.store._case(db, case_id)
        jobs = [dict(r) for r in db.execute("SELECT * FROM work_items WHERE case_id=? ORDER BY id", (row["id"],))]
        for job in jobs:
            job["steps"] = json.loads(job["steps"])
            for step in job["steps"]:
                step["references"] = []
                for sid in step.get("source_ids", []):
                    ref = db.execute("SELECT payload FROM case_sources WHERE case_id=? AND source_id=?", (row["id"], sid)).fetchone()
                    if ref:
                        step["references"].append(json.loads(ref[0]))
            job["materials"] = [{**dict(m), "source": json.loads(m["source"])} for m in db.execute("SELECT * FROM repair_materials WHERE work_id=? ORDER BY id", (job["id"],))]
            job["requests"] = [dict(r) for r in db.execute("SELECT * FROM parts_requests WHERE work_id=? ORDER BY id", (job["id"],))]
        reviews = [dict(r) for r in db.execute("SELECT * FROM case_diagnostics WHERE case_id=? ORDER BY session_id", (row["id"],))]
        for review in reviews:
            review["result"] = json.loads(review["result"])
        included = {r["session_id"] for r in reviews}
        history = [{k: s.get(k) for k in ("session_id", "checked_at")} for s in self.store.vehicles[row["vehicle_id"]]["sessions"] if s["session_id"] not in included]
        updates = [{**dict(e), "payload": json.loads(e["payload"])} for e in db.execute("SELECT e.id,e.body,e.payload,e.created_at,m.full_name AS author FROM case_events e JOIN masters m ON m.id=e.actor_id WHERE case_id=? AND kind='parts_request_result' ORDER BY e.id DESC LIMIT 10", (row["id"],))]
        return {"jobs": jobs, "diagnostics": reviews, "history": history,
                "pending_diagnostics": sum(r["status"] not in ("reviewed", "not_applicable") for r in reviews),
                "paused": bool(row["work_paused"]), "updates": updates}

    def observe(self, db, event_id):
        event = db.execute("SELECT * FROM case_events WHERE id=?", (event_id,)).fetchone()
        if event["kind"] not in ("inspection", "observation", "diagnostic", "chat_user"):
            return
        found = db.execute("SELECT f.* FROM repair_findings f JOIN finding_sources s ON s.finding_id=f.id WHERE s.event_id=?", (event_id,)).fetchone()
        if found:
            self._observation_task(db, found, event["actor_id"])

    def _observation_task(self, db, finding, actor_id):
        if db.execute("SELECT 1 FROM work_items WHERE finding_id=?", (finding["id"],)).fetchone():
            return
        case = self.store._case(db, self.store.case_number(finding["case_id"]))
        db.execute("""INSERT INTO work_items(case_id,title,component,current_step,expected_result,severity,origin,status,created_by,updated_by,created_at,updated_at,task_type,finding_id)
          VALUES(?,?,?,?,?,'routine','observation','proposed',?,?,?,?, 'diagnostic',?)""",
          (case["id"], "Уточнить наблюдение: "+finding["component"], finding["component"], finding["description"], "Установлены дефект и необходимая работа", actor_id, actor_id, now(), now(), finding["id"]))

    def add_observation(self, case_id, actor, text, component=""):
        if not text.strip():
            raise HTTPException(422, "Опишите новое наблюдение")
        with self.store.db(write=True) as db:
            row = self.store._case(db, case_id, True)
            eid = self.store._event(db, row["id"], actor, "observation", text.strip(), {"after_inspection": row["inspection_status"] != "pending"})
            finding = db.execute("SELECT f.* FROM repair_findings f JOIN finding_sources s ON s.finding_id=f.id WHERE s.event_id=?", (eid,)).fetchone()
            if not finding:
                fid = capture(db, eid, row["id"], row["vehicle_id"], row["engine_model"], actor["id"], now(), text, component.strip() or "Новое наблюдение — уточнить работу", text)
                finding = db.execute("SELECT * FROM repair_findings WHERE id=?", (fid,)).fetchone()
                self._observation_task(db, finding, actor["id"])
        return self.store.case(case_id)

    def diagnostic(self, case_id, actor, session_id, action="include", review="", result=None):
        with self.store.db(write=True) as db:
            row = self.store._case(db, case_id, True)
            vehicle = self.store.vehicles[row["vehicle_id"]]
            if row["engine_model"] != vehicle["engine_model"] or not any(s["session_id"] == session_id for s in vehicle["sessions"]):
                raise HTTPException(409, "Запись не соответствует машине и подтверждённому двигателю")
            old = db.execute("SELECT * FROM case_diagnostics WHERE case_id=? AND session_id=?", (row["id"], session_id)).fetchone()
            if action not in ("include", "analyzed", "reviewed", "not_applicable"):
                raise HTTPException(422, "Неизвестное действие с записью")
            if action in ("reviewed", "not_applicable") and not review.strip():
                raise HTTPException(422, "Запишите результат разбора или причину исключения записи")
            if action == "reviewed" and (not old or (json.loads(old["result"]).get("status") == "check_failed" or json.loads(old["result"]).get("signal_quality") == "bad") or old["result"] == '{}'):
                raise HTTPException(409, "Сначала получите пригодный результат ML; плохую запись нужно повторить или обоснованно исключить")
            status = "pending" if action == "include" else "needs_repeat" if action == "analyzed" and result and (result.get("status") == "check_failed" or result.get("signal_quality") == "bad") else action
            if old and action == "include":
                return
            db.execute("""INSERT INTO case_diagnostics VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(case_id,session_id)
              DO UPDATE SET status=excluded.status,result=excluded.result,review=excluded.review,updated_by=excluded.updated_by,updated_at=excluded.updated_at""",
              (row["id"], session_id, row["engine_model"], status, json.dumps(result or (json.loads(old["result"]) if old else {}), ensure_ascii=False), review, actor["id"], now()))
            self.store._event(db, row["id"], actor, "diagnostic_review", f"Запись {session_id}: {status}", {"session_id": session_id, "status": status, "result": review})

    def build_plan(self, case_id, actor):
        with self.store.db(write=True) as db:
            row = self.store._case(db, case_id, True)
            self._guard(db, row)
            if row["identity_status"] != "confirmed" or row["inspection_status"] == "pending":
                raise HTTPException(409, "Сначала подтвердите комплектацию и завершите внешний осмотр")
            if row["acoustic_status"] == "pending":
                raise HTTPException(409, "Выберите акустическую запись или явно продолжите без неё")
            if db.execute("SELECT 1 FROM case_diagnostics WHERE case_id=? AND status NOT IN ('reviewed','not_applicable')", (row["id"],)).fetchone():
                raise HTTPException(409, "Есть включённые в обращение неразобранные записи. Завершите разбор или укажите причину исключения")
            findings = self.store.findings.snapshot(case_id, db)
            for f in findings:
                if f["status"] != "open" or db.execute("SELECT 1 FROM work_items WHERE case_id=? AND finding_id=? AND managed=1 AND status!='cancelled'", (row["id"], f["id"])).fetchone():
                    continue
                wid = self.store.control._add_task(db, row["id"], actor, "Ремонт: "+f["component"], f["component"], "Подтвердить необходимую работу и подготовить полный состав материалов", "Дефект устранён, контрольная проверка записана", origin="repair_plan")
                db.execute("UPDATE work_items SET managed=1,finding_id=?,task_type='repair',engine_model=? WHERE id=?", (f["id"],row["engine_model"],wid))
            db.execute("UPDATE work_items SET status='done',result='Разбор наблюдений завершён при переходе к плану ремонта',updated_by=?,updated_at=? WHERE case_id=? AND task_type='diagnostic' AND status NOT IN ('done','cancelled')", (actor["id"], now(), row["id"]))
            db.execute("UPDATE repair_cases SET stage='repair' WHERE id=?", (row["id"],))
            self.store._event(db, row["id"], actor, "repair_plan_built", "По результатам осмотра и диагностики сформирован план ремонта")
        return self.store.case(case_id)

    def prepare(self, case_id, actor, work_id, title, steps, materials, sources=None, agent=False):
        if not title.strip() or not isinstance(steps,list) or not steps or len(steps) > 20 or not isinstance(materials,list) or len(materials) > 24:
            raise HTTPException(422, "Нужны цель, 1–20 шагов и не более 24 материалов")
        if any(not isinstance(s,dict) or not isinstance(s.get("text"),str) or not s["text"].strip() or len(s["text"])>4000 for s in steps) or any(not isinstance(m,dict) for m in materials):
            raise HTTPException(422, "Каждый шаг должен содержать непустое описание")
        refs = sources or {}
        with self.store.db(write=True) as db:
            row, work = self._row(db, case_id, work_id)
            self._guard(db, row)
            if work["status"] in ("done", "cancelled", "active"):
                raise HTTPException(409, "Нельзя менять выполняемую или закрытую операцию")
            if db.execute("SELECT 1 FROM parts_requests WHERE work_id=? AND status!='cancelled'", (work_id,)).fetchone():
                raise HTTPException(409, "По составу уже есть заявки: сначала разберите поставку или отмените потребность")
            checked = []
            for m in materials:
                name, designation = str(m.get("name", "")).strip(), str(m.get("designation", "")).strip()
                quantity = m.get("quantity", 1)
                if not name or len(name)>500 or len(designation)>500 or type(quantity) is not int or not 1<=quantity<=100 or m.get("kind") not in ("part", "consumable"):
                    raise HTTPException(422, "Проверьте наименование, количество и тип материала")
                quote = str(m.get("source_quote", ""))[:1200]
                src = refs.get(m.get("source_id")) if agent else None
                if agent and (not src or src.get("engine_model") != row["engine_model"] or not quote or normalized(quote) not in normalized(src.get("text", ""))):
                    raise HTTPException(422, "Для каждого материала нужна точная цитата руководства подтверждённого двигателя")
                if agent and designation and normalized(designation) not in normalized(quote):
                    raise HTTPException(422, "Точное обозначение материала должно присутствовать в цитате. Если его нет — оставьте поле пустым и укажите необходимость уточнения")
                if agent and quantity>1 and not re.search(rf"\b{quantity}\s+(?:шт\w*|болт\w*|кольц\w*|проклад\w*|трубк\w*|шайб\w*|гайк\w*)",quote,re.I):
                    raise HTTPException(422, "Количество больше одного должно быть явно указано в цитате; номер позиции не является количеством")
                checked.append((name, designation, quantity, m["kind"], json.dumps(src or {}, ensure_ascii=False), quote, "manual" if agent else "mechanic"))
            if agent:
                for step in steps:
                    ids = step.get("source_ids", [])
                    if not step.get("text") or not ids or any(sid not in refs or refs[sid].get("engine_model") != row["engine_model"] for sid in ids):
                        raise HTTPException(422, "Каждый шаг должен ссылаться на найденное руководство этого двигателя")
            db.execute("DELETE FROM repair_materials WHERE work_id=?", (work_id,))
            for m in checked:
                db.execute("INSERT INTO repair_materials(case_id,work_id,name,designation,quantity,kind,source,source_quote,source_kind,updated_by,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)", (row["id"], work_id, *m, actor["id"], now()))
            db.execute("UPDATE work_items SET title=?,steps=?,scope_confirmed=0,materials_confirmed=0,status='proposed',engine_model=?,updated_by=?,updated_at=? WHERE id=?", (title.strip()[:700], json.dumps(steps, ensure_ascii=False), row["engine_model"],actor["id"], now(), work_id))
            self.store._event(db, row["id"], actor, "repair_prepared", "Подготовлены операция и список запчастей/расходников", {"work_id": work_id, "source_kind": "manual" if agent else "mechanic", "requires_confirmation": True})
        return self.store.case(case_id)

    def _refresh(self, db, work_id):
        work = db.execute("SELECT * FROM work_items WHERE id=?", (work_id,)).fetchone()
        if work["status"] in ("done", "cancelled", "review"):
            return work["status"]
        engine = db.execute("SELECT engine_model FROM repair_cases WHERE id=?",(work["case_id"],)).fetchone()[0]
        if work["engine_model"] != engine:
            db.execute("UPDATE work_items SET status='materials_check' WHERE id=?",(work_id,))
            return 'materials_check'
        states = [r[0] for r in db.execute("SELECT availability FROM repair_materials WHERE work_id=?", (work_id,))]
        status = ("proposed" if not work["scope_confirmed"] else "materials_check" if not work["materials_confirmed"] or "unknown" in states else
                  "waiting_parts" if any(s not in ("in_stock", "received") for s in states) else "active" if work["status"] == "active" else "ready")
        db.execute("UPDATE work_items SET status=? WHERE id=?", (status, work_id))
        ready = db.execute("SELECT 1 FROM work_items WHERE case_id=? AND managed=1 AND status IN ('ready','active')", (work["case_id"],)).fetchone()
        db.execute("UPDATE repair_cases SET stage=? WHERE id=? AND stage IN ('repair','waiting_parts')", ("repair" if ready or status != "waiting_parts" else "waiting_parts", work["case_id"]))
        return status

    def action(self, case_id, actor, work_id, action, result, verification=""):
        if not result.strip():
            raise HTTPException(422, "Запишите подтверждение или результат работы")
        with self.store.db(write=True) as db:
            row, work = self._row(db, case_id, work_id)
            self._guard(db, row)
            if work["engine_model"] != row["engine_model"]:
                raise HTTPException(409, "Операция подготовлена для прежнего двигателя. Подготовьте её заново по актуальному руководству")
            if work["status"] in ("done", "cancelled"):
                raise HTTPException(409, "Работа уже закрыта")
            if action == "approve":
                if not json.loads(work["steps"]):
                    raise HTTPException(409, "Сначала подготовьте операцию и полный состав материалов")
                db.execute("UPDATE work_items SET scope_confirmed=1,materials_confirmed=1 WHERE id=?", (work_id,))
                self._refresh(db, work_id)
            elif action == "start":
                if self._refresh(db, work_id) != "ready":
                    raise HTTPException(409, "До начала ремонта подтвердите работу, полный состав и наличие всех материалов")
                db.execute("UPDATE work_items SET status='ready' WHERE case_id=? AND managed=1 AND status='active'", (row["id"],))
                db.execute("UPDATE work_items SET status='active' WHERE id=?", (work_id,))
            elif action == "finish":
                if work["status"] != "active" or not verification.strip() or negative_result(result) or negative_result(verification):
                    raise HTTPException(409, "Нужны начатая операция, выполненная работа и положительный результат проверки")
                if self._refresh(db, work_id) != "active":
                    raise HTTPException(409, "Состояние материалов изменилось — проверьте комплектность")
                db.execute("UPDATE work_items SET status='done',result=? WHERE id=?", (result.strip()+"\nПроверка: "+verification.strip(), work_id))
                if work["finding_id"]:
                    db.execute("UPDATE repair_findings SET status='resolved',resolution=?,verification=?,resolved_by=?,resolved_in_case=?,updated_at=? WHERE id=?", (result.strip(), verification.strip(), actor["id"], row["id"], now(), work["finding_id"]))
            else:
                raise HTTPException(422, "Неизвестное действие")
            db.execute("UPDATE work_items SET updated_by=?,updated_at=? WHERE id=?", (actor["id"], now(), work_id))
            available = db.execute("SELECT 1 FROM work_items WHERE case_id=? AND managed=1 AND status IN ('ready','active')",(row["id"],)).fetchone()
            waiting = db.execute("SELECT 1 FROM work_items WHERE case_id=? AND managed=1 AND status='waiting_parts'",(row["id"],)).fetchone()
            db.execute("UPDATE repair_cases SET stage=? WHERE id=?",('waiting_parts' if waiting and not available else 'repair',row["id"]))
            self.store._event(db, row["id"], actor, "repair_action", f"Работа №{work_id}: {action}", {"work_id": work_id, "action": action, "result": result.strip(), "verification": verification.strip()})
        return self.store.case(case_id)

    def stock(self, case_id, actor, material_id, availability):
        if availability not in ("unknown", "in_stock", "missing", "received"):
            raise HTTPException(422, "Неизвестное состояние материала")
        with self.store.db(write=True) as db:
            row = self.store._case(db, case_id, True)
            m = db.execute("SELECT * FROM repair_materials WHERE id=? AND case_id=?", (material_id, row["id"])).fetchone()
            if not m:
                raise HTTPException(404, "Материал не найден")
            if db.execute("SELECT engine_model FROM work_items WHERE id=?",(m["work_id"],)).fetchone()[0] != row["engine_model"]:
                raise HTTPException(409, "Материалы относятся к прежнему двигателю. Сначала переподготовьте операцию")
            if db.execute("SELECT status FROM work_items WHERE id=?",(m["work_id"],)).fetchone()[0] in ("done","cancelled"):
                raise HTTPException(409, "Нельзя менять комплектность завершённой операции")
            order = db.execute("SELECT * FROM parts_requests WHERE material_id=? AND status IN ('requested','available','ordered')", (material_id,)).fetchone()
            if availability == "received":
                if not order or order["status"] != "available":
                    raise HTTPException(409, "Комплектовщик ещё не подтвердил, что деталь можно получить")
                db.execute("UPDATE parts_requests SET status='received',updated_by=?,updated_at=?,result='Получение подтверждено механиком' WHERE id=?", (actor["id"], now(), order["id"]))
            elif order:
                raise HTTPException(409, "Есть активная заявка: дождитесь готовности к выдаче или обоснованно отмените её")
            db.execute("UPDATE repair_materials SET availability=?,updated_by=?,updated_at=? WHERE id=?", (availability, actor["id"], now(), material_id))
            self._refresh(db, m["work_id"])
            self.store._event(db, row["id"], actor, "material_stock", f"{m['name']}: {availability}", {"material_id": material_id, "work_id": m["work_id"], "availability": availability})
        return self.store.case(case_id)

    def request(self, case_id, actor, work_id, submit=False):
        with self.store.db(write=True) as db:
            row, work = self._row(db, case_id, work_id)
            if not work["finding_id"] or not work["scope_confirmed"] or not work["materials_confirmed"]:
                raise HTTPException(409, "Сначала подтвердите необходимую работу и полный состав")
            items = [dict(m) for m in db.execute("SELECT * FROM repair_materials WHERE work_id=? AND availability='missing'", (work_id,))]
            if not items:
                raise HTTPException(409, "Нет недостающих материалов для новой заявки")
            if not submit:
                return {"work_id": work_id, "items": items, "requires_confirmation": True}
            batch = uuid4().hex[:12]
            ids = []
            for m in items:
                old = db.execute("SELECT id FROM parts_requests WHERE material_id=? AND status IN ('requested','available','ordered')", (m["id"],)).fetchone()
                if old:
                    ids.append(old[0]);continue
                rid = db.execute("""INSERT INTO parts_requests(case_id,finding_id,vehicle_id,part_name,quantity,requested_by,created_at,updated_at,updated_by,work_id,material_id,batch_id)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""", (row["id"], work["finding_id"], row["vehicle_id"], m["name"]+(" · "+m["designation"] if m["designation"] else ""), m["quantity"], actor["id"], now(), now(), actor["id"], work_id, m["id"], batch)).lastrowid
                ids.append(rid)
            self._refresh(db, work_id)
            self.store._event(db, row["id"], actor, "supply_submitted", "Механик подтвердил отправку потребности комплектовщику", {"work_id": work_id, "request_ids": ids, "batch_id": batch})
        return {"request_ids": ids, "batch_id": batch, "case": self.store.case(case_id)}

    def pause(self, case_id, actor, summary):
        if not summary.strip():
            raise HTTPException(422, "Запишите, что выполнено и что осталось на следующую работу")
        with self.store.db(write=True) as db:
            row = self.store._case(db, case_id, True)
            db.execute("UPDATE repair_cases SET work_paused=1 WHERE id=?", (row["id"],))
            db.execute("UPDATE work_items SET status='ready' WHERE case_id=? AND managed=1 AND status='active'", (row["id"],))
            db.execute("UPDATE case_work_periods SET ended_at=?,summary=? WHERE case_id=? AND actor_id=? AND ended_at IS NULL", (now(), summary.strip(), row["id"], actor["id"]))
            self.store._event(db, row["id"], actor, "work_paused", "Текущая работа завершена; ремонт остаётся открытым", {"result": summary.strip(), "repair_incomplete": True})
        return self.store.case(case_id)

    def resume(self, db, pk, actor):
        db.execute("UPDATE repair_cases SET work_paused=0 WHERE id=?", (pk,))
        if not db.execute("SELECT 1 FROM case_work_periods WHERE case_id=? AND actor_id=? AND ended_at IS NULL", (pk, actor["id"])).fetchone():
            db.execute("INSERT INTO case_work_periods(case_id,actor_id,auth_session_id,started_at) VALUES(?,?,?,?)", (pk, actor["id"], actor["auth_session_id"], now()))
