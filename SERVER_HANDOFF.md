# K-Sites Server Handoff

> Give this file to the Kimi Code instance on the Linux GPU server. It summarizes the current state of the whole K-Sites project and the exact next steps.
>
> Target server: Ubuntu 26.04, NVIDIA RTX PRO 6000 Blackwell Server Edition (96 GB GDDR7), 2× Intel Xeon 6515P, 1 TiB RAM.
>
> Scope: this server will run the **entire K-Sites Flask backend** (organism/GO resolution, analysis pipeline, job queue, measured-knockout evidence API, and the new local RAG feature). The static frontend remains hosted on GitHub Pages.

---

## 1. Project overview

**K-Sites** helps molecular biologists choose a safe gene to knockout. For a chosen Gene Ontology (GO) term it ranks genes by:

- Pleiotropy (how many biological processes the gene is involved in)
- Measured knockout evidence from mouse, yeast, zebrafish, fly, worm, human cell lines
- gnomAD population constraint, GTEx expression, Ensembl paralogs
- For genes with no measured data: an optional RAG phenotype prediction from PubMed abstracts

**Live public site:** hosted on GitHub Pages (`site/`), built by `.github/workflows/pages.yml`.
**Backend:** Flask app (`webapp/app.py`) that runs locally and is exposed through ngrok/cloudflared.

---

## 2. Repository state

- **Git remote:** `mine` → `https://github.com/Shubham-Kumar-13/K-sites.git`
- **Default branch:** `main` at `ee66c47` — this is the current live website code, **untouched**.
- **Active development branch:** `feature/local-open-source-rag` at `a66e12e`
- **Other local branch:** `ui-redesign` (no unique commits)

The `feature/local-open-source-rag` branch is now on GitHub. Clone it directly:

```bash
git clone -b feature/local-open-source-rag https://github.com/Shubham-Kumar-13/K-sites.git
```

---

## 3. What this server runs

The Flask backend (`webapp/app.py`) is the heart of K-Sites. It exposes the API that the static GitHub Pages frontend calls. Its responsibilities include:

- **Organism and GO term resolution:** convert a free-text organism name to a TaxID and a GO term name/ID to a gene list.
- **Analysis pipeline:** score genes by pleiotropy, collect measured knockout evidence, and rank genes by safety.
- **Job queue:** SQLite-backed async job runner for long analyses.
- **Measured-knockout evidence API:** serve pre-built evidence JSON files from `webapp/results/evidence-data/`.
- **RAG phenotype prediction:** optional local LLM inference for genes without measured data.
- **Results export:** CSV, XLSX, and static HTML report generation.

The static site in `site/` is built separately by GitHub Actions and points its API base at this backend.

### RAG changes on this branch

The old RAG system (free MiniLM embedding + optional user-provided OpenAI API key) has been replaced with a fully local, open-source LLM pipeline.

### New RAG behavior

- **Single on/off toggle** in the UI for phenotype prediction.
- **Two inference modes:**
  - **Fast search** — lighter model, faster, for many genes.
  - **In-depth search** — stronger model, slower, for deeper reasoning.
- **No user API key required.** The website uses the project's own NCBI API key (stored as an environment variable, not in code).
- **Biomedical retrieval:** PubMed/Europe PMC search, MedCPT cross-encoder reranking, abstract deduplication.
- **Structured reasoning:** the LLM returns JSON evidence with PMID citations; citations are validated before they change a verdict.
- **Graceful degradation:** In-depth falls back to Fast; if both fail, the gene gets `UNKNOWN` rather than a guessed severity.
- **No gene cap** on RAG — it runs on every unmeasured gene the user requests (bounded by PubMed `retmax` and context-token budget).

### Key files changed/added

- `k_sites/rag_system/` — new retrieval, prompt, and inference engine
- `k_sites/workflow/safety_recommender.py` — updated to consume structured RAG output
- `webapp/app.py` — new `rag_mode` column, Fast/In-depth UI toggle, removed API-key fields
- `webapp/static/js/engine/safety.js`, `webapp/static/js/results.js` — updated UI controls
- `webapp/utils/help_content.py` — updated help text
- `deploy/RAG_SERVER.md` — production server instructions
- `tools/evaluate_rag_phenotype.py` — reproducible benchmark and calibration

