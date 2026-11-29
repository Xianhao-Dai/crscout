"""The crscout command line."""

import argparse
import json
import math
import sys
from dataclasses import asdict
from pathlib import Path

from .agent import run_review
from .git import GitSnapshot
from .model import OpenAIModel
from .review import Report


def timeout_seconds(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("timeout must be a finite positive number")
    return seconds


def tool_budget(value: str) -> int:
    calls = int(value)
    if calls < 0:
        raise argparse.ArgumentTypeError("tool budget must be nonnegative")
    return calls


def review_options(command: argparse.ArgumentParser) -> None:
    command.add_argument("--timeout", type=timeout_seconds, default=30.0, help="model request timeout in seconds")
    command.add_argument("--max-tool-calls", type=tool_budget, default=8, help="tool attempts per agent review")


def print_review(report: Report) -> None:
    status = "部分审查" if report.status == "partial" else "审查完成"
    print(f"{status} · {report.mode} · {report.model} · {report.elapsed_ms} ms")
    print(f"{report.merge_base[:12]}..{report.head[:12]}")
    if not report.findings:
        print("暂无通过核验的发现。" if report.status == "partial" else "未发现问题。")
    for item in report.findings:
        label = "确认" if item["status"] == "confirmed" else "待确认"
        print(f"\n[{label}] {item['path']}:{item['line']}  {item['title']}")
        print(f"  触发条件 · {item['trigger']}")
        print(f"  实际后果 · {item['consequence']}")
        for evidence in item["evidence"]:
            print(f"  证据 · {evidence['path']}:{evidence['line']}  {evidence['code'].strip()}")
            print(f"    {evidence['reason']}")
        if item.get("question"):
            print(f"  问题 · {item['question']}")
    for note in report.notes:
        print(f"  {note}")
    print(f"模型请求 {report.model_requests} 次 · 工具记录 {len(report.trace)} 条")
    for entry in report.trace:
        print(f"  第 {entry['round']} 轮 · {entry['tool']} · {entry['status']} · {entry['detail']}")


def write_json(value: object, path: Path | None = None) -> None:
    text = json.dumps(value, ensure_ascii=False, indent=2)
    if path is None:
        print(text)
    else:
        path.write_text(text + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    from .evaluation import FakeModel, case_ids, evaluate, generate_sample

    parser = argparse.ArgumentParser(prog="crscout", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    review = commands.add_parser("review", help="review a committed Git diff")
    review.add_argument("--repo", type=Path, default=Path.cwd(), help="Git repository path")
    review.add_argument("--base", default="main")
    review.add_argument("--head", default="HEAD")
    review.add_argument("--mode", choices=("agent", "diff-only"), default="diff-only")
    review.add_argument("--intent", help="one sentence describing the expected behavior")
    review.add_argument("--json", action="store_true", help="emit a JSON review including its trace")
    review.add_argument("--trace", type=Path, help="save the tool trace to a JSON file")
    review_options(review)

    sample = commands.add_parser("sample", help="create an example Git repository")
    sample.add_argument("case", choices=case_ids())
    sample.add_argument("--output", type=Path, required=True, help="new repository directory")

    evaluation = commands.add_parser("eval", help="compare both modes on the same fixtures")
    evaluation.add_argument("--fake", action="store_true", help="use the offline scripted model")
    evaluation.add_argument("--case", choices=case_ids(), help="run a single case")
    evaluation.add_argument("--output", type=Path, help="write the evaluation JSON to a file")
    review_options(evaluation)
    args = parser.parse_args(argv)

    try:
        if args.command == "sample":
            print(generate_sample(args.case, args.output))
            return 0
        if args.command == "eval":
            model = FakeModel() if args.fake else OpenAIModel(timeout=args.timeout)
            results = evaluate(model, max_tool_calls=args.max_tool_calls, case_id=args.case)
            write_json(results, args.output)
            return int(any(metrics["partial_reviews"] for metrics in results["summary"].values()))

        snapshot = GitSnapshot.open(args.repo, args.base, args.head)
        model = OpenAIModel(timeout=args.timeout)
        report = run_review(
            snapshot, model, mode=args.mode, intent=args.intent, max_tool_calls=args.max_tool_calls
        )
        if args.trace is not None:
            write_json(report.trace, args.trace)
        if args.json:
            write_json(asdict(report))
        else:
            print_review(report)
    except (ValueError, OSError) as exc:
        parser.exit(2, f"crscout: {exc}\n")
    return 1 if report.status == "partial" else 0


if __name__ == "__main__":
    sys.exit(main())
