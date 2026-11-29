import json
import subprocess
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from crscout.agent import run_review
from crscout.git import GitSnapshot
from crscout.model import ModelError, ToolCall, Turn


class ScriptedModel:
    name = "test-script"

    def __init__(self, *turns):
        self.turns = iter(turns)
        self.requests = []

    def complete(self, messages, tools):
        self.requests.append((deepcopy(messages), deepcopy(tools)))
        turn = next(self.turns)
        if isinstance(turn, Exception):
            raise turn
        return turn


def finding(*, line=2, evidence_path="paginator.py", evidence_line=2):
    return {
        "status": "needs_confirmation",
        "title": "Page one may be missing",
        "path": "paginator.py",
        "line": line,
        "trigger": "A caller needs all pages.",
        "consequence": "The first page is skipped.",
        "evidence": [
            {"path": evidence_path, "line": evidence_line, "reason": "The starting page is two."}
        ],
        "question": "Was page one fetched upstream?",
    }


def final_turn(*findings):
    return Turn(json.dumps({"findings": findings}))


class ReviewTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.repo = Path(workspace.name)
        self.git("init", "-b", "main")
        self.git("config", "user.name", "CRScout Test")
        self.git("config", "user.email", "test@example.com")
        self.write("paginator.py", "def fetch():\n    start_page = 1\n    return start_page\n")
        self.write("caller.py", "from paginator import fetch\nresult = fetch()\n")
        self.commit("base")
        self.git("checkout", "-b", "change")
        self.write("paginator.py", "def fetch():\n    start_page = 2\n    return start_page\n")
        self.commit("change")
        self.head = self.git("rev-parse", "HEAD")
        self.git("checkout", "main")
        self.write("base_only.py", "base_branch_only = True\n")
        self.commit("advance base independently")
        self.write("paginator.py", "dirty worktree\n")

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.repo), *args], stderr=subprocess.PIPE, text=True
        ).strip()

    def write(self, path, text):
        (self.repo / path).write_text(text, encoding="utf-8")

    def commit(self, message):
        self.git("add", ".")
        self.git("commit", "-m", message)

    def snapshot(self):
        return GitSnapshot.open(self.repo, "main", "change")

    def test_snapshot_is_committed_merge_base_diff(self):
        snapshot = self.snapshot()
        self.assertEqual(snapshot.head, self.head)
        self.assertEqual(snapshot.base, self.git("rev-parse", "main"))
        self.assertEqual(snapshot.merge_base, self.git("rev-parse", "main^"))
        self.assertIn("+    start_page = 2", snapshot.diff)
        self.assertNotIn("base_only.py", snapshot.diff)
        self.assertNotIn("dirty worktree", snapshot.diff)
        self.assertEqual(snapshot.file_lines("paginator.py")[1], "    start_page = 2")

    def test_baseline_makes_one_request_and_verifies_visible_evidence(self):
        model = ScriptedModel(final_turn(finding()))
        result = run_review(self.snapshot(), model, mode="diff-only", intent="Review pagination.")
        self.assertEqual(result.status, "complete")
        self.assertEqual(result.findings[0]["evidence"][0]["code"], "    start_page = 2")
        self.assertEqual(len(model.requests), 1)
        self.assertEqual(model.requests[0][1], [])
        self.assertEqual(json.loads(model.requests[0][0][1]["content"])["intent"], "Review pagination.")

    def test_baseline_rejects_unseen_evidence_and_nonchanged_anchors(self):
        model = ScriptedModel(final_turn(finding(evidence_path="caller.py"), finding(line=3)))
        result = run_review(self.snapshot(), model, mode="diff-only")
        self.assertEqual(result.status, "partial")
        self.assertEqual(result.findings, [])
        self.assertEqual(len(result.notes), 2)

    def test_agent_searches_then_reads_head_and_returns_a_final_review(self):
        self.write("caller.py", "working tree changes\n")
        model = ScriptedModel(
            Turn(calls=(ToolCall("search", "search_symbol", '{"symbol":"fetch"}'),)),
            Turn(calls=(ToolCall("read", "read_file",
                                 '{"path":"caller.py","start_line":1,"end_line":2}'),)),
            final_turn(finding(evidence_path="caller.py", evidence_line=2)),
        )
        baseline = ScriptedModel(final_turn())
        snapshot = self.snapshot()
        result = run_review(snapshot, model, mode="agent", intent="Check callers.")
        run_review(snapshot, baseline, mode="diff-only", intent="Check callers.")
        self.assertEqual(model.requests[0][0], baseline.requests[0][0])
        self.assertEqual(len(model.requests[0][1]), 2)
        self.assertEqual(result.status, "complete")
        self.assertEqual(result.model_requests, 3)
        self.assertEqual([item["id"] for item in result.trace], ["search", "read"])
        self.assertEqual(result.findings[0]["evidence"][0]["code"], "result = fetch()")
        search_messages, _ = model.requests[1]
        self.assertEqual(search_messages[-2]["tool_calls"][0]["id"], "search")
        self.assertEqual(search_messages[-1]["tool_call_id"], "search")
        self.assertIn('"path": "caller.py"', search_messages[-1]["content"])
        read_messages, _ = model.requests[2]
        self.assertEqual(read_messages[-1]["tool_call_id"], "read")
        self.assertNotIn("working tree changes", read_messages[-1]["content"])

    def test_bad_arguments_count_and_over_budget_calls_receive_errors(self):
        model = ScriptedModel(
            Turn(calls=(
                ToolCall("bad", "read_file", '{"path":"../caller.py"}'),
                ToolCall("extra", "search_symbol", '{"symbol":"fetch"}'),
            )),
            final_turn(finding()),
        )
        result = run_review(self.snapshot(), model, mode="agent", max_tool_calls=1)
        self.assertEqual(result.status, "partial")
        self.assertEqual(len(result.findings), 1)
        self.assertEqual([item["status"] for item in result.trace], ["error", "skipped"])
        messages, tools = model.requests[1]
        self.assertEqual(tools, [])
        self.assertEqual([message["tool_call_id"] for message in messages[-2:]], ["bad", "extra"])
        self.assertTrue(all("error" in json.loads(message["content"]) for message in messages[-2:]))

    def test_request_failure_is_partial(self):
        model = ScriptedModel(ModelError("Model request timed out."))
        result = run_review(self.snapshot(), model, mode="agent")
        self.assertEqual(result.status, "partial")
        self.assertEqual(result.model_requests, 1)
        self.assertEqual(result.notes, ["Model request timed out."])
