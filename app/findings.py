"""Observed defects outlive chat, safety incidents and administrative closure."""
import json
import re
from datetime import datetime, timezone
from fastapi import HTTPException


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def negative_result(text):
    return bool(re.search(r"^\s*ничего\s*[.!;]*\s*$|^\s*ничего[.!;]|ничего\s+не\s+(?:делал|сделал|менял|ремонтировал)|(?:вс[её]\s+)?остал\w*\s+как\s+(?:и\s+)?было|ремонт\w*\s+не\s+(?:произвед\w*|выполн\w*|провод\w*)|не\s+(?:устран\w*|почин\w*|отремонтирова\w*)|без\s+ремонта|неисправность\s+(?:сохранилась|осталась)", text, re.I))


def observed_defect(text, context=""):
    """Conservative fast path; other concrete observations use record_finding."""
    if re.search(r"\bесли\b|\bдопустим\b|\bпредположим\b|\b(?:как|почему)\b|\b(?:есть|видны|бывают|имеются)\s+ли\b|\b(?:проверь\w*|проверить|найди)\b|в\s+(?:руководстве|инструкции)|нет\s+(?:трещин\w*|повреждени\w*|течи)|(?:трещин\w*|повреждени\w*)\s+нет|не\s+поврежден\w*", text, re.I):
        return None
    if not re.search(r"трещин\w*|тресну\w*|треснул\w*|поврежден\w*|поврежд[её]н\w*|прогор\w*|подтека\w*|есть\s+течь|не\s+работает|заеда\w*", text, re.I):
        return None
    # The existing safety controller owns brake damage and unexpected teardown.
    if re.search(r"тормоз\w*|поршен\w*|разобрал\w*\s+(?:двигател\w*|мотор)", text, re.I):
        return None
    inferred = False
    if re.search(r"труб\w*", text, re.I):
        if re.search(r"\begr\b|егр|рециркуляц", text, re.I):
            component = "Трубка рециркуляции (EGR)"
        elif re.search(r"\begr\b|егр|рециркуляц", context, re.I):
            component, inferred = "Трубка рециркуляции (EGR)", True
        else:
            component = "Трубка — назначение уточнить"
    elif re.search(r"фар\w*|ламп\w*", text, re.I):
        component = "Освещение — уточнить прибор"
    elif re.search(r"рем[её]н\w*", text, re.I):
        component = "Приводной ремень — уточнить исполнение"
    else:
        component = "Обнаруженный дефект — уточнить узел"
    return {"component": component, "description": text[:2000], "inferred": inferred}


