"""SQLite ownership, stable checkpoints and uncertain tool operations."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
import json
import os
from pathlib import Path
import threading
import time
import uuid

_ATTEMPT = ContextVar("task_attempt", default=None)


class RecoveryError(RuntimeError):
    pass


@contextmanager
def attempt_scope(attempt_id):
    marker = _ATTEMPT.set(attempt_id)
    try:
        yield
    finally:
        _ATTEMPT.reset(marker)


class TaskRecovery:
    def __init__(self, store, workspace, *, lease_seconds=60, clock=time.time, heartbeat=True):
        self.store, self.clock, self.lease_seconds = store, clock, lease_seconds
        self.workspace = os.path.normcase(str(Path(workspace).resolve()))
        self.run_id = uuid.uuid4().hex
        self._stop = threading.Event()
        self._thread = None
        with store._lock, store._db:
            store._db.executescript("""
              CREATE TABLE IF NOT EXISTS task_runs(run_id TEXT PRIMARY KEY, workspace TEXT, pid INTEGER,
                lease_until REAL, status TEXT);
              CREATE TABLE IF NOT EXISTS task_attempts(attempt_id TEXT PRIMARY KEY, task_id TEXT,
                run_id TEXT, started REAL, status TEXT);
              CREATE TABLE IF NOT EXISTS task_checkpoints(id INTEGER PRIMARY KEY, task_id TEXT,
                attempt_id TEXT, revision INTEGER, timestamp REAL, provider TEXT, messages TEXT);
              CREATE INDEX IF NOT EXISTS task_checkpoint_lookup ON task_checkpoints(task_id,id);
              CREATE TABLE IF NOT EXISTS task_model_responses(id INTEGER PRIMARY KEY,
                task_id TEXT, attempt_id TEXT, timestamp REAL, assistant TEXT, calls TEXT);
              CREATE TABLE IF NOT EXISTS task_operations(operation_id TEXT PRIMARY KEY, task_id TEXT,
                attempt_id TEXT, call_id TEXT, tool TEXT, arguments TEXT, read_only INTEGER,
                status TEXT, result TEXT, timestamp REAL, resolution TEXT);
              CREATE INDEX IF NOT EXISTS task_operation_lookup ON task_operations(task_id,status);
            """)
            store._db.execute("INSERT INTO task_runs VALUES(?,?,?,?,?)",
                (self.run_id, self.workspace, os.getpid(), clock()+lease_seconds, "active"))
        if heartbeat:
            self._thread = threading.Thread(target=self._heartbeat, name="task-heartbeat", daemon=True)
            self._thread.start()

    def _heartbeat(self):
        while not self._stop.wait(min(10, self.lease_seconds / 3)):
            try:
                if not self.renew():
                    return
            except Exception:
                # A failure does not grant ownership; guards fail closed.
                continue

    def renew(self):
        with self.store._lock, self.store._db:
            row = self.store._db.execute("UPDATE task_runs SET lease_until=? WHERE run_id=? AND status='active'",
                                        (self.clock()+self.lease_seconds,self.run_id))
            return bool(row.rowcount)

    def _save(self, state):
        self.store._db.execute("UPDATE tasks SET status=?,revision=?,data=? WHERE task_id=?",
            (state.status,state.revision,json.dumps(asdict(state),ensure_ascii=True),state.task_id))

    def guard(self, task_id, expected_attempt=None):
        state = self.store.get(task_id)
        if not state.run_id:
            return
        row = self.store._db.execute("SELECT lease_until,status FROM task_runs WHERE run_id=?",(state.run_id,)).fetchone()
        expected = expected_attempt
        if state.run_id != self.run_id or not row or row[1] != "active" or row[0] <= self.clock():
            raise RecoveryError("Task execution ownership lost; refusing stale execution")
        if expected and state.attempt_id != expected:
            raise RecoveryError("Task attempt changed; refusing late worker result")

    def begin(self, task_id, expected_attempt=None):
        with self.store._lock, self.store._db:
            self.store._db.execute("BEGIN IMMEDIATE")
            state = self.store.get(task_id)
            if state.attempt_id:
                self.guard(task_id, expected_attempt)
                return state.attempt_id
            if state.status not in {"pending","running"}:
                raise RecoveryError("Task is not startable")
            state.run_id, state.attempt_id, state.workspace = self.run_id, uuid.uuid4().hex, self.workspace
            state.updated_at = self.clock()
            self._save(state)
            self.store._db.execute("INSERT INTO task_attempts VALUES(?,?,?,?,?)",
                (state.attempt_id,task_id,self.run_id,self.clock(),"running"))
            return state.attempt_id

    def scan(self):
        """Only expire known leases; never guess ownership of legacy tasks."""
        interrupted=[]
        with self.store._lock, self.store._db:
            self.store._db.execute("BEGIN IMMEDIATE")
            expired = {r[0] for r in self.store._db.execute(
                "SELECT run_id FROM task_runs WHERE lease_until<=? OR status!='active'",(self.clock(),))}
            for row in self.store._db.execute("SELECT data FROM tasks WHERE status IN ('pending','running','waiting_user')").fetchall():
                from src.features.task_state import TaskState
                state = TaskState(**json.loads(row[0]))
                if state.run_id and state.run_id in expired:
                    state.status, state.outcome = "interrupted", "owner_lost"
                    state.revision += 1
                    state.updated_at = self.clock()
                    self._save(state)
                    self.store._event(state.task_id,"interrupted",{"status":"interrupted","attempt_id":state.attempt_id})
                    self.store._db.execute("UPDATE task_attempts SET status='interrupted' WHERE attempt_id=?",(state.attempt_id,))
                    self.store._db.execute("UPDATE task_operations SET status='unknown' WHERE task_id=? AND status='running'",(state.task_id,))
                    interrupted.append(state.task_id)
            self.store._db.execute("UPDATE task_operations SET status='unknown' WHERE (status='running' OR (status='failed' AND read_only=0)) AND task_id IN (SELECT task_id FROM tasks WHERE status IN ('cancelled','failed','interrupted'))")
            for run_id in expired:
                self.store._db.execute("UPDATE task_runs SET status='expired' WHERE run_id=?",(run_id,))
        return interrupted

    def model_response(self, task_id, assistant, calls):
        with self.store._lock,self.store._db:
            self.store._db.execute("BEGIN IMMEDIATE")
            self.guard(task_id, _ATTEMPT.get())
            state=self.store.get(task_id)
            self.store._db.execute("INSERT INTO task_model_responses(task_id,attempt_id,timestamp,assistant,calls) VALUES(?,?,?,?,?)",
                (task_id,state.attempt_id,self.clock(),json.dumps(assistant,ensure_ascii=True,default=str),
                 json.dumps([{"id":c.id,"name":c.name,"arguments":c.arguments,"parse_error":c.parse_error} for c in calls],ensure_ascii=True)))

    def checkpoint(self, task_id, messages, provider, expected_attempt=None):
        with self.store._lock, self.store._db:
            self.store._db.execute("BEGIN IMMEDIATE")
            self.guard(task_id, expected_attempt)
            state=self.store.get(task_id)
            self.store._db.execute("INSERT INTO task_checkpoints(task_id,attempt_id,revision,timestamp,provider,messages) VALUES(?,?,?,?,?,?)",
                (task_id,state.attempt_id,state.revision,self.clock(),provider,json.dumps(messages,ensure_ascii=True,default=str)))

    def latest(self, task_id):
        with self.store._lock:
            row=self.store._db.execute("SELECT provider,messages FROM task_checkpoints WHERE task_id=? ORDER BY id DESC LIMIT 1",(task_id,)).fetchone()
        return {"provider":row[0],"messages":json.loads(row[1])} if row else None

    def family(self, task_id):
        rows=self.store._db.execute("""WITH RECURSIVE family(id) AS
          (SELECT ? UNION ALL SELECT t.task_id FROM tasks t JOIN family f
           ON json_extract(t.data,'$.parent_id')=f.id)
          SELECT id FROM family""",(task_id,)).fetchall()
        return [r[0] for r in rows]

    def operations(self, task_id, *, family=False):
        with self.store._lock:
            ids=self.family(task_id) if family else [task_id]
            rows=self.store._db.execute("SELECT operation_id,task_id,tool,arguments,read_only,status,result,resolution FROM task_operations WHERE task_id IN ("+
                ",".join("?" for _ in ids)+") ORDER BY timestamp",ids).fetchall()
        return [dict(zip(["operation_id","task_id","tool","arguments","read_only","status","result","resolution"],r)) for r in rows]

    def resume(self, task_id, provider, *, expected_revision=None):
        self.scan()
        with self.store._lock, self.store._db:
            self.store._db.execute("BEGIN IMMEDIATE")
            state=self.store.get(task_id)
            if expected_revision is not None and state.revision != expected_revision:
                raise RecoveryError("Task changed during routing; inspect its latest state before resuming")
            own_run=self.store._db.execute("SELECT lease_until,status FROM task_runs WHERE run_id=?",(self.run_id,)).fetchone()
            if not own_run or own_run[1]!="active" or own_run[0]<=self.clock():
                raise RecoveryError("Recovery instance lease lost; restart Pony before claiming tasks")
            if state.status not in {"interrupted","cancelled","failed"}:
                raise RecoveryError("Only interrupted/cancelled/failed tasks can be resumed; active/completed tasks cannot")
            if not state.attempt_id:
                raise RecoveryError("Legacy task has no recovery checkpoint/attempt; automatic recovery unavailable")
            if state.workspace != self.workspace:
                raise RecoveryError("Recovery workspace differs from original task")
            live=self.store._db.execute("SELECT lease_until,status FROM task_runs WHERE run_id=?",(state.run_id,)).fetchone()
            if state.run_id != self.run_id and live and live[1]=="active" and live[0]>self.clock():
                raise RecoveryError("Original execution instance is still active; recovery denied")
            # Even cancelled operations may have finished a side effect before
            # cancellation was observed. Never blindly replay them.
            self.store._db.execute("UPDATE task_operations SET status='unknown' WHERE task_id=? AND status='running'",(task_id,))
            family_ops=self.operations(task_id,family=True)
            unknown=[op for op in family_ops if not op["read_only"] and op["status"]=="unknown"]
            if unknown:
                raise RecoveryError("Uncertain side effects require inspection: "+", ".join(op["operation_id"] for op in unknown)+
                                    ". Use /task operations <id> and /task resolve <id> <operation_id> applied|not_applied|abandon")
            cp=self.latest(task_id)
            if cp and cp["provider"] != provider:
                raise RecoveryError("Checkpoint provider differs; cannot safely restore message protocol")
            old=state.attempt_id
            self.store._db.execute("UPDATE task_attempts SET status=? WHERE attempt_id=?",(state.status,old))
            state.run_id,state.attempt_id=self.run_id,uuid.uuid4().hex
            state.status,state.outcome="running","recovering"
            state.revision+=1
            self._save(state)
            self.store._db.execute("INSERT INTO task_attempts VALUES(?,?,?,?,?)",
                (state.attempt_id,task_id,self.run_id,self.clock(),"running"))
            self.store._event(task_id,"resumed",{"status":"running","previous_attempt":old,"attempt_id":state.attempt_id})
            children=[]
            for child_id in self.family(task_id)[1:]:
                child=self.store.get(child_id)
                child_cp=self.latest(child_id)
                children.append({"task_id":child_id,"status":child.status,"goal":child.goal,
                                 "evidence":child.evidence[-5:],"messages":child_cp["messages"][-1:] if child_cp else []})
            return {"attempt_id":state.attempt_id,"messages":cp["messages"] if cp else [],
                    "operations":family_ops,"children":children}

    def cached_effect(self, task_id, tool, arguments, read_only):
        if read_only:
            return None
        with self.store._lock:
            self.guard(task_id, _ATTEMPT.get())
            state = self.store.get(task_id)
            if state.outcome != "recovering":
                return None
            row = self.store._db.execute("SELECT status,result,resolution FROM task_operations WHERE task_id=? AND tool=? AND arguments=? AND (status='succeeded' OR (status='resolved' AND resolution IN ('applied','abandon'))) ORDER BY timestamp DESC LIMIT 1",
                (task_id,tool,json.dumps(arguments,ensure_ascii=True,sort_keys=True))).fetchone()
            if row:
                return "[恢复保护：未重复执行此前操作；请读取当前文件核验。] " + (row[1] or row[2])
        return None

    def resolve(self, task_id, operation_id, resolution):
        if resolution not in {"applied","not_applied","abandon"}:
            raise RecoveryError("Resolution must be applied|not_applied|abandon")
        with self.store._lock,self.store._db:
            self.store._db.execute("BEGIN IMMEDIATE")
            state=self.store.get(task_id)
            if state.status not in {"interrupted","cancelled","failed"}:
                raise RecoveryError("Resolve only after task interruption, never while active")
            row=self.store._db.execute("UPDATE task_operations SET status='resolved',resolution=? WHERE operation_id=? AND task_id=? AND status='unknown'",
                                      (resolution,operation_id,task_id))
            if not row.rowcount:
                raise RecoveryError("Unknown operation or already resolved")
            self.store._event(task_id,"operation_resolved",{"operation_id":operation_id,"resolution":resolution})

    def tool_started(self, task_id, call_id, tool, arguments, read_only):
        with self.store._lock,self.store._db:
            self.store._db.execute("BEGIN IMMEDIATE")
            self.guard(task_id, _ATTEMPT.get())
            state=self.store.get(task_id)
            if state.status != "running":
                raise RecoveryError("Task is not executing; refusing new tool side effects")
            operation_id=uuid.uuid4().hex
            self.store._db.execute("INSERT INTO task_operations VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (operation_id,task_id,state.attempt_id,call_id,tool,json.dumps(arguments,ensure_ascii=True,sort_keys=True),int(read_only),"running","",self.clock(),""))
            return operation_id

    def tool_finished(self, task_id, operation_id, result):
        with self.store._lock,self.store._db:
            self.store._db.execute("BEGIN IMMEDIATE")
            self.guard(task_id, _ATTEMPT.get())
            self.store._db.execute("UPDATE task_operations SET status=?,result=? WHERE operation_id=? AND status='running'",
                ("failed" if result.is_error else "succeeded",str(result),operation_id))

    def close(self):
        self._stop.set()
        if self._thread:
            self._thread.join(1)
        with self.store._lock,self.store._db:
            self.store._db.execute("UPDATE task_runs SET status='stopped',lease_until=0 WHERE run_id=?",(self.run_id,))
