#!/usr/bin/env bash
# 构建并运行 Java 版 DeepAgent 的 CO-RSI 评测 / 演进示例（run_rsi.ps1 的 Linux 等价脚本）。
#
# 流程：
#   1. 读取 .env 或当前进程的模型环境变量；
#   2. 打包 deep-agent-rsi uber-jar；
#   3. 设置 PYTHONPATH，执行 corsi doctor / prepare / run / report。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
EXAMPLE_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
CORSI_DIR="$EXAMPLE_ROOT/corsi"

MODE="evaluate"
CORSI_HOME=""
OUTPUT=""
ENV_FILE=""
PYTHON_EXE=""
COUNTS="12,6,8"
DATASET_MIRROR="https://hf-mirror.com"
REBUILD_DATASET=0
SKIP_BUILD=0
SETUP_CORSI=0

usage() {
    cat <<'EOF'
用法: run_rsi.sh [选项]

  -m, --mode MODE            evaluate | evolve | both（默认 evaluate）
      --corsi-home DIR       CO-RSI 仓库根目录，默认按脚本位置推导
  -o, --output DIR           运行目录，默认 examples/deep_agent_java_rsi/runs/<mode>
      --env-file FILE        模型配置文件，默认 examples/deep_agent_java_rsi/.env
      --python-exe PATH      运行 corsi 的 Python 解释器，默认优先用 <CorsiHome>/.venv/bin/python
      --counts LIST          SearchQA 抽样数量（train,val,test），默认 12,6,8
      --dataset-mirror URL   HuggingFace 镜像前缀，默认 https://hf-mirror.com
      --rebuild-dataset      删除并重建 corsi/datasets/searchqa
      --skip-build           跳过 Maven 打包，直接使用 target 下已有 jar
      --setup-corsi          先准备 CO-RSI 的 Python 环境（有 uv 则 uv sync --locked，否则 pip install -e）
  -h, --help                 显示本帮助
EOF
}

die() {
    echo "错误: $*" >&2
    exit 1
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        -m|--mode) MODE="${2:?缺少参数值}"; shift 2 ;;
        --corsi-home) CORSI_HOME="${2:?缺少参数值}"; shift 2 ;;
        -o|--output) OUTPUT="${2:?缺少参数值}"; shift 2 ;;
        --env-file) ENV_FILE="${2:?缺少参数值}"; shift 2 ;;
        --python-exe) PYTHON_EXE="${2:?缺少参数值}"; shift 2 ;;
        --counts) COUNTS="${2:?缺少参数值}"; shift 2 ;;
        --dataset-mirror) DATASET_MIRROR="${2:?缺少参数值}"; shift 2 ;;
        --rebuild-dataset) REBUILD_DATASET=1; shift ;;
        --skip-build) SKIP_BUILD=1; shift ;;
        --setup-corsi) SETUP_CORSI=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) die "未知参数: $1（使用 --help 查看用法）" ;;
    esac
done

case "$MODE" in
    evaluate|evolve|both) ;;
    *) die "无效的 --mode: $MODE（可选 evaluate / evolve / both）" ;;
esac

if [[ -z "$CORSI_HOME" ]]; then
    CORSI_HOME="$(cd "$SCRIPT_DIR/../../.." && pwd)"
fi
[[ -d "$CORSI_HOME" ]] || die "CO-RSI 目录不存在: $CORSI_HOME"

write_step() {
    printf '\n==> %s\n' "$1"
}

