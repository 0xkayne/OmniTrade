#!/usr/bin/env bash
#
# 提交前的验证门禁。这是 `docs/docs-paradigm.md` §9 和 `scripts/README.md`「存储约定」两节
# 的手工步骤的可执行形式 —— 那些步骤以前只以散文存在，每次都要重新拼一遍环境变量。
#
# 用法：
#   scripts/verify.sh            # 全部阶段
#   scripts/verify.sh lint arch  # 只跑指定阶段
#
# 阶段：lint · format · arch · skills · diagrams · test · docs

set -euo pipefail

# Rebuildable state belongs on the caller's shared scratch volume.
export UV_CACHE_DIR="${UV_CACHE_DIR:-/share/$USER/uv-cache}"
export PYTHONPYCACHEPREFIX="${PYTHONPYCACHEPREFIX:-/share/$USER/tmp/omnitrade-pycache}"
export RUFF_CACHE_DIR="${RUFF_CACHE_DIR:-/share/$USER/tmp/omnitrade-ruff-cache}"
export TMPDIR="${TMPDIR:-/share/$USER/tmp}"
export UV_LINK_MODE=copy
mkdir -p "$TMPDIR" "$PYTHONPYCACHEPREFIX" "$RUFF_CACHE_DIR"

cd "$(dirname "$0")/.."

STAGES=(lint format arch skills diagrams test docs)
if [ $# -gt 0 ]; then
  STAGES=("$@")
fi

failed=()
for stage in "${STAGES[@]}"; do
  echo
  echo "── $stage ──────────────────────────────────────────────"
  case "$stage" in
    lint) uv run --locked --extra dev --group docs ruff check . ;;
    format) uv run --locked --extra dev --group docs ruff format --check . ;;
    arch) uv run --locked --extra dev --group docs pytest tests/test_architecture.py -q ;;
    skills) uv run --locked --extra dev --group docs python scripts/validate_skills.py ;;
    diagrams) ./scripts/render_diagrams.sh --check ;;
    test) uv run --locked --extra dev --group docs pytest -m "not network" -q ;;
    docs)
      uv run --locked --extra dev --group docs mkdocs build --strict \
        --site-dir "$TMPDIR/omnitrade-mkdocs-site"
      ;;
    *)
      echo "未知阶段：$stage（可选：${STAGES[*]}）" >&2
      exit 2
      ;;
  esac || failed+=("$stage")
done

echo
if [ ${#failed[@]} -gt 0 ]; then
  echo "✗ 未通过：${failed[*]}"
  exit 1
fi
echo "✓ 全部通过：${STAGES[*]}"
