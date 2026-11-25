<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import { ArrowRight, Pause, Play, Download, Plus, Check } from 'lucide-vue-next'
import { useRouter } from 'vue-router'
import { api, date, number, post, statusNames } from '../api'
import type { Production, ProductionRequest, Source } from '../types'
import StatusBadge from '../components/StatusBadge.vue'

const router=useRouter(), productions=ref<Production[]>([]), sources=ref<Source[]>([])
const error=ref(''), busy=ref(false), creating=ref(false), selected=ref('')
const current=computed(()=>productions.value.find(p=>p.id===selected.value)??productions.value[0])
const form=reactive<ProductionRequest>({domain:'Biomedical research across diseases, therapeutics, molecular biology and public health',source_ids:[],concurrency:2,scope_batch_size:4,target_per_scope:1,daily_token_budget:5000000,max_scopes:0,consecutive_empty_limit:8,translate:true,budget:{max_model_calls:48,max_tool_calls:70,max_total_tokens:800000,max_seconds:2400,max_candidates:3}})
let timer:ReturnType<typeof setTimeout>|undefined, disposed=false
async function load(){
  try{const data=await api<Production[]>('/productions');if(!disposed){productions.value=data;if(!selected.value&&data[0])selected.value=data[0].id}}
  catch(e){if(!disposed)error.value=String(e)}
}
async function poll(){await load();if(!disposed)timer=setTimeout(poll,4000)}
onMounted(async()=>{
  void poll()
  try{const data=await api<Source[]>('/sources');if(!disposed){sources.value=data;form.source_ids=data.filter(s=>s.enabled&&s.configured).map(s=>s.source_id)}}catch(e){if(!disposed)error.value=String(e)}
})
onUnmounted(()=>{disposed=true;clearTimeout(timer)})
async function create(){
  busy.value=true;error.value=''
  try{const value=await post<Production>('/productions',form);selected.value=value.id;creating.value=false;await load()}
  catch(e){error.value=String(e)}finally{busy.value=false}
}
async function control(action:'pause'|'resume'|'export'){
  if(!current.value)return
  busy.value=true;error.value=''
  try{await post('/productions/'+current.value.id+'/'+action);if(action==='export')await router.push('/datasets');else await load()}
  catch(e){error.value=String(e)}finally{busy.value=false}
}
const label=(status:string)=>status==='waiting_budget'?'等待日预算':statusNames[status]??status
</script>

