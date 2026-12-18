// Run with `npm test` (node:test + Node's built-in TypeScript type stripping).
import { test } from "node:test";
import assert from "node:assert/strict";

import {
  allowedToolsError,
  buildRunLimits,
  formatSeconds,
  limitReachedMessage,
  parseAllowedTools,
  parseLimit,
  runLimitInputsFromManifest,
  runLimitsError,
  runLimitsSummary,
} from "../src/lib/runLimits.ts";

const blank = { maxIterations: "", timeoutSeconds: "", maxOutputTokens: "" };

test("parseLimit takes positive whole numbers only", () => {
  assert.equal(parseLimit(" 12 "), 12);
  assert.equal(parseLimit(""), null);
  assert.equal(parseLimit("0"), null);
  assert.equal(parseLimit("1.5"), null);
  assert.equal(parseLimit("-3"), null);
});

test("buildRunLimits sends only what was filled in", () => {
  assert.equal(buildRunLimits(blank), undefined);
  assert.deepEqual(buildRunLimits({ ...blank, maxIterations: "20", maxOutputTokens: "5000" }),
    { max_iterations: 20, max_output_tokens: 5000 });
});

test("runLimitsError checks format and bounds", () => {
  assert.equal(runLimitsError(blank), null);
  assert.equal(runLimitsError({ ...blank, timeoutSeconds: "600" }), null);
  assert.match(runLimitsError({ ...blank, maxIterations: "abc" }) ?? "", /whole number/);
  assert.match(runLimitsError({ ...blank, timeoutSeconds: "999999" }) ?? "", /at most/);
});

test("manifest inputs prefer run_limits and fall back to max_iterations", () => {
  assert.deepEqual(runLimitInputsFromManifest({ run_limits: { max_iterations: 9, timeout_seconds: 60, max_output_tokens: null } }),
    { maxIterations: "9", timeoutSeconds: "60", maxOutputTokens: "" });
  assert.deepEqual(runLimitInputsFromManifest({ max_iterations: 12 }), { ...blank, maxIterations: "12" });
  assert.deepEqual(runLimitInputsFromManifest({}), blank);
});

test("allowed tools parse and validate", () => {
  assert.equal(parseAllowedTools("  , \n"), null);
  assert.deepEqual(parseAllowedTools("@builtin, @docs\n@docs/search, @builtin"), ["@builtin", "@docs", "@docs/search"]);
  assert.equal(allowedToolsError(["*", "@builtin", "my_tool", "@srv/tool"]), null);
  assert.match(allowedToolsError(["a/b/c"]) ?? "", /a\/b\/c/);
  assert.match(allowedToolsError(Array.from({ length: 65 }, (_, i) => `t${i}`)) ?? "", /64/);
});

test("formatting", () => {
  assert.equal(formatSeconds(3600), "1h");
  assert.equal(formatSeconds(90), "1m 30s");
  assert.equal(runLimitsSummary({ max_iterations: 75, timeout_seconds: 3600 }), "75 iterations · 1h · no output cap");
  assert.equal(limitReachedMessage("timeout_seconds", { timeout_seconds: 120 }), "Stopped: reached the time limit (2m).");
  assert.equal(limitReachedMessage("max_iterations"), "Stopped: reached the iteration limit.");
});

test("defaultLimitPlaceholder shows the server's default when it has one", async () => {
  const { defaultLimitPlaceholder } = await import("../src/lib/runLimits.ts");
  assert.equal(defaultLimitPlaceholder(20, 75), "20 (default)");
  assert.equal(defaultLimitPlaceholder(undefined, 75), "75 (default)");
  assert.equal(defaultLimitPlaceholder(null, 75), "No limit");
  assert.equal(defaultLimitPlaceholder(undefined, null), "No limit");
});