def create_schema(db):
    columns = {r[1] for r in db.execute("PRAGMA table_info(repair_cases)")}
    for name, declaration in (("completion_outcome", "TEXT"), ("completion_check", "TEXT")):
        if name not in columns:
            db.execute(f"ALTER TABLE repair_cases ADD COLUMN {name} {declaration}")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS repair_findings (
      id INTEGER PRIMARY KEY, case_id INTEGER NOT NULL REFERENCES repair_cases(id),
      vehicle_id TEXT NOT NULL, engine_model TEXT NOT NULL, component TEXT NOT NULL,
      description TEXT NOT NULL, quote TEXT NOT NULL, inferred INTEGER NOT NULL DEFAULT 0,
      reported_by INTEGER NOT NULL REFERENCES masters(id), reported_at TEXT NOT NULL,
      recorded_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open',
      resolution TEXT NOT NULL DEFAULT '', verification TEXT NOT NULL DEFAULT '',
      resolved_by INTEGER, resolved_in_case INTEGER, updated_at TEXT NOT NULL,
      parts_availability TEXT NOT NULL DEFAULT 'unknown', part_name TEXT NOT NULL DEFAULT '');
    CREATE TABLE IF NOT EXISTS finding_sources (
      event_id INTEGER NOT NULL REFERENCES case_events(id), finding_id INTEGER NOT NULL REFERENCES repair_findings(id),
      PRIMARY KEY(event_id,finding_id));
    CREATE TABLE IF NOT EXISTS parts_requests (
      id INTEGER PRIMARY KEY, case_id INTEGER NOT NULL REFERENCES repair_cases(id),
      finding_id INTEGER NOT NULL REFERENCES repair_findings(id), vehicle_id TEXT NOT NULL,
      part_name TEXT NOT NULL, quantity INTEGER NOT NULL, requested_by INTEGER NOT NULL,
      status TEXT NOT NULL DEFAULT 'requested', created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL, result TEXT NOT NULL DEFAULT '', updated_by INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS findings_vehicle ON repair_findings(vehicle_id,id);
    """)
    # Recover explicit historical observations with their original source/author.
    # This does not fabricate a repair, a new employee statement or a new incident.
    rows = db.execute("""SELECT e.id,e.case_id,c.vehicle_id,c.engine_model,e.body,e.actor_id,e.created_at,e.kind,e.payload
       FROM case_events e JOIN repair_cases c ON c.id=e.case_id
       WHERE e.kind IN ('chat_user','observation','diagnostic','inspection') ORDER BY e.id""").fetchall()
    for row in rows:
        if db.execute("SELECT 1 FROM finding_sources WHERE event_id=?", (row[0],)).fetchone():
            continue
        text = "\n".join(json.loads(row[8]).get("items", [])) if row[7] == "inspection" else row[4]
        context = db.execute("SELECT body FROM case_events WHERE case_id=? AND id<? AND kind='agent_reply' ORDER BY id DESC LIMIT 1", (row[1], row[0])).fetchone()
        observation = observed_defect(text, context[0] if context else "")
        if observation:
            capture(db, row[0], row[1], row[2], json.loads(row[8]).get("engine_model", row[3]), row[5], row[6], text, **observation)


def capture(db, event_id, pk, vehicle_id, engine, reporter, date, quote, component, description, inferred=False):
    old = db.execute("SELECT finding_id FROM finding_sources WHERE event_id=?", (event_id,)).fetchone()
    if old:
        return old[0]
    existing = db.execute("SELECT id FROM repair_findings WHERE case_id=? AND component=? AND status='open'", (pk, component)).fetchone()
    if existing:
        finding_id = existing[0]
    else:
        finding_id = db.execute("""INSERT INTO repair_findings(case_id,vehicle_id,engine_model,component,description,quote,inferred,reported_by,reported_at,recorded_at,updated_at)
          VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (pk, vehicle_id, engine, component[:300], description[:2000], quote[:6000], int(inferred), reporter, date, now(), now())).lastrowid
    db.execute("INSERT OR IGNORE INTO finding_sources VALUES(?,?)", (event_id, finding_id))
    return finding_id


