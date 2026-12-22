// Agent types
export type BrowserNetworkMode = "PUBLIC" | "VPC";

export interface AgentResponse {
  id: number;
  arn: string;
  runtime_id: string;
  name: string | null;
  description: string | null;
  status: string | null;
  region: string;
  account_id: string;
  log_group: string | null;
  available_qualifiers: string[];
  active_session_count: number;
  registered_at: string | null;
  last_refreshed_at: string | null;
  source: "register" | "deploy" | "harness" | null;
  deployment_status: string | null;
  execution_role_arn: string | null;
  config_hash: string | null;
  endpoint_name: string | null;
  endpoint_arn: string | null;
  endpoint_status: string | null;
  protocol: string | null;
  network_mode: string | null;
  agent_framework: string | null;
  authorizer_config: { type?: string; name?: string; pool_id?: string; discovery_url?: string; allowed_audience?: string[]; allowed_clients?: string[]; allowed_scopes?: string[] } | null;
  model_id: string | null;
  allowed_model_ids: string[];
  /** model_id/allowed_model_ids entries no longer in the current model catalog — still work (grandfathered), just no longer assignable to new agents. See issue #64. */
  deprecated_model_ids: string[];
  deployed_at: string | null;
  tags: Record<string, string>;
  cost_summary: {
    total_input_tokens: number;
    total_output_tokens: number;
    total_cache_read_input_tokens?: number;
    total_cache_write_input_tokens?: number;
    total_model_cost: number;
    total_runtime_cost: number;
    total_memory_cost: number;
    total_cost: number;
    total_invocations: number;
  } | null;
  memory_names: string[];
  mcp_names: string[];
  a2a_names: string[];
  harness_id: string | null;
  /** False when the agent doesn't report token usage, so usage limits skip it. */
  usage_tracked?: boolean;
  registry_record_id: string | null;
  registry_status: string | null;
  code_interpreter_id?: string | null;
  browser_id?: string | null;
  browser_enabled?: boolean;
  /** Managed agents: callers may add their own inline functions to a run (issue #97). */
  caller_tools_enabled?: boolean;
  code_interpreter_status?: string | null;
  vpc_config_id: number | null;
  status_reason?: string | null;
  /** Bedrock Guardrails (issue #17). `null` = agent predates the feature, or a registered agent. */
  guardrail_selection: GuardrailSelection | null;
  /** What was baked into the agent at its last deploy (null = no guardrail). */
  guardrail: GuardrailConfig | null;
  /** True when selection=default and the current global default differs from `guardrail`. */
  guardrail_drift: boolean;
  /** Which modes the support matrix allows for this agent. */
  guardrail_supported: GuardrailSupport;
  /** GetGuardrail summary stored at the last deploy/update (or refresh) — rendering it never calls Bedrock. */
  guardrail_details?: GuardrailDetails | null;
  /** Bedrock prompt caching baked in at the last deploy (issue #94); null = off. */
  prompt_cache?: PromptCacheConfig | null;
  /** Per-run ceilings baked in at the last deploy (issue #97); a caller can only lower them. */
  run_limits?: RunLimits | null;
  /** Managed agents: the harness's allowed tools; null = every tool. */
  allowed_tools?: string[] | null;
}

export type RunLimitName = "max_iterations" | "timeout_seconds" | "max_output_tokens";

/** Per-run limits (issue #97). null/absent = no limit on that dimension. */
export interface RunLimits {
  max_iterations?: number | null;
  timeout_seconds?: number | null;
  max_output_tokens?: number | null;
}

export type PromptCacheTtl = "5m" | "1h";

export interface PromptCacheConfig {
  enabled: boolean;
  ttl: PromptCacheTtl;
}

// Bedrock Guardrails (issue #17, CONTRACT 5)
export type GuardrailMode = "enforce" | "monitor";
export type GuardrailStreamProcessingMode = "sync" | "async";
export type GuardrailSelection = "default" | "custom" | "none";

export interface GuardrailRef {
  guardrail_id: string;
  guardrail_arn?: string;
  /** Numeric string or "DRAFT". */
  guardrail_version: string;
}

export interface GuardrailConfig extends GuardrailRef {
  mode: GuardrailMode;
  stream_processing_mode: GuardrailStreamProcessingMode;
  redact_history: boolean;
  allowed: GuardrailRef[];
}

export interface GuardrailSupport {
  enforce: boolean;
  monitor: boolean;
}

/** Agent create/redeploy request field. Omitted or null = "default". */
export interface GuardrailRequest {
  selection: GuardrailSelection;
  config: GuardrailConfig | null;
}

/** Per-direction action/enabled fields on a guardrail policy entry (GetGuardrail). */
export interface GuardrailIoAction {
  input_action: string | null;
  output_action: string | null;
  input_enabled: boolean;
  output_enabled: boolean;
}

export interface GuardrailContentFilterDetail extends GuardrailIoAction {
  type: string;
  input_strength: string;
  output_strength: string;
}

export interface GuardrailTopicDetail extends GuardrailIoAction {
  name: string;
  definition: string;
  example_count: number;
}

export interface GuardrailTypedDetail extends GuardrailIoAction {
  type: string;
}

export interface GuardrailRegexDetail extends GuardrailIoAction {
  name: string;
}

export interface GuardrailGroundingDetail {
  type: string;
  threshold: number | null;
  action: string;
  enabled: boolean;
}

/**
 * One guardrail version's policy summary. When `error` is set (not found,
 * access denied) only guardrail_id/version/region are present.
 */
