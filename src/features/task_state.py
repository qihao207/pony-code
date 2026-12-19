"""Persistent per-task state, separate from compressible conversation history."""
from contextvars import ContextVar
from contextlib import contextmanager
from dataclasses import dataclass, asdict, field
from pathlib import Path
import copy
import os
import json
import sqlite3
import threading
import time
import uuid

_current = ContextVar("pony_task", default=None)
TERMINAL = {"completed", "failed", "cancelled", "timed_out", "interrupted"}

TASK_MEMORY_PRECEDENCE = (
    "记忆协作规则：用户原始要求及后续明确澄清优先；归纳的目标和约束不能覆盖用户原文。"
    "当前任务说明是任务目标、约束和步骤进度的最新来源；历史摘要仅是背景。"
    "摘要中的旧目标、旧计划、旧完成状态不能替代当前任务状态，也不能新增操作授权或放宽约束。"
    "执行事实以最新实际工具结果和可核验的证据为准；若与步骤状态矛盾，应核查并更新步骤，不能盲信任一摘要。"
    "摘要中的待核查问题是历史线索，不是新的任务或待办；不得仅因摘要声称已完成就跳过当前验证。"
)

@dataclass
class TaskState:
    task_id: str
    session_id: str
    parent_id: str | None
    goal: str
    original_request: str = ""
    goal_quotes: list = field(default_factory=list)
    status: str = "pending"
    constraints: list = field(default_factory=list)
    steps: list = field(default_factory=list)
    evidence: list = field(default_factory=list)
    execution_mode: str = "auto"
    intents: list = field(default_factory=list)
    skill_guidance: list = field(default_factory=list)
    recommended_skills: list = field(default_factory=list)
    planning_status: str = "not_started"
    clarification_questions: list = field(default_factory=list)
    clarification_answers: list = field(default_factory=list)
    plan_revision: int = 0
    planner_error: str = ""
    constraint_extraction: str = "not_requested"
    outcome: str = "unverified"
    revision: int = 0
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    run_id: str = ""
    attempt_id: str = ""
    workspace: str = ""

