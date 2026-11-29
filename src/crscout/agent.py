"""The hand-written model → tool → model loop."""

import json
from time import perf_counter

from .git import GitSnapshot
from .model import Model, ModelError
from .review import Report, collect_findings, initial_messages
from .tools import TOOL_SCHEMAS, execute_tool


def remember_evidence(visible: dict[str, dict[int, str]], result: dict) -> None:
    """Track the head lines the model actually received."""
    for entry in result.get("lines", ()):
        visible.setdefault(result["path"], {})[entry["line"]] = entry["text"]
    for entry in result.get("matches", ()):
        visible.setdefault(entry["path"], {})[entry["line"]] = entry["text"]


def run_review(
    snapshot: GitSnapshot,
    model: Model,
    *,
    mode: str,
    intent: str | None = None,
    max_tool_calls: int = 8,
) -> Report:
    if mode not in ("agent", "diff-only") or max_tool_calls < 0:
        raise ValueError("Expected a supported review mode and a nonnegative tool budget.")

    started = perf_counter()
    report = Report(mode, model.name, snapshot.base, snapshot.head, snapshot.merge_base)
    messages = initial_messages(snapshot, intent)
    visible = {path: lines.copy() for path, lines in snapshot.diff_lines.items()}
    remaining = max_tool_calls

    while True:
        enabled = mode == "agent" and remaining > 0
        if mode == "agent" and remaining == 0:
            report.partial("Tool budget exhausted. The final request has no tools.")

        report.model_requests += 1
        try:
            turn = model.complete(messages, TOOL_SCHEMAS if enabled else [])
        except ModelError as exc:
            report.partial(str(exc))
            break

        if not turn.calls:
            if turn.finish_reason == "stop":
                collect_findings(report, turn.content, snapshot, visible)
            else:
                report.partial("Model did not finish with a final review.")
            break
        if not enabled or turn.finish_reason not in ("tool_calls", "stop"):
            report.partial("Model returned tool calls outside a valid tool round.")
            break

        # Preserve the assistant's calls before appending one response per call ID.
        messages.append({
            "role": "assistant",
            "content": turn.content,
            "tool_calls": [call.message_part() for call in turn.calls],
        })
        for call in turn.calls:
            if remaining:
                remaining -= 1  # A rejected request consumes the same budget as a valid call.
                result = execute_tool(snapshot, call)
                status = "error" if "error" in result else "ok"
                remember_evidence(visible, result)
            else:
                result = {"error": "Tool budget exhausted."}
                status = "skipped"

            messages.append({
                "role": "tool",
                "tool_call_id": call.id,
                "content": json.dumps(result, ensure_ascii=True),
            })
            report.trace.append({
                "round": report.model_requests,
                "id": call.id,
                "tool": call.name,
                "arguments": call.arguments[:240],
                "status": status,
                "detail": result.get("error") or f"{len(result.get('lines', result.get('matches', [])))} lines",
            })

    report.elapsed_ms = round((perf_counter() - started) * 1000)
    return report
