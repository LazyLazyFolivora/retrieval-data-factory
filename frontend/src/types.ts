export type StrategyName = 'relation_discovery' | 'bridge_investigation' | 'comparative_investigation' | 'evidence_applicability'
export type OrchestrationMode = 'general' | 'identity_evidence' | 'auto' | StrategyName
export interface Strategy { strategy_id:StrategyName; label:string; purpose:string; structure:string; available:boolean; graph_operations:string[] }
export interface Budget {
  max_model_calls: number | null
  max_tool_calls: number | null
  max_total_tokens: number | null
  max_seconds: number | null
  max_candidates: number | null
}
export interface ProductionRequest {
  allowed_strategies?:StrategyName[]
  composition_mode?:'direct'|'dependency_first'
  topic_source:'imported'|'agent'
  domain:string; source_ids:string[]; concurrency:number; scope_batch_size:number
  target_per_scope:number; target_total?:number|null; daily_token_budget:number|null; max_scopes:number
  consecutive_empty_limit:number; translate:boolean; budget:Budget
}
export interface Production {
  id:string; config:ProductionRequest; status:string; error:string|null
  created:string; updated:string; model_concurrency:number; worker_slots:number
  counts:{dispatched_scopes:number;active_scopes:number;finished_scopes:number;productive_scopes:number;usable:number;trainable:number;integrative:number;core:number;incidental:number;auxiliary:number;pending_scopes:number;last_hour_usable:number;last_hour_integrative:number}
  usage:{total_tokens:number;today_tokens:number;today_estimated_tokens:number;reserved_tokens:number;budget_day:string;model_calls:number;tool_calls:number}
  strategy_coverage?:{strategy_id:string;attempts:number;failed:number;active:number;target_samples:number;total_tokens:number}[]
  scopes?:{id:string;research_scope:string;field:string;rationale:string;seed_refs?:string[];origin?:string;created:string;run_id:string|null}[]
  jobs:{strategy_id?:string;run_id:string;kind:string;research_scope:string;status:string;error:string|null;created:string;result:{usable:number;trainable:number;integrative:number;core:number;incidental:number;auxiliary:number}|null}[]
}
export type ProductionSummary = Pick<Production, 'id' | 'config' | 'status' | 'created' | 'updated' | 'error'>
export interface ProductionExportSummary { id:string; created:string; trainable:number }
export interface ProductionJob { run_id:string; kind:string; research_scope:string; status:string; phase:string; error:string|null; created:string; updated:string; queue_position:number|null; last_step_phase:string|null; last_step_capability:string|null; last_step_source:string|null; last_step_at:string|null; last_call_kind:string|null; last_call_status:string|null; last_call_at:string|null; result:{trainable:number}|null }
export interface ProductionJobPage { total:number; page:number; page_size:number; jobs:ProductionJob[] }
export interface RunRequest {
  research_scope: string
  target_count: number
  source_ids: string[]
  time_range: string
  budget: Budget
  translate: boolean
  allow_delegation: boolean
  research_mode: 'integrative' | 'open'
  target_basis?: 'integrative' | 'usable'
  composition_mode?:'direct'|'evidence_graph'|'attribution_first'|'dependency_first'
  orchestration_mode?: OrchestrationMode
}
export interface ResearchAspect { aspect_id:string; label:string; inquiry:string; role?:string; depends_on?:string[]; entities?:string[]; candidate_capabilities?:string[] }
export interface ResearchAgenda { strategy_id?:StrategyName; strategy_reason?:string; focus:string; integration_goal:string; aspects:ResearchAspect[] }
export interface Integration {
  eligible:boolean
  independent_aspects:number
  material_count:number
  integration_goal:string
  aspects:(ResearchAspect & {material_ids:string[]})[]
  joint_requirements:{requirement_id:string;aspect_ids:string[];support_sets:string[][]}[]
  verified_citations:{requirement_id:string;step_id:string;quote:string;material_ids:string[]}[]
  issues:string[]
}
export interface Run {
  id: string
  research_scope: string
  status: string
  phase: string
  request: RunRequest
  cursor?: { candidate?: number }
  stats: Record<string, number>
  usage?: Record<string, number>
  counts?: Record<string, number>
  translation_pending?: number
  error?: string
  research_agenda?:ResearchAgenda
  aspect_findings?: (ResearchAspect & {status:string;finding:string;evidence_step_ids:string[]})[]
  created: string
  updated: string
}
export interface Source {
  source_id: string
  label: string
  channel: string
  description: string
  configured: boolean
  enabled: boolean
  availability: string
  configuration_message: string
  capabilities: { capability_id: string; operation: string; arguments: Record<string, string> }[]
  health?: { available: boolean; status: string; message: string; probe_run_id?: string }
}
export interface Step {
  id: string
  local_id: string
  session_id: string
  phase: string
  status: string
  capability_id: string
  source_id: string
  information_need?: string
  action: { information_need: string }
  args_template: Record<string, unknown>
  args_resolved?: Record<string, unknown>
  observation: Record<string, unknown>
  depends_on: string[]
  raw_refs: string[]
  raw_observation_ref?: string
  view_limited?: boolean
  reused_from?: string
  usage?: { physical_requests?: number; elapsed_seconds?: number }
}
export interface Event {
  id: number
  kind: string
  actor: string
  created: string
  data: Record<string, unknown>
}
export interface Context {
  id: string
  session_id: string
  role: string
  tokens: string
  created: string
  messages?: { role: string; content: unknown }[]
}
export interface Validation {
  orchestration?: {mode:string; eligible:boolean; strategy_match?:boolean; strategy_issues?:string[]; cross_source_requirements?:{requirement_id:string;step_ids:string[];source_ids:string[]}[]; identity_necessity_explanation?:string; issues:string[]; explanation?:string; contributions?:{step_id:string;source_id:string;capability_id:string}[]; needs?:(ResearchAspect & {contributions:{requirement_id:string;step_id:string;source_id:string;description:string}[]})[]}
  integration?:Integration
  planning_eligible: boolean
  sufficiency: boolean
  parameter_visibility: boolean
  meaningful_actions: number
  evidence_compositional: boolean
  verification_level: string
  optimality: string
  pruned_steps: string[]
  execution: { passed: boolean; issues: string[]; dependencies: { from: string; to: string; kind: string }[] }
  necessity: { step_id: string; evidence_necessary: boolean; execution_necessary: boolean; missing_requirements: string[]; blocked_steps: string[] }[]
  limitations: string[]
}
export interface SampleSummary {
  integrative?:boolean
  id: string
  run_id: string
  group_id: string
  collection: string
  status: string
  question: string
  created: string
  translated: boolean
}
export interface SamplePage { total:number; page:number; page_size:number; counts:Record<string,number>; samples:SampleSummary[] }
export interface Sample {
  training_qualification?: {planner_supervision:boolean; answer_supervision:boolean; status:string; issues:string[]}
  semantic_task?: {blueprint?: {objective:string; combination:string; public_starting_information:string; retrieval_unknowns?:{requirement_id:string;missing_information:string;evidence_role:string;evidence_steps:string[]}[]; unresolved_gaps?:string[]}}
  trajectory_lineage?: {construction_step_ids:string[]; selected_step_ids:string[]; omitted_construction_step_ids:string[]}
  sample_id: string
  task_group_id: string
  run_id: string
  question: string
  reference_answer: string
  public_context: Record<string, unknown>
  collection: string
  status: string
  task_type: string
  validation: Validation
  steps: Step[]
  answer_quality: string
  answer_review: { issues: string[] }
  construction: { research_scope: string; note: string }
  translation?: { question: string; reference_answer: string; public_context: Record<string, unknown> }
  requirements: { requirement_id: string; description: string; evidence_steps: string[] }[]
}
export interface Dataset {
  export_id: string
  created: string
  independent_samples: number
  files: Record<string, number>
  excluded: Record<string, number>
  size_bytes: number
}
export interface SourceConfig {
  enabled: boolean
  base_url: string
  path: string
  api_key_env: string
  knowledge_base_ids: string[]
  extra: Record<string, unknown>
}
export interface Settings {
  workspace: string
  embedded_worker: boolean
  allowed_origins: string[]
  model: { base_url: string; model: string; api_key_env: string; context_window: number; output_tokens: number; safety_tokens: number; timeout: number; tokenize_url: string; extra_body: Record<string, unknown> }
  sources: Record<string, SourceConfig>
}
