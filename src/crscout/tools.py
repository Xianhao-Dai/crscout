"""Two bounded, read-only tools for a single committed Git snapshot."""

import json
import os
from collections.abc import Iterable, Iterator
from typing import Any

from .git import GitError, GitSnapshot, _git, _text
from .model import Message, ToolCall

_READ_LIMIT = 80
_MATCH_LIMIT = 30
_LINE_CHARS = 800
_RESULT_CHARS = 12_000

TOOL_SCHEMAS: list[Message] = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read an inclusive, 1-based line range from a file at the reviewed head.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Exact repository-relative path"},
                    "start_line": {"type": "integer", "minimum": 1},
                    "end_line": {"type": "integer", "minimum": 1},
                },
                "required": ["path", "start_line", "end_line"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_symbol",
            "description": "Find whole-word references to a literal symbol at the reviewed head.",
            "parameters": {
                "type": "object",
                "properties": {"symbol": {"type": "string"}},
                "required": ["symbol"],
                "additionalProperties": False,
            },
        },
    },
]


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate tool arguments.")
    return result


def _bounded(rows: Iterable[Message], limit: int) -> tuple[list[Message], bool]:
    result = []
    chars = 0
    omitted = False
    for row in rows:
        cost = len(row["text"]) + len(row.get("path", ""))
        if len(row["text"]) > _LINE_CHARS:
            omitted = True
            continue
        if len(result) == limit or chars + cost > _RESULT_CHARS:
            return result, True
        result.append(row)
        chars += cost
    return result, omitted


def _read_file(snapshot: GitSnapshot, path: Any, start_line: Any, end_line: Any) -> Message:
    if not isinstance(path, str) or not 1 <= len(path) <= 4096:
        raise ValueError("Provide an exact repository-relative path.")
    if type(start_line) is not int or type(end_line) is not int or not 1 <= start_line <= end_line:
        raise ValueError("Use a positive inclusive range with start_line <= end_line.")

    lines = snapshot.file_lines(path)
    if start_line > len(lines):
        raise ValueError(f"File has {len(lines)} lines. Choose an existing start_line.")
    requested_end = min(end_line, len(lines))
    end = min(requested_end, start_line + _READ_LIMIT - 1)
    rows = ({"line": line, "text": lines[line - 1]} for line in range(start_line, end + 1))
    result, truncated = _bounded(rows, _READ_LIMIT)
    output: Message = {"path": path, "lines": result}
    if truncated or end < requested_end:
        output["truncated"] = True
    return output


def _grep_rows(data: bytes, head: str) -> Iterator[Message]:
    prefix = f"{head}:".encode("ascii")
    cursor = 0
    while cursor < len(data):
        path_end = data.find(b"\0", cursor)
        line_end = data.find(b"\0", path_end + 1)
        text_end = data.find(b"\n", line_end + 1)
        if min(path_end, line_end, text_end) < 0 or not data.startswith(prefix, cursor):
            raise GitError("Cannot read the search results returned by Git.")
        yield {
            "path": os.fsdecode(data[cursor + len(prefix) : path_end]),
            "line": int(data[path_end + 1 : line_end]),
            "text": _text(data[line_end + 1 : text_end]),
        }
        cursor = text_end + 1


def _search_symbol(snapshot: GitSnapshot, symbol: Any) -> Message:
    if not isinstance(symbol, str) or not 1 <= len(symbol) <= 128 or any(
        char.isspace() or char == "\0" for char in symbol
    ):
        raise ValueError("Provide a short literal symbol without whitespace.")
    try:
        data = _git(
            snapshot.repo,
            "grep",
            "--no-color",
            "--no-column",
            "--no-textconv",
            "--no-recurse-submodules",
            "--full-name",
            "--line-number",
            "--null",
            "-I",
            "--fixed-strings",
            "--word-regexp",
            "--max-count",
            str(_MATCH_LIMIT + 1),
            "-e",
            symbol,
            snapshot.head,
            "--",
            ok_codes=(0, 1),
            attr_source=snapshot.head,
        )
    except GitError as exc:
        raise GitError("Search failed at head. Check that the repository has the reviewed commit.") from exc
    matches, truncated = _bounded(_grep_rows(data, snapshot.head), _MATCH_LIMIT)
    return {"matches": matches, "truncated": truncated}


def execute_tool(snapshot: GitSnapshot, call: ToolCall) -> Message:
    if call.name not in ("read_file", "search_symbol"):
        return {"error": "Unknown tool. Use read_file or search_symbol."}
    try:
        if len(call.arguments) > 8192:
            raise ValueError("Tool arguments exceed 8192 characters.")
        args = json.loads(call.arguments, object_pairs_hook=_unique_object)
        if call.name == "read_file":
            if not isinstance(args, dict) or args.keys() != {"path", "start_line", "end_line"}:
                raise ValueError("Pass exactly path, start_line, and end_line to read_file.")
            return _read_file(snapshot, args["path"], args["start_line"], args["end_line"])
        if not isinstance(args, dict) or args.keys() != {"symbol"}:
            raise ValueError("Pass exactly one symbol to search_symbol.")
        return _search_symbol(snapshot, args["symbol"])
    except (TypeError, RecursionError, json.JSONDecodeError):
        return {"error": "Tool arguments must be a valid JSON object."}
    except UnicodeError:
        return {"error": "Tool arguments contain characters Git cannot read."}
    except OSError:
        return {"error": "Could not start Git. Check that Git is available on PATH."}
    except ValueError as exc:
        return {"error": str(exc)[:240]}
