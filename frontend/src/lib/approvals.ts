import type { SSEApprovalRequest } from "@/api/types";

type ApprovalInput = Pick<SSEApprovalRequest, "tool_input_size" | "tool_input_truncated">;

/** Formats a byte count for the approval dialog, e.g. "812 bytes" or "40.2 KB". */
export function formatInputSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} ${bytes === 1 ? "byte" : "bytes"}`;
  return `${(bytes / 1024).toFixed(1)} KB`;
}

/** True when the request may be approved: the reviewer was shown all of the input. */
export function canApprove(data: ApprovalInput): boolean {
  return !data.tool_input_truncated;
}

/** Why a truncated request can't be approved, or null when it can. */
export function truncationNotice(data: ApprovalInput): string | null {
  if (!data.tool_input_truncated) return null;
  if (data.tool_input_size == null) {
    return "This agent shortened the tool input before sending it, so it can't be approved. Redeploy the agent to review the full input.";
  }
  return `The tool input is ${formatInputSize(data.tool_input_size)}, over the 32 KB that can be reviewed, so it can't be approved. Only the first 32 KB is shown.`;
}