export interface GuardrailDetailsEntry {
  guardrail_id: string;
  version: string;
  region?: string;
  error?: string;
  guardrail_arn?: string;
  name?: string;
  description?: string;
  status?: string;
  updated_at?: string | null;
  blocked_input_messaging?: string;
  blocked_outputs_messaging?: string;
  encrypted_with_cmk?: boolean;
  cross_region_profile?: string | null;
  content_filters?: GuardrailContentFilterDetail[];
  content_tier?: string | null;
  denied_topics?: GuardrailTopicDetail[];
  topic_tier?: string | null;
  custom_word_count?: number;
  managed_word_lists?: GuardrailTypedDetail[];
  pii_entities?: GuardrailTypedDetail[];
  regexes?: GuardrailRegexDetail[];
  contextual_grounding?: GuardrailGroundingDetail[];
  automated_reasoning_policy_count?: number;
}

/** AgentResponse.guardrail_details — primary first, then alternates. */
export interface GuardrailDetails {
  fetched_at: string;
  guardrails: GuardrailDetailsEntry[];
}

/** GET /api/settings/guardrails entry. */
export interface GuardrailSummary {
  guardrail_id: string;
  guardrail_arn: string;
  name: string;
  description: string;
  status: string;
  versions: string[];
}

export type GuardrailDefaultSource = "settings" | "environment" | "none";

/** GET /api/settings/guardrail-default */
export interface GuardrailDefault {
  enabled: boolean;
  locked: boolean;
  config: GuardrailConfig | null;
  source: GuardrailDefaultSource;
}

/** PUT /api/settings/guardrail-default body. `config` is required when `enabled`. */
export interface GuardrailDefaultUpdateRequest {
  enabled: boolean;
  locked: boolean;
  config: GuardrailConfig | null;
}

export interface GuardrailPolicyHit {
  policy: string;
  type?: string;
  name?: string;
  action?: string;
}

export type GuardrailEventSource = "INPUT" | "OUTPUT" | "UNKNOWN";
export type GuardrailEventAction = "intervened" | "detected";

/** SSE `guardrail` event payload (CONTRACT 3). Never contains matched text. */
export interface SSEGuardrail {
  mode: GuardrailMode;
  source: GuardrailEventSource;
  action: GuardrailEventAction;
  guardrail_id: string;
  guardrail_version: string;
  policies: GuardrailPolicyHit[];
}

export interface GuardrailIntervention extends SSEGuardrail {
  timestamp: string;
  session_id: string;
}

/** GET /api/agents/{id}/guardrails/interventions */
export interface GuardrailInterventionsResponse {
  interventions: GuardrailIntervention[];
  supported: boolean;
  note: string | null;
}

export interface AgentHarnessDeployRequest {
  source: "harness";
  name: string;
  description: string;
  agent_description: string;
  behavioral_guidelines: string;
  output_expectations: string;
  model_id: string;
  allowed_model_ids?: string[];
  provider?: string;
  base_url?: string;
  api_key?: string;
  role_arn: string;
  network_mode: string;
  vpc_config_id: number | null;
  idle_timeout: number | null;
  max_lifetime: number | null;
  authorizer_type: string | null;
  authorizer_pool_id: string | null;
  authorizer_discovery_url: string | null;
  authorizer_allowed_audience: string[];
  authorizer_allowed_clients: string[];
  authorizer_allowed_scopes: string[];
  authorizer_client_id: string | null;
  authorizer_client_secret: string | null;
  mcp_servers: number[];
  memory_ids?: number[];
  skill_ids?: string[];
  tags?: Record<string, string>;
  harness_max_iterations: number | null;
  harness_max_tokens: number | null;
  harness_tools?: Record<string, unknown>[];
  run_limits?: RunLimits | null;
  /** The harness's allowedTools: names or '*', '@builtin', '@server', '@server/tool'. Omit for every tool. */
  allowed_tools?: string[] | null;
  code_interpreter_enabled: boolean;
  code_interpreter_region: string;
  code_interpreter_network_mode: string;
  code_interpreter_role_id: number | null;
  /** The AgentCore Browser tool (issue #97). Loom creates the agent's own browser. */
  browser_enabled?: boolean;
  /** VPC needs the agent itself deployed into a VPC. */
  browser_network_mode?: BrowserNetworkMode;
  /** Let callers add their own inline functions to a run and answer them (issue #97). */
  caller_tools_enabled?: boolean;
  guardrail?: GuardrailRequest | null;
}

export interface AgentRegisterRequest {
  source: "register";
  arn: string;
  model_id?: string;
}

export interface AgentDeployRequest {
  source: "deploy";
  name: string;
  description: string;
  agent_description: string;
  behavioral_guidelines: string;
  output_expectations: string;
  model_id: string;
  allowed_model_ids?: string[];
  provider?: string;
  base_url?: string;
  api_key?: string;
  role_arn: string | null;
  protocol: string;
  network_mode: string;
  agent_framework?: string;
  vpc_config_id: number | null;
  idle_timeout: number | null;
  max_lifetime: number | null;
  authorizer_type: string | null;
  authorizer_pool_id: string | null;
  authorizer_discovery_url: string | null;
  authorizer_allowed_audience: string[];
  authorizer_allowed_clients: string[];
  authorizer_allowed_scopes: string[];
  authorizer_client_id: string | null;
  authorizer_client_secret: string | null;
  memory_enabled: boolean;
  memory_ids: number[];
  mcp_servers: number[];
  a2a_agents: number[];
  skill_ids?: string[];
  code_interpreter_enabled: boolean;
  code_interpreter_region: string;
  code_interpreter_network_mode: string;
  code_interpreter_role_id: number | null;
  /** The AgentCore Browser tool (issue #97). Loom creates the agent's own browser. */
  browser_enabled?: boolean;
  /** VPC needs the agent itself deployed into a VPC. */
  browser_network_mode?: BrowserNetworkMode;
  tags?: Record<string, string>;
  guardrail?: GuardrailRequest | null;
  prompt_cache?: PromptCacheConfig | null;
  run_limits?: RunLimits | null;
}

