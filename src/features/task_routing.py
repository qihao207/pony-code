"""Bounded task references for intent routing; never grants recovery permission."""
import json


def recent_candidates(store, workspace, limit=5):
    return [s for s in store.list_tasks(100)
            if s.parent_id is None and s.workspace == workspace and s.attempt_id
            and s.status in {"cancelled", "failed", "interrupted"}][:limit]


def describe_candidate(state):
    return {
        "task_id": state.task_id, "revision": state.revision,
        "goal": state.goal[:600], "original_request": state.original_request[:1200],
        "status": state.status, "outcome": state.outcome,
        "steps": [{"subject": str(s.get("subject", ""))[:200], "status": s.get("status")}
                  for s in state.steps[:10]],
        "constraints": [{"kind": c.get("kind"), "text": str(c.get("text", ""))[:300],
                         "path": str(c.get("path", ""))[:300]} for c in state.constraints[:8]],
        "recent_tools": [{"tool": e.get("tool"), "is_error": e.get("is_error")}
                         for e in state.evidence[-3:]],
    }


def validate_route(plan, request, candidates, *, required=True):
    route = plan.get("task_route")
    if route is None:
        if required:
            raise ValueError("Task routing decision is required")
        return {"action": "new_task", "task_id": None}
    if not isinstance(route, dict) or set(route) != {"action", "task_id", "reason", "authorization_quote"}:
        raise ValueError("Invalid task routing fields")
    action, target = route["action"], route["task_id"]
    if action not in {"new_task", "query_task", "resume_task", "clarify"}:
        raise ValueError("Unknown task routing action")
    if not isinstance(route["reason"], str) or not 1 <= len(route["reason"].strip()) <= 500:
        raise ValueError("Routing reason is required")
    quote = route["authorization_quote"]
    if not isinstance(quote, str) or len(quote) > 4000:
        raise ValueError("Invalid routing quote")
    if action in {"query_task", "resume_task"}:
        if not isinstance(target, str) or target not in {s["task_id"] for s in candidates}:
            raise ValueError("Routing target must be a provided task candidate")
        if not quote.strip() or quote not in request:
            raise ValueError("Routing authorization must quote the current user request")
        if plan["needs_clarification"]:
            raise ValueError("Ambiguous routing must clarify before reading or resuming")
    elif target is not None:
        raise ValueError("New tasks and clarification cannot select an old task")
    if action == "clarify" and not plan["needs_clarification"]:
        raise ValueError("Routing clarification requires questions")
    if action != "new_task" and (plan["todos"] or plan.get("recommended_skills")):
        raise ValueError("Old-task routing cannot replace its plan or load new skills")
    return route


def status_report(store, recovery, task_id):
    from dataclasses import asdict
    state = store.get(task_id)
    payload = asdict(state)
    payload["evidence"] = state.evidence[-5:]
    operations = recovery.operations(task_id, family=True)
    payload["operations"] = [{k: (v[:1000] if isinstance(v, str) and k in {"result", "arguments"} else v)
                              for k, v in op.items()} for op in operations[-20:]]
    payload["operation_count"] = len(operations)
    return ("任务状态查询（仅查询，未恢复执行）：\n" + json.dumps(payload, ensure_ascii=False, indent=2) +
            "\n运行中或 unknown 的操作不代表没有副作用，恢复前需核查。")
