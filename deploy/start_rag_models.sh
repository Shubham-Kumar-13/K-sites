#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VLLM_BIN="${VLLM_BIN:-vllm}"
HF_HOME="${HF_HOME:-${ROOT_DIR}/.cache/huggingface}"
FAST_MODEL="${KSITES_FAST_MODEL:-hugging-quants/Meta-Llama-3.1-8B-Instruct-AWQ-INT4}"
DEEP_MODEL="${KSITES_DEEP_MODEL:-Qwen/Qwen2.5-32B-Instruct-AWQ}"
LLM_HOST="${KSITES_LLM_HOST:-127.0.0.1}"
FAST_PORT="${KSITES_FAST_LLM_PORT:-8000}"
DEEP_PORT="${KSITES_DEEP_LLM_PORT:-8001}"
MAX_MODEL_LEN="${KSITES_MAX_MODEL_LEN:-32768}"
FAST_GPU_SHARE="${KSITES_FAST_GPU_SHARE:-0.25}"
DEEP_GPU_SHARE="${KSITES_DEEP_GPU_SHARE:-0.60}"
FAST_MAX_SEQS="${KSITES_FAST_MAX_SEQS:-8}"
DEEP_MAX_SEQS="${KSITES_DEEP_MAX_SEQS:-4}"
LOG_DIR="${ROOT_DIR}/logs/rag"
PID_DIR="${ROOT_DIR}/.cache/rag-pids"

if ! command -v "${VLLM_BIN}" >/dev/null 2>&1; then
    echo "vLLM is not installed. Install deploy/requirements-rag-server.txt in the server virtual environment." >&2
    exit 1
fi

mkdir -p "${HF_HOME}" "${LOG_DIR}" "${PID_DIR}"
export HF_HOME
export PYTORCH_CUDA_ALLOC_CONF="${PYTORCH_CUDA_ALLOC_CONF:-expandable_segments:True}"

start_model() {
    local name="$1"
    local model="$2"
    local port="$3"
    local gpu_share="$4"
    local max_seqs="$5"
    local pid_file="${PID_DIR}/${name}.pid"

    if [[ -f "${pid_file}" ]] && kill -0 "$(cat "${pid_file}")" 2>/dev/null; then
        echo "${name} is already running with PID $(cat "${pid_file}")"
        return
    fi

    echo "Starting ${name}: ${model} on ${LLM_HOST}:${port}"
    nohup "${VLLM_BIN}" serve "${model}" \
        --served-model-name "${model}" \
        --host "${LLM_HOST}" \
        --port "${port}" \
        --quantization awq \
        --dtype half \
        --max-model-len "${MAX_MODEL_LEN}" \
        --gpu-memory-utilization "${gpu_share}" \
        --max-num-seqs "${max_seqs}" \
        --download-dir "${HF_HOME}" \
        >"${LOG_DIR}/${name}.log" 2>&1 &
    echo "$!" >"${pid_file}"
    echo "${name} PID $(cat "${pid_file}"); log: ${LOG_DIR}/${name}.log"
}

start_model fast "${FAST_MODEL}" "${FAST_PORT}" "${FAST_GPU_SHARE}" "${FAST_MAX_SEQS}"
start_model in-depth "${DEEP_MODEL}" "${DEEP_PORT}" "${DEEP_GPU_SHARE}" "${DEEP_MAX_SEQS}"

cat <<EOF
Model processes are starting. Check readiness before starting RAG jobs:
  curl http://${LLM_HOST}:${FAST_PORT}/v1/models
  curl http://${LLM_HOST}:${DEEP_PORT}/v1/models
EOF
