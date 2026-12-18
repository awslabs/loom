import { apiFetch } from "./client";
import type { CostBreakdownResponse, CostDashboardResponse, CostActualsResponse, ModelPricing } from "./types";
import { breakdownQuery, type BreakdownRequest } from "@/lib/costBreakdown";

export async function fetchModelPricing(): Promise<ModelPricing[]> {
  return apiFetch<ModelPricing[]>("/api/agents/models/pricing");
}

export async function fetchCostDashboard(
  days: number = 30,
  group?: string
): Promise<CostDashboardResponse> {
  const params = new URLSearchParams({ days: String(days) });
  if (group) params.set("group", group);
  return apiFetch<CostDashboardResponse>(`/api/dashboard/costs?${params}`);
}

export async function fetchCostActuals(
  days: number = 30,
  group?: string
): Promise<CostActualsResponse> {
  const params = new URLSearchParams({ days: String(days) });
  if (group) params.set("group", group);
  return apiFetch<CostActualsResponse>(`/api/dashboard/costs/actuals?${params}`, {
    method: "POST",
  });
}

/** Cost by one dimension over combinable filters (issue #21). */
export async function fetchCostBreakdown(request: BreakdownRequest): Promise<CostBreakdownResponse> {
  return apiFetch<CostBreakdownResponse>(`/api/dashboard/costs/breakdown?${breakdownQuery(request)}`);
}
