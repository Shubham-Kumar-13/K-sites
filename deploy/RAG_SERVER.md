# Open-model RAG on the Linux GPU server

The website and Flask API use the same code on Windows and Linux. The LLMs run only on the
server; browsers never receive an NCBI or model-provider key. vLLM exposes an OpenAI-compatible
API on two loopback ports.

| Mode | Model | Default endpoint |
|---|---|---|
| Fast | `hugging-quants/Meta-Llama-3.1-8B-Instruct-AWQ-INT4` | `http://127.0.0.1:8000/v1` |
| In-depth | `Qwen/Qwen2.5-32B-Instruct-AWQ` | `http://127.0.0.1:8001/v1` |

The default GPU shares are 25% and 60%. Check actual free memory with `nvidia-smi` before
starting them; do not assume a particular A6000 memory configuration. MedCPT retrieval and
reranking default to CPU in `rag.env.example` to reserve GPU memory for the LLMs.

## 1. Install

Use a Python environment supported by the server's vLLM build, then install the K-Sites
dependencies and vLLM:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install -r deploy/requirements-rag-server.txt
```

Accept the model licences on Hugging Face and authenticate if either download requires it.
Do not put Hugging Face or NCBI tokens in Git, the static site, or browser JavaScript.

## 2. Configure and start

```bash
cp deploy/rag.env.example deploy/rag.env
# Edit deploy/rag.env locally; it contains secrets and must not be committed.
set -a; source deploy/rag.env; set +a
chmod +x deploy/start_rag_models.sh
deploy/start_rag_models.sh
```

The script writes logs to `logs/rag/` and PIDs to `.cache/rag-pids/`. Wait for both endpoints:

```bash
curl http://127.0.0.1:8000/v1/models
curl http://127.0.0.1:8001/v1/models
```

Start Flask with the same environment loaded. Keep the two vLLM ports on loopback unless a
separate authenticated reverse proxy is configured. The public website talks only to Flask.

## 3. Validate before deployment

Run the unit tests and a small real analysis first. Then evaluate both prompt variants. The
benchmark calibrates only on calibration genes and reports the untouched hold-out separately:

```bash
python tools/evaluate_rag_phenotype.py --mode fast --prompt-variant evidence --calibrate \
  --out .cache/rag-fast-evidence.json
python tools/evaluate_rag_phenotype.py --mode fast --prompt-variant concise --calibrate \
  --out .cache/rag-fast-concise.json
python tools/evaluate_rag_phenotype.py --mode in_depth --prompt-variant evidence --calibrate \
  --out .cache/rag-deep-evidence.json --include-keyword
```

Compare lethal sensitivity, viable false alarms, UNKNOWN coverage, per-gene quotations, runtime,
and model-downgrade events. Set `KSITES_RAG_CONFIDENCE_THRESHOLD` only from calibration results.
A real model report is required before claiming improved accuracy; a mock endpoint verifies only
the API contract and failure handling.

## Operations

- Abstracts, searches, aliases, ranked retrieval, and completed predictions are cached under
  `KSITES_RAG_CACHE_DIR`. Failed inference is not cached.
- In-depth inference retries on the Fast endpoint and labels the downgrade. If both fail, the
  gene receives UNKNOWN rather than a guessed severity.
- `KSITES_RAG_SEARCH_RETMAX` bounds each PubMed query before deduplication. It is not a gene cap
  or an output-paper cap; ranked abstracts are packed by `KSITES_RAG_CONTEXT_TOKENS`.
- NCBI allows about 10 requests/second with a key and 3 without. K-Sites serializes its NCBI
  request slots across worker threads and caches responses to reduce shared-key pressure.
- Increase `KSITES_MAX_PARALLEL_JOBS` only after measuring GPU memory and queue latency. The
  existing default is unchanged.
