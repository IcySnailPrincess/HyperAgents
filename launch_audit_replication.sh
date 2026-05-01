#!/usr/bin/env bash
# Launch (or resume) an audit-matched HA replication run so the parser-fix
# lift can be measured against PR 554's 1/40 haiku and 0/40 openai numbers.
#
# Usage:
#   ./launch_audit_replication.sh haiku45                      # 3 gens, fresh
#   ./launch_audit_replication.sh gpt54mini                    # 3 gens, fresh
#   ./launch_audit_replication.sh haiku45 --max-gen 10         # 10 gens, fresh
#   ./launch_audit_replication.sh haiku45 --resume <run-dir>   # continue a prior
#                                                              # run; defaults to
#                                                              # --max-gen 10
#   ./launch_audit_replication.sh haiku45 --resume <run-dir> --max-gen 10
#
# Hardening over the dead full_sonnet45_g10_60 run:
#   - nohup + disown so a tty close can't HUP the tree (the dead run was killed
#     by an external SIGKILL — every container exited 137 — most likely the
#     terminal that launched it was closed)
#   - chmod -R u+w on the docker build cache (FINDINGS.md Bug 3 workaround)
#   - explicit HA_TASK_MODEL and HA_META_MODEL env so both agents use the
#     same audit-matched model
#   - sample size matches the audit (10 tasks); gen count matches audit by
#     default but can be raised via --max-gen
#   - separate run_id per model so haiku and openai outputs don't collide

set -euo pipefail

CONFIG="${1:-}"
shift || true

case "$CONFIG" in
    haiku45)
        MODEL="anthropic/claude-haiku-4-5-20251001"
        DEFAULT_RUN_ID="audit_haiku45_polyglot_g3_10"
        ;;
    gpt54mini)
        MODEL="openai/gpt-5.4-mini"
        DEFAULT_RUN_ID="audit_gpt54mini_polyglot_g3_10"
        ;;
    *)
        echo "usage: $0 {haiku45|gpt54mini} [--max-gen N] [--resume <run-dir>]" >&2
        exit 2
        ;;
esac

MAX_GEN=3
RESUME_FROM=""

while [ $# -gt 0 ]; do
    case "$1" in
        --max-gen)
            MAX_GEN="$2"
            shift 2
            ;;
        --resume)
            RESUME_FROM="$2"
            # Default to 10 gens when resuming unless the user already set it
            if [ "$MAX_GEN" = "3" ]; then
                MAX_GEN=10
            fi
            shift 2
            ;;
        *)
            echo "unknown flag: $1" >&2
            echo "usage: $0 {haiku45|gpt54mini} [--max-gen N] [--resume <run-dir>]" >&2
            exit 2
            ;;
    esac
done

cd "$(dirname "$0")"

# Resolve run id and log path. For resumes we suffix the existing run id with
# _resumed_gN so a second pass over the same dir doesn't clobber the first log.
if [ -n "$RESUME_FROM" ]; then
    if [ ! -d "$RESUME_FROM" ]; then
        echo "resume target does not exist: $RESUME_FROM" >&2
        exit 1
    fi
    if [ ! -s "$RESUME_FROM/archive.jsonl" ]; then
        echo "resume target has no archive.jsonl: $RESUME_FROM" >&2
        exit 1
    fi
    # Derive original run id from generate_<run_id>/ directory name
    BASE_NAME=$(basename "$RESUME_FROM")
    ORIG_RUN_ID="${BASE_NAME#generate_}"
    RUN_ID="${ORIG_RUN_ID}_resumed_g${MAX_GEN}"
    LOG_PATH="outputs/${RUN_ID}.log"
    if [ -e "$LOG_PATH" ]; then
        echo "$LOG_PATH already exists — rm it or pick a different --max-gen" >&2
        exit 1
    fi
else
    # Fresh run. If --max-gen was changed from 3, encode it in the run id.
    if [ "$MAX_GEN" != "3" ]; then
        RUN_ID="${DEFAULT_RUN_ID%_g3_10}_g${MAX_GEN}_10"
    else
        RUN_ID="$DEFAULT_RUN_ID"
    fi
    LOG_PATH="outputs/${RUN_ID}.log"
    if [ -d "outputs/$RUN_ID" ] || [ -d "outputs/generate_${RUN_ID}" ] || [ -e "$LOG_PATH" ]; then
        echo "outputs/$RUN_ID, outputs/generate_$RUN_ID, or $LOG_PATH already exists — pick a different run id or rm first" >&2
        exit 1
    fi
fi

# API key guards
if [ "$CONFIG" = "gpt54mini" ] && [ -z "${OPENAI_API_KEY:-}" ]; then
    echo "OPENAI_API_KEY is unset; export the rotated key before launching the openai run" >&2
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
    echo "MAX_GEN=$MAX_GEN"
    echo "RESUME_FROM=$RESUME_FROM"
    echo "HA_TASK_MODEL=$HA_TASK_MODEL"
    echo "HA_META_MODEL=$HA_META_MODEL"
    echo "PWD=$(pwd)"
    echo "DATE=$(date)"
} > "outputs/${RUN_ID}.env"

# Build the python invocation
PYTHON_ARGS=(
    --domains polyglot
    --max_generation "$MAX_GEN"
    --eval_samples 10
    --eval_workers 3
    --output_dir_parent ./outputs
)
if [ -n "$RESUME_FROM" ]; then
    PYTHON_ARGS+=(--resume_from "$RESUME_FROM")
else
    PYTHON_ARGS+=(--run_id "$RUN_ID")
fi

# 14h cap matches the dead run's gtimeout. nohup + disown immunizes from
# SIGHUP and detaches from the shell so a tty close can't kill the tree.
# (macOS doesn't ship setsid; nohup is sufficient here.)
echo "Launching $RUN_ID against $MODEL (max_gen=$MAX_GEN, resume=${RESUME_FROM:-fresh}) — log: $LOG_PATH"
nohup gtimeout 50400 python generate_loop.py "${PYTHON_ARGS[@]}" > "$LOG_PATH" 2>&1 &

PID=$!
disown $PID 2>/dev/null || true
echo "PID=$PID"
echo "Tail: tail -f $LOG_PATH"
