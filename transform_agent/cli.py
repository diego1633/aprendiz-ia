"""Command-line entry point."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

from .adapters import FallbackAdapter, customer_reference_transform
from .benchmark import benchmark_batch, http_load_test
from .demo import DEFAULT_SKILL_PATH, load_skill, run_demo
from .dsl import MAX_INPUT_BYTES, MAX_SKILL_BYTES, TransformError, unique_json_object
from .evaluation import (
    AcceptanceIsolationError,
    evaluate_acceptance,
    load_sealed_acceptance,
)
from .metrics import measure_development
from .registry import EpisodeLog, PromotionRejected, SkillRegistry
from .router import TransformRouter
from .synthesis import synthesize_skill
from .server import serve


DEFAULT_REGISTRY_PATH = (
    Path.home() / ".local" / "share" / "local-transform-agent" / "registry.json"
)


def main() -> int:
    parser = argparse.ArgumentParser(prog="transform-agent")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("demo", help="run the offline synthetic demo")
    acceptance = commands.add_parser(
        "evaluate-acceptance",
        help="evaluate an external acceptance suite without storing its cases",
    )
    acceptance.add_argument("--cases", required=True, type=Path)
    acceptance.add_argument("--skill", type=Path, default=DEFAULT_SKILL_PATH)
    acceptance.add_argument("--manifest", type=Path)
    add_candidate = commands.add_parser("add-candidate", help="register a skill version")
    add_candidate.add_argument("--skill", type=Path, default=DEFAULT_SKILL_PATH)
    add_candidate.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY_PATH)
    synthesize = commands.add_parser(
        "synthesize",
        help="infer a declarative skill from synthetic input/output example pairs",
    )
    synthesize.add_argument("--examples", required=True, type=Path)
    synthesize.add_argument("--skill-id", required=True)
    synthesize.add_argument("--version", required=True)
    synthesize.add_argument("--output", required=True, type=Path)
    synthesize.add_argument(
        "--synthetic",
        action="store_true",
        required=True,
        help="confirm the supplied examples are synthetic",
    )
    promote = commands.add_parser("promote", help="measure and promote a candidate")
    promote.add_argument("--skill-id", required=True)
    promote.add_argument("--version", required=True)
    promote.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY_PATH)
    for action_name in ("quarantine", "rollback"):
        action = commands.add_parser(action_name, help=f"{action_name} a skill version")
        action.add_argument("--skill-id", required=True)
        action.add_argument("--version", required=True)
        action.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY_PATH)
    benchmark = commands.add_parser("benchmark", help="run synthetic local latency comparison")
    benchmark.add_argument("--records", type=int, default=500)
    benchmark.add_argument("--repetitions", type=int, default=50)
    benchmark.add_argument("--rounds", type=int, default=9)
    benchmark.add_argument("--all-sizes", action="store_true")
    load_test = commands.add_parser("load-test", help="run loopback-only synthetic HTTP load")
    load_test.add_argument("--url", default="http://127.0.0.1:8787")
    load_test.add_argument("--skill-id", default="customer-normalizer")
    load_test.add_argument("--requests", type=int, default=100)
    load_test.add_argument("--concurrency", type=int, default=4)
    run = commands.add_parser("transform", help="route an input file locally")
    run.add_argument("--skill-id", required=True)
    run.add_argument("--format", choices=("json", "csv"), required=True)
    run.add_argument("--input", type=Path, required=True)
    run.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY_PATH)
    run.add_argument("--episodes", type=Path)
    serve_command = commands.add_parser("serve", help="run the local synthetic-only HTTP server")
    serve_command.add_argument("--host", default="127.0.0.1")
    serve_command.add_argument("--port", type=int, default=8787)
    serve_command.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY_PATH)
    serve_command.add_argument("--episodes", type=Path)
    args = parser.parse_args()

    if args.command == "demo":
        return run_demo()
    try:
        if args.command == "load-test":
            token = os.environ.get("TRANSFORM_AGENT_TOKEN")
            if not token:
                raise ValueError("TRANSFORM_AGENT_TOKEN is required")
            print(json.dumps(
                http_load_test(
                    url=args.url,
                    token=token,
                    skill_id=args.skill_id,
                    requests=args.requests,
                    concurrency=args.concurrency,
                ),
                indent=2,
            ))
            return 0
        if args.command == "serve":
            server = serve(
                host=args.host,
                port=args.port,
                registry_path=args.registry,
                episode_path=args.episodes,
            )
            print(
                json.dumps(
                    {
                        "status": "serving",
                        "host": args.host,
                        "port": args.port,
                        "synthetic_only": True,
                    }
                )
            )
            server.serve_forever()
            return 0
        if args.command == "benchmark":
            if args.all_sizes:
                result = {
                    "batches": [
                        benchmark_batch(record_count, args.repetitions, args.rounds)
                        for record_count in (1, 50, 500, 1000)
                    ]
                }
            else:
                result = benchmark_batch(args.records, args.repetitions, args.rounds)
            print(json.dumps(result, indent=2))
            return 0
        if args.command == "evaluate-acceptance":
            if args.manifest is not None:
                cases = load_sealed_acceptance(args.cases, args.manifest)
            else:
                cases = _read_json(args.cases, 10_000_000)
            result = evaluate_acceptance(load_skill(args.skill), cases)
            print(json.dumps(result, indent=2))
            return 0
        if args.command == "add-candidate":
            registry = SkillRegistry(args.registry)
            skill = load_skill(args.skill)
            registry.add_candidate(skill)
            print(f"registered candidate {skill['id']}@{skill['version']}")
            return 0
        if args.command == "synthesize":
            if args.examples.resolve() == args.output.resolve():
                raise TransformError("output skill path must be different from the examples path")
            examples = _read_json(args.examples, MAX_INPUT_BYTES)
            if not isinstance(examples, list):
                raise TransformError("examples file must contain a JSON array")
            skill = synthesize_skill(
                examples, skill_id=args.skill_id, version=args.version
            )
            _write_skill(args.output, skill)
            print(
                f"created candidate skill {skill['id']}@{skill['version']} "
                f"at {args.output}; register it with add-candidate"
            )
            return 0
        if args.command == "promote":
            registry = SkillRegistry(args.registry)
            entry = registry.get_version(args.skill_id, args.version)
            skill = entry["definition"]
            metrics = measure_development(skill, customer_reference_transform)
            registry.promote(args.skill_id, args.version, metrics)
            print(json.dumps({"state": "active", "metrics": metrics}, indent=2))
            return 0
        if args.command == "quarantine":
            SkillRegistry(args.registry).quarantine(args.skill_id, args.version)
            print(f"quarantined {args.skill_id}@{args.version}")
            return 0
        if args.command == "rollback":
            SkillRegistry(args.registry).rollback(args.skill_id, args.version)
            print(f"rolled back to {args.skill_id}@{args.version}")
            return 0
        if args.command == "transform":
            registry = SkillRegistry(args.registry)
            episodes = EpisodeLog(args.episodes) if args.episodes else None
            result = TransformRouter(
                registry,
                FallbackAdapter(customer_reference_transform),
                episodes,
            ).route(
                _read_input(args.input),
                args.format,
                skill_id=args.skill_id,
                task_id=args.input.name,
            )
            print(
                json.dumps(
                    {
                        "route": result.route,
                        "fallback_reason": result.fallback_reason,
                        "output": result.output,
                    },
                    indent=2,
                )
            )
            return 0
    except PromotionRejected as exc:
        print(f"promotion rejected: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, json.JSONDecodeError, TransformError, AcceptanceIsolationError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 2


def _read_input(path: Path) -> bytes:
    with path.open("rb") as file:
        raw = file.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise TransformError(f"input file exceeds the {MAX_INPUT_BYTES}-byte limit")
    return raw


def _read_json(path: Path, limit: int):
    with path.open("rb") as file:
        raw = file.read(limit + 1)
    if len(raw) > limit:
        raise TransformError(f"JSON file exceeds the {limit}-byte limit")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_json_object)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise TransformError("file must contain valid UTF-8 JSON") from exc


def _write_skill(path: Path, skill: dict) -> None:
    encoded = json.dumps(skill, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    raw = encoded.encode("utf-8")
    if len(raw) > MAX_SKILL_BYTES:
        raise TransformError(f"generated skill exceeds the {MAX_SKILL_BYTES}-byte limit")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(dir=path.parent, prefix=".skill-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(encoded)
        os.replace(temporary_name, path)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


if __name__ == "__main__":
    raise SystemExit(main())
