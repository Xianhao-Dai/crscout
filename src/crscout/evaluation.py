"""Build small Git cases and score both modes against case-specific expectations."""

import json
import os
import re
import subprocess
from dataclasses import asdict
from hashlib import sha256
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .agent import run_review
from .git import GitSnapshot
from .model import Message, Model, ToolCall, Turn
from .review import Report

_MODES = ("diff-only", "agent")


def case_ids() -> tuple[str, ...]:
    recipes = files("crscout").joinpath("cases")
    return tuple(sorted(entry.name[:-5] for entry in recipes.iterdir() if entry.name.endswith(".json")))


def _load_case(case_id: str) -> dict[str, Any]:
    if case_id not in case_ids():
        raise ValueError(f"Unknown case {case_id!r}. Choose from {', '.join(case_ids())}.")
    recipe = files("crscout").joinpath("cases", f"{case_id}.json")
    return json.loads(recipe.read_text(encoding="utf-8"))


def _git(repo: Path, *args: str) -> None:
    # Git callers such as hooks can export paths for a different repository.
    local_paths = {
        "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    }
    env = {
        **{key: value for key, value in os.environ.items() if key not in local_paths},
        "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+00:00",
        "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+00:00",
        "GIT_AUTHOR_NAME": "CRScout Fixture",
        "GIT_COMMITTER_NAME": "CRScout Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    }
    try:
        subprocess.run(
            [
                "git", "-C", str(repo), "-c", "commit.gpgSign=false",
                "-c", f"core.hooksPath={os.devnull}", "-c", "core.autocrlf=false",
                "-c", f"core.attributesFile={os.devnull}", *args,
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
    except subprocess.CalledProcessError as exc:
        raise ValueError(f"Could not build sample Git repo: {exc.stderr.strip()}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Git timed out while building sample repo.") from exc


def _write_sources(repo: Path, sources: dict[str, list[str] | None]) -> None:
    for name, lines in sources.items():
        path = (repo / name).resolve()
        if path == repo or not path.is_relative_to(repo) or ".git" in path.relative_to(repo).parts:
            raise ValueError(f"Invalid case file path: {name!r}.")
        if lines is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        source = "\n".join(lines) + ("\n" if lines else "")
        path.write_text(source, encoding="utf-8", newline="\n")


def generate_sample(case_id: str, path: Path) -> Path:
    return _generate_sample(_load_case(case_id), path)


def _generate_sample(case: dict[str, Any], path: Path) -> Path:
    repo = path.resolve()
    repo.mkdir(parents=True, exist_ok=True)
    if any(repo.iterdir()):
        raise ValueError(f"Sample destination must be empty: {repo}")
    _git(repo, "init", "--quiet", "--template=", "--object-format=sha1", "-b", "main")
    _write_sources(repo, case["before"])
    _git(repo, "add", "--force", "--all", "--", ".")
    _git(repo, "commit", "--quiet", "--allow-empty", "-m", "Add sample base")
    _git(repo, "switch", "--quiet", "-c", "review")
    _write_sources(repo, case["after"])
    _git(repo, "add", "--force", "--all", "--", ".")
    _git(repo, "commit", "--quiet", "--allow-empty", "-m", "Apply sample change")
    return repo


def _matches(item: dict[str, Any], rule: dict[str, Any]) -> bool:
    if any(item[key] != rule[key] for key in ("status", "path", "line")):
        return False
    ranges = rule["evidence_ranges"]
    if not any(
        entry["path"] in ranges
        and ranges[entry["path"]][0] <= entry["line"] <= ranges[entry["path"]][1]
        for entry in item["evidence"]
    ):
        return False
    return all(
        re.search(
            check["pattern"],
            " ".join(item[field] for field in check["fields"]),
            re.IGNORECASE,
        )
        for check in rule.get("text_checks", ())
    )


def _score(report: Report, expected: list[dict[str, Any]]) -> dict[str, int]:
    metrics = {
        "valid_findings": 0,
        "misses": 0,
        "false_positives": 0,
        "valid_questions": 0,
        "missed_questions": 0,
        "unexpected_questions": 0,
        "partial_reviews": int(report.status == "partial"),
        "elapsed_ms": report.elapsed_ms,
    }
    pending = expected.copy()
    for item in report.findings:
        match = next((i for i, rule in enumerate(pending) if _matches(item, rule)), None)
        confirmed = item["status"] == "confirmed"
        if match is None:
            metrics["false_positives" if confirmed else "unexpected_questions"] += 1
        else:
            pending.pop(match)
            metrics["valid_findings" if confirmed else "valid_questions"] += 1
    for rule in pending:
        metrics["misses" if rule["status"] == "confirmed" else "missed_questions"] += 1
    return metrics


def evaluate(model: Model, *, max_tool_calls: int = 8, case_id: str | None = None) -> dict[str, Any]:
    """Run both modes against the same pinned snapshot and intent for each case."""
    selected = case_ids() if case_id is None else (case_id,)
    cases = []
    with TemporaryDirectory(prefix="crscout-eval-") as directory:
        for name in selected:
            case = _load_case(name)
            repo = _generate_sample(case, Path(directory) / name)
            snapshot = GitSnapshot.open(repo, "main", "HEAD")
            runs = {}
            for mode in _MODES:
                report = run_review(
                    snapshot, model, mode=mode, intent=case["intent"], max_tool_calls=max_tool_calls
                )
                runs[mode] = {
                    "metrics": _score(report, case["expected"]),
                    "report": asdict(report),
                }
            cases.append({
                "id": name,
                "intent": case["intent"],
                "diff_sha256": sha256(snapshot.diff.encode("utf-8")).hexdigest(),
                "expected": case["expected"],
                "runs": runs,
            })
    summary = {
        mode: {
            key: sum(case["runs"][mode]["metrics"][key] for case in cases)
            for key in cases[0]["runs"][mode]["metrics"]
        }
        for mode in _MODES
    }
    return {"model": model.name, "max_tool_calls": max_tool_calls, "summary": summary, "cases": cases}


class FakeModel:
    """Scripted pagination reviewer for testing the tool protocol without credentials."""

    name = "pagination-fixture-fake"

    def complete(self, messages: list[Message], tools: list[Message]) -> Turn:
        results = [json.loads(message["content"]) for message in messages if message["role"] == "tool"]
        if not results:
            if tools:
                return self._call("search-1", "search_symbol", {"symbol": "fetch_pages"})
            return self._final()
        last = results[-1]
        if "matches" in last and tools:
            for match in last["matches"]:
                if match["path"] != "paginator.py" and "fetch_pages(fetch_page)" in match["text"]:
                    return self._call(
                        "read-1", "read_file",
                        {"path": match["path"], "start_line": 1, "end_line": 5},
                    )
        if "lines" not in last or any("first_page = fetch_page(1)" in line["text"] for line in last["lines"]):
            return self._final()

        finding = {
            "status": "needs_confirmation",
            "title": "Pagination skips the first page",
            "path": "paginator.py",
            "line": 3,
            "trigger": "The caller runs the paginator with records on page 1.",
            "consequence": "The paginator skips page 1 and omits its records.",
            "evidence": [
                {
                    "path": "paginator.py",
                    "line": 3,
                    "reason": "The pagination cursor now starts at 2.",
                }
            ],
        }
        for line in last["lines"]:
            if "Return every record" in line["text"]:
                finding["status"] = "confirmed"
                finding["evidence"].append({
                    "path": last["path"],
                    "line": line["line"],
                    "reason": "The caller contract requires records from the first page.",
                })
                return self._final(finding)
        finding["question"] = "Has an upstream step already fetched and emitted page 1?"
        return self._final(finding)

    @staticmethod
    def _call(call_id: str, name: str, args: dict[str, Any]) -> Turn:
        return Turn(calls=(ToolCall(call_id, name, json.dumps(args)),), finish_reason="tool_calls")

    @staticmethod
    def _final(*findings: dict[str, Any]) -> Turn:
        return Turn(content=json.dumps({"findings": findings}))
