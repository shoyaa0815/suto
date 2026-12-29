"""Public tool-call status projected from the durable runtime trace."""

import json
import re


TOOL_NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_.-]{0,127}")
TERMINAL_EVENTS = {"agent.completed", "agent.failed", "agent.cancelled", "agent.waiting_for_approval"}


def tool_activity(events: list[dict], *, active: bool) -> list[dict]:
    calls = {}
    ended_runs = set()
    for event in events:
        kind = event["event_type"]
        if kind in TERMINAL_EVENTS:
            ended_runs.add(event["run_id"])
            continue
        call_id = event["tool_call_id"]
        if not call_id:
            continue
        if kind == "tool.started":
            name = json.loads(event["data"]).get("tool_name")
            if isinstance(name, str) and TOOL_NAME.fullmatch(name):
                calls[call_id] = (event["run_id"], name, "running")
        elif call_id in calls:
            run_id, name, _ = calls[call_id]
            calls[call_id] = (run_id, name, "completed" if kind == "tool.completed" else "failed")

    return [
        {
            "id": call_id,
            "name": name,
            "status": "stopped" if status == "running" and (not active or run_id in ended_runs) else status,
        }
        for call_id, (run_id, name, status) in calls.items()
    ]
