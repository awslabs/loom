// Per-run limits and managed-agent allowed tools (issue #97).
import type { RunLimitName, RunLimits } from "@/api/types";

/** Loom's defaults when an owner leaves a limit unset (backend: LOOM_DEFAULT_*). */
export const DEFAULT_MAX_ITERATIONS = 75;
export const DEFAULT_TIMEOUT_SECONDS = 3600;

// Same bounds the backend enforces on owner ceilings.
export const RUN_LIMIT_BOUNDS: Record<RunLimitName, number> = {
  max_iterations: 10_000,
  timeout_seconds: 8 * 60 * 60,
  max_output_tokens: 10_000_000,
};

const LIMIT_LABELS: Record<RunLimitName, string> = {
  max_iterations: "Iterations",
  timeout_seconds: "Timeout",
  max_output_tokens: "Output tokens",
};

export interface RunLimitInputs {
  maxIterations: string;
  timeoutSeconds: string;
  maxOutputTokens: string;
}

export const EMPTY_RUN_LIMIT_INPUTS: RunLimitInputs = { maxIterations: "", timeoutSeconds: "", maxOutputTokens: "" };

/** Placeholder for a blank limit input: the default it falls back to. */
export function defaultLimitPlaceholder(serverDefault: number | null | undefined, fallback: number | null): string {
  const value = serverDefault === undefined ? fallback : serverDefault;
  return value ? `${value} (default)` : "No limit";
}

/** A positive whole number from a text input, or null when blank or invalid. */
export function parseLimit(value: string): number | null {
  const trimmed = value.trim();
  if (!/^\d+$/.test(trimmed)) return null;
  const n = Number(trimmed);
  return n > 0 ? n : null;
}

/** The first problem with the inputs, or null. Blank means "use Loom's default". */
export function runLimitsError(inputs: RunLimitInputs): string | null {
  const fields: [RunLimitName, string][] = [
    ["max_iterations", inputs.maxIterations],
    ["timeout_seconds", inputs.timeoutSeconds],
    ["max_output_tokens", inputs.maxOutputTokens],
  ];
  for (const [name, raw] of fields) {
    if (!raw.trim()) continue;
    const n = parseLimit(raw);
    if (n === null) return `${LIMIT_LABELS[name]} must be a whole number above 0.`;
    if (n > RUN_LIMIT_BOUNDS[name]) return `${LIMIT_LABELS[name]} can be at most ${RUN_LIMIT_BOUNDS[name].toLocaleString()}.`;
  }
  return null;
}

/** The request's `run_limits` block, or undefined when every input is blank. */
export function buildRunLimits(inputs: RunLimitInputs): RunLimits | undefined {
  const limits: RunLimits = {};
  const iterations = parseLimit(inputs.maxIterations);
  const timeout = parseLimit(inputs.timeoutSeconds);
  const outputTokens = parseLimit(inputs.maxOutputTokens);
  if (iterations !== null) limits.max_iterations = iterations;
  if (timeout !== null) limits.timeout_seconds = timeout;
  if (outputTokens !== null) limits.max_output_tokens = outputTokens;
  return Object.keys(limits).length > 0 ? limits : undefined;
}

/** Form inputs from a manifest or export: `run_limits`, else the older `max_iterations`. */
export function runLimitInputsFromManifest(parsed: Record<string, unknown>): RunLimitInputs {
  const block = parsed.run_limits && typeof parsed.run_limits === "object"
    ? (parsed.run_limits as Record<string, unknown>)
    : {};
  const str = (v: unknown): string => (typeof v === "number" && v > 0 ? String(v) : "");
  return {
    maxIterations: str(block.max_iterations ?? parsed.max_iterations),
    timeoutSeconds: str(block.timeout_seconds),
    maxOutputTokens: str(block.max_output_tokens),
  };
}

const ALLOWED_TOOL_PATTERN = /^(\*|@?[^/]+(\/[^/]+)?)$/;
export const MAX_ALLOWED_TOOLS = 64;

/** Allowed-tools text (comma- or line-separated) as a list; null for "every tool". */
export function parseAllowedTools(text: string): string[] | null {
  const entries: string[] = [];
  for (const raw of text.split(/[\n,]/)) {
    const entry = raw.trim();
    if (entry && !entries.includes(entry)) entries.push(entry);
  }
  return entries.length > 0 ? entries : null;
}

/** The first invalid allowed-tools entry as a message, or null. */
export function allowedToolsError(tools: string[] | null): string | null {
  if (!tools) return null;
  if (tools.length > MAX_ALLOWED_TOOLS) return `At most ${MAX_ALLOWED_TOOLS} entries.`;
  const bad = tools.find((t) => t.length > 64 || !ALLOWED_TOOL_PATTERN.test(t));
  return bad ? `"${bad.slice(0, 40)}" isn't a tool name, *, @builtin, @server or @server/tool.` : null;
}

/** Compact seconds: 90 -> "1m 30s", 3600 -> "1h". */
export function formatSeconds(seconds: number): string {
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = seconds % 60;
  const parts = [h ? `${h}h` : "", m ? `${m}m` : "", s ? `${s}s` : ""].filter(Boolean);
  return parts.length > 0 ? parts.join(" ") : "0s";
}

/** One-line summary, e.g. "75 iterations · 1h · no output cap". */
export function runLimitsSummary(limits: RunLimits | null | undefined): string {
  const l = limits ?? {};
  return [
    l.max_iterations ? `${l.max_iterations.toLocaleString()} iterations` : "no iteration cap",
    l.timeout_seconds ? formatSeconds(l.timeout_seconds) : "no timeout",
    l.max_output_tokens ? `${l.max_output_tokens.toLocaleString()} output tokens` : "no output cap",
  ].join(" · ");
}

/** The chat notice for a limit that ended a run. */
export function limitReachedMessage(limit: RunLimitName, limits?: RunLimits | null): string {
  const value = limits?.[limit];
  switch (limit) {
    case "max_iterations":
      return `Stopped: reached the iteration limit${value ? ` (${value.toLocaleString()} model calls)` : ""}.`;
    case "timeout_seconds":
      return `Stopped: reached the time limit${value ? ` (${formatSeconds(value)})` : ""}.`;
    case "max_output_tokens":
      return `Stopped: reached the output-token limit${value ? ` (${value.toLocaleString()} tokens)` : ""}.`;
  }
}