class Findings:
    def __init__(self, store):
        self.store = store

    def snapshot(self, case_id, db):
        row = self.store._case(db, case_id)
        findings = [dict(r) for r in db.execute("""SELECT f.*,m.full_name AS author FROM repair_findings f
            JOIN masters m ON m.id=f.reported_by WHERE f.case_id=? OR (f.vehicle_id=? AND f.status='open') ORDER BY f.id""", (row["id"], row["vehicle_id"]))]
        for f in findings:
            f["origin_case"] = self.store.case_number(f["case_id"])
            f["sources"] = [r[0] for r in db.execute("SELECT event_id FROM finding_sources WHERE finding_id=? ORDER BY event_id", (f["id"],))]
            f["requests"] = [dict(r) for r in db.execute("SELECT * FROM parts_requests WHERE finding_id=? ORDER BY id", (f["id"],))]
            previous = [dict(r) for r in db.execute("SELECT w.title,w.result,w.updated_at,m.full_name AS author FROM work_items w JOIN masters m ON m.id=w.updated_by WHERE w.case_id=? AND w.status='done' ORDER BY w.id DESC", (f["case_id"],))]
            f["previous_work"] = next((w for w in previous if f["quote"].strip() in w["title"]), None)
        return findings

    def capture_event(self, db, event_id):
        row = db.execute("""SELECT e.*,c.vehicle_id,c.engine_model FROM case_events e JOIN repair_cases c ON c.id=e.case_id WHERE e.id=?""", (event_id,)).fetchone()
        if row["kind"] not in ("chat_user", "observation", "diagnostic", "inspection"):
            return None
        text = "\n".join(json.loads(row["payload"]).get("items", [])) if row["kind"] == "inspection" else row["body"]
        context = db.execute("SELECT body FROM case_events WHERE case_id=? AND id<? AND kind='agent_reply' ORDER BY id DESC LIMIT 1", (row["case_id"], event_id)).fetchone()
        observation = observed_defect(text, context[0] if context else "")
        if not observation:
            return None
        return capture(db, event_id, row["case_id"], row["vehicle_id"], row["engine_model"], row["actor_id"], row["created_at"], text, **observation)

    def record(self, case_id, actor, quote, component, description):
        with self.store.db(write=True) as db:
            row = self.store._case(db, case_id, True)
            source = db.execute("SELECT id,body,created_at FROM case_events WHERE case_id=? AND kind='chat_user' AND actor_id=? ORDER BY id DESC LIMIT 1", (row["id"], actor["id"])).fetchone()
            if not source or not quote.strip() or quote not in source["body"]:
                raise HTTPException(422, "Нужна точная цитата текущего сообщения механика")
            finding_id = capture(db, source["id"], row["id"], row["vehicle_id"], row["engine_model"], actor["id"], source["created_at"], quote, component, description)
            self.store._event(db, row["id"], actor, "finding_recorded", f"Сохранено наблюдение по узлу: {component}", {"finding_id": finding_id, "source_event": source["id"]})
        return finding_id

    def _finding(self, db, case_id, finding_id):
        row = self.store._case(db, case_id, True)
        finding = db.execute("SELECT * FROM repair_findings WHERE id=? AND vehicle_id=?", (finding_id, row["vehicle_id"])).fetchone()
        if not finding:
            raise HTTPException(404, "Дефект не найден у этой машины")
        if finding["status"] != "open":
            raise HTTPException(409, "Дефект уже рассмотрен")
        return row, finding

    def disposition(self, case_id, actor, finding_id, action, result, verification=""):
        if action not in ("resolved", "refuted") or not result.strip():
            raise HTTPException(422, "Укажите решение и выполненную работу или обоснование")
        if action == "resolved" and (not verification.strip() or negative_result(result) or negative_result(verification)):
            raise HTTPException(409, "Нельзя отметить дефект устранённым без выполненной работы и результата проверки")
        if action == "refuted":
            self.store.control.supervisor(actor)
        with self.store.db(write=True) as db:
            row, f = self._finding(db, case_id, finding_id)
            if action == "resolved" and self.store.control.snapshot(case_id, db)["hold"]:
                raise HTTPException(409, "Сначала старший смены должен разобрать инцидент")
            if db.execute("SELECT 1 FROM parts_requests WHERE finding_id=? AND status IN ('requested','available','ordered')", (finding_id,)).fetchone():
                raise HTTPException(409, "Сначала отметьте получение запчасти либо отмените потребность с обоснованием")
            db.execute("UPDATE repair_findings SET status=?,resolution=?,verification=?,resolved_by=?,resolved_in_case=?,updated_at=? WHERE id=?", (action, result.strip(), verification.strip(), actor["id"], row["id"], now(), finding_id))
            if action == "refuted":
                db.execute("UPDATE work_items SET status='cancelled',result=?,updated_by=?,updated_at=? WHERE finding_id=? AND status NOT IN ('done','cancelled')", (result.strip(),actor["id"],now(),finding_id))
            else:
                db.execute("UPDATE work_items SET status='done',result=?,updated_by=?,updated_at=? WHERE finding_id=? AND task_type='diagnostic' AND status NOT IN ('done','cancelled')", (result.strip(),actor["id"],now(),finding_id))
            self.store._event(db, row["id"], actor, "finding_reviewed", "Дефект устранён" if action == "resolved" else "Наблюдение опровергнуто старшим", {"finding_id": finding_id, "result": result.strip(), "verification": verification.strip(), "status": action})
        return self.store.case(case_id)

    def availability(self, case_id, actor, finding_id, availability, part_name, quantity=1, submit=False):
        if availability not in ("in_stock", "missing", "unknown", "not_required") or not 1 <= quantity <= 100:
            raise HTTPException(422, "Укажите наличие и количество")
        if availability in ("in_stock", "missing") and not part_name.strip():
            raise HTTPException(422, "Укажите наименование нужной запчасти; артикул подбирает комплектовщик")
        with self.store.db(write=True) as db:
            row, f = self._finding(db, case_id, finding_id)
            db.execute("UPDATE repair_findings SET parts_availability=?,part_name=?,updated_at=? WHERE id=?", (availability, part_name.strip(), now(), finding_id))
            request_id = None
            if availability == "missing" and submit:
                old = db.execute("SELECT id,part_name,quantity FROM parts_requests WHERE finding_id=? AND material_id IS NULL AND status IN ('requested','available','ordered')", (finding_id,)).fetchone()
                if old and (old[1] != part_name.strip() or old[2] != quantity):
                    raise HTTPException(409, "Уже есть заявка с другим составом. Сначала комплектовщик должен отменить прежнюю потребность с обоснованием")
                request_id = old[0] if old else db.execute("""INSERT INTO parts_requests(case_id,finding_id,vehicle_id,part_name,quantity,requested_by,created_at,updated_at,updated_by)
                   VALUES(?,?,?,?,?,?,?,?,?)""", (row["id"], finding_id, row["vehicle_id"], part_name.strip()[:500], quantity, actor["id"], now(), now(), actor["id"])).lastrowid
                db.execute("UPDATE repair_cases SET stage='waiting_parts' WHERE id=?", (row["id"],))
            self.store._event(db, row["id"], actor, "parts_availability", "Уточнено наличие запчасти" + (f"; заявка комплектовщику ЗЧ-{request_id:06d}" if request_id else ""), {"finding_id": finding_id, "availability": availability, "part_name": part_name.strip(), "quantity": quantity, "request_id": request_id, "no_purchase": True, "draft_only": not submit})
        return self.store.case(case_id)

    def requests(self, actor):
        with self.store.db() as db:
            rows = [dict(r) for r in db.execute("""SELECT p.*,m.full_name AS author,COALESCE(NULLIF(w.engine_model,''),c.engine_model) AS engine_model FROM parts_requests p
              JOIN masters m ON m.id=p.requested_by JOIN repair_cases c ON c.id=p.case_id LEFT JOIN work_items w ON w.id=p.work_id ORDER BY p.id DESC LIMIT 200""")]
            for r in rows:
                r["case_number"] = self.store.case_number(r["case_id"])
                r["request_number"] = f"ЗЧ-{r['id']:06d}"
        return rows

    def chat_reply(self, case_id, actor, message):
        with self.store.db() as db:
            pk = self.store.case_pk(case_id)
            current = db.execute("SELECT id FROM case_events WHERE case_id=? AND kind='chat_user' ORDER BY id DESC LIMIT 1", (pk,)).fetchone()
            found = db.execute("SELECT f.* FROM repair_findings f JOIN finding_sources s ON s.finding_id=f.id WHERE s.event_id=? AND f.status='open'", (current[0],)).fetchone() if current else None
            previous = db.execute("SELECT payload FROM case_events WHERE case_id=? AND kind='agent_reply' ORDER BY id DESC LIMIT 1", (pk,)).fetchone()
            pending = json.loads(previous[0]).get("response", {}).get("pending_finding_id") if previous else None
            waiting = db.execute("SELECT * FROM repair_findings WHERE id=? AND vehicle_id=(SELECT vehicle_id FROM repair_cases WHERE id=?) AND status='open'", (pending, pk)).fetchone() if pending else None
        if found:
            if re.search(r"\b(?:заменил\w*|починил\w*|устранил\w*|отремонтировал\w*)", message, re.I) and not negative_result(message):
                return {"answer": f"Сообщение о выполненной работе сохранено у дефекта №{found['id']}. Запишите выполненную работу и результат контрольной проверки в карточке «Дефекты, план и инциденты». До подтверждения результата дефект остаётся открытым; повторно уточнять наличие уже установленной детали не требуется."}
            if "уточнить" in found["component"].casefold():
                return {"answer": f"Записал дефект №{found['id']}: {found['description']}. Точный узел пока не определён. Уточните его по руководству и укажите нужную деталь в карточке «Дефекты, план и инциденты». Без наименования детали заявку комплектовщику формировать рано. Дефект остаётся открытым до устранения и проверки."}
            return {"answer": f"Записал дефект №{found['id']}: {found['description']}. Он останется открытым до устранения и контрольной проверки, независимо от снятия паузы по другим инцидентам. "
                    + ("Назначение трубки взято из контекста — подтвердите нужный узел в карточке. " if found['inferred'] else "")
                    + f"Есть ли в наличии деталь для узла «{found['component']}»? Ответьте «есть», «нет» или «не проверено». При отсутствии сформирую внутреннюю заявку комплектовщику; подбор артикула и закупку выполняет человек.", "pending_finding_id": found["id"]}
        if waiting:
            with self.store.db() as db:
                planned = db.execute("SELECT id FROM work_items WHERE case_id=? AND finding_id=? AND managed=1 AND status NOT IN ('done','cancelled')", (self.store.case_pk(case_id),waiting["id"])).fetchone()
            if planned:
                return {"answer": f"Для дефекта уже есть пункт ремонта №{planned[0]}. Проверьте его полный состав запчастей и расходников в плане. Отсутствующие позиции попадут в черновик потребности; отправка — после вашего подтверждения. Другие готовые операции можно выполнять отдельно."}
            clean = message.strip().casefold().strip(".! ")
            availability = ("missing" if re.fullmatch(r"нет|нет\s+в\s+наличии|нет\s+на\s+складе|(?:детали|трубки|запчасти)\s+нет(?:\s+на\s+складе)?", clean) else
                            "in_stock" if re.fullmatch(r"да|есть|есть\s+в\s+наличии|есть\s+на\s+складе", clean) else
                            "unknown" if re.fullmatch(r"не\s+знаю|не\s+проверено|не\s+проверял", clean) else None)
            if availability:
                case = self.availability(case_id, actor, waiting["id"], availability, waiting["component"])
                f = next(f for f in case["control"]["findings"] if f["id"] == waiting["id"])
                if availability == "missing":
                    return {"answer": f"Отсутствие детали записано: {f['part_name']}. Подготовлен черновик потребности. Проверьте состав и подтвердите отправку комплектовщику кнопкой под ответом. Для полной операции в плане проверьте также расходники и остальные материалы; остальные доступные работы можно продолжить.", "parts_draft": {"finding_id": f["id"], "part_name": f["part_name"], "quantity": 1}}
                else:
                    answer = "Наличие записано: " + ("деталь есть." if availability == "in_stock" else "наличие пока не проверено.") + " Дефект остаётся открытым. Порядок работ уточните по руководству; выполнение и контрольный результат запишите в карточке дефекта."
                return {"answer": answer, **({"pending_finding_id": waiting["id"]} if availability == "unknown" else {})}
        return None

    def pending_from_answer(self, case_id, answer):
        if not (re.search(r"есть\s+ли|имеется\s+ли|(?:уточните|проверьте|сообщите).{0,35}наличи", answer, re.I) or ("?" in answer and re.search(r"наличи\w*|на\s+складе", answer, re.I))):
            return None
        with self.store.db() as db:
            findings = [f for f in self.snapshot(case_id, db) if f["status"] == "open" and f["parts_availability"] == "unknown" and "уточнить" not in f["component"].casefold()]
        matched = [f for f in findings if (re.search(r"\begr\b|егр|рециркуляц", f["component"], re.I) and re.search(r"\begr\b|егр|рециркуляц", answer, re.I)) or f["component"].casefold() in answer.casefold()]
        return matched[0]["id"] if len(matched) == 1 else findings[0]["id"] if len(findings) == 1 else None

    def request_result(self, actor, request_id, status, result, eta=""):
        with self.store.db() as db:
            if self.store._master(db, actor["id"])["role"] not in ("supervisor", "parts"):
                raise HTTPException(403, "Ответ по заявке записывает комплектовщик или старший смены")
        if status not in ("available", "ordered", "received", "cancelled") or not result.strip():
            raise HTTPException(422, "Укажите результат получения или причину отмены")
        if status == "ordered" and not eta.strip():
            raise HTTPException(422, "Укажите ожидаемый срок поставки")
        with self.store.db(write=True) as db:
            r = db.execute("SELECT * FROM parts_requests WHERE id=?", (request_id,)).fetchone()
            if not r:
                raise HTTPException(404, "Заявка не найдена")
            if r["status"] not in ("requested", "available", "ordered"):
                raise HTTPException(409, "Заявка уже рассмотрена")
            if r["material_id"] and status == "received" and self.store._master(db,actor["id"])["role"] == "parts":
                raise HTTPException(403, "Комплектовщик отмечает готовность к выдаче; получение отмечает механик")
            if r["work_id"] and status != "cancelled":
                engines = db.execute("SELECT w.engine_model,c.engine_model FROM work_items w JOIN repair_cases c ON c.id=w.case_id WHERE w.id=?",(r["work_id"],)).fetchone()
                if engines[0] != engines[1]:
                    raise HTTPException(409, "Комплектация изменилась; отмените прежнюю потребность и подготовьте актуальный состав")
            db.execute("UPDATE parts_requests SET status=?,result=?,eta=?,updated_by=?,updated_at=? WHERE id=?", (status, result.strip(), eta.strip(), actor["id"], now(), request_id))
            if status == "received":
                db.execute("UPDATE repair_findings SET parts_availability='in_stock' WHERE id=?", (r["finding_id"],))
            if r["material_id"]:
                db.execute("UPDATE repair_materials SET availability=?,updated_by=?,updated_at=? WHERE id=?", ("missing" if status == "cancelled" else status, actor["id"], now(), r["material_id"]))
                self.store.flow._refresh(db, r["work_id"])
            label = {"available": "Деталь есть на складе — можно получить", "ordered": "Деталь заказана; ожидается " + eta.strip(), "received": "Получение детали подтверждено", "cancelled": "Потребность отменена"}[status]
            self.store._event(db, r["case_id"], actor, "parts_request_result", f"{r['part_name']}: {label}", {"request_id": request_id, "work_id": r["work_id"], "result": result.strip(), "eta": eta.strip(), "status": status, "defect_not_resolved": True})
        return {"status": status}
