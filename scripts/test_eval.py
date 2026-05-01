"""Run the paper's final 'test' evaluation: take the best agent from a
training run's archive and evaluate it on the held-out 165/166-task subset.

Usage:
    python scripts/test_eval.py \
        --run-dir outputs/full_sonnet45_g10_60 \
        --output-dir outputs/full_sonnet45_g10_60_test_eval \
        --max-workers 3
"""
import argparse
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))


def best_gen_from_archive(run_dir: Path):
    """Find the highest-accuracy generation in the run.

    Inspects each gen_N/polyglot_eval/report.json. Ties broken by gen number
    descending (later gens preferred among ties).
    """
    gens = []
    for gen_dir in sorted(run_dir.glob("gen_*")):
        report_path = gen_dir / "polyglot_eval" / "report.json"
        if not report_path.exists():
            continue
        try:
            d = json.load(open(report_path))
        except Exception:
            continue
        score = d.get("accuracy_score", 0.0) or 0.0
        gens.append((score, gen_dir.name))
    if not gens:
        return None
    gens.sort(key=lambda g: (g[0], g[1]), reverse=True)
    return gens[0]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True, type=Path,
                        help="Training run directory (e.g. outputs/full_sonnet45_g10_60)")
    parser.add_argument("--output-dir", required=True, type=Path,
                        help="Where to write test eval results")
    parser.add_argument("--max-workers", type=int, default=3)
    parser.add_argument("--num-samples", type=int, default=-1,
                        help="Limit the test set (default -1 = all 166 test tasks)")
    parser.add_argument("--gen", type=str, default=None,
                        help="Override which gen's agent to evaluate (default: highest accuracy)")
    parser.add_argument("--model-name", type=str, default="test_eval",
                        help="model_name_or_path tag for the report")
    args = parser.parse_args()

    if args.gen:
        gen_name = args.gen
        score = None
    else:
        best = best_gen_from_archive(args.run_dir)
        if best is None:
            sys.exit(f"No gen reports found under {args.run_dir}")
        score, gen_name = best
        print(f"Best training gen: {gen_name} (training accuracy={score})")

    # generate_loop.py never materializes a per-gen <gen>/hyperagents tree on
    # disk — it stores gen_initial/hyperagents (the base) plus per-gen
    # agent_output/model_patch.diff files, and the harness applies the patch
    # chain inside each task container. Reconstruct that here: pass the
    # gen_initial tree as root_dir + the cumulative patch chain (recorded in
    # the chosen gen's metadata.json) as model_patch_paths.
    hyperagents_dir = args.run_dir / "gen_initial" / "hyperagents"
    if not hyperagents_dir.is_dir():
        sys.exit(f"Base hyperagents tree not found at {hyperagents_dir}")
    metadata_path = args.run_dir / gen_name / "metadata.json"
    if not metadata_path.is_file():
        sys.exit(f"metadata.json not found at {metadata_path}")
    metadata = json.load(open(metadata_path))
    patch_files = list(metadata.get("prev_patch_files", [])) + list(
        metadata.get("curr_patch_files", [])
    )
    # Resolve any relative patch paths against the repo root (matches the
    # convention generate_loop.py uses when invoking harness_polyglot).
    patch_files = [
        str((REPO_ROOT / p).resolve()) if not os.path.isabs(p) else p
        for p in patch_files
    ]
    print(f"Evaluating with base tree: {hyperagents_dir}")
    print(f"Applying {len(patch_files)} patch(es) from {gen_name}'s chain:")
    for p in patch_files:
        print(f"  {p}")

    test_subset_path = REPO_ROOT / "domains" / "polyglot" / "subsets" / "test.json"
    test_task_list = json.load(open(test_subset_path))
    print(f"Test set: {len(test_task_list)} held-out tasks")

    # Apply num-samples limit if given (useful for spot-checks)
    if args.num_samples > 0:
        test_task_list = test_task_list[: args.num_samples]
        print(f"Truncating to first {len(test_task_list)} for this run")

    args.output_dir.mkdir(parents=True, exist_ok=True)

    # Import inside main so the venv is set up first.
    from domains.polyglot.harness import harness as harness_polyglot
    from domains.polyglot.report import report as report_polyglot

    harness_polyglot(
        test_task_list=test_task_list,
        num_samples=-1,
        max_workers=args.max_workers,
        model_name_or_path=args.model_name,
        model_patch_paths=patch_files,
        num_evals=1,
        num_evals_parallel=1,
        pred_dname=str(args.output_dir),
        output_dir=str(args.output_dir),
        root_dir=str(hyperagents_dir),
    )
    report_polyglot(
        output_dir=str(args.output_dir),
        run_keyword=args.model_name,
        expected_num_tasks=len(test_task_list),
    )

    final_report = args.output_dir / "report.json"
    if final_report.exists():
        d = json.load(open(final_report))
        print()
        print("=" * 60)
        print(f"Test-set evaluation for {gen_name} (training accuracy: {score}):")
        print(f"  accuracy_score: {d.get('accuracy_score')}")
        print(f"  resolved: {len(d.get('total_resolved_ids', []))} / {d.get('total_submitted_instances')}")
        print(f"  emptypatch: {len(d.get('total_emptypatch_ids', []))}")
        print(f"  unresolved: {len(d.get('total_unresolved_ids', []))}")
        print("=" * 60)


if __name__ == "__main__":
    main()
