"""Persistent workshop accounts, vehicle passports and attributed repair history."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import re
from pathlib import Path
import secrets
import sqlite3
import threading
from uuid import uuid4

from fastapi import HTTPException
from app.costs import create_schema as create_cost_schema
from app.repair_control import RepairControl, create_schema as create_repair_schema, explicit_issue
from app.findings import Findings, create_schema as create_finding_schema, negative_result
from app.repair_flow import RepairFlow, create_schema as create_flow_schema


DEMO_USERS = (
    ("ivanov", "Иванов Иван Иванович", "Мастер-приёмщик"),
    ("nechaev", "Нечаев Пётр Сергеевич", "Механик"),
    ("stepanov", "Степанов Степан Степанович", "Механик"),
    ("senior", "Сидоров Алексей Николаевич", "Старший смены"),
    ("sklad", "Орлов Олег Викторович", "Комплектовщик"),
)
STAGES = {"reception": "Приёмка", "diagnostics": "Диагностика", "repair": "Ремонт",
          "waiting_parts": "Ожидание запчастей", "completed": "Завершено"}
NOTE_TYPES = {"observation": "Наблюдение", "diagnostic": "Диагностика",
              "repair": "Выполненная работа", "parts_request": "Запрос запчастей", "comment": "Комментарий"}
ENGINE_FUELS = {"ЯМЗ-236М2": "дизель", "ЯМЗ-536": "дизель", "ЗМЗ-5234.10": "бензин",
                "ЗМЗ-40904.10": "бензин", "ЗМЗ-40905.10": "бензин"}


def known_engine(value):
    normalized = re.sub(r"[\s‐‑–—−-]+", "", value.upper())
    return next((model for model in ENGINE_FUELS if re.sub(r"[\s-]+", "", model) == normalized), None)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def password_hash(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**15, r=8, p=3, maxmem=64*1024*1024)
    return f"scrypt${salt}${digest.hex()}"


def password_matches(password: str, stored: str) -> bool:
    try:
        algorithm, salt, expected = stored.split("$")
        if algorithm != "scrypt":
            return False
        digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**15, r=8, p=3, maxmem=64*1024*1024)
        return hmac.compare_digest(digest.hex(), expected)
    except (ValueError, TypeError):
        return False


def csrf_token(raw_token: str) -> str:
    return hashlib.sha256(("workshop-csrf:" + raw_token).encode()).hexdigest()


def demo_profile(vehicle: dict, index: int) -> dict:
    seed = int(hashlib.sha256(vehicle["vehicle_id"].encode()).hexdigest()[:8], 16)
    year = 2012 + seed % 12
    # Deliberately fictitious vehicle identity, not a manufacturer VIN decode.
    vin = f"DEMFLEET{index:09d}"
    return {"vin": vin, "year": year, "engine_serial": f"DEMO-ENGINE-{index:04d}",
            "initial_mileage": 80000 + seed % 260000, "source": "synthetic"}


class WorkshopStore:
    def __init__(self, path: Path, vehicles: list[dict], demo_password: str = ""):
        self.path, self.vehicles, self.demo_password = Path(path), {v["vehicle_id"]: v for v in vehicles}, demo_password
        self._ready = False
        self._init_lock = threading.Lock()
        self._agent_locks: dict[str, threading.Lock] = {}
        self._dummy_hash = None
        self.control = RepairControl(self)
        self.findings = Findings(self)
        self.flow = RepairFlow(self)

    def initialize(self):
        with self._init_lock:
            if self._ready:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with sqlite3.connect(self.path, timeout=20) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript("""
                CREATE TABLE IF NOT EXISTS masters (
                  id INTEGER PRIMARY KEY, login TEXT UNIQUE COLLATE NOCASE NOT NULL,
                  full_name TEXT NOT NULL, job_title TEXT NOT NULL, password_hash TEXT NOT NULL,
                  active INTEGER NOT NULL DEFAULT 1, is_demo INTEGER NOT NULL DEFAULT 1);
                CREATE TABLE IF NOT EXISTS master_sessions (
                  id TEXT PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL, master_id INTEGER NOT NULL,
                  created_at TEXT NOT NULL, expires_at TEXT NOT NULL, revoked_at TEXT,
                  FOREIGN KEY(master_id) REFERENCES masters(id));
                CREATE TABLE IF NOT EXISTS auth_events (
                  id INTEGER PRIMARY KEY, master_id INTEGER NOT NULL, session_id TEXT NOT NULL,
                  kind TEXT NOT NULL, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS login_failures (attempt_key TEXT NOT NULL, created_at TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS login_failures_key ON login_failures(attempt_key, created_at);
                CREATE TABLE IF NOT EXISTS vehicle_passports (
                  vehicle_id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS repair_cases (
                  id INTEGER PRIMARY KEY AUTOINCREMENT, vehicle_id TEXT NOT NULL,
                  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, opened_by INTEGER NOT NULL,
                  assigned_to INTEGER NOT NULL, mileage INTEGER NOT NULL, complaint TEXT NOT NULL,
                  engine_model TEXT NOT NULL, fuel TEXT NOT NULL,
                  identity_status TEXT NOT NULL DEFAULT 'pending', identity_by INTEGER, identity_at TEXT,
                  stage TEXT NOT NULL DEFAULT 'reception', closed_at TEXT, closed_by INTEGER,
                  result TEXT, version INTEGER NOT NULL DEFAULT 1,
                  FOREIGN KEY(opened_by) REFERENCES masters(id), FOREIGN KEY(assigned_to) REFERENCES masters(id));
                CREATE INDEX IF NOT EXISTS cases_vehicle ON repair_cases(vehicle_id, id);
                CREATE TABLE IF NOT EXISTS case_events (
                  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id INTEGER NOT NULL,
                  actor_id INTEGER NOT NULL, auth_session_id TEXT NOT NULL,
                  kind TEXT NOT NULL, body TEXT NOT NULL, payload TEXT NOT NULL,
                  created_at TEXT NOT NULL, FOREIGN KEY(case_id) REFERENCES repair_cases(id),
                  FOREIGN KEY(actor_id) REFERENCES masters(id));
                CREATE INDEX IF NOT EXISTS events_case ON case_events(case_id, id);
                CREATE TRIGGER IF NOT EXISTS case_events_no_update BEFORE UPDATE ON case_events
                  BEGIN SELECT RAISE(ABORT, 'case events are append only'); END;
                CREATE TRIGGER IF NOT EXISTS case_events_no_delete BEFORE DELETE ON case_events
                  BEGIN SELECT RAISE(ABORT, 'case events are append only'); END;
                CREATE TABLE IF NOT EXISTS case_agent_state (
                  case_id INTEGER NOT NULL, ml_session_id TEXT NOT NULL, payload TEXT NOT NULL,
                  PRIMARY KEY(case_id, ml_session_id));
                CREATE TABLE IF NOT EXISTS case_sources (
                  case_id INTEGER NOT NULL, source_id TEXT NOT NULL, payload TEXT NOT NULL,
                  PRIMARY KEY(case_id, source_id));
                """)
                columns = {r[1] for r in db.execute("PRAGMA table_info(repair_cases)")}
                for name, declaration in (("inspection_status", "TEXT NOT NULL DEFAULT 'pending'"),
                                          ("inspection_items", "TEXT NOT NULL DEFAULT '[]'"),
                                          ("acoustic_status", "TEXT NOT NULL DEFAULT 'pending'"),
                                          ("selected_ml_session", "TEXT"),
                                          ("engine_revision", "INTEGER NOT NULL DEFAULT 1")):
                    if name not in columns:
                        db.execute(f"ALTER TABLE repair_cases ADD COLUMN {name} {declaration}")
                create_cost_schema(db)
                create_repair_schema(db)
                create_finding_schema(db)
                create_flow_schema(db)
                if self.demo_password:
                    for login, full_name, title in DEMO_USERS:
                        if not db.execute("SELECT 1 FROM masters WHERE login=?", (login,)).fetchone():
                            db.execute("INSERT INTO masters(login,full_name,job_title,password_hash) VALUES(?,?,?,?)",
                                       (login, full_name, title, password_hash(self.demo_password)))
                    db.execute("UPDATE masters SET role='supervisor' WHERE login='senior' AND is_demo=1")
                    db.execute("UPDATE masters SET role='parts' WHERE login='sklad' AND is_demo=1")
                for index, vehicle in enumerate(self.vehicles.values(), 1):
                    db.execute("INSERT OR IGNORE INTO vehicle_passports VALUES(?,?)",
                               (vehicle["vehicle_id"], json.dumps(demo_profile(vehicle, index), ensure_ascii=False)))
            self._dummy_hash = password_hash(secrets.token_hex(16))
            self._ready = True

    @contextmanager
    def db(self, write=False):
        self.initialize()
        db = sqlite3.connect(self.path, timeout=20)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def masters(self) -> list[dict]:
        with self.db() as db:
            return [dict(r) for r in db.execute("SELECT id,login,full_name,job_title,is_demo,role FROM masters WHERE active=1 ORDER BY id")]

    def login(self, login: str, password: str, ip: str) -> tuple[str, dict]:
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(timespec="seconds")
        key = ip + "|" + login.casefold()
        with self.db() as db:
            count = db.execute("SELECT COUNT(*) FROM login_failures WHERE attempt_key=? AND created_at>?", (key, cutoff)).fetchone()[0]
            row = db.execute("SELECT * FROM masters WHERE login=? AND active=1", (login,)).fetchone()
        if count >= 6:
            raise HTTPException(429, "Слишком много попыток. Повторите через пять минут")
        valid = password_matches(password, row["password_hash"] if row else self._dummy_hash)
        if not row or not valid:
            with self.db(write=True) as db:
                db.execute("INSERT INTO login_failures VALUES(?,?)", (key, now()))
                db.execute("DELETE FROM login_failures WHERE created_at<?", (cutoff,))
            raise HTTPException(401, "Неверный логин или пароль")
        raw, session_id = secrets.token_urlsafe(32), uuid4().hex
        created = now()
        expires = (datetime.now(timezone.utc) + timedelta(hours=12)).isoformat(timespec="seconds")
        with self.db(write=True) as db:
            db.execute("DELETE FROM login_failures WHERE attempt_key=?", (key,))
            db.execute("INSERT INTO master_sessions VALUES(?,?,?,?,?,NULL)",
                       (session_id, hashlib.sha256(raw.encode()).hexdigest(), row["id"], created, expires))
            db.execute("INSERT INTO auth_events(master_id,session_id,kind,created_at) VALUES(?,?,?,?)",
                       (row["id"], session_id, "login", created))
        return raw, self.authenticate(raw)

    def authenticate(self, raw: str) -> dict:
        if not raw:
            raise HTTPException(401, "Войдите под своим профилем мастера")
        with self.db() as db:
            row = db.execute("""SELECT s.id AS auth_session_id,s.created_at AS login_at,
              m.id,m.login,m.full_name,m.job_title,m.is_demo,m.role FROM master_sessions s
              JOIN masters m ON m.id=s.master_id WHERE s.token_hash=? AND s.revoked_at IS NULL
              AND s.expires_at>? AND m.active=1""", (hashlib.sha256(raw.encode()).hexdigest(), now())).fetchone()
        if not row:
            raise HTTPException(401, "Сеанс завершён. Войдите снова")
        return {**dict(row), "csrf_token": csrf_token(raw)}

    def logout(self, actor: dict):
        with self.db(write=True) as db:
            db.execute("UPDATE master_sessions SET revoked_at=? WHERE id=?", (now(), actor["auth_session_id"]))
            db.execute("INSERT INTO auth_events(master_id,session_id,kind,created_at) VALUES(?,?,?,?)",
                       (actor["id"], actor["auth_session_id"], "logout", now()))

    def activity(self, actor: dict) -> list[dict]:
        with self.db() as db:
            return [dict(r) for r in db.execute("SELECT kind,created_at FROM auth_events WHERE master_id=? ORDER BY id DESC LIMIT 50", (actor["id"],))]

    @staticmethod
    def case_number(number: int) -> str:
        return f"C-{number:06d}"

    @staticmethod
    def case_pk(case_id: str) -> int:
        if not isinstance(case_id, str) or not case_id.startswith("C-") or not case_id[2:].isdigit():
            raise HTTPException(404, "Обращение не найдено")
        number = int(case_id[2:])
        if number < 1 or number > 2**63-1:
            raise HTTPException(404, "Обращение не найдено")
        return number

    def _case(self, db, case_id: str, writable=False):
        row = db.execute("SELECT * FROM repair_cases WHERE id=?", (self.case_pk(case_id),)).fetchone()
        if not row:
            raise HTTPException(404, "Обращение не найдено")
        if writable and row["closed_at"]:
            raise HTTPException(409, "Обращение завершено. Его история доступна для просмотра")
        return row

    @staticmethod
    def _master(db, master_id, require_active=True):
        row = db.execute("SELECT id,login,full_name,job_title,role FROM masters WHERE id=?" + (" AND active=1" if require_active else ""), (master_id,)).fetchone()
        if not row:
            raise HTTPException(422, "Мастер не найден")
        return dict(row)

    def _event(self, db, case_pk, actor, kind, body, payload=None):
        cursor = db.execute("INSERT INTO case_events(case_id,actor_id,auth_session_id,kind,body,payload,created_at) VALUES(?,?,?,?,?,?,?)",
                   (case_pk, actor["id"], actor["auth_session_id"], kind, body, json.dumps(payload or {}, ensure_ascii=False), now()))
        self.findings.capture_event(db, cursor.lastrowid)
        self.flow.observe(db, cursor.lastrowid)
        db.execute("UPDATE repair_cases SET updated_at=?,version=version+1 WHERE id=?", (now(), case_pk))
        return cursor.lastrowid

    def _case_json(self, db, row) -> dict:
        result = dict(row)
        result["case_id"] = self.case_number(row["id"])
        result["opened_by_master"] = self._master(db, row["opened_by"], False)
        result["assigned_master"] = self._master(db, row["assigned_to"], False)
        result["closed_by_master"] = self._master(db, row["closed_by"], False) if row["closed_by"] else None
        result["stage_title"] = STAGES[row["stage"]]
        result["completion_outcome"] = row["completion_outcome"] or ("unrepaired" if row["closed_at"] and negative_result(row["result"] or "") else "legacy_unreviewed" if row["closed_at"] else None)
        if result["completion_outcome"] == "unrepaired":
            result["stage_title"] = "Закрыто без ремонта"
        result["outcome_source"] = "recorded" if row["completion_outcome"] else "closing_comment" if row["closed_at"] else None
        result["inspection_items"] = json.loads(row["inspection_items"])
        result["manual_supported"] = row["engine_model"] in ENGINE_FUELS
        result["ml_compatible"] = (row["engine_model"] == self.vehicles[row["vehicle_id"]]["engine_model"]
                                   and row["fuel"] == self.vehicles[row["vehicle_id"]]["fuel"])
        return result

    def passport(self, vehicle_id: str) -> dict:
        vehicle = self.vehicles.get(vehicle_id)
        if not vehicle:
            raise HTTPException(404, "Машина не найдена")
        with self.db() as db:
            profile = json.loads(db.execute("SELECT payload FROM vehicle_passports WHERE vehicle_id=?", (vehicle_id,)).fetchone()[0])
            latest = db.execute("SELECT mileage,created_at FROM repair_cases WHERE vehicle_id=? ORDER BY id DESC LIMIT 1", (vehicle_id,)).fetchone()
            unresolved = db.execute("SELECT count(*) FROM repair_findings WHERE vehicle_id=? AND status='open'", (vehicle_id,)).fetchone()[0]
        return {**{k: v for k, v in vehicle.items() if k != "sessions"}, **profile,
                "unresolved_findings": unresolved,
                "last_mileage": latest["mileage"] if latest else profile["initial_mileage"],
                "mileage_at": latest["created_at"] if latest else "2026-11-01T09:00:00+03:00",
                "mileage_source": "entered" if latest else "synthetic",
                "engine_displacement_l": None, "power_hp": None,
                "sessions": [{"session_id": s["session_id"], "checked_at": s["checked_at"]} for s in vehicle["sessions"]]}

    def vehicle_list(self) -> list[dict]:
        return [self.passport(vehicle_id) for vehicle_id in self.vehicles]

    def cases(self, vehicle_id: str | None = None) -> list[dict]:
        with self.db() as db:
            rows = db.execute("SELECT * FROM repair_cases" + (" WHERE vehicle_id=?" if vehicle_id else "") + " ORDER BY id DESC LIMIT 200", (vehicle_id,) if vehicle_id else ()).fetchall()
            return [self._case_json(db, r) for r in rows]

    def create_case(self, actor, vehicle_id, mileage, complaint="", assigned_to=None) -> dict:
        vehicle = self.vehicles.get(vehicle_id)
        if not vehicle:
            raise HTTPException(404, "Машина не найдена")
        if not isinstance(mileage, int) or not 0 <= mileage <= 10_000_000:
            raise HTTPException(422, "Укажите пробег от 0 до 10 000 000 км")
        with self.db(write=True) as db:
            assigned = self._master(db, assigned_to or actor["id"])
            created = now()
            cursor = db.execute("""INSERT INTO repair_cases(vehicle_id,created_at,updated_at,opened_by,assigned_to,
               mileage,complaint,engine_model,fuel) VALUES(?,?,?,?,?,?,?,?,?)""",
               (vehicle_id, created, created, actor["id"], assigned["id"], mileage, complaint, vehicle["engine_model"], vehicle["fuel"]))
            pk = cursor.lastrowid
            self._event(db, pk, actor, "created", "Обращение создано", {"mileage": mileage, "complaint": complaint, "assigned_to": assigned["full_name"]})
            self.flow.resume(db, pk, actor)
        issue = explicit_issue(complaint)
        if issue:
            self.control.report(self.case_number(pk), actor, **issue)
        return self.case(self.case_number(pk))

    def case(self, case_id: str) -> dict:
        with self.db() as db:
            row = self._case(db, case_id)
            result = self._case_json(db, row)
            events = db.execute("""SELECT e.*,m.full_name AS actor_name,m.login AS actor_login,
                s.created_at AS login_at FROM case_events e JOIN masters m ON m.id=e.actor_id
                LEFT JOIN master_sessions s ON s.id=e.auth_session_id WHERE e.case_id=? ORDER BY e.id""", (row["id"],)).fetchall()
            result["events"] = [{**dict(e), "payload": json.loads(e["payload"])} for e in events]
            latest = db.execute("SELECT payload FROM case_events WHERE case_id=? AND kind='chat_user' ORDER BY id DESC LIMIT 1", (row["id"],)).fetchone()
            result["last_ml_session_id"] = json.loads(latest[0]).get("ml_session_id") if latest else None
            result["control"] = self.control.snapshot(case_id, db)
            result["flow"] = self.flow.snapshot(case_id, db)
        return result

    def continue_case(self, case_id: str, actor) -> dict:
        with self.db(write=True) as db:
            row = self._case(db, case_id, writable=True)
            previous = self._master(db, row["assigned_to"], False)
            db.execute("UPDATE repair_cases SET assigned_to=? WHERE id=?", (actor["id"], row["id"]))
            self.flow.resume(db, row["id"], actor)
            self._event(db, row["id"], actor, "continued", "Работа с обращением продолжена",
                        {"previous_assignee": previous["full_name"], "assigned_to": actor["full_name"]})
        return self.case(case_id)

    def reopen(self, case_id, actor, reason):
        self.control.supervisor(actor)
        if not reason.strip():
            raise HTTPException(422, "Укажите причину возобновления")
        with self.db(write=True) as db:
            row = self._case(db, case_id)
            if not row["closed_at"]:
                raise HTTPException(409, "Обращение уже открыто")
            stage = "diagnostics" if row["identity_status"] == "confirmed" and row["inspection_status"] != "pending" else "reception"
            db.execute("UPDATE repair_cases SET stage=?,closed_at=NULL,closed_by=NULL,result=NULL,completion_outcome=NULL,completion_check=NULL WHERE id=?", (stage, row["id"]))
            self.flow.resume(db, row["id"], actor)
            self._event(db, row["id"], actor, "reopened", "Обращение возобновлено старшим смены", {"reason": reason.strip(), "previous_result": row["result"], "previous_outcome": row["completion_outcome"], "previous_closed_at": row["closed_at"]})
        if row["selected_ml_session"] and row["engine_model"] == self.vehicles[row["vehicle_id"]]["engine_model"]:
            self.flow.diagnostic(case_id, actor, row["selected_ml_session"])
        return self.case(case_id)

    def identity(self, case_id, actor, status, note="", engine_model=None):
        if status not in ("confirmed", "discrepancy", "unknown"):
            raise HTTPException(422, "Неизвестный ответ подтверждения")
        with self.db(write=True) as db:
            row = self._case(db, case_id, writable=True)
            engine = row["engine_model"]
            fuel = row["fuel"]
            if engine_model is not None:
                if not engine_model.strip():
                    raise HTTPException(422, "Укажите установленную модель двигателя")
                engine = known_engine(engine_model.strip()) or engine_model.strip()
                fuel = ENGINE_FUELS.get(engine, "не определено")
                if engine not in ENGINE_FUELS:
                    status = "discrepancy"
            if status == "confirmed" and engine not in ENGINE_FUELS:
                raise HTTPException(409, "Нет подходящего руководства для указанного двигателя. Продолжение ремонта заблокировано")
            changed = (engine, fuel) != (row["engine_model"], row["fuel"])
            db.execute("""UPDATE repair_cases SET identity_status=?,identity_by=?,identity_at=?,
                          engine_model=?,fuel=?,engine_revision=engine_revision+?,
                          stage=CASE WHEN ? THEN 'reception' ELSE stage END WHERE id=?""",
                       (status, actor["id"], now(), engine, fuel, int(changed), status != "confirmed" or changed, row["id"]))
            if changed:
                db.execute("DELETE FROM case_agent_state WHERE case_id=?", (row["id"],))
                db.execute("UPDATE repair_cases SET acoustic_status='pending',selected_ml_session=NULL WHERE id=?", (row["id"],))
                db.execute("UPDATE case_diagnostics SET status='not_applicable',review='Запись прежней комплектации исключена из текущего разбора после смены двигателя',updated_by=?,updated_at=? WHERE case_id=? AND engine_model!=? AND status NOT IN ('reviewed','not_applicable')", (actor["id"],now(),row["id"],engine))
                db.execute("UPDATE work_items SET status='materials_check',scope_confirmed=0,materials_confirmed=0 WHERE case_id=? AND managed=1 AND engine_model!=? AND status NOT IN ('done','cancelled')", (row["id"],engine))
            labels = {"confirmed": "Двигатель и топливо подтверждены", "discrepancy": "Отмечено расхождение комплектации", "unknown": "Комплектацию пока не удалось определить"}
            self._event(db, row["id"], actor, "identity", labels[status],
                        {"status": status, "note": note, "engine_model": engine, "fuel": fuel,
                         "previous_engine": row["engine_model"], "manual_supported": engine in ENGINE_FUELS})
        return self.case(case_id)

    def inspection(self, case_id, actor, status, items=()):
        if status not in ("confirmed", "skipped"):
            raise HTTPException(422, "Неизвестный результат осмотра")
        clean = [item.strip() for item in items if item.strip()]
        if status == "confirmed" and not clean:
            raise HTTPException(422, "Запишите результат осмотра или пропустите этап")
        if status == "skipped":
            clean = []
        with self.db(write=True) as db:
            row = self._case(db, case_id, writable=True)
            if row["inspection_status"] != "pending":
                raise HTTPException(409, "Внешний осмотр уже завершён. Добавьте новое наблюдение, не переписывая завершённый этап")
            if row["identity_status"] != "confirmed" or row["engine_model"] not in ENGINE_FUELS:
                raise HTTPException(409, "Сначала определите и подтвердите двигатель")
            db.execute("""UPDATE repair_cases SET inspection_status=?,inspection_items=?,
                          stage=CASE WHEN stage='reception' THEN 'diagnostics' ELSE stage END WHERE id=?""",
                       (status, json.dumps(clean, ensure_ascii=False), row["id"]))
            self._event(db, row["id"], actor, "inspection",
                        "Внешний осмотр пропущен" if status == "skipped" else "Результат внешнего осмотра подтверждён",
                        {"status": status, "items": clean, "from_stage": row["stage"]})
        for text in clean:
            issue = explicit_issue(text)
            if issue:
                self.control.report(case_id, actor, **issue)
        self.control.seed(case_id, actor)
        return self.case(case_id)

    def note(self, case_id, actor, kind, body, performer_id=None, helper_ids=()):
        if kind not in NOTE_TYPES or not body.strip():
            raise HTTPException(422, "Выберите вид записи и заполните описание")
        with self.db(write=True) as db:
            row = self._case(db, case_id, writable=True)
            performer = self._master(db, performer_id or actor["id"])
            helpers = [self._master(db, mid) for mid in dict.fromkeys(helper_ids) if mid != performer["id"]]
            self._event(db, row["id"], actor, kind, body.strip(),
                        {"performer": performer, "helpers": helpers, "attribution": "reported_by_author"})
        issue = explicit_issue(body)
        if issue:
            self.control.report(case_id, actor, **issue)
        return self.case(case_id)

    def acoustic(self, case_id, actor, session_id=None):
        with self.db(write=True) as db:
            row = self._case(db, case_id, writable=True)
            if row["identity_status"] != "confirmed" or row["inspection_status"] == "pending":
                raise HTTPException(409, "Сначала подтвердите двигатель и сохраните или пропустите осмотр")
            vehicle = self.vehicles[row["vehicle_id"]]
            if session_id:
                if row["engine_model"] != vehicle["engine_model"] or row["fuel"] != vehicle["fuel"]:
                    raise HTTPException(409, "Подготовленная запись относится к прежнему двигателю")
                if not any(s["session_id"] == session_id for s in vehicle["sessions"]):
                    raise HTTPException(404, "Проверка не принадлежит этой машине")
            status = "selected" if session_id else "skipped"
            db.execute("""UPDATE repair_cases SET acoustic_status=?,selected_ml_session=?,
                          stage=CASE WHEN stage='reception' THEN 'diagnostics' ELSE stage END WHERE id=?""",
                       (status, session_id, row["id"]))
            self._event(db, row["id"], actor, "acoustic", "Выбрана акустическая проверка" if session_id else "Работа без акустической проверки",
                        {"status": status, "ml_session_id": session_id})
        if session_id:
            self.flow.diagnostic(case_id, actor, session_id)
        return self.case(case_id)

    def stage(self, case_id, actor, stage, result="", outcome="repaired", verification="", acknowledge_unrepaired=False):
        if stage not in STAGES:
            raise HTTPException(422, "Неизвестный этап")
        if stage == "completed" and not result.strip():
            raise HTTPException(422, "Опишите результат перед завершением обращения")
        if stage == "repair":
            return self.flow.build_plan(case_id, actor)
        with self.db(write=True) as db:
            row = self._case(db, case_id, writable=True)
            if stage == "completed":
                if outcome not in ("repaired", "unrepaired"):
                    raise HTTPException(422, "Выберите исход обращения")
                if outcome == "repaired":
                    if negative_result(result):
                        raise HTTPException(409, "В отчёте указано, что ремонт не выполнен. Выберите «Закрыто без ремонта» либо уточните фактически выполненную работу")
                    self.control.closure_check(db, case_id)
                    if self.findings.snapshot(case_id, db) and (not verification.strip() or negative_result(verification)):
                        raise HTTPException(409, "Запишите результат контрольной проверки после устранения дефектов")
                else:
                    if not acknowledge_unrepaired:
                        raise HTTPException(409, "Подтвердите: ремонт не выполнен, готовность транспорта не подтверждена")
                    if self.control.snapshot(case_id, db)["hold"]:
                        raise HTTPException(409, "Сначала старший смены должен разобрать открытый инцидент")
                    unresolved = [f["component"] for f in self.findings.snapshot(case_id, db) if f["status"] == "open"]
                    self.control._notice(db, row["id"], actor, "unrepaired", f"Обращение {case_id} закрыто без ремонта. Отчёт: {result.strip()}. Открытые дефекты: {', '.join(unresolved) or 'см. незавершённый план'}. Готовность транспорта не подтверждена.")
                db.execute("UPDATE repair_cases SET completion_outcome=?,completion_check=? WHERE id=?", (outcome, verification.strip(), row["id"]))
            if stage in ("diagnostics", "repair") and self.control.snapshot(case_id, db)["hold"]:
                raise HTTPException(409, "Работы на паузе до разбора инцидента старшим смены")
            if stage in ("diagnostics", "repair", "waiting_parts") and (row["identity_status"] != "confirmed" or row["engine_model"] not in ENGINE_FUELS):
                raise HTTPException(409, "Сначала подтвердите двигатель и топливо")
            if stage in ("diagnostics", "repair", "waiting_parts") and row["inspection_status"] == "pending":
                raise HTTPException(409, "Сохраните внешний осмотр или явно пропустите этап")
            db.execute("UPDATE repair_cases SET stage=?,closed_at=?,closed_by=?,result=? WHERE id=?",
                       (stage, now() if stage == "completed" else None,
                        actor["id"] if stage == "completed" else None, result.strip() or None, row["id"]))
            self._event(db, row["id"], actor, "completed" if stage == "completed" else "stage",
                        ("Закрыто без ремонта; неисправности сохраняются" if outcome == "unrepaired" else "Обращение завершено") if stage == "completed" else f"Этап: {STAGES[stage]}",
                        {"from": row["stage"], "to": stage, "result": result.strip(), "outcome": outcome if stage == "completed" else None, "verification": verification.strip()})
        return self.case(case_id)

    def validate_agent_case(self, case_id, vehicle_id):
        with self.db() as db:
            row = self._case(db, case_id, writable=True)
            if row["vehicle_id"] != vehicle_id:
                raise HTTPException(409, "Машина не соответствует обращению")
            if row["work_paused"]:
                raise HTTPException(409, "Текущая работа приостановлена. Нажмите «Продолжить работу», ремонт остаётся открытым")
            if row["identity_status"] != "confirmed" or row["engine_model"] not in ENGINE_FUELS:
                raise HTTPException(409, "Подтвердите двигатель и топливо перед работой с агентом")
            if row["inspection_status"] == "pending":
                raise HTTPException(409, "Сохраните внешний осмотр или пропустите этап")
        return self.case(case_id)

    def record(self, case_id, actor, kind, body, payload=None):
        with self.db(write=True) as db:
            row = self._case(db, case_id, writable=True)
            self._event(db, row["id"], actor, kind, body, payload)

    def load_agent_state(self, case_id, ml_session_id):
        with self.db() as db:
            row = db.execute("SELECT payload FROM case_agent_state WHERE case_id=? AND ml_session_id=?",
                             (self.case_pk(case_id), ml_session_id)).fetchone()
            return json.loads(row[0]) if row else None

    def save_agent_state(self, case_id, ml_session_id, state):
        excluded = {"pending_images", "shown_figures", "shown_pages", "case_context", "meter_context", "control_actor", "control_context", "control_answer", "current_message", "pending_finding_id", "diagnosed_this_turn"}
        saved = {k: v for k, v in state.items() if k not in excluded}
        saved["history"] = saved.get("history", [])[-20:]
        with self.db(write=True) as db:
            pk = self.case_pk(case_id)
            db.execute("INSERT INTO case_agent_state VALUES(?,?,?) ON CONFLICT(case_id,ml_session_id) DO UPDATE SET payload=excluded.payload",
                       (pk, ml_session_id, json.dumps(saved, ensure_ascii=False)))
            for source_id, source in state.get("sources", {}).items():
                db.execute("INSERT OR IGNORE INTO case_sources VALUES(?,?,?)", (pk, source_id, json.dumps(source, ensure_ascii=False)))

    def source(self, case_id, source_id):
        with self.db() as db:
            self._case(db, case_id)
            row = db.execute("SELECT payload FROM case_sources WHERE case_id=? AND source_id=?", (self.case_pk(case_id), source_id)).fetchone()
            if not row:
                raise HTTPException(404, "Источник не найден в обращении")
            return json.loads(row[0])

    def agent_lock(self, case_id):
        with self._init_lock:
            return self._agent_locks.setdefault(case_id, threading.Lock())

    def demo_service_history(self, vehicle_id):
        p = self.passport(vehicle_id)
        return [{"date": "2026-10-01", "mileage": max(0, p["initial_mileage"] - 5000),
                 "work": "Учебный пример: плановое техническое обслуживание",
                 "result": "Учебная запись для демонстрации истории, не реальный ремонт",
                 "source": "synthetic", "executor": "Демонстрационный мастер"}]
