#!/usr/bin/env bash
# Launch an audit-matched HA replication run so the parser-fix lift can be
# measured against PR 554's 1/40 haiku and 0/40 openai numbers.
#
# Usage:
#   ./launch_audit_replication.sh haiku45      # uses anthropic/claude-haiku-4-5-20251001
#   ./launch_audit_replication.sh gpt54mini    # uses openai/gpt-5.4-mini
#
# Hardening over the dead full_sonnet45_g10_60 run:
#   - nohup + setsid so a tty close can't HUP the tree (the dead run was killed
#     by an external SIGKILL — every container exited 137 — most likely the
#     terminal that launched it was closed)
#   - chmod -R u+w on the docker build cache (FINDINGS.md Bug 3 workaround)
#   - explicit HA_TASK_MODEL and HA_META_MODEL env so both agents use the
#     same audit-matched model
#   - sample size and gen count match the audit (10 tasks, 3 gens)
#   - separate run_id per model so haiku and openai outputs don't collide

set -euo pipefail

CONFIG="${1:-}"
case "$CONFIG" in
    haiku45)
        MODEL="anthropic/claude-haiku-4-5-20251001"
        RUN_ID="audit_haiku45_polyglot_g3_10"
        ;;
    gpt54mini)
        MODEL="openai/gpt-5.4-mini"
        RUN_ID="audit_gpt54mini_polyglot_g3_10"
        ;;
    *)
        echo "usage: $0 {haiku45|gpt54mini}" >&2
        exit 2
        ;;
esac

cd "$(dirname "$0")"

# Guard rails
if [ -d "outputs/$RUN_ID" ] || [ -e "outputs/$RUN_ID.log" ]; then
    echo "outputs/$RUN_ID already exists — pick a different run id or rm first" >&2
    exit 1
fi
if [ "$CONFIG" = "gpt54mini" ] && [ -z "${OPENAI_API_KEY:-}" ]; then
    echo "OPENAI_API_KEY is unset; export it before launching the openai run" >&2
    exit 1
fi
if [ "$CONFIG" = "haiku45" ] && [ -z "${ANTHROPIC_API_KEY:-}" ] && ! grep -q "^ANTHROPIC_API_KEY=" .env 2>/dev/null; then
    echo "ANTHROPIC_API_KEY missing from both env and .env" >&2
    exit 1
fi

# Bug 3 workaround: re-runs need the build cache writable
chmod -R u+w domains/polyglot/logs/build_images/ 2>/dev/null || true

# Both task and meta agents use the same model so the comparison stays clean
export HA_TASK_MODEL="$MODEL"
export HA_META_MODEL="$MODEL"

# Activate venv
source venv_nat/bin/activate

# Preserve the launcher env in a sidecar so future post-mortems can reproduce it
mkdir -p outputs
{
    echo "RUN_ID=$RUN_ID"
    echo "MODEL=$MODEL"
    echo "HA_TASK_MODEL=$HA_TASK_MODEL"
    echo "HA_META_MODEL=$HA_META_MODEL"
    echo "PWD=$(pwd)"
    echo "DATE=$(date)"
} > "outputs/${RUN_ID}.env"

# 14h cap matches the dead run's gtimeout. nohup + disown immunizes from
# SIGHUP and detaches from the shell so a tty close can't kill the tree.
# (macOS doesn't ship setsid; nohup is sufficient here.)
echo "Launching $RUN_ID against $MODEL — log: outputs/$RUN_ID.log"
nohup gtimeout 50400 python generate_loop.py \
    --domains polyglot \
    --max_generation 3 \
    --eval_samples 10 \
    --eval_workers 3 \
    --output_dir_parent ./outputs \
    --run_id "$RUN_ID" \
    > "outputs/${RUN_ID}.log" 2>&1 &

PID=$!
disown $PID 2>/dev/null || true
echo "PID=$PID"
echo "Tail: tail -f outputs/${RUN_ID}.log"
