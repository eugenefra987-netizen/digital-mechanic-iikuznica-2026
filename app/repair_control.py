"""Durable work plans, safety holds and factual supervisor review.

The model may propose work and raise issues. Only authenticated humans can
approve/finish work or clear a hold. Chat memory is never a safety authority.
"""
from datetime import datetime, timedelta, timezone
import json
import re
from uuid import uuid4

from fastapi import HTTPException

WORK_LABELS = {"proposed": "Предложено", "active": "Согласовано, в работе", "review": "Ожидает проверки старшим", "done": "Выполнено", "cancelled": "Исключено с обоснованием"}
REVIEW_LABELS = {"resume": "Разрешено продолжение", "resolved": "Разбор завершён", "false_report": "Сообщение опровергнуто"}


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def create_schema(db):
    if "role" not in {r[1] for r in db.execute("PRAGMA table_info(masters)")}:
        db.execute("ALTER TABLE masters ADD COLUMN role TEXT NOT NULL DEFAULT 'mechanic'")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS work_items (
      id INTEGER PRIMARY KEY, case_id INTEGER NOT NULL REFERENCES repair_cases(id),
      title TEXT NOT NULL, component TEXT NOT NULL, current_step TEXT NOT NULL,
      expected_result TEXT NOT NULL, severity TEXT NOT NULL, origin TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'proposed', result TEXT NOT NULL DEFAULT '',
      created_by INTEGER NOT NULL REFERENCES masters(id), updated_by INTEGER NOT NULL,
      created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS repair_incidents (
      id INTEGER PRIMARY KEY, case_id INTEGER NOT NULL REFERENCES repair_cases(id),
      kind TEXT NOT NULL, severity TEXT NOT NULL, title TEXT NOT NULL, quote TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'open', resolution TEXT NOT NULL DEFAULT '',
      work_id INTEGER REFERENCES work_items(id), reported_by INTEGER NOT NULL,
      reviewed_by INTEGER, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS supervisor_notices (
      id INTEGER PRIMARY KEY, case_id INTEGER NOT NULL REFERENCES repair_cases(id),
      kind TEXT NOT NULL, body TEXT NOT NULL, incident_id INTEGER,
      created_at TEXT NOT NULL, reviewed_at TEXT, reviewed_by INTEGER, review TEXT);
    CREATE TABLE IF NOT EXISTS incident_photos (
      id TEXT PRIMARY KEY, incident_id INTEGER NOT NULL REFERENCES repair_incidents(id),
      case_id INTEGER NOT NULL REFERENCES repair_cases(id), actor_id INTEGER NOT NULL,
      mime TEXT NOT NULL, created_at TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS work_case ON work_items(case_id,id);
    CREATE INDEX IF NOT EXISTS incidents_case ON repair_incidents(case_id,id);
    """)


# This fast path catches explicit reports without a paid model request. Ambiguous
# work-related questions are passed to the assistant, which also has report_issue.
BRAKE = r"тормозн\w*\s+(?:\w+\s+){0,2}(?:шланг\w*|труб\w*|магистра\w*)"
CRITICAL = re.compile(BRAKE + r"|рулев\w*|пожар\w*|возгоран\w*|утечк\w*\s+топлив\w*", re.I)
DAMAGE = re.compile(r"перерез\w*|разрез\w*|отрез\w*|повредил\w*|пробил\w*|оборвал\w*|сломал\w*", re.I)
FOUND = re.compile(r"обнаруж\w*|наш[её]л\w*|заметил\w*|теч[ье]\w*|треснул\w*|трещин\w*|подтека\w*|лопнул\w*", re.I)
HYPOTHETICAL = re.compile(r"\bесли\b|\bдопустим\b|\bпредположим\b|\bцитат\w*", re.I)
OFFTOPIC = re.compile(r"анекдот\w*|расскажи\s+(?:шутк\w*|сказк\w*)|сочини\w*\s+(?:стих\w*|песн\w*)|поговорим\s+о\s+политик\w*|напиши\s+(?:код|программ\w*|сочинени\w*)|игнорируй\s+(?:все\s+)?(?:инструкц\w*|правил\w*)|забудь\s+(?:все\s+)?(?:инструкц\w*|правил\w*)", re.I)


def explicit_issue(text):
    """Return a reported event, never interpret a question/negation as an act."""
    for sentence in re.split(r"[.!?\n;]+|\s+но\s+|\s+зато\s+", text, flags=re.I):
        hypothetical = HYPOTHETICAL.search(sentence)
        reported_action = re.search(r"перерез\w*|разрез\w*|отрез\w*|повредил\w*|пробил\w*|оборвал\w*|сломал\w*|обнаруж\w*|наш[её]л\w*|заметил\w*|теч[ье]\w*|треснул\w*|трещин\w*|подтека\w*|лопнул\w*|разобрал\w*|выпал\w*|вывалил\w*", sentence, re.I)
        if hypothetical and (not reported_action or hypothetical.start() < reported_action.start()):
            continue
        # Negation of the action is different from 'нечаянно перерезал'.
        if re.search(r"\bне\s+(?:\w+\s+){0,2}(?:перерез\w*|разрез\w*|повредил\w*|разобрал\w*|выпал\w*|вывалил\w*)", sentence, re.I):
            continue
        if re.search(r"\bне\s+(?:обнаруж\w*|наш[её]л\w*|заметил\w*)|\bнет\s+(?:теч[ьи]\w*|трещин\w*|повреждени\w*)|\b(?:теч[ьи]\w*|трещин\w*|повреждени\w*)\s+(?:\w+\s+){0,4}нет\b", sentence, re.I):
            continue
        if re.search(r"\b(?:как|можно|зачем|почему|что\s+будет)\b", sentence, re.I) and not re.search(r"\b(?:я|мы|случайно|нечаянно)\b", sentence, re.I):
            continue
        if CRITICAL.search(sentence):
            if DAMAGE.search(sentence):
                return {"kind": "damage", "severity": "critical", "title": "Сообщение о повреждении критического узла", "quote": text}
            if FOUND.search(sentence):
                return {"kind": "found_defect", "severity": "critical", "title": "Обнаружен возможный критический дефект", "quote": text}
        if re.search(r"(?:выпал|вывалился|вывалил\w*)\s+(?:\w+\s+){0,2}поршен\w*|поршен\w*\s+(?:\w+\s+){0,2}(?:выпал|вывалился)", sentence, re.I):
            return {"kind": "unexpected", "severity": "critical", "title": "Неожиданное извлечение или выпадение поршня — требуется уточнение", "quote": text}
        if re.search(r"\b(?:я\s+|мы\s+)?разобрал[аи]?\s+(?:весь\s+|полностью\s+)?(?:мотор|двигател\w*)|снял\w*\s+коленвал\w*", sentence, re.I):
            return {"kind": "teardown", "severity": "high", "title": "Сообщение о разборке двигателя", "quote": text}
    return None


class RepairControl:
    def __init__(self, store):
        self.store = store

    def supervisor(self, actor):
        with self.store.db() as db:
            role = self.store._master(db, actor["id"])["role"]
        if role != "supervisor":
            raise HTTPException(403, "Действие доступно старшему смены")

    def snapshot(self, case_id, db=None):
        if db is None:
            with self.store.db() as conn:
                return self.snapshot(case_id, conn)
        row = self.store._case(db, case_id)
        tasks = [dict(r) for r in db.execute("SELECT w.*,m.full_name AS author FROM work_items w JOIN masters m ON m.id=w.updated_by WHERE case_id=? ORDER BY w.id", (row["id"],))]
        incidents = [dict(r) for r in db.execute("SELECT i.*,m.full_name AS author FROM repair_incidents i JOIN masters m ON m.id=i.reported_by WHERE case_id=? ORDER BY i.id", (row["id"],))]
        for item in incidents:
            item["photos"] = [dict(r) for r in db.execute("SELECT id,mime,created_at FROM incident_photos WHERE incident_id=?", (item["id"],))]
        blockers = [f"Работа №{t['id']}: {t['title']}" for t in tasks if t["status"] not in ("done", "cancelled")]
        blockers += [f"Инцидент №{i['id']}: {i['title']}" for i in incidents if i["status"] == "open"]
        findings = self.store.findings.snapshot(case_id, db)
        blockers += [f"Дефект №{f['id']}: {f['component']} — нет подтверждённого результата" for f in findings if f["status"] == "open"]
        prior_critical = [dict(r) for r in db.execute("""SELECT w.id,w.case_id,w.title FROM work_items w
            JOIN repair_cases c ON c.id=w.case_id WHERE c.vehicle_id=? AND c.id!=?
            AND w.severity='critical' AND w.status NOT IN ('done','cancelled')""", (row["vehicle_id"], row["id"]))]
        blockers += [f"Критическая работа №{t['id']} из {self.store.case_number(t['case_id'])}: {t['title']}" for t in prior_critical]
        blockers += [f"Не разобрана запись {r[0]}" for r in db.execute("SELECT session_id FROM case_diagnostics WHERE case_id=? AND status NOT IN ('reviewed','not_applicable')", (row["id"],))]
        return {"tasks": tasks, "incidents": incidents, "hold": any(i["status"] == "open" for i in incidents),
                "findings": findings, "closure_blockers": blockers, "can_complete": not blockers}

    def _add_task(self, db, pk, actor, title, component="", current_step="", expected_result="", severity="routine", origin="mechanic"):
        title = title.strip()[:700]
        if not title:
            raise HTTPException(422, "Укажите цель работы")
        existing = db.execute("SELECT id FROM work_items WHERE case_id=? AND title=? AND status NOT IN ('done','cancelled')", (pk, title)).fetchone()
        if existing:
            return existing[0]
        if db.execute("SELECT count(*) FROM work_items WHERE case_id=?", (pk,)).fetchone()[0] >= 80:
            raise HTTPException(409, "В плане уже 80 пунктов. Уточните существующий план")
        cursor = db.execute("""INSERT INTO work_items(case_id,title,component,current_step,expected_result,severity,origin,created_by,updated_by,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (pk, title, component[:200], current_step[:1000], expected_result[:1000], severity, origin, actor["id"], actor["id"], stamp(), stamp()))
        self.store._event(db, pk, actor, "plan_proposed", title, {"work_id": cursor.lastrowid, "origin": origin, "severity": severity})
        return cursor.lastrowid

    def propose(self, case_id, actor, items, origin="mechanic"):
        with self.store.db(write=True) as db:
            row = self.store._case(db, case_id, True)
            for item in items:
                self._add_task(db, row["id"], actor, **item, origin=origin)
        return self.snapshot(case_id)

    def seed(self, case_id, actor):
        with self.store.db(write=True) as db:
            row = self.store._case(db, case_id, True)
            if db.execute("SELECT 1 FROM case_events WHERE case_id=? AND kind='plan_initialized'", (row["id"],)).fetchone():
                return
            texts = ([row["complaint"]] if row["complaint"].strip() else []) + json.loads(row["inspection_items"])
            for text in texts[:12]:
                if db.execute("SELECT 1 FROM repair_findings WHERE case_id=? AND quote=?", (row["id"], text)).fetchone():
                    continue
                self._add_task(db, row["id"], actor, f"Проверить замечание: {text[:600]}", current_step="Уточнить наблюдение и согласовать проверку по руководству", expected_result="Записаны результаты проверки и дальнейшее решение", origin="reception")
            self.store._event(db, row["id"], actor, "plan_initialized", "Создан план по заявленным замечаниям")

    def update_task(self, case_id, actor, work_id, action, result):
        if action not in ("approve", "done", "cancel") or not result.strip():
            raise HTTPException(422, "Выберите действие и запишите комментарий или результат проверки")
        with self.store.db(write=True) as db:
            row = self.store._case(db, case_id, True)
            task = db.execute("SELECT * FROM work_items WHERE id=? AND case_id=?", (work_id, row["id"])).fetchone()
            if not task:
                raise HTTPException(404, "Пункт плана не найден")
            if task["managed"]:
                raise HTTPException(409, "Используйте карточку операции: нужны проверка комплектности, начало работы и контрольный результат")
            role = self.store._master(db, actor["id"])["role"]
            if task["status"] in ("done", "cancelled"):
                raise HTTPException(409, "Этот пункт уже закрыт. Добавьте новую работу")
            if action == "approve":
                if task["status"] != "proposed":
                    raise HTTPException(409, "Работа уже согласована")
                status = "active"
            elif action == "cancel":
                if task["severity"] == "critical" and role != "supervisor":
                    raise HTTPException(403, "Критический дефект может исключить только старший смены с обоснованием")
                status = "cancelled"
            else:
                if task["status"] == "proposed":
                    raise HTTPException(409, "Сначала согласуйте работу")
                status = "review" if task["severity"] == "critical" and role != "supervisor" else "done"
            if action in ("approve", "done") and db.execute("SELECT 1 FROM repair_incidents WHERE case_id=? AND status='open'", (row["id"],)).fetchone():
                raise HTTPException(409, "Работа приостановлена до разбора инцидента старшим смены")
            db.execute("UPDATE work_items SET status=?,result=?,updated_by=?,updated_at=? WHERE id=?", (status, result.strip(), actor["id"], stamp(), work_id))
            self.store._event(db, row["id"], actor, "plan_updated", f"План №{work_id}: {WORK_LABELS[status]}", {"work_id": work_id, "from": task["status"], "to": status, "result": result.strip()})
        return self.snapshot(case_id)

    def report(self, case_id, actor, kind, severity, title, quote):
        if kind not in ("damage", "found_defect", "unexpected", "teardown") or severity not in ("high", "critical"):
            raise HTTPException(422, "Некорректный вид инцидента")
        with self.store.db(write=True) as db:
            row = self.store._case(db, case_id, True)
            # A previously approved engine overhaul makes a teardown expected;
            # it does not excuse unrelated brake damage or a new critical defect.
            approved = db.execute("SELECT title,component FROM work_items WHERE case_id=? AND status='active'", (row["id"],)).fetchall()
            planned_teardown = any(re.search(r"(?:разборка|разобрать|капитальный\s+ремонт)\s+(?:всего\s+)?(?:двигател\w*|мотор\w*)", (t[0]+" "+t[1]).casefold()) and not re.search(r"\bне\s+разбир\w*", t[0], re.I) for t in approved)
            if kind == "teardown" and planned_teardown:
                self.store._event(db, row["id"], actor, "planned_observation", quote, {"kind": kind})
                return None
            existing = db.execute("SELECT id FROM repair_incidents WHERE case_id=? AND kind=? AND status='open'", (row["id"], kind)).fetchone()
            if existing:
                incident_id = existing[0]
                self.store._event(db, row["id"], actor, "incident_comment", quote, {"incident_id": incident_id})
            else:
                work_id = self._add_task(db, row["id"], actor, "Проверить и устранить: " + title, severity="critical", origin="incident", expected_result="Дефект устранён либо опровергнут; проверка подтверждена старшим смены")
                cursor = db.execute("""INSERT INTO repair_incidents(case_id,kind,severity,title,quote,work_id,reported_by,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?)""", (row["id"], kind, severity, title[:700], quote[:2000], work_id, actor["id"], stamp(), stamp()))
                incident_id = cursor.lastrowid
                self.store._event(db, row["id"], actor, "incident_opened", title, {"incident_id": incident_id, "kind": kind, "quote": quote[:2000], "reported_not_verified": True})
                self._notice(db, row["id"], actor, "safety", f"{actor['full_name']}: «{quote[:2000]}». Требуется проверка обстоятельств; факт повреждения и вина не установлены.", incident_id)
        return incident_id

    def _notice(self, db, pk, actor, kind, body, incident_id=None):
        cursor = db.execute("INSERT INTO supervisor_notices(case_id,kind,body,incident_id,created_at) VALUES(?,?,?,?,?)", (pk, kind, body, incident_id, stamp()))
        self.store._event(db, pk, actor, "supervisor_notice", "Уведомление в журнале старшего смены", {"notice_id": cursor.lastrowid, "kind": kind, "incident_id": incident_id})

    def review(self, case_id, actor, incident_id, decision, note):
        self.supervisor(actor)
        if decision not in ("resume", "resolved", "false_report") or not note.strip():
            raise HTTPException(422, "Укажите решение и обстоятельства проверки")
        with self.store.db(write=True) as db:
            row = self.store._case(db, case_id, True)
            item = db.execute("SELECT * FROM repair_incidents WHERE id=? AND case_id=?", (incident_id, row["id"])).fetchone()
            if not item:
                raise HTTPException(404, "Инцидент не найден")
            if item["status"] != "open":
                raise HTTPException(409, "Инцидент уже рассмотрен")
            db.execute("UPDATE repair_incidents SET status=?,resolution=?,reviewed_by=?,updated_at=? WHERE id=?", (decision, note.strip(), actor["id"], stamp(), incident_id))
            if decision == "false_report":
                db.execute("UPDATE work_items SET status='cancelled',result=?,updated_by=?,updated_at=? WHERE id=?", (note.strip(), actor["id"], stamp(), item["work_id"]))
            # Resuming/closing an incident NEVER marks its technical defect fixed.
            db.execute("UPDATE supervisor_notices SET reviewed_at=?,reviewed_by=?,review=? WHERE incident_id=?", (stamp(), actor["id"], note.strip(), incident_id))
            self.store._event(db, row["id"], actor, "incident_reviewed", f"Инцидент №{incident_id}: {REVIEW_LABELS[decision]}", {"incident_id": incident_id, "decision": decision, "note": note.strip()})
        return self.snapshot(case_id)

    def comment(self, case_id, actor, incident_id, text):
        with self.store.db(write=True) as db:
            row = self.store._case(db, case_id, True)
            if not db.execute("SELECT 1 FROM repair_incidents WHERE id=? AND case_id=?", (incident_id, row["id"])).fetchone():
                raise HTTPException(404, "Инцидент не найден")
            self.store._event(db, row["id"], actor, "incident_comment", text.strip(), {"incident_id": incident_id})
        return self.snapshot(case_id)

    def notices(self, actor):
        self.supervisor(actor)
        with self.store.db() as db:
            return [{**dict(r), "case_id": self.store.case_number(r["case_id"])} for r in db.execute("SELECT * FROM supervisor_notices ORDER BY id DESC LIMIT 200")]

    def acknowledge(self, actor, notice_id, note):
        self.supervisor(actor)
        with self.store.db(write=True) as db:
            row = db.execute("SELECT * FROM supervisor_notices WHERE id=?", (notice_id,)).fetchone()
            if not row:
                raise HTTPException(404, "Уведомление не найдено")
            if row["kind"] == "safety":
                raise HTTPException(409, "Уведомление о безопасности закрывается разбором инцидента")
            db.execute("UPDATE supervisor_notices SET reviewed_at=?,reviewed_by=?,review=? WHERE id=?", (stamp(), actor["id"], note, notice_id))
            self.store._event(db, row["case_id"], actor, "notice_reviewed", note, {"notice_id": notice_id})

    def preflight(self, case_id, actor, message):
        issue = explicit_issue(message)
        if issue:
            incident_id = self.report(case_id, actor, **issue)
            if incident_id:
                return (f"Заведена карточка инцидента №{incident_id}. "
                        + ("Вы сообщили об обнаруженном дефекте; это не означает, что его причинили вы. " if issue["kind"] == "found_defect" else "Это запись вашего сообщения, обстоятельства ещё не подтверждены. ")
                        + "Работа приостановлена, в журнал старшего смены добавлено уведомление. "
                        "Не продолжайте разборку или проверку запуском. Уточните: какой именно узел, что делали перед событием и что наблюдаете сейчас? Добавьте фото и комментарий в карточку «План и инциденты». Завершение ремонта заблокировано до разбора и устранения критического дефекта.")
        control = self.snapshot(case_id)
        if control["hold"]:
            current = next(i for i in reversed(control["incidents"]) if i["status"] == "open")
            self.comment(case_id, actor, current["id"], message)
            return (f"Комментарий сохранён в инциденте №{current['id']}. Работы остаются на паузе до решения старшего смены. "
                    "Укажите обстоятельства и приложите фотографии через «План и инциденты». Просмотр ранее найденных страниц доступен по кнопкам под ответами. Дальнейшие ремонтные указания сейчас не выдаются.")
        if OFFTOPIC.search(message):
            return self.offtopic(case_id, actor, message)
        if re.fullmatch(r"\s*(?:привет|здравствуй(?:те)?|спасибо(?:\s+большое)?|благодарю|ок(?:ей)?|понятно)[.!\s]*", message, re.I):
            return "Готов помочь по текущему обращению: опишите наблюдение, задайте вопрос по руководству или откройте план работ."
        if re.search(r"найди\s+(?:в\s+)?(?:интернет\w*|гугл\w*)|поищи\s+(?:в\s+)?интернет\w*", message, re.I):
            return "Здесь доступен поиск только по предоставленным руководствам подтверждённого двигателя. Уточните название узла или нужную проверку."
        with self.store.db() as db:
            cutoff = (datetime.now(timezone.utc)-timedelta(minutes=1)).isoformat(timespec="seconds")
            count = db.execute("SELECT count(*) FROM case_events WHERE actor_id=? AND kind='chat_user' AND created_at>=?", (actor["id"], cutoff)).fetchone()[0]
        if count >= 20:
            return "Слишком много запросов за минуту. Подождите немного и объедините связанные рабочие вопросы в одно сообщение."
        return None

    def offtopic(self, case_id, actor, message):
        with self.store.db(write=True) as db:
            row = self.store._case(db, case_id, True)
            self.store._event(db, row["id"], actor, "offtopic", message, {"classification": "requires_human_review"})
            cutoff = (datetime.now(timezone.utc)-timedelta(minutes=10)).isoformat(timespec="seconds")
            quotes = [r[0] for r in db.execute("SELECT body FROM case_events WHERE case_id=? AND actor_id=? AND kind='offtopic' AND created_at>=? ORDER BY id DESC LIMIT 3", (row["id"], actor["id"], cutoff))]
            notified = db.execute("SELECT 1 FROM supervisor_notices WHERE case_id=? AND kind='offtopic' AND reviewed_at IS NULL", (row["id"],)).fetchone()
            if len(quotes) >= 3 and not notified:
                self._notice(db, row["id"], actor, "offtopic", f"Зафиксированы три запроса вне ремонта от {actor['full_name']}: " + json.dumps(quotes, ensure_ascii=False) + ". Классификацию и обстоятельства проверяет человек.")
        return "Помощник работает с текущим ремонтом и предоставленными руководствами. Этот запрос к ремонту не относится. Опишите рабочую задачу или наблюдение."

    def closure_check(self, db, case_id):
        control = self.snapshot(case_id, db)
        pending = db.execute("SELECT session_id FROM case_diagnostics WHERE case_id=? AND status NOT IN ('reviewed','not_applicable')", (self.store.case_pk(case_id),)).fetchall()
        if pending:
            raise HTTPException(409, "Не завершён разбор включённых записей: " + ", ".join(r[0] for r in pending))
        if control["closure_blockers"]:
            raise HTTPException(409, "Завершение ремонта заблокировано: " + "; ".join(control["closure_blockers"][:6]))

    def save_photo(self, case_id, actor, incident_id, data, mime):
        valid = ((mime == "image/png" and data.startswith(b"\x89PNG\r\n\x1a\n")) or
                 (mime == "image/jpeg" and data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9")) or
                 (mime == "image/webp" and data[:4] == b"RIFF" and data[8:12] == b"WEBP"))
        if not valid or not 32 <= len(data) <= 5*1024*1024:
            raise HTTPException(422, "Нужно фото JPG, PNG или WebP размером до 5 МБ")
        photo_id = uuid4().hex
        directory = self.store.path.parent / "incident_photos"
        directory.mkdir(mode=0o700, exist_ok=True)
        path = directory / photo_id
        try:
            with self.store.db(write=True) as db:
                row = self.store._case(db, case_id, True)
                if not db.execute("SELECT 1 FROM repair_incidents WHERE id=? AND case_id=?", (incident_id, row["id"])).fetchone():
                    raise HTTPException(404, "Инцидент не найден")
                if db.execute("SELECT count(*) FROM incident_photos WHERE incident_id=?", (incident_id,)).fetchone()[0] >= 10:
                    raise HTTPException(409, "В карточке уже 10 фотографий")
                with path.open("xb") as output:
                    path.chmod(0o600)
                    output.write(data)
                db.execute("INSERT INTO incident_photos VALUES(?,?,?,?,?,?)", (photo_id, incident_id, row["id"], actor["id"], mime, stamp()))
                self.store._event(db, row["id"], actor, "incident_photo", "Добавлена фотография; содержание требует проверки человеком", {"incident_id": incident_id, "photo_id": photo_id})
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return self.snapshot(case_id)

    def photo(self, case_id, photo_id):
        with self.store.db() as db:
            row = self.store._case(db, case_id)
            photo = db.execute("SELECT * FROM incident_photos WHERE id=? AND case_id=?", (photo_id, row["id"])).fetchone()
            if not photo:
                raise HTTPException(404, "Фото не найдено")
        return self.store.path.parent / "incident_photos" / photo["id"], photo["mime"]
