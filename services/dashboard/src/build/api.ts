// Calls to the Build expert (experts/build), through the dev server's /build-api proxy.
// Types mirror shared/contracts (RiskOutput, Diagnosis) for the fields this page shows.

export const BUILD_API = "/build-api";

export const TOOL_NAMES: Record<string, string> = {
  tsc: "TypeScript (tsc)",
  eslint: "ESLint",
  bundler: "Bundler",
  other: "Build (format or other)",
};

export type RiskFactor = {
  feature: string;
  value: string | number | boolean;
  shap_value: number;
  direction: "raises" | "lowers";
  reason: string;
  path: string | null;
  line: number | null;
};

export type RiskOutput = {
  probability: number | null;
  threshold: number;
  alert: boolean;
  status: "ok" | "degraded" | "error";
  error_message: string | null;
  model_version: string;
  sub_risks: Record<string, number>;
  top_factors: RiskFactor[];
  latency_ms: number;
};

export type BuildLocation = { path: string; line: number | null; code: string | null };

export type Diagnosis = {
  status: "diagnosed" | "misrouted" | "error";
  error_message: string | null;
  suggested_category: string | null;
  root_cause: string | null;
  confidence: number | null;
  evidence: { source: string; text: string; line: number | null; path: string | null }[];
  retrieved_cases: { case_id: string; similarity: number; summary: string; fix_summary: string }[];
  remediation: { summary: string; steps: string[] } | null;
  llm_model?: string | null;
  details: { expert: string; tool?: string; locations?: BuildLocation[] } | null;
  latency_ms: number;
};

export type SubRiskQuality = { trained: boolean; pr_auc: number | null; failures: number | null };

export type ModelSummary = {
  model_version: string;
  loaded: boolean;
  threshold?: number;
  dataset_id?: string;
  test?: {
    precision: number | null;
    recall: number | null;
    f1: number | null;
    pr_auc: number | null;
    roc_auc: number | null;
    commits: number | null;
    failures: number | null;
  };
  /** How well each tool's own model ranked the test commits (keys: tsc, lint, bundler). */
  sub_risks?: Record<string, SubRiskQuality>;
  best_baseline?: { description: string | null; f1: number | null; pr_auc: number | null };
};

export type ExampleKind = "commits" | "failures";
export type Example = { kind: ExampleKind; name: string; label: string };

/** A commit or failed job to send: from the kit's examples or an uploaded file. */
export type Input = { label: string; body: unknown; actual: "failed" | "passed" | null };

// DEFAULT: a prediction takes milliseconds; 30 s covers a slow first answer.
const TIMEOUT_MS = 30_000;
const UNREACHABLE = "Could not reach the Build expert. Check that it is running, then try again.";
// What nginx answers when the expert's container is down.
const GATEWAY_ERRORS = new Set([502, 503, 504]);

/** FastAPI's `detail`: a sentence, or a list of the fields that are wrong. */
function detailText(detail: unknown): string {
  if (typeof detail === "string") return detail;
  if (!Array.isArray(detail)) return detail == null ? "" : JSON.stringify(detail);
  return (detail as { loc?: (string | number)[]; msg?: string }[])
    .slice(0, 3)
    .map((d) => `${(d.loc ?? []).filter((p) => p !== "body").join(".") || "file"}: ${d.msg ?? "not valid"}`)
    .join("; ");
}

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`${BUILD_API}${path}`, {
      ...init,
      headers: { "Content-Type": "application/json" },
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
  } catch (e) {
    if (e instanceof DOMException && e.name === "TimeoutError") {
      throw new Error(`The Build expert did not answer within ${TIMEOUT_MS / 1000} seconds. Try again.`);
    }
    throw new Error(UNREACHABLE);
  }
  if (GATEWAY_ERRORS.has(response.status)) throw new Error(UNREACHABLE);
  if (!response.ok) {
    let detail = "";
    try {
      const body = (await response.json()) as { detail?: unknown };
      detail = detailText(body.detail);
    } catch {
      detail = response.statusText;
    }
    if (response.status === 422) throw new Error(`This file does not have the expected fields. ${detail.slice(0, 300)}`);
    throw new Error(`The Build expert answered ${response.status}${detail ? `: ${detail.slice(0, 300)}` : ""}`);
  }
  return (await response.json()) as T;
}

export const getModel = () => call<ModelSummary>("/model");
export const getExamples = () => call<Example[]>("/examples");
export const getExample = (e: Example) => call<unknown>(`/examples/${e.kind}/${encodeURIComponent(e.name)}`);
export const predict = (context: unknown) =>
  call<RiskOutput[]>("/predict", { method: "POST", body: JSON.stringify(context) }).then((r) => {
    if (!r[0]) throw new Error("The Build expert sent back no prediction.");
    return r[0];
  });
export const diagnose = (failure: unknown) =>
  call<Diagnosis>("/diagnose", { method: "POST", body: JSON.stringify(failure) });

/** What really happened, from the kit's file names (`..._failed.json`, `..._passed.json`). */
export function actualFromName(name: string): "failed" | "passed" | null {
  if (name.endsWith("_failed.json")) return "failed";
  if (name.endsWith("_passed.json")) return "passed";
  return null;
}

/** "owner/name" of the commit or job, when the JSON has it. */
export function repoOf(body: unknown): string | null {
  const repo = (body as { repo?: { owner?: unknown; name?: unknown } } | null)?.repo;
  return typeof repo?.owner === "string" && typeof repo.name === "string" ? `${repo.owner}/${repo.name}` : null;
}

// Repos whose training labels did not hold up in the manual label check (docs/experts/build.md).
const UNCERTAIN_REPOS = new Set(["nrwl/nx"]);
export const hasUncertainLabels = (body: unknown): boolean => UNCERTAIN_REPOS.has(repoOf(body)?.toLowerCase() ?? "");

// DEFAULT: below this test PR-AUC (1 is perfect) a tool's score is shown as unreliable.
const MIN_SUB_RISK_PR_AUC = 0.1;
export const isUnreliable = (q: SubRiskQuality | undefined): boolean =>
  q?.pr_auc != null && q.pr_auc < MIN_SUB_RISK_PR_AUC;

/** The model's test score next to the best simple rule's, in words. */
export function versusBaseline(score: number | null | undefined, baseline: number | null | undefined): string {
  if (score == null || baseline == null) return "no baseline to compare with";
  const diff = score - baseline;
  if (Math.abs(diff) < 0.0005) return `same as the best simple rule (${baseline.toFixed(3)})`;
  return `${Math.abs(diff).toFixed(3)} ${diff > 0 ? "above" : "below"} the best simple rule (${baseline.toFixed(3)})`;
}

export const pct = (p: number | null | undefined, digits = 1): string =>
  p == null ? "n/a" : `${(p * 100).toFixed(digits)}%`;

/** The dashboard's risk level: alert = high, at least half the threshold = medium, else low. */
export function levelOf(r: RiskOutput): "high" | "medium" | "low" | "none" {
  if (r.status === "error" || r.probability == null) return "none";
  if (r.alert) return "high";
  return r.probability >= r.threshold * 0.5 ? "medium" : "low";
}