export interface AgentDeployMeta {
  protocol: string;
  network_mode: string;
  authorizer_config: { type?: string; name?: string } | null;
  memory_names: string[];
  mcp_names: string[];
  a2a_names: string[];
}

export interface IamRole {
  role_name: string;
  role_arn: string;
  description: string;
}

export interface CognitoPool {
  pool_id: string;
  pool_name: string;
}

export interface ModelOption {
  model_id: string;
  display_name: string;
  group?: string;
  provider?: string;
}

export interface Provider {
  id: string;
  display_name: string;
  requires_api_key: boolean;
  requires_base_url: boolean;
  harness_supported: boolean;
  available: boolean;
}

// Config types
export interface ConfigEntry {
  id: number;
  agent_id: number;
  key: string;
  value: string;
  is_secret: boolean;
  source: string;
  created_at: string;
  updated_at: string;
}

export interface ConfigUpdateRequest {
  config: Record<string, string>;
}

// Credential provider types
export interface CredentialProvider {
  id: number;
  agent_id: number;
  name: string;
  vendor: string;
  callback_url: string;
  scopes: string[];
  provider_type: string;
  created_at: string;
}

export interface CredentialProviderCreateRequest {
  name: string;
  vendor: string;
  client_id: string;
  client_secret: string;
  auth_server_url: string;
  scopes: string[];
  provider_type: string;
}

// Integration types
export interface AgentIntegration {
  id: number;
  agent_id: number;
  integration_type: string;
  integration_config: Record<string, string>;
  credential_provider_id: number | null;
  enabled: boolean;
  created_at: string;
  updated_at: string;
}

export interface IntegrationCreateRequest {
  integration_type: string;
  integration_config: Record<string, string>;
  credential_provider_id?: number;
}

export interface IntegrationUpdateRequest {
  integration_config?: Record<string, string>;
  credential_provider_id?: number | null;
  enabled?: boolean;
}

// Invocation types
export interface InvokeRequest {
  prompt: string;
  qualifier?: string;
  session_id?: string;
  credential_id?: number;
  bearer_token?: string;
  model_id?: string;
  connector_ids?: number[];
  use_linked_token?: boolean;
  /** Runtime guardrail selection — must match the agent's primary or an `allowed` entry. */
  guardrail_id?: string;
  guardrail_version?: string;
  /** Per-run limits (issue #97): each can only lower the agent's ceiling. */
  max_iterations?: number;
  timeout_seconds?: number;
  max_output_tokens?: number;
  /** Managed agents only: a subset of the agent's allowed tools. */
  allowed_tools?: string[];
}

export interface InvocationResponse {
  id: number;
  session_id: string;
  invocation_id: string;
  request_id: string | null;
  /** Model that served this call (runtime override or the agent default); null for turns recorded before it was tracked. */
  model_id: string | null;
  client_invoke_time: number | null;
  client_done_time: number | null;
  agent_start_time: number | null;
  cold_start_latency_ms: number | null;
  client_duration_ms: number | null;
  status: string;
  error_message: string | null;
  prompt_text: string | null;
  thinking_text: string | null;
  response_text: string | null;
  input_tokens: number | null;
  output_tokens: number | null;
  cache_read_input_tokens?: number | null;
  cache_write_input_tokens?: number | null;
  model_calls?: number | null;
  usage_source?: string | null;
  estimated_cost: number | null;
  compute_cost: number | null;
  compute_cpu_cost: number | null;
  compute_memory_cost: number | null;
  idle_timeout_cost: number | null;
  idle_cpu_cost: number | null;
  idle_memory_cost: number | null;
  memory_retrievals: number | null;
  memory_events_sent: number | null;
  memory_estimated_cost: number | null;
  stm_cost: number | null;
  ltm_cost: number | null;
  cost_source: string | null;
  created_at: string | null;
}

export interface SessionResponse {
  agent_id: number;
  session_id: string;
  qualifier: string;
  status: string;
  live_status: string;
  created_at: string | null;
  user_id: string | null;
  hidden_at: string | null;
  invocations: InvocationResponse[];
}

// Log types
export interface LogEvent {
  timestamp_ms: number;
  timestamp_iso: string;
  message: string;
  session_id: string | null;
}

export interface LogResponse {
  log_group: string;
  log_stream: string;
  events: LogEvent[];
}

export interface LogStreamInfo {
  name: string;
  last_event_time: number;
}

export interface LogStreamsResponse {
  log_group: string;
  streams: LogStreamInfo[];
}

export interface VendedLogSource {
  key: string;
  label: string;
  log_group: string;
  stream: string;
}

export interface VendedLogSourcesResponse {
  sources: VendedLogSource[];
}

// Trace types
export interface TraceSummary {
  trace_id: string;
  session_id: string | null;
  start_time_iso: string;
  end_time_iso: string;
  duration_ms: number;
  span_count: number;
  event_count: number;
}

export interface TraceListResponse {
  traces: TraceSummary[];
}

export interface TraceEvent {
  observed_time_iso: string;
  severity_number: number;
  scope: string;
  body: Record<string, unknown> | string;
}