<template>
  <div class="page">
    <div class="page-heading"><div><p class="eyebrow">CONTINUOUS RESEARCH</p><h1>持续生产</h1><p class="subtitle">Agent 自主选题，多个研究任务并行，数据持续入库。</p></div><button class="button secondary" @click="creating=!creating"><Plus :size="16"/>新建生产计划</button></div>
    <div v-if="error" class="error-panel" role="alert">{{error}}</div>
    <section v-if="creating||!productions.length" class="panel form-section">
      <h2>交给 Agent 的研究边界</h2>
      <form @submit.prevent="create">
        <label class="field-label">领域范围<textarea v-model="form.domain" required minlength="3" rows="3"/></label>
        <p class="field-help">默认覆盖生物医学全领域。具体研究范围由 Agent 根据已有题目、领域覆盖和失败记录自动选择。</p>
        <div class="form-grid">
          <label class="field-label">并行研究数<input v-model.number="form.concurrency" type="number" min="1" max="8" required/></label>
          <label class="field-label">每日 token 预算<input v-model.number="form.daily_token_budget" type="number" min="200000" max="1000000000" required/><span class="field-help">按 UTC 日更新；为在途任务预留预算，余额不足时等待。</span></label>
          <label class="field-label">每个范围的目标综合题数<input v-model.number="form.target_per_scope" type="number" min="1" max="20" required/></label>
          <label class="field-label">研究范围数量上限<input v-model.number="form.max_scopes" type="number" min="0" max="1000000" required/><span class="field-help">0 表示持续运行，直到暂停；可设置小批量验收。</span></label>
        </div>
        <fieldset><legend>可用来源</legend><div class="source-selection"><label v-for="source in sources" :key="source.source_id" :class="['source-option',{disabled:!source.configured||!source.enabled}]"><input v-model="form.source_ids" :value="source.source_id" type="checkbox" :disabled="!source.configured||!source.enabled"/><span class="source-check"><Check :size="13"/></span><span>{{source.label}}</span></label></div></fieldset>
        <details class="advanced"><summary>单范围预算与生产选项</summary><div class="form-grid">
          <label class="field-label">模型调用上限<input v-model.number="form.budget.max_model_calls" type="number" min="4" max="500" required/></label>
          <label class="field-label">检索动作上限<input v-model.number="form.budget.max_tool_calls" type="number" min="2" max="1000" required/></label>
          <label class="field-label">单范围 token 上限<input v-model.number="form.budget.max_total_tokens" type="number" min="2000" max="20000000" required/></label>
          <label class="field-label">有效运行时间上限（秒）<input v-model.number="form.budget.max_seconds" type="number" min="30" max="86400" required/></label>
          <label class="field-label">候选尝试上限<input v-model.number="form.budget.max_candidates" type="number" min="1" max="200" required/></label>
          <label class="field-label">每批自动选择范围数<input v-model.number="form.scope_batch_size" type="number" min="1" max="8" required/></label>
          <label class="field-label">连续空产出暂停阈值<input v-model.number="form.consecutive_empty_limit" type="number" min="2" max="100" required/></label>
        </div><label class="check-row"><input v-model="form.translate" type="checkbox"/>同步生成中文对照</label></details>
        <button class="button primary" :disabled="busy||!form.source_ids.length">{{busy?'正在启动…':'启动持续生产'}}<ArrowRight :size="16"/></button>
      </form>
    </section>
    <template v-if="current">
      <div class="section-heading lower"><label class="field-label">生产计划<select v-model="selected" aria-label="生产计划"><option v-for="p in productions" :key="p.id" :value="p.id">{{date(p.created)}} · {{p.config.domain}}</option></select></label><div class="actions"><span class="muted">{{label(current.status)}}</span><button v-if="['running','waiting_budget'].includes(current.status)" class="button secondary" :disabled="busy" @click="control('pause')"><Pause :size="15"/>暂停生产</button><button v-else-if="current.status==='paused'" class="button secondary" :disabled="busy" @click="control('resume')"><Play :size="15"/>恢复生产</button><button class="button secondary" :disabled="busy||!current.counts.integrative" @click="control('export')"><Download :size="15"/>导出综合题</button></div></div>
      <div v-if="current.error" class="error-panel" role="status">{{current.error}}</div>
      <div class="metrics-panel"><div><span>已完成的综合题</span><div>{{number(current.counts.integrative)}}<small>独立问题</small></div></div><div><span>在研 / 并行上限</span><div>{{current.counts.active_scopes}} / {{current.config.concurrency}}<small>范围</small></div></div><div><span>有产出的范围 / 已结束</span><div>{{current.counts.productive_scopes}} / {{current.counts.finished_scopes}}<small>范围</small></div></div></div>
      <section class="panel form-section"><h2>生产用量</h2><p class="field-help">过去 60 分钟入库 {{number(current.counts.last_hour_integrative)}} 道综合题。</p><p class="reading">今日 {{number(current.usage.today_tokens)}} / {{number(current.config.daily_token_budget)}} tokens；在途任务预留 {{number(current.usage.reserved_tokens)}} tokens。</p><p v-if="current.usage.today_estimated_tokens" class="field-help">另有 {{number(current.usage.today_estimated_tokens)}} tokens 为结果未知请求的保守估计，已计入预算。</p><p class="field-help">累计 {{number(current.usage.total_tokens)}} tokens · {{number(current.usage.model_calls)}} 次模型调用 · {{number(current.usage.tool_calls)}} 次检索。{{current.counts.integrative?`已知累计成本 / 已完成综合题：${number(Math.round(current.usage.total_tokens/current.counts.integrative))} tokens/题。`:'尚无综合题，不计算单题成本。'}}</p><p class="field-help">待研究范围 {{current.counts.pending_scopes}} 个。当前服务有 {{current.worker_slots}} 个 Worker 槽、模型请求并发上限 {{current.model_concurrency}}。增加 Agent 不保证模型吞吐同比增加。</p><p class="field-help">题数在子任务结束后汇总；不达标候选保留记录，精确重复题不重复入库。关闭网页不影响后台生产。</p></section>
      <div class="section-heading lower"><h2>近期自动选题与研究</h2><RouterLink class="text-link" to="/samples">查看入库样本 <ArrowRight :size="14"/></RouterLink></div>
      <section class="panel table-wrap"><table><thead><tr><th>任务与范围</th><th>状态</th><th>综合题</th><th>开始时间</th></tr></thead><tbody><tr v-for="job in current.jobs" :key="job.run_id"><td class="wide-cell"><RouterLink :to="'/runs/'+job.run_id" class="row-link">{{job.kind==='planner'?'Agent 自动选择下一批范围':job.research_scope}}</RouterLink><small v-if="job.error">{{job.error}}</small></td><td><StatusBadge :status="job.status"/></td><td>{{job.kind==='research'?(job.result?.integrative??'—'):'—'}}</td><td class="muted nowrap">{{date(job.created)}}</td></tr></tbody></table><div v-if="!current.jobs.length" class="empty-state small">调度器正在准备选题任务…</div></section>
    </template>
  </div>
</template>
