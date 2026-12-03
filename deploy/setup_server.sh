#!/usr/bin/env bash
set -euo pipefail

# K-Sites Linux GPU server setup script.
# Run this after cloning/pulling the repository on the GPU server.
# Target: NVIDIA RTX PRO 6000 Blackwell Server Edition (96 GB VRAM).

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REPO_URL="https://github.com/Shubham-Kumar-13/K-sites.git"
BRANCH="feature/local-open-source-rag"

echo "=== K-Sites server setup ==="
echo "Root directory: ${ROOT_DIR}"

# --------------------------------------------------------------------------------------------------
# 1. Basic checks
# --------------------------------------------------------------------------------------------------
if [[ "$OSTYPE" != linux* ]]; then
    echo "ERROR: This script is for Linux only." >&2
    exit 1
fi

if ! command -v nvidia-smi >/dev/null 2>&1; then
    echo "WARNING: nvidia-smi not found. An NVIDIA GPU is required for vLLM." >&2
else
    echo ""
    echo "=== Current GPU status ==="
    nvidia-smi --query-gpu=name,memory.total,memory.used,memory.free --format=csv,noheader
    echo ""
    echo "=== GPU processes ==="
    nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv,noheader || true
    echo ""
    echo "If another process is already using significant VRAM, you must either:"
    echo "  a) Stop it before running vLLM, or"
    echo "  b) Reduce KSITES_FAST_GPU_SHARE and KSITES_DEEP_GPU_SHARE in ${ROOT_DIR}/deploy/rag.env"
    echo ""
fi

if ! command -v python3 >/dev/null 2>&1; then
    echo "ERROR: python3 is required." >&2
    exit 1
fi

# --------------------------------------------------------------------------------------------------
# 2. Ensure we are on the right branch
# --------------------------------------------------------------------------------------------------
cd "${ROOT_DIR}"
CURRENT_BRANCH="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo "")"
if [[ "${CURRENT_BRANCH}" != "${BRANCH}" ]]; then
    echo "Current branch is '${CURRENT_BRANCH}'. Checking out ${BRANCH}..."
    git fetch origin "${BRANCH}" 2>/dev/null || true
    git checkout "${BRANCH}" 2>/dev/null || git checkout -b "${BRANCH}" "origin/${BRANCH}"
fi

echo "Git branch: $(git rev-parse --abbrev-ref HEAD)"
echo "Git commit: $(git rev-parse --short HEAD)"

# --------------------------------------------------------------------------------------------------
# 3. Create Python virtual environment
# --------------------------------------------------------------------------------------------------
if [[ ! -d "${ROOT_DIR}/.venv" ]]; then
    echo "Creating Python virtual environment..."
    python3 -m venv "${ROOT_DIR}/.venv"
fi

source "${ROOT_DIR}/.venv/bin/activate"
python -m pip install --upgrade pip

# --------------------------------------------------------------------------------------------------
# 4. Install dependencies
# --------------------------------------------------------------------------------------------------
echo "Installing K-Sites dependencies..."
pip install -r "${ROOT_DIR}/requirements.txt"

echo "Installing vLLM..."
pip install -r "${ROOT_DIR}/deploy/requirements-rag-server.txt"

# --------------------------------------------------------------------------------------------------
# 5. Create environment file from template
# --------------------------------------------------------------------------------------------------
ENV_FILE="${ROOT_DIR}/deploy/rag.env"
if [[ ! -f "${ENV_FILE}" ]]; then
    echo "Creating ${ENV_FILE} from template..."
    cp "${ROOT_DIR}/deploy/rag.env.example" "${ENV_FILE}"
    echo ""
    echo "================================================================="
    echo "IMPORTANT: Edit ${ENV_FILE} and fill in real values, especially:"
    echo "  - NCBI_API_KEY"
    echo "  - KSITES_EVIDENCE_DIR (point to webapp/results/evidence-data)"
    echo "================================================================="
    echo ""
else
    echo "Environment file already exists: ${ENV_FILE}"
fi

# --------------------------------------------------------------------------------------------------
# 6. Create cache and log directories
# --------------------------------------------------------------------------------------------------
mkdir -p "${ROOT_DIR}/logs/rag"
mkdir -p "${ROOT_DIR}/.cache/rag-pids"
mkdir -p "${ROOT_DIR}/.cache/huggingface"
mkdir -p "${ROOT_DIR}/.cache/rag"

# --------------------------------------------------------------------------------------------------
# 7. Pre-download models (optional but recommended)
# --------------------------------------------------------------------------------------------------
read -rp "Pre-download AWQ models now? This requires Hugging Face auth if needed. [y/N] " answer
if [[ "${answer,,}" == "y" ]]; then
    source "${ENV_FILE}"
    export HF_HOME="${ROOT_DIR}/.cache/huggingface"
    echo "Downloading Fast model: ${KSITES_FAST_MODEL}..."
    python - <<PY
from transformers import AutoModelForCausalLM, AutoTokenizer
import os
for model in [os.environ["KSITES_FAST_MODEL"], os.environ["KSITES_DEEP_MODEL"]]:
    print(f"Loading {model}...")
    AutoTokenizer.from_pretrained(model)
    AutoModelForCausalLM.from_pretrained(model, device_map="auto")
PY
fi

# --------------------------------------------------------------------------------------------------
# 8. Quick sanity checks
# --------------------------------------------------------------------------------------------------
echo ""
echo "Setup complete. Next steps:"
echo ""
echo "  1. Edit ${ENV_FILE} with real secrets and paths."
echo "  2. Check GPU usage: nvidia-smi"
echo "     If another process is using VRAM, lower KSITES_FAST_GPU_SHARE / KSITES_DEEP_GPU_SHARE in ${ENV_FILE}."
echo "  3. Source the environment:"
echo "       set -a; source ${ENV_FILE}; set +a"
echo "  4. Start the LLM servers:"
echo "       ${ROOT_DIR}/deploy/start_rag_models.sh"
echo "  5. Wait for both endpoints:"
echo "       curl http://127.0.0.1:8000/v1/models"
echo "       curl http://127.0.0.1:8001/v1/models"
echo "  6. Start Flask:"
echo "       python ${ROOT_DIR}/webapp/app.py"
echo "  7. Run validation:"
echo "       python ${ROOT_DIR}/tools/evaluate_rag_phenotype.py --mode fast --prompt-variant evidence --calibrate --out .cache/rag-fast-evidence.json"
echo ""
echo "Do not commit ${ENV_FILE} or .venv."
