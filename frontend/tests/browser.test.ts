import { test } from "node:test";
import assert from "node:assert/strict";
import { parseManifestBrowser } from "../src/lib/browser.ts";

test("a boolean turns the browser on or off with a public network", () => {
  assert.deepEqual(parseManifestBrowser(true), { enabled: true, networkMode: "PUBLIC" });
  assert.deepEqual(parseManifestBrowser(false), { enabled: false, networkMode: "PUBLIC" });
});

test("the export block is read back", () => {
  assert.deepEqual(parseManifestBrowser({ enabled: true, network_mode: "VPC" }), { enabled: true, networkMode: "VPC" });
  assert.deepEqual(parseManifestBrowser({ enabled: true }), { enabled: true, networkMode: "PUBLIC" });
});

test("anything else is off", () => {
  for (const value of [null, "yes", 1, { enabled: "true" }, { network_mode: "VPC" }]) {
    assert.equal(parseManifestBrowser(value).enabled, false);
  }
  assert.equal(parseManifestBrowser({ enabled: true, network_mode: "SANDBOX" }).networkMode, "PUBLIC");
});