export interface TraceSpan {
  span_id: string;
  scope: string;
  start_time_iso: string;
  end_time_iso: string;
  duration_ms: number;
  event_count: number;
  events: TraceEvent[];
}

export interface TraceDetailResponse {
  trace_id: string;
  session_id: string | null;
  start_time_iso: string;
  end_time_iso: string;
  duration_ms: number;
  span_count: number;
  event_count: number;
  spans: TraceSpan[];
}

// Security types
export interface ManagedRole {
  id: number;
  role_name: string;
  role_arn: string;
  role_type: "agent" | "code_interpreter";
  description: string;
  policy_document: PolicyDocument;
  tags: Record<string, string>;
  created_at: string | null;
  updated_at: string | null;
}

export interface PolicyDocument {
  Version?: string;
  Statement?: PolicyStatement[];
}

export interface PolicyStatement {
  Effect: string;
  Action: string | string[];
  Resource: string | string[];
  Sid?: string;
}

/**
 * Registers an IAM role that already exists. There is no create mode — Loom
 * does not provision IAM roles, so the ARN is required.
 */
export interface ManagedRoleCreateRequest {
  role_arn: string;
  role_type?: "agent" | "code_interpreter";
  description?: string;
  tags?: Record<string, string>;
}

/** Only the description is editable; Loom cannot apply a policy change. */
export interface ManagedRoleUpdateRequest {
  description?: string;
}

export interface CognitoPool {
  pool_id: string;
  pool_name: string;
  discovery_url: string;
}

export interface AuthorizerCredential {
  id: number;
  authorizer_config_id: number;
  label: string;
  client_id: string;
  has_secret: boolean;
  created_at: string | null;
}

export interface AuthorizerConfigResponse {
  id: number;
  name: string;
  authorizer_type: string;
  pool_id: string | null;
  discovery_url: string | null;
  allowed_audience: string[];
  allowed_clients: string[];
  allowed_scopes: string[];
  client_id: string | null;
  has_client_secret: boolean;
  user_client_id: string | null;
  has_user_client_secret: boolean;
  user_redirect_uri: string | null;
  tags: Record<string, string>;
  created_at: string | null;
  updated_at: string | null;
}

export interface AuthorizerConfigCreateRequest {
  name: string;
  authorizer_type: string;
  pool_id?: string;
  discovery_url?: string;
  allowed_audience?: string[];
  allowed_clients?: string[];
  allowed_scopes?: string[];
  user_client_id?: string;
  user_client_secret?: string;
  user_redirect_uri?: string;
  /** Resource tags from a tag profile. Must include loom:group. */
  tags?: Record<string, string>;
}

export interface AuthorizerConfigUpdateRequest {
  name?: string;
  authorizer_type?: string;
  pool_id?: string;
  discovery_url?: string;
  allowed_audience?: string[];
  allowed_clients?: string[];
  allowed_scopes?: string[];
  user_client_id?: string;
  user_client_secret?: string;
  user_redirect_uri?: string;
}

// Memory types
export interface MemoryStrategyRequest {
  strategy_type: "semantic" | "summary" | "user_preference" | "episodic" | "custom";
  name: string;
  description?: string;
  namespaces?: string[];
  configuration?: Record<string, unknown>;
}

export interface MemoryCreateRequest {
  name: string;
  description?: string;
  event_expiry_duration: number;
  memory_execution_role_arn?: string;
  encryption_key_arn?: string;
  memory_strategies?: MemoryStrategyRequest[];
  tags?: Record<string, string>;
}

export interface MemoryResponse {
  id: number;
  name: string;
  description: string | null;
  arn: string | null;
  memory_id: string | null;
  status: string;
  event_expiry_duration: number;
  strategies_config: unknown[] | null;
  strategies_response: unknown[] | null;
  tags: Record<string, string>;
  failure_reason: string | null;
  created_at: string | null;
  updated_at: string | null;
  region: string;
  account_id: string;
  memory_execution_role_arn: string | null;
  encryption_key_arn: string | null;
  cost_summary: {
    total_memory_estimated_cost: number;
    total_stm_cost: number;
    total_ltm_cost: number;
    total_retrievals: number;
    total_events_sent: number;
  } | null;
}

export interface MemoryRecordItem {
  memoryRecordId: string;
  text: string;
  memoryStrategyId: string;
  createdAt: string;
  updatedAt: string;
}

export interface MemoryRecordsResponse {
  memory_id: string;
  actor_id: string;
  records: MemoryRecordItem[];
}

// SSE event types
export interface SSETokenInfo {
  token_type: string;
  source?: string;
  credential_provider?: string;
  flow?: string;
  claims: {
    iss?: string;
    sub?: string;
    aud?: string | string[];
    azp?: string;
    appid?: string;
    cid?: string;
    scp?: string;
    roles?: string[];
    act?: Record<string, unknown>;
    exp?: number;
    iat?: number;
  };
}

export interface SSESessionStart {
  session_id: string;
  invocation_id: string;
  client_invoke_time: number;
  user_id?: string;
  token_source?: string;
  has_token?: boolean;
  user_token?: SSETokenInfo;
  /** The limits this run is held to (issue #97). */
  run_limits?: RunLimits;
  /** Limits the request asked to raise, held at the agent's ceiling instead. */
  run_limits_clamped?: RunLimitName[];
  /** Managed agents: the allowed tools this run was sent with. */
  allowed_tools?: string[];
  usage_warnings?: string[];
}

/** A run limit ended the agent's loop before it finished (issue #97). */
export interface SSELimitReached {
  limit: RunLimitName;
  stop_reason: string;
}