### Local validation done on this PC

- Both 8B and 32B GGUF models downloaded.
- `llama.cpp` Windows runtime downloaded.
- 32B smoke test passed (mock abstract → valid JSON evidence).
- 8B unit test passed (mock PubMed result → valid structured prediction).
- 47-gene website preview job ran to completion on CPU (human, GO:0006284 base-excision repair, Fast mode).
- Real PubMed → 8B inference **timed out** after 15 minutes because CPU inference is too slow.
- **Result card with real RAG citations was not verified on this PC.**

---

## 4. What is pending

1. **Set up the Linux GPU server** for the whole K-Sites Flask backend using the plan below.
2. **Verify the backend basics:** health endpoint, organism/GO resolution, evidence data serving, and a small analysis job.
3. **Check for existing GPU processes** and adjust vLLM GPU memory shares if needed.
4. **Download the production AWQ models** and run them with vLLM.
5. **Run a real open-model benchmark** using `tools/evaluate_rag_phenotype.py` and compare Fast vs In-depth prompt variants.
6. **Verify the website result card** shows real, verified PMID citations.
7. **Decide whether to merge** `feature/local-open-source-rag` into `main` after validation.

---

## 5. Server hardware and space

Actual target server:

- **GPU:** NVIDIA RTX PRO 6000 Blackwell Server Edition (96 GB GDDR7 VRAM)
- **CPU:** 2 × Intel Xeon 6515P (64 threads)
- **RAM:** 1 TiB
- **Disk:** 169 GB free on root, 337 GB free on `/data`

**Important:** at handoff time, another process is already using ~27.5 GB VRAM on the GPU. Before starting vLLM, check `nvidia-smi` and either stop that process (if safe) or reduce vLLM's GPU memory shares so all three workloads fit in 96 GB.

Model file sizes:

| Model | Purpose | Approximate size |
|---|---|---|
| `hugging-quants/Meta-Llama-3.1-8B-Instruct-AWQ-INT4` | Fast search | ~5 GB |
| `Qwen/Qwen2.5-32B-Instruct-AWQ` | In-depth search | ~20 GB |

---

## 6. Server setup plan

### 6.1 Copy what you can from this PC

You can copy:

- The entire git repository
- `webapp/results/evidence-data/` (measured knockout evidence, ~21 MB)

You **cannot** copy and reuse directly:

- `.venv/` — it is a Windows virtual environment; recreate it on Linux.
- `.cache/llama-runtime/` — `llama-server.exe` and DLLs are Windows-only.
- `cloudflared.exe` — Windows binary.

For best GPU performance, do **not** reuse the local GGUF files. Download the AWQ models and serve them with vLLM.

### 6.2 Install dependencies

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install -r deploy/requirements-rag-server.txt
```

### 6.3 Configure environment

Create `deploy/rag.env` from `deploy/rag.env.example` and fill in at least:

```bash
NCBI_API_KEY=<the project's NCBI key>
KSITES_FAST_MODEL=hugging-quants/Meta-Llama-3.1-8B-Instruct-AWQ-INT4
KSITES_FAST_LLM_BASE_URL=http://127.0.0.1:8000/v1
KSITES_DEEP_MODEL=Qwen/Qwen2.5-32B-Instruct-AWQ
KSITES_DEEP_LLM_BASE_URL=http://127.0.0.1:8001/v1
KSITES_EVIDENCE_DIR=/path/to/webapp/results/evidence-data
```

Do not commit `deploy/rag.env` — it contains secrets.

### 6.4 Check GPU usage before starting vLLM

Before launching the models, check what is already on the GPU:

```bash
nvidia-smi
ps -fp <PID-of-any-existing-gpu-process>
```

If another process is using VRAM and you cannot stop it, reduce vLLM's shares in `deploy/rag.env` so the total fits in 96 GB. For example, if an unrelated process is using ~27 GB:

```bash
KSITES_FAST_GPU_SHARE=0.15      # ~14 GB
KSITES_DEEP_GPU_SHARE=0.35      # ~34 GB
```

If the GPU is free, the defaults (0.25 / 0.60) are fine.

### 6.5 Start the LLM servers

```bash
set -a; source deploy/rag.env; set +a
chmod +x deploy/start_rag_models.sh
deploy/start_rag_models.sh
```

Wait for both endpoints:

```bash
curl http://127.0.0.1:8000/v1/models
curl http://127.0.0.1:8001/v1/models
```

### 6.5 Start Flask

```bash
set -a; source deploy/rag.env; set +a
python webapp/app.py
```

Check the backend is healthy:

```bash
curl http://127.0.0.1:5000/api/health
curl -s -H "X-KSites-Token: token" http://127.0.0.1:5000/api/auth/check
```

The public site (GitHub Pages) should point its API base at this Flask backend. If the backend port or host changes, rebuild the static site with:

```bash
python tools/build_static_site.py --api-base https://your-server.example.com --out site
```

---

## 7. Validation checklist on the server

Run these before claiming the backend is ready:

```bash
# 1. Unit tests
python -m pytest tests/test_rag_system.py tests/test_biological_retriever.py tests/test_site_builders.py tests/test_markdown_lite.py -v

