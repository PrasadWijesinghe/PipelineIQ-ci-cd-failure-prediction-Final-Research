# Dependency & Runtime Expert (Member 1)

Folder `experts/dependency`, package `dependency_expert`, schema `dependency`, port 8101.
Proposal: C1, "Intelligent Dependency & Runtime Failure Expert" (E.M.S. Lakshan Bandara Ekanayaka, IT23209466).

## 1. What it does

- **Before a run (`POST /predict`):** for each commit (`scope="commit"`), predict the risk that CI fails due to dependency resolution, lockfile drift, native module builds, or Node.js runtime incompatibility. Explain alerts with up to 5 SHAP `RiskFactor`s pointing to concrete manifest, lockfile, or runtime changes.
- **After a failure (`diagnose:dependency` worker):** inspect the sanitised failed-job log using the 14-indicator regex classifier (`features/log_features.py`), decline non-dependency failures with `status="misrouted"`, retrieve verified past fixes from `dependency.kb_cases` (`pgvector` + `tsvector` RRF), and produce a grounded `Diagnosis` with `DependencyDetails`.
- **Feedback loop (`POST /review`):** when a developer confirms the cause (`cause_confirmed=True`) and the verifying run passes (`verifying_run_passed=True`), store the verified fix as a `VerifiedCase` in `dependency.kb_cases` (with `repo_licence`).

## 2. Repos and workflows

### 2.1 Repo list (`config/repos/dependency.yaml`)

19 enabled permissive-licence (`MIT`, `Apache-2.0`) Node.js repositories spanning backend frameworks (`expressjs/express`, `nestjs/nest`, `fastify/fastify`, `koajs/koa`, `strapi/strapi`), frontend/build tools (`vercel/next.js`, `facebook/react`, `vitejs/vite`, `webpack/webpack`, `eslint/eslint`), ORMs (`prisma/prisma`, `Automattic/mongoose`, `typeorm/typeorm`, `sequelize/sequelize`), and package/test tooling (`pnpm/pnpm`, `axios/axios`, `jestjs/jest`, `vitest-dev/vitest`, `microsoft/playwright`), plus 69 disabled candidate repositories (`licence: TODO`; 88 total) managed via `scripts/load_groups.py` (`config/dependency_repository_groups.yaml`).

### 2.2 Workflow selection and collection

- Empty `workflows: []` triggers auto-detection via `config/workflow_detection.yaml`.
- Failed-job logs are sanitised via `shared/sanitise` before storage or classification; raw unredacted logs are never persisted.

## 3. Labels and log classification

Failed jobs are classified using the 14 deterministic boolean indicators in `dependency_expert/features/log_features.py` combined with manual verification (`master_dataset.py`):

| Failure Kind (`DependencyDetails.kind`) | Primary Log Signatures (current `log_features.py`) |
|---|---|
| `version_conflict` | `ERESOLVE`, `ERR_PNPM_PEER_DEP_ISSUES`, `YN0002`, `YN0060`, `YN0086`, `ETARGET`, `ENOVERSIONS`, conflicting peer dependencies, unable to resolve dependency tree |
| `lockfile_mismatch` | `ELOCKVERIFY`, `ERR_PNPM_*` lockfile errors, lockfile out-of-sync / outdated / mismatch / incompatible messages, `uv.lock` parse errors |
| `node_incompatibility` | `EBADENGINE`, `NODE_MODULE_VERSION`, `ERR_DLOPEN_FAILED`, `gyp ERR!`, native binding / `node-gyp` / `prebuild-install` failures |
| `missing_package` | `E404`, `MODULE_NOT_FOUND`, `ERR_MODULE_NOT_FOUND`, `TS2307`, `TS2305`, `Cannot find module/package`, `No module named`, missing dependency source |
| `other` | `EINTEGRITY`, checksum/digest mismatch, `preinstall` / `install` / `postinstall` / `prepare` lifecycle script failures |

Note: `log_features.py` currently retains a few Python/`uv`/`mypy` patterns inherited from the prototype audit (`uv.lock`, `pip install`, `mypy`, `No module named`); Node.js CI patterns remain the primary target for the platform model. Jobs showing only test assertions, lint/type errors, CI permissions, or external network timeouts without dependency indicators are declined with `status="misrouted"` and routed to `TEST`, `BUILD`, or `INFRA`.

