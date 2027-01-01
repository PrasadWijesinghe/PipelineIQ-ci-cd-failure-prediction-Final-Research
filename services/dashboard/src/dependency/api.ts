const env = (import.meta as ImportMeta & { env?: Record<string, string | undefined> }).env;
const BASE_URL =
  env?.VITE_DEPENDENCY_EXPERT_URL?.replace(/\/$/, "") ?? "http://127.0.0.1:8101";

export interface DependencyHealth {
  status: string;
  model_version: string;
  kb_cases: number;
}

export async function fetchDependencyHealth(): Promise<DependencyHealth> {
  const res = await fetch(`${BASE_URL}/health`);
  if (!res.ok) {
    throw new Error(`Dependency expert health check failed (${res.status})`);
  }
  return res.json();
}

export async function submitDependencyPredict(
  context: Record<string, unknown>,
  deadlineMs = 10000
): Promise<unknown[]> {
  const res = await fetch(`${BASE_URL}/predict`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Deadline-Ms": String(deadlineMs),
    },
    body: JSON.stringify(context),
  });
  if (!res.ok) {
    throw new Error(`Dependency prediction failed (${res.status})`);
  }
  return res.json();
}