# 读取 .env：仅当进程环境中该变量为空时才写入，与 run_rsi.ps1 保持一致。
import_model_env() {
    local path="$1"
    [[ -f "$path" ]] || return 0
    local line trimmed name value
    while IFS= read -r line || [[ -n "$line" ]]; do
        trimmed="${line#"${line%%[![:space:]]*}"}"
        trimmed="${trimmed%"${trimmed##*[![:space:]]}"}"
        [[ -z "$trimmed" || "$trimmed" == \#* ]] && continue
        [[ "$trimmed" == *=* ]] || continue
        name="${trimmed%%=*}"
        value="${trimmed#*=}"
        name="${name#"${name%%[![:space:]]*}"}"
        name="${name%"${name##*[![:space:]]}"}"
        value="${value#"${value%%[![:space:]]*}"}"
        value="${value%"${value##*[![:space:]]}"}"
        value="${value%\"}"; value="${value#\"}"
        value="${value%\'}"; value="${value#\'}"
        [[ -z "$name" ]] && continue
        if [[ -z "${!name:-}" ]]; then
            export "$name=$value"
        fi
    done < "$path"
}

assert_model_env() {
    if [[ -z "${OPENAI_BASE_URL:-}" || -z "${OPENAI_API_KEY:-}" || -z "${MODEL_NAME:-}" ]]; then
        die '缺少模型配置：请在 .env 中填写 OPENAI_BASE_URL / OPENAI_API_KEY / MODEL_NAME，或先导出同名环境变量。'
    fi
    printf '模型服务: %s\n' "$OPENAI_BASE_URL"
    printf '模型名称: %s\n' "$MODEL_NAME"
}

ENV_FILE="${ENV_FILE:-$EXAMPLE_ROOT/.env}"
import_model_env "$ENV_FILE"
assert_model_env

if [[ "$SKIP_BUILD" -eq 0 ]]; then
    write_step '打包 deep-agent-rsi'
    (cd "$EXAMPLE_ROOT" && mvn -q package -DskipTests) || die 'Maven 打包失败。'
fi

JAR="$EXAMPLE_ROOT/target/deep-agent-rsi-0.1.0.jar"
[[ -f "$JAR" ]] || die "未找到 $JAR，请先执行 mvn package。"

export PYTHONPATH="$CORSI_HOME/src:$CORSI_HOME:$CORSI_DIR${PYTHONPATH:+:$PYTHONPATH}"

# 选择运行 corsi 的 Python：显式参数 > CO-RSI 的 .venv > PATH 中的 python3 / python。
if [[ -n "$PYTHON_EXE" ]]; then
    PYTHON="$PYTHON_EXE"
elif [[ -x "$CORSI_HOME/.venv/bin/python" ]]; then
    PYTHON="$CORSI_HOME/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
    PYTHON="$(command -v python3)"
else
    PYTHON="$(command -v python || true)"
fi
[[ -n "$PYTHON" && -x "$PYTHON" ]] || die '未找到可用的 Python 解释器，请用 --python-exe 指定。'

invoke_corsi() {
    "$PYTHON" -m corsi "$@"
}

if [[ "$SETUP_CORSI" -eq 1 ]]; then
    if command -v uv >/dev/null 2>&1; then
        write_step '准备 CO-RSI Python 环境（uv sync --locked）'
        (cd "$CORSI_HOME" && uv sync --locked) || die 'uv sync 失败。'
        if [[ -x "$CORSI_HOME/.venv/bin/python" ]]; then
            PYTHON="$CORSI_HOME/.venv/bin/python"
        fi
    else
        write_step '准备 CO-RSI Python 环境（pip install -e）'
        "$PYTHON" -m pip install --quiet -e "$CORSI_HOME" || die 'pip install -e 失败。'
    fi
fi

if ! "$PYTHON" -c "import importlib.metadata as m; print(m.version('corsi'))" >/dev/null 2>&1; then
    die "corsi 未安装到 $PYTHON（需要包元数据）：请在 $CORSI_HOME 执行 uv sync --locked 或 python -m pip install -e .，或用 --python-exe 指定已安装 corsi 的解释器。"
fi

# SearchQA 清单只构建一次；数据缓存与清单都由 CO-RSI 数据模块生成并校验。
MANIFEST="$CORSI_DIR/datasets/searchqa/manifest.json"
if [[ "$REBUILD_DATASET" -eq 1 || ! -f "$MANIFEST" ]]; then
    write_step '准备 SearchQA 数据集清单'
    export CORSI_DATASET_MIRROR="$DATASET_MIRROR"
    export CORSI_HOME
    dataset_args=(
        "$SCRIPT_DIR/prepare_qa_dataset.py"
        --benchmark searchqa
        --corsi-home "$CORSI_HOME"
        --counts "$COUNTS"
        --seed 7
    )
    if [[ "$REBUILD_DATASET" -eq 1 ]]; then
        dataset_args+=(--force)
    fi
    "$PYTHON" "${dataset_args[@]}" || die 'SearchQA 数据集清单生成失败；可设置 --dataset-mirror 或改用本地 JSONL。'
    [[ -f "$MANIFEST" ]] || die 'SearchQA 数据集清单生成失败；可设置 --dataset-mirror 或改用本地 JSONL。'
fi

if [[ "$MODE" == "both" ]]; then
    modes=(evaluate evolve)
else
    modes=("$MODE")
fi

for current in "${modes[@]}"; do
    if [[ "$current" == "evaluate" ]]; then
        RECIPE="$CORSI_DIR/recipe-evaluate.yaml"
    else
        RECIPE="$CORSI_DIR/recipe-evolve.yaml"
    fi
    if [[ -n "$OUTPUT" ]]; then
        RUN_DIR="$OUTPUT/$current"
    else
        RUN_DIR="$EXAMPLE_ROOT/runs/$current"
    fi

    write_step "corsi doctor --components ($current)"
    invoke_corsi doctor --recipe "$RECIPE" --components --format json

    if [[ -d "$RUN_DIR" && -n "$(ls -A "$RUN_DIR" 2>/dev/null)" ]]; then
        printf '复用已存在的运行目录: %s（需要全新运行请换一个 --output 目录）\n' "$RUN_DIR"
    else
        write_step "corsi prepare ($current)"
        invoke_corsi prepare --recipe "$RECIPE" --output "$RUN_DIR"
    fi

    write_step "corsi run ($current)"
    invoke_corsi run --resume --output "$RUN_DIR" --audit-final

    write_step "corsi report ($current)"
    invoke_corsi report --output "$RUN_DIR" --format json

    printf '运行目录: %s\n' "$RUN_DIR"
done