export interface SSEChunk {
  text: string;
}

export interface SSESessionEnd {
  session_id: string;
  invocation_id: string;
  request_id: string | null;
  qualifier: string;
  client_invoke_time: number;
  client_done_time: number;
  client_duration_ms: number;
  cold_start_latency_ms: number | null;
  agent_start_time: number | null;
  input_tokens: number | null;
  output_tokens: number | null;
  cache_read_input_tokens?: number | null;
  cache_write_input_tokens?: number | null;
  model_calls?: number | null;
  usage_source?: string | null;
  estimated_cost: number | null;
  compute_cost: number | null;
  compute_cpu_cost: number | null;
  compute_memory_cost: number | null;
  idle_timeout_cost: number | null;
  idle_cpu_cost: number | null;
  idle_memory_cost: number | null;
  memory_retrievals: number | null;
  memory_events_sent: number | null;
  memory_estimated_cost: number | null;
  stm_cost: number | null;
  ltm_cost: number | null;
}

export interface SSEToolUse {
  name: string;
}

export interface SSEError {
  message: string;
}

export interface SSEApprovalRequest {
  request_id: string;
  tool_name: string;
  tool_input_summary: string;
  /** UTF-8 bytes of the full input; null when the agent predates size reporting. */
  tool_input_size?: number | null;
  /** True when the summary is only part of the input. Such a request can't be approved. */
  tool_input_truncated?: boolean;
  policy_name: string;
  policy_type: string;
  approval_mode: string;
  timeout_seconds: number;
  session_id?: string;
}

export interface SSEApprovalResolved {
  request_id: string;
  status: string;
  decided_by?: string;
  reason?: string;
}

export interface SSEElicitationRequest {
  elicitation_id: string;
  request_id?: string;
  server_name?: string;
  tool_name?: string;
  schema?: Record<string, unknown>;
  message: string;
}

export interface ApprovalPolicy {
  id: number;
  name: string;
  policy_type: string;
  tool_match_rules: string[];
  approval_mode: string;
  timeout_seconds: number;
  agent_scope: Record<string, unknown>;
  approval_cache_ttl: number;
  enabled: boolean;
  created_at: string | null;
  updated_at: string | null;
}

export interface UsageLimit {
  id: number;
  name: string;
  scope: { type: "user"; username: string } | { type: "group"; group: string };
  target: { type: "all" } | { type: "model"; model_id: string } | { type: "family"; family: string };
  measure: "tokens" | "budget";
  threshold: number;
  window: "daily" | "weekly" | "monthly" | "rolling";
  enforcement: "warn" | "throttle" | "block";
  /** Throttle only (issue #154): calls allowed per `per` once over the threshold. */
  max_calls: number | null;
  per: "minute" | "hour" | null;
  enabled: boolean;
  /** Measured usage in the current window, computed when the limit is read. */
  current_usage: number;
  created_at: string | null;
  updated_at: string | null;
}

export interface ApprovalLog {
  id: number;
  request_id: string;
  session_id: string | null;
  agent_id: number | null;
  tool_name: string;
  tool_input_summary: string | null;
  policy_name: string | null;
  pattern_type: string;
  status: string;
  requested_at: string | null;
  decided_at: string | null;
  decided_by: string | null;
  reason: string | null;
}

// Tag policy types
export interface TagPolicy {
  id: number;
  key: string;
  default_value: string | null;
  designation: "platform:required" | "custom:optional";
  required: boolean;
  show_on_card: boolean;
  created_at: string | null;
  updated_at: string | null;
}

export interface TagPolicyCreateRequest {
  key: string;
  default_value?: string;
  required?: boolean;
  show_on_card?: boolean;
}

export interface TagPolicyUpdateRequest {
  key: string;
  default_value?: string;
  required?: boolean;
  show_on_card?: boolean;
}

// Tag profile types
export interface TagProfile {
  id: number;
  name: string;
  tags: Record<string, string>;
  created_at: string | null;
  updated_at: string | null;
}

export interface TagProfileCreateRequest {
  name: string;
  tags: Record<string, string>;
}

// VPC Configuration types
export interface VpcConfig {
  id: number;
  name: string;
  description: string | null;
  vpc_id: string;
  subnet_ids: string[];
  sg_ids: string[];
  created_at: string | null;
  updated_at: string | null;
}

export interface VpcConfigCreateRequest {
  name: string;
  description?: string;
  vpc_id: string;
  subnet_ids: string[];
  sg_ids: string[];
}

export interface VpcSubnetDetail {
  subnet_id: string;
  availability_zone: string | null;
  availability_zone_id: string | null;
  cidr_block: string | null;
  available_ips: number | null;
  name: string | null;
}

export interface VpcSgRuleDetail {
  protocol: string;
  from_port: number | null;
  to_port: number | null;
  cidr: string | null;
  source_sg_id: string | null;
  source_sg_name: string | null;
  description: string | null;
}

export interface VpcSgDetail {
  sg_id: string;
  name: string | null;
  ingress: VpcSgRuleDetail[];
  egress: VpcSgRuleDetail[];
}

export interface VpcConfigDetail {
  id: number;
  name: string;
  description: string | null;
  vpc_id: string;
  subnets: VpcSubnetDetail[];
  security_groups: VpcSgDetail[];
}

export interface ConnectorInfo {
  id: number;
  name: string;
  description: string | null;
  auth_type: "none" | "oauth2" | "api_key";
  has_user_api_key: boolean;
  supports_elicitation: boolean;
  delegation_mode?: "m2m" | "obo";
}

