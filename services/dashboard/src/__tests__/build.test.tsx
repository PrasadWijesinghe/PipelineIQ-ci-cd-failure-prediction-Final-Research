import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { versusBaseline } from "../build/api";
import BuildDetailsPanel from "../build/BuildDetailsPanel";
import BuildExpertPage from "../build/BuildExpertPage";

const model = {
  model_version: "build/test",
  loaded: true,
  threshold: 0.3,
  test: { precision: 0.5, recall: 0.5, f1: 0.49, pr_auc: 0.51, roc_auc: 0.8, commits: 1000, failures: 90 },
  best_baseline: { description: "last build on the branch failed", f1: 0.5, pr_auc: 0.3 },
  sub_risks: {
    tsc: { trained: true, pr_auc: 0.4, failures: 50 },
    lint: { trained: true, pr_auc: 0.01, failures: 9 },
    bundler: { trained: false, pr_auc: null, failures: null },
  },
};
const examples = [
  { kind: "commits", name: "01_a_b_failed.json", label: "01 · a b · build failed" },
  { kind: "failures", name: "01_a_tsc.json", label: "01 · a · rules said tsc" },
];
const risk = {
  probability: 0.62,
  threshold: 0.3,
  alert: true,
  status: "ok",
  error_message: null,
  model_version: "build/test",
  sub_risks: { tsc: 0.4, lint: 0.02 },
  top_factors: [
    { feature: "branch_last_build_failed", value: true, shap_value: 0.9, direction: "raises", reason: "the previous build on this branch failed", path: null, line: null },
  ],
  latency_ms: 12,
};
const diagnosis = {
  status: "diagnosed",
  error_message: null,
  suggested_category: null,
  root_cause: "A property does not exist on the type.",
  confidence: 0.9,
  evidence: [{ source: "log", text: "error TS2339", line: 1, path: null }],
  retrieved_cases: [],
  remediation: { summary: "Add the property", steps: ["Open the file"] },
  details: { expert: "build", tool: "tsc", locations: [{ path: "src/a.ts", line: 7, code: "TS2339" }] },
  latency_ms: 5,
};

type Answer = { status?: number; body: unknown } | Error;
let answers: Record<string, Answer>;
let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  answers = {
    "/model": { body: model },
    "/examples": { body: examples },
    "/examples/commits/01_a_b_failed.json": { body: { repo: { owner: "a", name: "b" } } },
    "/examples/failures/01_a_tsc.json": { body: { job: 1 } },
    "/predict": { body: [risk] },
    "/diagnose": { body: diagnosis },
  };
  fetchMock = vi.fn((url: string) => {
    const answer = answers[url.replace("/build-api", "")];
    if (answer instanceof Error || answer instanceof DOMException) return Promise.reject(answer);
    return Promise.resolve(new Response(JSON.stringify(answer.body), { status: answer.status ?? 200 }));
  });
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => vi.unstubAllGlobals());

const open = async () => {
  render(<BuildExpertPage />);
  await screen.findByText(/Connected/);
};
const predictNow = () => fireEvent.click(screen.getByRole("button", { name: "Predict build risk" }));
const upload = (body: string, name = "mine.json") => {
  // jsdom's File has no text(); the page only needs these three fields.
  const file = { name, size: body.length, text: () => Promise.resolve(body) };
  fireEvent.change(screen.getByLabelText(/Upload a CommitContext/), { target: { files: [file] } });
};

