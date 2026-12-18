import { StatusPill } from "@/components/StatusPill";

/** Explains why usage limits skip an agent: Loom only estimates its tokens. */
export const USAGE_NOT_TRACKED_TITLE =
  "This agent doesn't report its token usage, so Loom only estimates it from the prompt and response. " +
  "Usage limits don't apply to it, and its estimated usage isn't counted toward anyone's limits.";

/** Marks an agent whose usage isn't tracked, so usage limits don't apply to it. */
export function UsageNotTrackedPill({ className = "" }: { className?: string }) {
  return (
    <span className={`w-fit shrink-0 ${className}`} title={USAGE_NOT_TRACKED_TITLE}>
      <StatusPill label="Usage not tracked" variant="neutral" className="w-fit" />
    </span>
  );
}