// MCP Server types
export interface McpServer {
  id: number;
  name: string;
  description: string | null;
  endpoint_url: string;
  transport_type: "sse" | "streamable_http";
  status: "active" | "inactive" | "error";
  auth_type: "none" | "oauth2" | "api_key";
  oauth2_well_known_url: string | null;
  oauth2_client_id: string | null;
  oauth2_scopes: string | null;
  has_oauth2_secret: boolean;
  delegation_mode?: "m2m" | "obo";
  obo_grant_type?: "JWT_AUTHORIZATION_GRANT" | "TOKEN_EXCHANGE" | null;
  oauth2_audience?: string | null;
  api_key_header_name: string | null;
  has_admin_api_key: boolean;
  supports_elicitation: boolean;
  runtime_endpoint_url: string | null;
  created_at: string | null;
  updated_at: string | null;
  registry_record_id: string | null;
  registry_status: string | null;
}

export interface McpServerCreateRequest {
  name: string;
  description?: string;
  endpoint_url: string;
  transport_type: "sse" | "streamable_http";
  auth_type?: "none" | "oauth2" | "api_key";
  oauth2_well_known_url?: string;
  oauth2_client_id?: string;
  oauth2_client_secret?: string;
  oauth2_scopes?: string;
  delegation_mode?: "m2m" | "obo";
  obo_grant_type?: "JWT_AUTHORIZATION_GRANT" | "TOKEN_EXCHANGE";
  oauth2_audience?: string;
  api_key_header_name?: string;
  api_key?: string;
  supports_elicitation?: boolean;
  runtime_endpoint_url?: string;
  /** Resource tags from a tag profile. Must include loom:group — the API
   *  rejects a create without it, since authorization is keyed on that tag. */
  tags?: Record<string, string>;
}

export interface McpServerUpdateRequest {
  name?: string;
  description?: string;
  endpoint_url?: string;
  transport_type?: "sse" | "streamable_http";
  status?: "active" | "inactive" | "error";
  auth_type?: "none" | "oauth2" | "api_key";
  oauth2_well_known_url?: string;
  oauth2_client_id?: string;
  oauth2_client_secret?: string;
  oauth2_scopes?: string;
  delegation_mode?: "m2m" | "obo";
  obo_grant_type?: "JWT_AUTHORIZATION_GRANT" | "TOKEN_EXCHANGE" | null;
  oauth2_audience?: string;
  api_key_header_name?: string;
  api_key?: string;
  supports_elicitation?: boolean;
  runtime_endpoint_url?: string;
}

export interface McpTool {
  id: number;
  server_id: number;
  tool_name: string;
  description: string | null;
  input_schema: Record<string, unknown> | null;
  last_refreshed_at: string | null;
}

