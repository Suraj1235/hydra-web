"""Command line: ``python -m benchmarks.testbed {list,serve,run,report,freeze,check-freeze}``.

The model comes from ``--model-base-url/--model`` or the environment that
``hydra-research/serve_model.sh`` exports (OPENAI_BASE_URL, OPENAI_API_KEY,
HYDRA_MODEL); the key is read from the environment, never from the command line.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from collections import Counter
from pathlib import Path

from benchmarks.testbed.baselines.scripted_model import ScriptedModel, browser_use_policy, perstep_policy
from benchmarks.testbed.baselines.systems import resolve_system
from benchmarks.testbed.runner import report
from benchmarks.testbed.runner.meter import HttpUpstream, Upstream
from benchmarks.testbed.runner.runner import StudyConfig, run_study
from benchmarks.testbed.runner.taskset import (
    BLIND_SPLITS,
    CLASSES,
    GATES,
    Task,
    freeze_differences,
    load_all_tasks,
    validate,
    write_freeze,
)
from benchmarks.testbed.server import WorldServer
from benchmarks.testbed.world import WorldConfig

RESULTS = Path(__file__).resolve().parent / "results"


def select(tasks: list[Task], args: argparse.Namespace) -> list[Task]:
    # "all" stays the original set: a blind split runs only when asked for by name
    chosen = [t for t in tasks if t.split == args.split or (args.split == "all" and t.split not in BLIND_SPLITS)]
    if args.gate:
        chosen = [t for t in chosen if args.gate in t.gates]
    if args.cls:
        chosen = [t for t in chosen if t.cls == args.cls]
    if args.task:
        known = {t.id for t in tasks}
        if unknown := [i for i in args.task if i not in known]:
            raise SystemExit(f"unknown task id(s): {', '.join(unknown)}")
        chosen = [t for t in tasks if t.id in args.task]
    if not chosen:
        raise SystemExit("no task matches")
    return chosen


def upstream_from(args: argparse.Namespace) -> Upstream | None:
    if args.scripted_model:
        policy = browser_use_policy() if args.scripted_model == "browser_use" else perstep_policy()
        return ScriptedModel(policy)
    base = args.model_base_url or os.environ.get("OPENAI_BASE_URL")
    if not base:
        return None
    model = args.model or os.environ.get("HYDRA_MODEL")
    if not model:
        raise SystemExit("--model (or HYDRA_MODEL) is required with a model endpoint")
    return HttpUpstream(base, os.environ.get(args.api_key_env, ""), model)


def command_run(args: argparse.Namespace) -> int:
    tasks = load_all_tasks()
    if problems := validate(tasks):
        raise SystemExit("invalid task set:\n" + "\n".join(problems))
    systems = [resolve_system(name, tasks) for name in args.system]
    upstream = upstream_from(args)
    if any(s.uses_model for s in systems) and upstream is None:
        raise SystemExit("a model system needs --model-base-url (or OPENAI_BASE_URL) or --scripted-model")
    chosen = select(tasks, args)
    out = Path(args.out) if args.out else RESULTS / time.strftime("%Y%m%d-%H%M%S")
    selection = f"split={args.split}" + (f" gate={args.gate}" if args.gate else "") + (
        f" class={args.cls}" if args.cls else "") + (f" tasks={','.join(args.task)}" if args.task else "")
    config = StudyConfig(
        tasks=chosen, systems=systems, out_dir=out, k=args.k, seed=args.seed, attended=not args.unattended,
        warm=args.warm, upstream=upstream, full_selection=not args.task and not args.cls and args.split != "all",
        selection=selection, timeout_s=args.timeout, max_steps=args.max_steps, keep_profiles=args.keep_profiles,
    )
    results = asyncio.run(run_study(config))
    print(report.markdown(results))
    print(f"Results: {out / 'results.json'}")
    return 0


def command_list(args: argparse.Namespace) -> int:
    tasks = load_all_tasks()
    for task in select(tasks, args):
        print(f"{task.id:34} {task.cls:12} {task.split:9} {','.join(task.gates)}")
    tasks = [t for t in tasks if (t.split == args.split if args.split in BLIND_SPLITS else t.split not in BLIND_SPLITS)]
    print("\nby class:", dict(Counter(t.cls for t in tasks)))
    print("by gate:", dict(sorted(Counter(g for t in tasks for g in t.gates).items())))
    return 0


def command_serve(args: argparse.Namespace) -> int:
    with WorldServer() as server:
        if args.task:
            task = next(t for t in load_all_tasks() if t.id == args.task[0])
            server.load(task.world_config(args.seed))
            print(task.render(server.bases)[0])
        else:
            server.load(WorldConfig(seed=args.seed))
        for name, base in server.bases.items():
            print(f"{name:10} {base}")
        print("Ctrl-C to stop.", flush=True)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            return 0


def command_report(args: argparse.Namespace) -> int:
    results = json.loads(Path(args.results).read_text(encoding="utf-8"))
    meta = {k: v for k, v in results.items() if k not in ("summary", "comparisons", "trials")}
    rebuilt = report.build_results(meta, results["trials"], seed=meta.get("seed", 0))
    print(report.markdown(rebuilt))
    return 0


def command_freeze(args: argparse.Namespace) -> int:
    if problems := validate(load_all_tasks()):
        raise SystemExit("invalid task set:\n" + "\n".join(problems))
    print(json.dumps(write_freeze(), indent=2))
    return 0


def command_check_freeze(args: argparse.Namespace) -> int:
    differences = freeze_differences()
    print("frozen set unchanged" if not differences else f"changed since freezing: {', '.join(differences)}")
    return 1 if differences else 0


def parser() -> argparse.ArgumentParser:
    main_parser = argparse.ArgumentParser(prog="python -m benchmarks.testbed", description=__doc__.split("\n")[0])
    commands = main_parser.add_subparsers(dest="command", required=True)

    def selection(p: argparse.ArgumentParser) -> None:
        p.add_argument("--split", choices=("in_build", "held_out", *BLIND_SPLITS, "all"), default="in_build")
        p.add_argument("--gate", choices=GATES)
        p.add_argument("--class", dest="cls", choices=CLASSES)
        p.add_argument("--task", action="append", default=[], help="task id (repeatable)")

    run = commands.add_parser("run", help="run systems on tasks and judge them")
    selection(run)
    run.add_argument("--system", action="append", required=True, help="reference, null, perstep, browser_use or module:factory")
    run.add_argument("--k", type=int, default=3)
    run.add_argument("--seed", type=int, default=0)
    run.add_argument("--model-base-url")
    run.add_argument("--model")
    run.add_argument("--api-key-env", default="OPENAI_API_KEY")
    run.add_argument("--scripted-model", choices=("perstep", "browser_use"), help="test the pipeline without a model")
    run.add_argument("--unattended", action="store_true", help="the person answers nothing")
    run.add_argument("--warm", action="store_true", help="keep each system's learned store across trials")
    run.add_argument("--timeout", type=float)
    run.add_argument("--max-steps", type=int)
    run.add_argument("--keep-profiles", action="store_true")
    run.add_argument("--out")
    run.set_defaults(handler=command_run)

    listing = commands.add_parser("list", help="list tasks")
    selection(listing)
    listing.set_defaults(handler=command_list)

    serve = commands.add_parser("serve", help="serve the world for manual browsing")
    serve.add_argument("--seed", type=int, default=0)
    serve.add_argument("--task", action="append", default=[])
    serve.set_defaults(handler=command_serve)

    render = commands.add_parser("report", help="rebuild the report from results.json")
    render.add_argument("results")
    render.set_defaults(handler=command_report)

    commands.add_parser("freeze", help="record hashes of tasks, judge and world").set_defaults(handler=command_freeze)
    commands.add_parser("check-freeze", help="compare with the frozen hashes").set_defaults(handler=command_check_freeze)
    return main_parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", stream=sys.stderr)
    for noisy in ("httpx", "mcp"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    args = parser().parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