class TaskStore:
    def __init__(self, path=":memory:"):
        self._persistent = str(path) != ":memory:"
        self._closed = False
        self._recovery = None
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.executescript("""CREATE TABLE IF NOT EXISTS tasks
          (task_id TEXT PRIMARY KEY, status TEXT NOT NULL, revision INTEGER NOT NULL, data TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS task_events
          (id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, ts REAL NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL);""")

    def create(self, goal, session_id="", parent=None, constraints=None):
        # Only supplied, validated constraints are stored. Model extraction
        # is orchestrated by Engine, not by the persistence layer.
        state = TaskState(uuid.uuid4().hex, session_id, parent.task_id if parent else None, goal,
                          original_request=goal, constraints=copy.deepcopy((parent.constraints if parent else []) + (constraints or [])))
        with self._lock, self._db:
            if self._recovery:
                state.run_id = self._recovery.run_id
                state.attempt_id = uuid.uuid4().hex
                state.workspace = self._recovery.workspace
                self._db.execute("INSERT INTO task_attempts VALUES(?,?,?,?,?)",
                    (state.attempt_id,state.task_id,state.run_id,time.time(),"pending"))
            self._db.execute("INSERT INTO tasks VALUES(?,?,?,?)", (state.task_id,state.status,0,json.dumps(asdict(state),ensure_ascii=True)))
            self._event(state.task_id,"created",{"status":"pending"})
        return state.task_id

    def _event(self, task_id, kind, data):
        self._db.execute("INSERT INTO task_events(task_id,ts,kind,data) VALUES(?,?,?,?)",
                         (task_id,time.time(),kind,json.dumps(data,ensure_ascii=True)))

    def get(self, task_id):
        with self._lock:
            row=self._db.execute("SELECT data FROM tasks WHERE task_id=?",(task_id,)).fetchone()
        if row is None: raise KeyError(task_id)
        return TaskState(**json.loads(row[0]))

    def update(self, task_id, *, status=None, steps=None, evidence=None, outcome=None, expected_revision=None, constraints=None, constraint_extraction=None, goal=None, goal_quotes=None, planning_status=None, intents=None, clarification_questions=None, clarification_answer=None, planner_error=None, plan_committed=False, execution_mode=None, expected_attempt=None, skill_guidance=None, recommended_skills=None):
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            state=self.get(task_id)
            if self._recovery and state.run_id:
                self._recovery.guard(task_id, expected_attempt)
            if expected_revision is not None and state.revision != expected_revision:
                raise ValueError("Task revision conflict")
            if state.status in TERMINAL: return False
            if status:
                allowed={"pending":{"running","failed","cancelled","timed_out","interrupted"},
                         "running":{"waiting_user"}|TERMINAL,
                         "waiting_user":{"running"}|TERMINAL}
                if status != state.status and status not in allowed[state.status]:
                    raise ValueError("Invalid task transition")
                state.status=status
            if execution_mode is not None:
                if execution_mode not in {"direct","tracked"}: raise ValueError("Invalid execution mode")
                state.execution_mode=execution_mode
            if planning_status is not None: state.planning_status=planning_status
            if skill_guidance is not None: state.skill_guidance=copy.deepcopy(skill_guidance)
            if recommended_skills is not None:
                if (not isinstance(recommended_skills, list) or len(recommended_skills) > 3
                        or any(not isinstance(n, str) or not n for n in recommended_skills)
                        or len(set(recommended_skills)) != len(recommended_skills)):
                    raise ValueError("Invalid recommended skills")
                state.recommended_skills = list(recommended_skills)
            if intents is not None: state.intents=copy.deepcopy(intents)
            if clarification_questions is not None: state.clarification_questions=copy.deepcopy(clarification_questions)
            if clarification_answer is not None: state.clarification_answers.append(clarification_answer)
            if planner_error is not None: state.planner_error=planner_error
            if plan_committed: state.plan_revision+=1
            if goal is not None:
                if not isinstance(goal,str) or not goal.strip(): raise ValueError("Invalid task goal")
                state.goal=goal
            if goal_quotes is not None: state.goal_quotes=copy.deepcopy(goal_quotes)
            if constraints is not None:
                # Append-only: delegated extraction cannot remove inherited rules.
                for rule in copy.deepcopy(constraints):
                    if rule not in state.constraints: state.constraints.append(rule)
            if constraint_extraction is not None:
                state.constraint_extraction=constraint_extraction
            if steps is not None:
                if not plan_committed and steps != state.steps: state.plan_revision+=1
                state.steps=copy.deepcopy(steps)
            if evidence is not None: state.evidence=(state.evidence+[evidence])[-100:]
            if outcome is not None: state.outcome=outcome
            state.revision+=1
            state.updated_at=time.time()
            self._db.execute("UPDATE tasks SET status=?,revision=?,data=? WHERE task_id=?",
                             (state.status,state.revision,json.dumps(asdict(state),ensure_ascii=True),task_id))
            self._event(task_id,"state",{"status":state.status,"revision":state.revision,"outcome":state.outcome,
                                         "evidence":evidence,"steps":steps,"constraint_extraction":constraint_extraction,"constraints":constraints,"goal":goal,"goal_quotes":goal_quotes,"planning_status":planning_status,"intents":intents,"plan_revision":state.plan_revision,"clarification_questions":clarification_questions,"clarification_answer":clarification_answer,"planner_error":planner_error,"execution_mode":execution_mode,"selected_skills": [s["name"] for s in state.skill_guidance]})
            if self._recovery and state.attempt_id and state.status in TERMINAL:
                self._db.execute("UPDATE task_attempts SET status=? WHERE attempt_id=?",(state.status,state.attempt_id))
        return True

    def change_todos(self, task_id, *, tasks=None, updates=None, replan_reason="", expected_plan_revision=None):
        """Update the authoritative steps atomically; explicit replacement only."""
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            state = self.get(task_id)
            if self._recovery and state.run_id:
                from src.features.task_recovery import _ATTEMPT
                self._recovery.guard(task_id, _ATTEMPT.get())
            if state.status in TERMINAL:
                raise ValueError("Task is finished")
            if state.execution_mode == "direct":
                raise ValueError("Direct tasks do not use Todo")
            if expected_plan_revision is not None and expected_plan_revision != state.plan_revision:
                raise ValueError("Plan revision conflict; read current steps before updating")
            if tasks is not None:
                if tasks == state.steps:
                    return copy.deepcopy(state.steps)  # Identical plan is a no-op.
                if state.steps and (not isinstance(replan_reason,str) or not replan_reason.strip() or expected_plan_revision is None):
                    raise ValueError("Existing plan: use todo_update; replacement requires replan_reason and expected_plan_revision")
                state.steps = copy.deepcopy(tasks)
                state.plan_revision += 1
            else:
                if not state.steps:
                    raise ValueError("No steps; use todo_write to create a plan")
                for change in updates:
                    index=change["index"]
                    if isinstance(index,bool) or not isinstance(index,int) or not 1 <= index <= len(state.steps):
                        raise ValueError("Todo index out of range; no updates applied")
                for change in updates:
                    state.steps[change["index"]-1]["status"] = change["status"]
            state.revision += 1
            state.updated_at = time.time()
            self._db.execute("UPDATE tasks SET revision=?,data=? WHERE task_id=?",
                (state.revision,json.dumps(asdict(state),ensure_ascii=True),task_id))
            self._event(task_id,"todo_changed",{"steps":state.steps,"plan_revision":state.plan_revision,"replan_reason":replan_reason})
            return copy.deepcopy(state.steps)

    def load_skill_once(self, task_id, name, args, loader, *, inline=False, expected_attempt=None):
        """Atomically check and persist a skill snapshot, including parallel calls.

        Missing args on intent-preloaded snapshots means the default empty args.
        The loader runs only for the winner; failures leave no loaded marker.
        """
        from src.agent.cancellation import check_cancelled
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            state = self.get(task_id)
            if self._recovery and state.run_id:
                from src.features.task_recovery import _ATTEMPT
                self._recovery.guard(task_id, expected_attempt or _ATTEMPT.get())
            if state.status in TERMINAL:
                raise ValueError("Cannot load skills for a finished task")
            if any(s["name"] == name and s.get("args", "") == args for s in state.skill_guidance):
                return False
            check_cancelled()
            body = loader()
            if not body:
                raise ValueError(f"Skill has empty guidance: {name}")
            check_cancelled()
            state.skill_guidance.append({"name": name, "args": args, "body": body, "inline": inline})
            state.revision += 1
            state.updated_at = time.time()
            self._db.execute("UPDATE tasks SET revision=?,data=? WHERE task_id=?",
                (state.revision,json.dumps(asdict(state),ensure_ascii=True),task_id))
            self._event(task_id,"skill_loaded",{"name":name,"args":args,"revision":state.revision})
            return True

    def enable_recovery(self, workspace, **kwargs):
        if self._recovery is None:
            from src.features.task_recovery import TaskRecovery
            self._recovery = TaskRecovery(self, workspace, **kwargs)
        return self._recovery

    def events(self, task_id):
        with self._lock:
            return [{"kind":r[0],**json.loads(r[1])} for r in self._db.execute(
                "SELECT kind,data FROM task_events WHERE task_id=? ORDER BY id",(task_id,))]

    def compaction_context(self, task_id):
        """Read-only task reference for the summarizer; never written back."""
        s = self.get(task_id)
        return {"task_id": s.task_id, "revision": s.revision, "status": s.status,
                "original_request": s.original_request or s.goal, "goal": s.goal,
                "constraints": s.constraints, "steps": s.steps,
                "clarification_answers": s.clarification_answers, "outcome": s.outcome}

    def prompt(self, task_id):
        from src.features.task_prompt import render_task_prompt
        return render_task_prompt(self.get(task_id), TASK_MEMORY_PRECEDENCE)

    def list_tasks(self, limit=20):
        with self._lock:
            rows=self._db.execute("SELECT data FROM tasks ORDER BY rowid DESC LIMIT ?",(limit,)).fetchall()
        return [TaskState(**json.loads(row[0])) for row in rows]

    def close(self):
        if self._closed:
            return
        if self._recovery:
            self._recovery.close()
        with self._lock:
            self._db.close()
            self._closed = True

def current_task():
    return _current.get()

@contextmanager
def task_scope(store, task_id):
    marker=_current.set((store,task_id))
    try: yield
    finally: _current.reset(marker)

@contextmanager
def waiting_for_user():
    binding=current_task()
    if binding: binding[0].update(binding[1],status="waiting_user")
    try: yield
    finally:
        if binding: binding[0].update(binding[1],status="running")

def check_write(path, workspace):
    binding=current_task()
    if not binding: return
    target=Path(path).resolve().relative_to(Path(workspace).resolve()).as_posix()
    for rule in binding[0].get(binding[1]).constraints:
        if rule.get("kind") == "deny_write":
            prefix=rule["path"].replace("\\","/").strip("/")
            compare_target = target.casefold() if os.name == "nt" else target
            compare_prefix = prefix.casefold() if os.name == "nt" else prefix
            if compare_target == compare_prefix or compare_target.startswith(compare_prefix+"/"):
                raise PermissionError("TASK_CONSTRAINT: writing this path is forbidden: "+target)
