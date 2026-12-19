import type { BrowserNetworkMode } from "@/api/types";

export interface ManifestBrowser {
  enabled: boolean;
  networkMode: BrowserNetworkMode;
}

/**
 * Read an agent manifest's `browser` value: `true`/`false`, or
 * `{ enabled, network_mode }` as `GET /api/agents/{id}/export` writes it.
 * Anything unrecognised turns the browser off and falls back to PUBLIC.
 */
export function parseManifestBrowser(value: unknown): ManifestBrowser {
  if (typeof value === "boolean") return { enabled: value, networkMode: "PUBLIC" };
  if (value === null || typeof value !== "object") return { enabled: false, networkMode: "PUBLIC" };
  const block = value as Record<string, unknown>;
  return {
    enabled: block.enabled === true,
    networkMode: block.network_mode === "VPC" ? "VPC" : "PUBLIC",
  };
}