## 4. Features (pre-run)

All 34 pre-execution features are computed in `dependency_expert/features/pre_execution.py` using identical pure functions for training and `/predict` serving. Plain-language SHAP templates live in `dependency_expert/features/descriptions.yaml` using per-direction `{raises, lowers}` keys (unlike `build_expert`'s flat single-template map, so fallback negative factors also get accurate wording). Missing runtime or history values are `None`, never sentinel numbers (`0` or `-1`).

| Group | Count | Signals | Source in `CommitContext` |
|---|---|---|---|
| A. Manifest & Semver Diff | 14 | `package.json` count, deps added/removed/updated, major/minor/patch semver bumps, wildcard/git/workspace specs, `peerDependencies`, `engines`, `overrides`/`resolutions`, install lifecycle scripts (`preinstall`/`install`/`postinstall`/`prepare`), manifest churn | `FileSnapshot` (`PACKAGE_MANIFEST`) with patch fallback |
| B. Lockfile Consistency | 6 | Lockfiles changed, additions/deletions, `manifest_changed_without_lockfile`, `lockfile_changed_without_manifest`, multiple lockfiles changed | `ChangedFile` (`LOCKFILE`, `PACKAGE_MANIFEST`) |
| C. Runtime & CI Environment | 9 | Distinct Node versions, min/max Node major, Node major spread across matrix, workflow/`.nvmrc`/`.npmrc` changes, frozen-lockfile install commands (`npm ci`, `--frozen-lockfile`), Windows/macOS runners, dependency-bot branch, PR flag | `CommitContext.workflow_jobs`, `changed_files`, `branch`, `event` |
| D. Historical Risk | 5 | 30d and 90d dependency failure rates, consecutive dependency failure streak, hours since last dependency failure, overlap with previously failing packages | Historical records strictly with `created_at < context.history_cutoff` |

**No look-ahead leakage:** historical metrics only consider runs completed strictly before `CommitContext.history_cutoff`.

## 5. Model, serving, and explanations

- **Dependencies (`experts/dependency/pyproject.toml`):** `pandas`, `scikit-learn`, `shap`, and `xgboost` currently sit under the optional `prototype` extra, and neither `numpy` nor `pyarrow` is listed directly yet. Organize training/serving dependencies and add `numpy` and `pyarrow` before reading `rows.parquet` / `outcomes.parquet` in production training and serving.
- **Baseline:** Logistic Regression on Groups A–D (plus a manifest/lockfile-mismatch heuristic baseline).
- **Primary candidates:** XGBoost and Random Forest classifiers evaluated with temporal splits (embargoed on `history_cutoff`) and leave-one-repo-out (`GroupKFold`) cross-validation.
- **Calibration & threshold:** Probability calibration (isotonic/sigmoid) with an operating threshold tuned on validation data for high precision (`>= 0.80`).
- **Serving (`serving.py`):** Configured via `DEPENDENCY_MODEL_DIR` (mirroring `build_expert`'s `BUILD_MODEL_DIR` / `BuildPredictor` design pattern without cross-expert imports). Loads the exported model bundle (`models/dependency/<version>/`) along with the training dataset's `outcomes.parquet` and `manifest.json` (`data_dir/datasets/<dataset_id>/`) for identical history lookups. Falls back to the deterministic stub when unset or unloadable, returns `status="degraded"` when a repository has no stored history, and keeps existing stub tests green.
- **Explanations:** `shap.TreeExplainer` converts up to 5 attributions into `RiskFactor` objects using `features/descriptions.yaml` (`direction` matches the sign of `shap_value`, missing/zero/false features are skipped from normal SHAP reasons, and alerts always carry at least one reason).

## 6. Diagnosis and knowledge base

- **Knowledge base (`dependency.kb_cases`):** Uses an expert-owned Alembic setup (`alembic.ini` + `migrations/`, mirroring `experts/testing`) to create `dependency.kb_cases` (`vector(384)` + `tsvector` RRF hybrid search via `shared/embeddings`). Stores `VerifiedCase` entries with `repo_licence` only after `ReviewDecision.cause_confirmed=True` and `verifying_run_passed=True` (`POST /review`). `GET /health` reports the current `kb_cases` count.
- **LLM gateway client (`rag/gateway.py`):** Mirrors the safe single-call gateway pattern with `EXPERT_NAME="dependency"`, calling `POST LLM_GATEWAY_URL/complete` with a hard timeout and no retries. Converts failures (`429`, `502`, timeouts) into `GatewayUnavailable` and falls back to deterministic diagnosis text. Never logs prompts, raw replies, or secrets.
- **Post-failure diagnosis (`diagnose.py`):** Reads `DATA_DIR/<log_ref>` (falling back to `log_excerpt`), extracts the 14 log indicators, infers `DependencyDetails.kind` and implicated package names, retrieves top-3 cases via hybrid RRF search, and optionally refines root cause and remediation via `rag/gateway.py` and `rag/prompts/diagnose.md` (enabled via `DEPENDENCY_LLM=on`). Remediation may only cite retrieved `case_id`s.

## 7. Current status & repo notes

- **Platform expert (`experts/dependency/`, port 8101):** `api.py`, `predict.py`, `diagnose.py`, and `worker.py` still run stub logic while Tasks D3–D8 replace them incrementally.
- **PP1 prototype (`services/dependency_api/main.py` & `models/dependency/xgboost_log_only.joblib`):** Separate standalone log classifier API used for PP1; kept distinct from the contract-based expert.
- **Dashboard (`services/dashboard/src/dependency/`):** Currently uses standalone PP1 types (`DEPENDENCY_FAILURE | OTHER_FAILURE`) and `mockData.ts` with no `api.ts`; wiring to live `/predict` and `/diagnoses` endpoints is planned in Task D8.
- **Environment variables:** Add `DEPENDENCY_MODEL_DIR` and `DEPENDENCY_LLM` to `.env.example` when implemented (alongside existing `LLM_GATEWAY_URL`).

## 8. Implementation plan (Tasks D1–D8)

| Task | Scope | Key Files | Status / Success Criteria |
|---|---|---|---|
| **D1** | Design Doc | `docs/experts/dependency.md` | **Done** (matches `docs/experts/README.md` & shared contracts) |
| **D2** | Pre-Execution Features + Tests | `features/pre_execution.py`, `features/descriptions.yaml`, `tests/test_pre_execution.py` | **Done** (34 pure features, no look-ahead leakage; 18/18 pytest, ruff, mypy clean) |
| **D3** | Data Ingestion & Frozen Dataset | `dataset/builder.py`, `data/datasets/dependency/v1/` | Pending (`rows.parquet`, `outcomes.parquet`, sha256 `manifest.json`, verified labels) |
| **D4** | Baseline + Model Training | `model/baselines.py`, `model/train.py`, `config/dependency_model.yaml` | Pending (LogReg vs XGBoost/RF, temporal + LORO CV, calibration, exported bundle `models/dependency/v1/`) |
| **D5** | SHAP Serving Layer | `model/explain.py`, `serving.py`, `predict.py` | Pending (`DependencyPredictor`, top ≤5 `RiskFactor`s; stub fallback when unset) |
| **D6** | Knowledge Base (`pgvector`) | `db.py`, `migrations/`, `rag/kb.py` | Pending (`make migrate` creates `dependency.kb_cases`; hybrid RRF retrieval) |
| **D7** | LLM + RAG Diagnosis Worker | `rag/gateway.py`, `rag/prompts/diagnose.md`, `diagnose.py`, `worker.py` | Pending (valid `Diagnosis` with `DependencyDetails`, misrouted check, safe LLM timeout fallback) |
| **D8** | Review Loop & Dashboard | `api.py`, `services/dashboard/src/dependency/api.ts` | Pending (`POST /review` write-back, `/health` `kb_cases` count, live UI, `make check` green) |

## 9. Hard rules

- **No edits to `shared/contracts/`:** boundary contracts remain frozen.
- **No cross-expert imports:** import only from `shared/`; never import `build_expert` or `testing_expert`.
- **No look-ahead leakage:** history queries must filter strictly on `created_at < context.history_cutoff`.
- **No secrets or raw logs:** store sanitised logs only; store author/reviewer identities as salted SHA-256 hashes; never print `.env`.
- **Offline tests:** unit tests make no real network or LLM calls (`LLM_PROVIDER=mock`); bind `127.0.0.1` for local Windows runs.