# 2. Backend basics
python -c "from k_sites.workflow.pipeline import run_pipeline; print('pipeline import OK')"
curl http://127.0.0.1:5000/api/health

# 3. Run a small analysis job end-to-end (no RAG first)
# Use the web UI or the CLI to analyze a small GO term, e.g. human GO:0006284.

# 4. Real-model calibration (Fast, evidence prompt)
python tools/evaluate_rag_phenotype.py --mode fast --prompt-variant evidence --calibrate \
  --out .cache/rag-fast-evidence.json

# 3. Real-model calibration (Fast, concise prompt)
python tools/evaluate_rag_phenotype.py --mode fast --prompt-variant concise --calibrate \
  --out .cache/rag-fast-concise.json

# 4. Real-model calibration (In-depth)
python tools/evaluate_rag_phenotype.py --mode in_depth --prompt-variant evidence --calibrate \
  --out .cache/rag-deep-evidence.json --include-keyword
```

Compare:

- Lethal sensitivity
- Viable false-alarm rate
- UNKNOWN coverage
- Whether cited PMIDs are real and support the claim
- Runtime per gene
- Model-downgrade events

Set `KSITES_RAG_CONFIDENCE_THRESHOLD` only from these calibration results.

---

## 8. Known test state

- The stale `lastfailed` pytest cache was cleared on this PC.
- Two real test failures were fixed and committed in `f2e8bb4`:
  - `tests/test_markdown_lite.py` — updated for heading IDs
  - `tools/build_static_site.py` — fixed rerun-link rewriting for static site
- Run `pytest` on the server to confirm the suite is green before merging.

---

## 9. Important notes for the server-side agent

- **Do not commit secrets.** `deploy/rag.env`, `.env`, and any API keys stay local.
- **Do not modify `main` directly.** Keep work on `feature/local-open-source-rag` until validated.
- **The live website on `main` must keep working.** Any merge to `main` should be tested end-to-end.
- **CPU preview is not production.** The GGUF files on this PC were only for local validation. Use vLLM + AWQ on the RTX PRO 6000.
- **The 32B model needs most of the GPU.** MedCPT retrieval and reranking default to CPU in `deploy/rag.env.example` to leave VRAM for the LLMs.

---

## 10. Useful references

- `deploy/RAG_SERVER.md` — detailed production server instructions
- `ARCHITECTURE.md` — overall system architecture
- `DEPLOYMENT.md` — deployment notes for the live site
- `FEATURE_IMPLEMENTATION_SUMMARY.md` — feature changelog
- `webapp/utils/help_content.py` — user-facing explanations of evidence types and RAG
- `k_sites/knockout_evidence/assessment.py` — how "estimate" evidence is calculated
- `k_sites/workflow/safety_recommender.py` — how safety verdicts are assigned
- `k_sites/workflow/pipeline.py` — overall analysis pipeline

---

## 11. Current working directory context

This handoff was generated from:

```
C:\Users\HP\Desktop\Work\K-Sites
Branch: feature/local-open-source-rag
Commit: 388e06e
Date: 2026-12-03
```