describe("Build expert page", () => {
  it("compares the model with the best simple rule, also when it is worse", async () => {
    await open();
    expect(screen.getByText("0.010 below the best simple rule (0.500)")).toBeInTheDocument();
    expect(screen.getByText("0.210 above the best simple rule (0.300)")).toBeInTheDocument();
    expect(screen.getByText(/1,000 newest commits, 90 of them build failures/)).toBeInTheDocument();
  });

  it("predicts an example and marks the tool scores that cannot be trusted", async () => {
    await open();
    predictNow();
    expect(await screen.findByText("62.0%")).toBeInTheDocument();
    expect(screen.getByText("ALERT")).toBeInTheDocument();
    expect(screen.getByText("the previous build on this branch failed")).toBeInTheDocument();
    expect(screen.getByText(/What really happened: the build failed/)).toBeInTheDocument();
    expect(screen.getAllByText(/not reliable/)).toHaveLength(1);
    expect(screen.getByText(/not predicted: too few past failures/)).toBeInTheDocument();
    expect(screen.queryByText(/Be careful with nrwl\/nx/)).not.toBeInTheDocument();
  });

  it("warns about nrwl/nx, whose training labels are uncertain", async () => {
    await open();
    upload(JSON.stringify({ repo: { owner: "nrwl", name: "nx" } }));
    await screen.findByText("using the uploaded file");
    predictNow();
    expect(await screen.findByText(/Be careful with nrwl\/nx/)).toBeInTheDocument();
  });

  it("diagnoses a failed job with its file, line and code", async () => {
    await open();
    fireEvent.click(screen.getByRole("tab", { name: /After a failure/ }));
    fireEvent.click(screen.getByRole("button", { name: "Diagnose this failure" }));
    expect(await screen.findByText("TypeScript (tsc) failure")).toBeInTheDocument();
    const row = within(screen.getByRole("table")).getByText("src/a.ts").closest("tr");
    expect(row).toHaveTextContent("7");
    expect(row).toHaveTextContent("TS2339");
    expect(screen.getByRole("link", { name: "Failures" })).toHaveAttribute("href", "#/failures");
  });

  it("says when an AI model worded the diagnosis", async () => {
    answers["/diagnose"] = { body: { ...diagnosis, llm_model: "gemini-x" } };
    await open();
    fireEvent.click(screen.getByRole("tab", { name: /After a failure/ }));
    fireEvent.click(screen.getByRole("button", { name: "Diagnose this failure" }));
    expect(await screen.findByText(/worded by AI \(gemini-x\)/)).toBeInTheDocument();
  });

  it("hands a misrouted job back with the category it belongs to", async () => {
    answers["/diagnose"] = { body: { ...diagnosis, status: "misrouted", suggested_category: "dependency", details: null, remediation: null } };
    await open();
    fireEvent.click(screen.getByRole("tab", { name: /After a failure/ }));
    fireEvent.click(screen.getByRole("button", { name: "Diagnose this failure" }));
    expect(await screen.findByText("Not a build failure")).toBeInTheDocument();
    expect(screen.getByText("dependency")).toBeInTheDocument();
  });

  it("rejects an upload that is not JSON and names the wrong fields of one that is", async () => {
    await open();
    upload("not json");
    expect(await screen.findByRole("alert")).toHaveTextContent("mine.json is not valid JSON.");
    answers["/predict"] = { status: 422, body: { detail: [{ loc: ["body", "repo"], msg: "Field required" }] } };
    upload("{}");
    await screen.findByText("using the uploaded file");
    predictNow();
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("repo: Field required"));
  });

  it("explains how to start the expert when it is offline", async () => {
    answers["/model"] = new TypeError("Failed to fetch");
    render(<BuildExpertPage />);
    expect(await screen.findByText("Expert offline")).toBeInTheDocument();
    expect(screen.getByText(/uvicorn build_expert\.api:app --port 8102/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Predict build risk" })).toBeDisabled();
  });

  it("stays connected when only the examples fail", async () => {
    answers["/examples"] = { status: 500, body: {} };
    await open();
    expect(screen.getByText(/No example commits/)).toBeInTheDocument();
  });

  it.each([
    ["a timeout", new DOMException("timed out", "TimeoutError") as unknown as Error, /did not answer within 30 seconds/],
    ["a stopped container", { status: 502, body: {} }, /Could not reach the Build expert/],
    ["an empty answer", { body: [] }, /sent back no prediction/],
  ])("shows a readable message after %s", async (_name, answer, message) => {
    answers["/predict"] = answer;
    await open();
    predictNow();
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
  });

  it("does not show a score when the expert could not make one", async () => {
    answers["/predict"] = { body: [{ ...risk, probability: null, alert: false, status: "error", error_message: "broken" }] };
    await open();
    predictNow();
    expect(await screen.findByText(/could not score this commit\. broken/)).toBeInTheDocument();
  });

  it("says that a placeholder is answering when no model is loaded", async () => {
    answers["/model"] = { body: { model_version: "stub", loaded: false } };
    await open();
    expect(screen.getByText(/placeholders, not predictions/)).toBeInTheDocument();
  });
});

describe("BuildDetailsPanel", () => {
  it("shows the tool and the first eight places", () => {
    const locations = Array.from({ length: 10 }, (_, i) => ({ path: `src/f${i}.ts`, line: i + 1, code: "TS1" }));
    render(<BuildDetailsPanel details={{ tool: "tsc", locations }} />);
    expect(screen.getByText("TypeScript (tsc)")).toBeInTheDocument();
    expect(screen.getAllByRole("row")).toHaveLength(9);
    expect(screen.getByText("and 2 more")).toBeInTheDocument();
  });

  it("says so when the log names no file", () => {
    render(<BuildDetailsPanel details={{ tool: "other" }} />);
    expect(screen.getByText("No file or line could be read from the log.")).toBeInTheDocument();
  });
});

it("versusBaseline never calls equal scores better", () => {
  expect(versusBaseline(0.5, 0.5)).toBe("same as the best simple rule (0.500)");
  expect(versusBaseline(null, 0.5)).toBe("no baseline to compare with");
});