export interface McpServerAccess {
  id: number;
  server_id: number;
  persona_id: number;
  access_level: "all_tools" | "selected_tools";
  allowed_tool_names: string[] | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface McpAccessUpdateRequest {
  rules: Array<{
    persona_id: number;
    access_level: "all_tools" | "selected_tools";
    allowed_tool_names?: string[];
  }>;
}

export interface ToolInvokeRequest {
  tool_name: string;
  arguments: Record<string, unknown>;
}

export interface ToolInvokeResult {
  success: boolean;
  request: Record<string, unknown>;
  result: Record<string, unknown> | null;
  error: string | null;
}

export interface TestConnectionResult {
  success: boolean;
  message: string;
}

// A2A Agent types
export interface A2aAgent {
  id: number;
  base_url: string;
  name: string;
  description: string;
  agent_version: string;
  documentation_url: string | null;
  provider_organization: string | null;
  provider_url: string | null;
  capabilities: {
    streaming?: boolean;
    pushNotifications?: boolean;
    stateTransitionHistory?: boolean;
  };
  authentication_schemes: string[];
  default_input_modes: string[];
  default_output_modes: string[];
  agent_card_raw: Record<string, unknown>;
  status: "active" | "inactive" | "error";
  auth_type: "none" | "oauth2";
  oauth2_well_known_url: string | null;
  oauth2_client_id: string | null;
  oauth2_scopes: string | null;
  has_oauth2_secret: boolean;
  delegation_mode?: "m2m" | "obo";
  obo_grant_type?: "JWT_AUTHORIZATION_GRANT" | "TOKEN_EXCHANGE" | null;
  agentcore_session_id: string | null;
  last_fetched_at: string | null;
  created_at: string | null;
  updated_at: string | null;
  registry_record_id: string | null;
  registry_status: string | null;
}

export interface A2aAgentCreateRequest {
  base_url: string;
  name?: string;
  auth_type?: "none" | "oauth2";
  oauth2_well_known_url?: string;
  oauth2_client_id?: string;
  oauth2_client_secret?: string;
  oauth2_scopes?: string;
  delegation_mode?: "m2m" | "obo";
  obo_grant_type?: "JWT_AUTHORIZATION_GRANT" | "TOKEN_EXCHANGE";
  /** Resource tags from a tag profile. Must include loom:group. */
  tags?: Record<string, string>;
}

export interface A2aAgentUpdateRequest {
  base_url?: string;
  name?: string;
  status?: "active" | "inactive" | "error";
  auth_type?: "none" | "oauth2";
  oauth2_well_known_url?: string;
  oauth2_client_id?: string;
  oauth2_client_secret?: string;
  oauth2_scopes?: string;
  delegation_mode?: "m2m" | "obo";
  obo_grant_type?: "JWT_AUTHORIZATION_GRANT" | "TOKEN_EXCHANGE" | null;
}

export interface A2aAgentSkill {
  id: number;
  agent_id: number;
  skill_id: string;
  name: string;
  description: string;
  tags: string[];
  examples: string[] | null;
  input_modes: string[] | null;
  output_modes: string[] | null;
  last_refreshed_at: string | null;
}

export interface A2aAgentAccess {
  id: number;
  agent_id: number;
  persona_id: number;
  access_level: "all_skills" | "selected_skills";
  allowed_skill_ids: string[] | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface A2aAccessUpdateRequest {
  rules: Array<{
    persona_id: number;
    access_level: "all_skills" | "selected_skills";
    allowed_skill_ids?: string[];
  }>;
}

// Pricing types
export interface ModelPricing {
  model_id: string;
  display_name: string;
  group: string;
  max_tokens: number;
  input_price_per_1k_tokens: number;
  output_price_per_1k_tokens: number;
  pricing_as_of: string;
}

// Cost dashboard types
export interface AgentCostSummary {
  agent_id: number;
  agent_name: string | null;
  model_id: string | null;
  total_invocations: number;
  total_input_tokens: number;
  total_output_tokens: number;
  total_cache_read_input_tokens?: number;
  total_cache_write_input_tokens?: number;
  total_estimated_cost: number;
  total_compute_cpu_cost: number;
  total_compute_memory_cost: number;
  total_idle_cpu_cost: number;
  total_idle_memory_cost: number;
  total_stm_cost: number;
  total_ltm_cost: number;
  avg_cost_per_invocation: number;
}

/** Dimension a cost breakdown is grouped by (issue #21). */
export type CostBreakdownDimension = "agent" | "user" | "idp_group" | "agent_group" | "day";

/** Summed cost fields, shared by a breakdown row and its totals. */
export interface CostBreakdownCosts {
  total_invocations: number;
  total_input_tokens: number;
  total_output_tokens: number;
  total_cache_read_input_tokens: number;
  total_cache_write_input_tokens: number;
  total_estimated_cost: number;
  total_compute_cpu_cost: number;
  total_compute_memory_cost: number;
  total_idle_cpu_cost: number;
  total_idle_memory_cost: number;
  total_stm_cost: number;
  total_ltm_cost: number;
  model_cost: number;
  runtime_cost: number;
  memory_cost: number;
  total_cost: number;
  avg_cost_per_invocation: number;
}

export interface CostBreakdownRow extends CostBreakdownCosts {
  /** Stable key: agent ID, username, group or date. "" is the Unattributed / Untagged row. */
  key: string;
  label: string;
}

export interface CostBreakdownFacets {
  agents: { id: number; name: string }[];
  users?: string[];
  idp_groups?: string[];
  agent_groups?: string[];
}

export interface CostBreakdownResponse {
  dimension: CostBreakdownDimension;
  days: number;
  /** "all" (super-admin), "group" (the caller's groups) or "self" (own usage only). */
  scope: "all" | "group" | "self";
  /** True for IdP groups: a session counts in each of its user's groups. */
  rows_overlap: boolean;
  rows: CostBreakdownRow[];
  totals: CostBreakdownCosts;
  facets: CostBreakdownFacets;
}

export interface CostDashboardResponse {
  group: string | null;
  days: number;
  total_invocations: number;
  total_input_tokens: number;
  total_output_tokens: number;
  total_cache_read_input_tokens?: number;
  total_cache_write_input_tokens?: number;
  total_estimated_cost: number;
  total_compute_cpu_cost: number;
  total_compute_memory_cost: number;
  total_idle_cpu_cost: number;
  total_idle_memory_cost: number;
  total_stm_cost: number;
  total_ltm_cost: number;
  agents: AgentCostSummary[];
}

export interface CostActualSession {
  agent_name: string | null;
  session_id: string | null;
  event_count: number;
  first_timestamp: string | null;
  last_timestamp: string | null;
  vcpu_hours: number;
  memory_gb_hours: number;
  cpu_cost: number;
  memory_cost: number;
  total_cost: number;
}

export interface CostActualAgent {
  agent_id: number;
  agent_name: string;
  runtime_id: string;
  log_group: string;
  sessions: CostActualSession[];
  total_cpu_cost: number;
  total_memory_cost: number;
  total_cost: number;
}

export interface CostActualMemorySession {
  session_id: string;
  log_events: number;
  retrieve_records: number;
  records_stored: number;
  extractions: number;
  consolidations: number;
  errors: number;
  ltm_retrieval_cost: number;
  ltm_storage_cost: number;
  total_cost: number;
}

export interface CostActualMemory {
  memory_id: string;
  memory_name: string;
  log_group: string;
  total_log_events: number;
  retrieve_records: number;
  records_stored: number;
  extractions: number;
  consolidations: number;
  errors: number;
  ltm_retrieval_cost: number;
  ltm_storage_cost: number;
  total_cost: number;
  sessions: CostActualMemorySession[];
}

export interface CostActualsResponse {
  group: string | null;
  days: number;
  io_wait_discount_percent: number;
  agents: CostActualAgent[];
  memory: CostActualMemory[];
  summary: { total_events: number };
}

// Registry types
export type RegistryStatus = "DRAFT" | "PENDING_APPROVAL" | "APPROVED" | "REJECTED" | "DEPRECATED";

export interface RegistryRecord {
  record_id: string;
  name: string;
  descriptor_type: string;
  status: string;
  description: string | null;
  created_at: string | null;
  updated_at: string | null;
  record_version: string | null;
}

export interface RegistryRecordDetail extends RegistryRecord {
  descriptors: Record<string, unknown>;
  status_reason: string | null;
}

export interface SkillDependent {
  agent_id: number;
  agent_name: string;
}

export type McpNamespace = "aws.agentcore" | "remote.mcp" | "npm" | "custom";

export interface RegistryRecordCreateRequest {
  resource_type: "mcp" | "a2a" | "agent" | "skill";
  resource_id?: number;
  namespace?: McpNamespace;
  skill_name?: string;
  skill_description?: string;
  skill_license?: string;
  skill_version?: string;
  skill_md?: string;
}

export interface RegistryRecordSkillUpdateRequest {
  skill_name: string;
  skill_description: string;
  skill_license: string;
  skill_version: string;
  skill_md: string;
}

export interface RegistrySearchResult {
  results: Array<Record<string, unknown>>;
}

// External integration types
export interface IntegrationEndpoint {
  qualifier: string;
  invocation_url: string;
  protocol_url: string | null;
  protocol_url_label: string | null;
}

export interface IntegrationAuthSigV4 {
  method: "SigV4";
  iam_action: string;
  resource_arn: string;
  execution_role_arn: string | null;
  example_policy: Record<string, unknown>;
  example_boto3: string;
  example_cli: string;
}

export interface IntegrationAuthOAuth2 {
  method: "OAuth2";
  authorizer_type: string;
  discovery_url: string | null;
  token_endpoint: string | null;
  allowed_client_ids: string[];
  allowed_scopes: string[];
  example_token_request: string;
  example_invocation: string;
}

export interface IntegrationInfoResponse {
  runtime_arn: string;
  region: string;
  protocol: string;
  network_mode: string;
  endpoints: IntegrationEndpoint[];
  auth: IntegrationAuthSigV4 | IntegrationAuthOAuth2;
}

// ---------------------------------------------------------------------------
// AgentCore Evaluations (read-only results)
// ---------------------------------------------------------------------------

export interface OnlineEvaluationSource {
  id: string;
  name: string | null;
  status: string | null;
  execution_status: string | null;
  sampling_percentage: number | null;
  session_timeout_minutes: number | null;
  evaluators: string[];
  shared: boolean;
  last_evaluated_at: string | null;
  updated_at: string | null;
}

export interface EvaluatorSummary {
  evaluator_id: string | null;
  average_score: number | null;
  total_evaluated: number | null;
  total_failed: number | null;
}

export interface BatchEvaluationSource {
  id: string;
  name: string | null;
  description: string | null;
  status: string | null;
  created_at: string | null;
  updated_at: string | null;
  evaluators: string[];
  shared: boolean;
  targeted_session_count: number;
  sessions_total: number | null;
  sessions_completed: number | null;
  sessions_failed: number | null;
  sessions_ignored: number | null;
  evaluator_summaries: EvaluatorSummary[];
}

export interface EvaluationOverviewResponse {
  online: OnlineEvaluationSource[];
  batch: BatchEvaluationSource[];
}

export interface EvaluationScore {
  evaluator: string | null;
  value: number | null;
  label: string | null;
  explanation: string | null;
  level: string | null;
}

export interface EvaluatedTrace {
  session_id: string | null;
  trace_id: string | null;
  trace_time: string | null;
  evaluated_at: string | null;
  scores: EvaluationScore[];
}

export interface EvaluationResultsResponse {
  results: EvaluatedTrace[];
  truncated: boolean;
}

export interface EvaluatedExchangeResponse {
  prompt: string | null;
  answer: string | null;
}

export interface EvaluatorInfo {
  id: string;
  name: string | null;
  description: string | null;
  type: string | null;
  group: string;
}

/** How a test case's runs are scored: on-demand Evaluate calls, or one batch evaluation job. */
export type EvaluationMode = "on_demand" | "batch";

export interface EvaluationTestCaseRequest {
  name: string;
  prompt: string;
  expected_response?: string | null;
  evaluator_ids: string[];
  pass_threshold: number;
  model_id?: string | null;
  evaluation_mode?: EvaluationMode;
}

export interface EvaluationTestCase {
  id: number;
  agent_id: number;
  name: string;
  prompt: string;
  expected_response: string | null;
  evaluator_ids: string[];
  pass_threshold: number;
  model_id: string | null;
  evaluation_mode: EvaluationMode;
  last_batch_evaluation_id: string | null;
  last_run_at: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface TestCaseScoreDetail {
  evaluator: string | null;
  value: number | null;
  label: string | null;
  explanation: string | null;
  level: string | null;
}

export interface TestCaseRunDetailResponse {
  status: string | null;
  scores: TestCaseScoreDetail[];
  errors: string[];
  session_id: string | null;
  /** The mode this run was scored with (null for runs from before modes existed). */
  evaluation_mode?: EvaluationMode | null;
  /** AgentCore batchEvaluationId, for batch-mode runs. */
  batch_job_id?: string | null;
}

export interface TestCaseRunSummary {
  batch_evaluation_id: string;
  status: string | null;
  created_at: string | null;
  updated_at: string | null;
  errors: string[];
  evaluation_mode?: EvaluationMode | null;
  batch_job_id?: string | null;
}

export interface RunAllEntry {
  test_case_id: number;
  batch_evaluation_id: string;
  evaluation_mode: EvaluationMode;
}

/** What "Run all" started: a run per test case, with batch-mode runs sharing one job per evaluator set. */
export interface RunAllResponse {
  runs: RunAllEntry[];
  batch_jobs: number;
}

export interface RunTestCaseResponse {
  batch_evaluation_id: string;
  status: string;
  agent_response: string | null;
}
