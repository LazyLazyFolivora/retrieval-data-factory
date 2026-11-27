<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ArrowLeft, ArrowRight, Check, ChevronDown } from 'lucide-vue-next'
import { api, post } from '../api'
import { useNotifications } from '../store'
import type { Run, RunRequest, Source, Strategy, OrchestrationMode } from '../types'
const router = useRouter(), notice = useNotifications()
const sources = ref<Source[]>([]), busy = ref(false), error = ref('')
const strategyAvailable = ref(false), strategy = ref<OrchestrationMode>('general'), strategies = ref<Strategy[]>([])
const dependencyModeAvailable = ref(false)
const form = reactive<RunRequest>({ research_scope:'', research_mode:'integrative', composition_mode:'direct', target_count:1, source_ids:[], time_range:'', translate:true, allow_delegation:false, budget:{max_model_calls:48,max_tool_calls:70,max_total_tokens:800000,max_seconds:2400,max_candidates:3} })
const lastLimitedTokens = ref(800000)
function toggleUnlimitedTokens(checked: boolean) {
  if (checked && form.budget.max_total_tokens !== null) lastLimitedTokens.value = form.budget.max_total_tokens
  form.budget.max_total_tokens = checked ? null : lastLimitedTokens.value
}
onMounted(async () => { try { sources.value = await api<Source[]>('/sources'); form.source_ids = sources.value.filter(s => s.configured).map(s => s.source_id) } catch(e) { error.value = String(e) } })
onMounted(async () => {
  try {
    const schema = await api<{components?:{schemas?:{RunRequest?:{properties?:Record<string,unknown>}}}}>('/openapi.json')
    strategyAvailable.value = Boolean(schema.components?.schemas?.RunRequest?.properties?.orchestration_mode)
    dependencyModeAvailable.value = Boolean(schema.components?.schemas?.RunRequest?.properties?.composition_mode)
  } catch { strategyAvailable.value = false }
})
onMounted(async () => { try { const data=await api<Strategy[]>('/strategies'); if(Array.isArray(data)) strategies.value=data } catch { /* Older backends have no strategy catalog. */ } })
const selectedCapabilities=computed(()=>new Set(sources.value.filter(s=>form.source_ids.includes(s.source_id)).flatMap(s=>s.capabilities.map(c=>c.capability_id))))
const available=(s:Strategy)=>s.available&&(!s.graph_operations.length||s.graph_operations.some(c=>selectedCapabilities.value.has(c)))
async function submit() { if (busy.value) return; if(form.research_mode==='integrative' && strategies.value.some(s=>s.strategy_id===strategy.value&&!available(s))){error.value='所选策略需要当前来源不具备的能力，请调整来源或策略。';return} if(form.composition_mode==='dependency_first' && strategy.value!=='general'){error.value='证据依赖实验模式只能与通用综合研究一起使用。';return} busy.value = true; error.value = ''; try { const {composition_mode,...legacy}=form; const run = await post<Run>('/runs',{...legacy,...(dependencyModeAvailable.value?{composition_mode}:{}),...(strategyAvailable.value && form.research_mode==='integrative' && strategy.value!=='general' ? {orchestration_mode:strategy.value} : {})}); notice.show('研究已提交，后台将开始探索。'); await router.push('/runs/'+run.id) } catch(e) { error.value = String(e) } finally { busy.value = false } }
</script>
<template>
  <div class="page narrow"><RouterLink to="/" class="back-link"><ArrowLeft :size="15" />研究任务</RouterLink><div class="page-heading"><div><p class="eyebrow">NEW RESEARCH</p><h1>开始一项研究</h1><p class="subtitle">描述范围即可，系统自动展开检索、组合问题并记录轨迹。</p></div></div>
    <form @submit.prevent="submit">
      <section class="panel form-section"><label class="field-label" for="scope">研究范围</label><textarea id="scope" v-model="form.research_scope" required minlength="3" maxlength="10000" rows="6" placeholder="例如：肺癌靶向治疗的耐药机制、相关实体关联，以及不同证据中的研究进展与分歧。" /><p class="field-help">可以给出领域、实体或研究方向，不必提供具体题目和答案。</p><label class="field-label">研究模式<select v-model="form.research_mode"><option value="integrative">综合研究：需要多方面取证与信息整合</option><option value="open">自由探索：保留所有有效多步题</option></select><span class="field-help">综合模式先设计研究纲要，再分别取证；普通有效题会保留，但不计入综合目标。</span></label><label v-if="strategyAvailable && form.research_mode==='integrative'" class="field-label">编排策略<select v-model="strategy"><option value="general">通用综合研究</option><option v-if="strategies.length" value="auto">自动选择合适策略</option><option v-for="item in strategies" :key="item.strategy_id" :value="item.strategy_id" :disabled="!available(item)">{{item.label}}{{available(item)?'':'（所选来源不支持）'}}</option><option value="identity_evidence">实体核对与证据衔接（旧实验）</option></select><span class="field-help">策略决定研究信息的组织方式，Agent 根据发现选择来源与参数。普通有效题会保留，但不一定符合策略目标。</span></label><div class="form-grid"><label class="field-label">{{form.research_mode==='integrative'?'目标综合题目数':'目标核心题目数'}}<input v-model.number="form.target_count" type="number" min="1" max="10000" required /><span class="field-help">辅助、重复和自然单步题不计入目标。</span></label><label class="field-label">资料时间范围 <span class="muted">可选</span><input v-model="form.time_range" placeholder="例如 2021–2026，或不限" /><span class="field-help">作为研究约束交给 Agent，保留实际资料日期。</span></label></div></section>
      <section v-if="dependencyModeAvailable && form.research_mode==='integrative'" class="panel form-section"><label class="field-label">构题方式<select v-model="form.composition_mode"><option value="direct">直接综合构题（当前基线）</option><option value="dependency_first">先选择证据依赖（实验对照）</option></select><span class="field-help">实验对照会额外调用模型；保存的题仍经过正常计划编译、回放和审核。</span></label></section>
      <section class="panel form-section"><div class="section-heading"><h2>可用来源</h2><RouterLink to="/sources" class="text-link">管理配置 <ArrowRight :size="14" /></RouterLink></div><p class="field-help">Agent 根据发现选择查询路径。选中来源不意味着每道题都必须使用。</p><div class="source-selection"><label v-for="source in sources" :key="source.source_id" :class="['source-option',{disabled:!source.configured}]"><input v-model="form.source_ids" type="checkbox" :value="source.source_id" :disabled="!source.configured" /><span class="source-check"><Check :size="13" /></span><span>{{ source.label }}<small>{{ source.configured ? ({graph:'图谱',external:'外部来源',knowledge_base:'知识库'}[source.channel] ?? source.channel) : '待配置' }}</small></span></label></div></section>
      <section class="panel form-section"><label class="check-row"><input v-model="form.translate" type="checkbox" /><span>同时生成中文对照副本<small>英文为原始样本，中英文共享轨迹、证据和分组。</small></span></label><details class="advanced"><summary>预算与执行选项 <ChevronDown :size="14" /></summary><div class="form-grid"><label class="field-label">模型调用上限<input v-model.number="form.budget.max_model_calls" type="number" min="4" max="500" required /></label><label class="field-label">检索动作上限<input v-model.number="form.budget.max_tool_calls" type="number" min="2" max="1000" required /></label><label class="field-label">累计 token 预算<input v-model.number="form.budget.max_total_tokens" type="number" min="2000" max="1000000000" :disabled="form.budget.max_total_tokens===null" :required="form.budget.max_total_tokens!==null" /></label><label class="check-row"><input type="checkbox" :checked="form.budget.max_total_tokens===null" @change="toggleUnlimitedTokens(($event.target as HTMLInputElement).checked)"/><span>不设总 token 上限<small>仍受模型调用、检索次数、运行时间和候选数限制。</small></span></label><label class="field-label">有效运行时间（秒）<input v-model.number="form.budget.max_seconds" type="number" min="30" max="86400" required /></label><label class="field-label">候选问题尝试上限<input v-model.number="form.budget.max_candidates" type="number" min="1" max="200" required /></label></div><label class="check-row"><input v-model="form.allow_delegation" type="checkbox" /><span>允许独立研究分支<small>在总预算内委派有界子任务；模型请求仍按服务容量调度。</small></span></label></details></section>
      <div v-if="error" class="error-panel" role="alert">{{ error }}</div><div class="form-actions"><span class="muted">达到预算后会如实结束并保留已有记录。</span><button class="button primary" :disabled="busy || !form.source_ids.length">{{ busy ? '正在提交…' : '开始研究' }}<ArrowRight :size="16" /></button></div>
    </form>
  </div>
</template>
