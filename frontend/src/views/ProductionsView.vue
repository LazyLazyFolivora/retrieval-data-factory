<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { ArrowRight, Download, FileUp, Pause, Play, Plus, RotateCcw } from 'lucide-vue-next'
import { api, date, downloadUrl, number, post, runErrorMessage, statusNames, topicSkillUrl } from '../api'
import type { Production, ProductionJobPage, ProductionRequest, ProductionSummary, Source } from '../types'
import StatusBadge from '../components/StatusBadge.vue'

type Topic = { research_scope:string; field:string; rationale:string; strategy_id?:string|null; seed_refs?:string[] }
const productions=ref<ProductionSummary[]>([]), detail=ref<Production|null>(null), sources=ref<Source[]>([]), selected=ref('')
const error=ref(''), topicError=ref(''), busy=ref(false), showCreate=ref(false), fileName=ref(''), topicText=ref('')
const recoveryMessage=ref('')
const jobFilter=ref('all'),jobPage=ref(1),jobResults=ref<ProductionJobPage|null>(null),activeJobs=ref<ProductionJobPage|null>(null)
const current=computed(()=>detail.value?.id===selected.value?detail.value:null)
const form=reactive<ProductionRequest>({
  domain:'Biomedical research across diseases, therapeutics, molecular biology and public health',
  source_ids:[],topic_source:'imported',composition_mode:'direct',concurrency:2,scope_batch_size:4,
  target_per_scope:10,target_total:100,daily_token_budget:null,max_scopes:0,consecutive_empty_limit:8,translate:true,
  budget:{max_model_calls:null,max_tool_calls:null,max_total_tokens:null,max_seconds:null,max_candidates:null},
})
let timer:ReturnType<typeof setTimeout>|undefined, disposed=false
function parseTopics(text:string):Topic[]{
  const value=text.trim()
  if(!value)return []
  const parsed:unknown=value.startsWith('[')?JSON.parse(value):value.split(/\r?\n/).filter(Boolean).map(line=>line.trim().startsWith('{')?JSON.parse(line):line.trim())
  if(!Array.isArray(parsed))throw new Error('请导入 JSONL、JSON 数组或每行一个主题的文本文件。')
  const topics=parsed.map((item:unknown)=>typeof item==='string'
    ? {research_scope:item,field:'biomedical research',rationale:'Imported direction for biomedical research',seed_refs:[]}
    : item as Topic)
  if(!topics.length||topics.length>500)throw new Error('每次请导入 1 至 500 个主题。')
  for(const [index,topic] of topics.entries())
    if(!topic||typeof topic.research_scope!=='string'||topic.research_scope.trim().length<15||typeof topic.field!=='string'||topic.field.trim().length<3||typeof topic.rationale!=='string'||topic.rationale.trim().length<10)
      throw new Error(`第 ${index+1} 行需要有效的 research_scope、field 和 rationale。`)
  return topics
}
const topicCount=computed(()=>{try{return parseTopics(topicText.value).length}catch{return 0}})
const progress=computed(()=>current.value?.config.target_total?Math.min(100,Math.round(current.value.counts.trainable/current.value.config.target_total*100)):0)
async function loadJobs(){
  const id=current.value?.id
  if(!id)return
  const filter=jobFilter.value,page=jobPage.value
  const [active,listed]=await Promise.all([
    api<ProductionJobPage>(`/productions/${id}/jobs?status=active&page_size=100`),
    api<ProductionJobPage>(`/productions/${id}/jobs?status=${filter}&page=${page}&page_size=20`),
  ])
  if(!disposed&&current.value?.id===id&&jobFilter.value===filter&&jobPage.value===page){activeJobs.value=active;jobResults.value=listed}
}
async function load(){try{const data=await api<ProductionSummary[]>('/productions');if(!disposed){productions.value=data;if(!selected.value&&data[0])selected.value=data[0].id;if(selected.value){const value=await api<Production>('/productions/'+selected.value);if(!disposed&&selected.value===value.id)detail.value=value}await loadJobs();error.value=''}}catch(e){if(!disposed)error.value=String(e)}}
watch(selected,(id,previous)=>{if(previous&&id!==previous){detail.value=null;if(!disposed)void load().catch(e=>{error.value=String(e)})}})
watch([jobFilter,jobPage],()=>{if(!disposed)void loadJobs().catch(e=>{error.value=String(e)})})
watch(jobFilter,()=>{jobPage.value=1})
async function poll(){await load();if(!disposed)timer=setTimeout(poll,4000)}
onMounted(async()=>{void poll();try{const data=await api<Source[]>('/sources');if(!disposed){sources.value=data;form.source_ids=data.filter(s=>s.enabled&&s.configured).map(s=>s.source_id)}}catch(e){if(!disposed)error.value=String(e)}})
onUnmounted(()=>{disposed=true;clearTimeout(timer)})
async function readFile(event:Event){const file=(event.target as HTMLInputElement).files?.[0];if(file){fileName.value=file.name;topicText.value=await file.text();topicError.value='';try{parseTopics(topicText.value)}catch(e){topicError.value=String(e)}}}
async function create(){
  topicError.value='';error.value=''
  let scopes:Topic[]
  try{scopes=parseTopics(topicText.value)}catch(e){topicError.value=String(e);return}
  if(!scopes.length){topicError.value='请先导入主题文件。';return}
  if(!Number.isInteger(form.target_total)||!form.target_total||form.target_total<1){error.value='请输入大于 0 的目标题数。';return}
  if(!form.source_ids.length){error.value='没有可用的检索来源，请先检查来源设置。';return}
  busy.value=true
  try{const value=await post<Production>('/productions/from-scopes',{config:form,scopes});selected.value=value.id;showCreate.value=false;topicText.value='';fileName.value='';await load()}
  catch(e){error.value=String(e)}finally{busy.value=false}
}
async function addTopics(){
  if(!current.value)return
  busy.value=true;error.value=''
  try{await post('/productions/'+current.value.id+'/scopes',{scopes:parseTopics(topicText.value)});topicText.value='';fileName.value='';await load()}
  catch(e){error.value=String(e)}finally{busy.value=false}
}
async function control(action:'pause'|'resume'|'export'){
  if(!current.value)return
  busy.value=true;error.value=''
  try{if(action==='export'){const result=await post<{export_id:string}>('/productions/'+current.value.id+'/export');window.location.href=downloadUrl(result.export_id)}
    else{await post('/productions/'+current.value.id+'/'+action);await load()}}
  catch(e){error.value=String(e)}finally{busy.value=false}
}
async function recoverInterrupted(){
  if(!current.value)return
  busy.value=true;error.value='';recoveryMessage.value=''
  try{
    const result=await post<{resumed:number}>('/runs/resume-interrupted',{production_id:current.value.id})
    recoveryMessage.value=result.resumed?`已恢复 ${result.resumed} 个中断任务。`:'当前批次没有可恢复的中断任务。'
    await load()
  }catch(e){error.value=String(e)}finally{busy.value=false}
}
const label=(status:string)=>status==='waiting_budget'?'恢复调度中':status==='waiting_topics'?'等待更多主题':statusNames[status]??status
const elapsed=(value:string|null)=>value?Math.max(0,Math.floor((Date.now()-new Date(value).getTime())/60000))+' 分钟前':'尚无步骤'
</script>

<template>
  <div class="page production-page">
    <header class="production-heading"><div><p class="eyebrow">RESEARCH FACTORY</p><h1>批量出题</h1><p class="subtitle">提供研究主题和目标题数，研究 Agent 会完成检索、构题与轨迹记录。</p></div><button v-if="productions.length&&!showCreate" class="button secondary" @click="showCreate=true"><Plus :size="17"/>新建批次</button></header>
    <div v-if="error" class="error-panel" role="alert">{{error}}</div>
    <section v-if="showCreate||!productions.length" class="panel production-create" aria-labelledby="create-title">
      <div class="create-intro"><div class="create-icon"><FileUp :size="21" :stroke-width="1.5"/></div><div><h2 id="create-title">开始一批研究</h2><p>设置题数，导入主题。其余参数已有默认值。</p></div></div>
      <form @submit.prevent="create">
        <div class="create-grid">
          <label class="field-label target-field">目标题数<input v-model.number="form.target_total" type="number" inputmode="numeric" min="1" max="1000000" required aria-describedby="target-hint"/><span id="target-hint" class="field-help">达到目标后停止派发新任务；已开始的任务会完成。</span></label>
          <div class="topic-field"><span class="field-label">题目主题</span><label class="file-drop"><FileUp :size="22" :stroke-width="1.5"/><span>{{fileName||'选择主题文件'}}</span><small>JSONL、JSON 或 TXT · 最多 500 个</small><input type="file" accept=".jsonl,.json,.txt,application/json,text/plain" @change="readFile"/></label><p v-if="topicError" class="input-error" role="alert">{{topicError}}</p><p v-else class="field-help">{{topicCount?`已识别 ${topicCount} 个主题`:'主题可由外部模型生成，也可以每行手写一个。'}}</p></div>
        </div>
        <div class="skill-strip"><div><span>还没有主题文件？</span><small>下载主题生成 Skill，让外部模型输出可直接导入的 JSONL。</small></div><a :href="topicSkillUrl()" class="text-link" download="biomedical-topic-generation.zip"><Download :size="16"/>下载 Skill</a></div>
        <details class="advanced create-advanced"><summary>高级设置</summary><label class="field-label">研究领域边界<textarea v-model="form.domain" rows="2" minlength="3" required/></label><div class="form-grid"><label class="field-label">并行任务数<input v-model.number="form.concurrency" type="number" min="1" max="32" required/></label><label class="field-label">每个主题目标题数<input v-model.number="form.target_per_scope" type="number" min="1" max="100" required/></label></div><fieldset><legend>检索来源</legend><div class="source-selection"><label v-for="source in sources" :key="source.source_id" :class="['source-option',{disabled:!source.configured||!source.enabled}]"><input v-model="form.source_ids" type="checkbox" :value="source.source_id" :disabled="!source.configured||!source.enabled"/><span>{{source.label}}</span></label></div></fieldset><label class="check-row"><input v-model="form.translate" type="checkbox"/>生成中文对照副本</label></details>
        <div class="create-actions"><button v-if="productions.length" type="button" class="button secondary" @click="showCreate=false">取消</button><button type="submit" class="button primary" :disabled="busy||!topicCount||!form.source_ids.length">{{busy?'正在创建…':'开始生成'}}<ArrowRight :size="17"/></button></div>
      </form>
    </section>
    <template v-if="current">
      <div class="production-toolbar"><label class="field-label">当前批次<select v-model="selected" aria-label="选择生产批次"><option v-for="item in productions" :key="item.id" :value="item.id">{{date(item.created)}} · {{item.config.target_total?number(item.config.target_total)+' 题':'持续生产'}}</option></select></label><span class="production-status"><i :class="current.status"/>{{label(current.status)}} · 任务槽 {{current.worker_slots}} · 模型并发 {{current.model_concurrency}}</span></div>
      <section class="panel production-progress"><div class="progress-head"><div><span class="eyebrow">可训练的参考轨迹</span><p class="progress-count">{{number(current.counts.trainable)}}<span v-if="current.config.target_total"> / {{number(current.config.target_total)}}</span></p></div><div class="progress-actions"><button v-if="['running','waiting_budget','waiting_topics'].includes(current.status)" class="button secondary" :disabled="busy" @click="control('pause')"><Pause :size="16"/>暂停</button><button v-else-if="current.status==='paused'" class="button secondary" :disabled="busy" @click="control('resume')"><Play :size="16"/>继续</button><button v-if="['running','waiting_budget','waiting_topics'].includes(current.status)" class="button secondary" :disabled="busy" @click="recoverInterrupted"><RotateCcw :size="16"/>恢复中断任务</button><button class="button primary" :disabled="busy||!current.counts.trainable" @click="control('export')"><Download :size="16"/>下载训练集</button></div></div><div v-if="current.config.target_total" class="progress-track" role="progressbar" :aria-valuenow="Math.min(current.counts.trainable,current.config.target_total)" :aria-valuemax="current.config.target_total" aria-label="训练题数进度"><span :style="{width:progress+'%'}"/></div><p class="progress-caption">{{current.status==='waiting_topics'?'主题已用完，可继续导入更多主题。':'任务结束后更新题数。训练导出只包含已验证的参考轨迹。'}}</p><p v-if="recoveryMessage" class="field-help" role="status">{{recoveryMessage}}</p><div class="production-stats"><div><span>正在研究</span><strong>{{current.counts.active_scopes}}</strong></div><div><span>已生成核心题</span><strong>{{current.counts.core}}</strong></div><div><span>可训练轨迹</span><strong>{{current.counts.trainable}}</strong></div><div><span>待研究主题</span><strong>{{current.counts.pending_scopes}}</strong></div></div></section>
      <div v-if="current.error" class="error-panel" role="status">{{current.error}}</div>
      <section v-if="current.config.topic_source==='imported'&&current.status!=='completed'&&!showCreate" class="panel add-topics"><div><h2>补充主题</h2><p class="field-help">主题用完后可继续导入。系统自动去重。</p></div><label class="button secondary file-button"><Plus :size="16"/>导入文件<input type="file" accept=".jsonl,.json,.txt" @change="readFile"/></label><button v-if="topicCount" class="button primary" :disabled="busy" @click="addTopics">加入 {{topicCount}} 个主题</button></section>
      <div class="section-heading lower"><h2>运行队列 <span class="count">{{activeJobs?.total??0}}</span></h2><span class="field-help">显示正在研究和等待中的任务；步骤时间用于发现停滞。</span></div>
      <section class="panel table-wrap"><table><thead><tr><th>研究主题</th><th>队列状态</th><th>当前阶段</th><th>最近步骤及时间</th><th>最近活动</th></tr></thead><tbody><tr v-for="job in activeJobs?.jobs??[]" :key="job.run_id"><td class="wide-cell"><RouterLink :to="'/runs/'+job.run_id" class="row-link">{{job.research_scope}}</RouterLink></td><td><StatusBadge :status="job.status"/><small v-if="job.queue_position">队列第 {{job.queue_position}} 位</small></td><td>{{job.phase}}</td><td><span v-if="job.last_step_at">{{job.last_step_source||'内部'}} · {{job.last_step_capability}}<small>{{date(job.last_step_at)}} · {{elapsed(job.last_step_at)}}</small></span><span v-else>尚无步骤</span></td><td class="muted nowrap">{{elapsed(job.last_call_at||job.last_step_at||job.updated)}}</td></tr></tbody></table><div v-if="!activeJobs?.jobs.length" class="empty-state small">当前没有排队或运行中的任务。</div><p v-if="activeJobs&&activeJobs.total>activeJobs.jobs.length" class="queue-note">仅显示前 {{activeJobs.jobs.length}} 项；可在下方筛选查看全部。</p></section>
      <div class="section-heading lower"><h2>任务记录 <span class="count">{{jobResults?.total??0}}</span></h2><label class="field-label job-filter">筛选<select v-model="jobFilter" aria-label="筛选任务状态"><option value="all">全部</option><option value="active">排队与研究中</option><option value="queued">排队中</option><option value="running">研究中</option><option value="failed">中断与预算耗尽</option><option value="finished">已结束</option><option value="paused">已暂停</option></select></label></div>
      <section class="panel table-wrap"><table><thead><tr><th>研究主题</th><th>状态</th><th>阶段</th><th>训练题</th><th>最近活动</th></tr></thead><tbody><tr v-for="job in jobResults?.jobs??[]" :key="job.run_id"><td class="wide-cell"><RouterLink :to="'/runs/'+job.run_id" class="row-link">{{job.research_scope}}</RouterLink><small v-if="job.error">{{runErrorMessage(job.error)}}</small></td><td><StatusBadge :status="job.status"/></td><td>{{job.phase}}</td><td>{{job.result?.trainable??'—'}}</td><td class="muted nowrap">{{elapsed(job.last_call_at||job.last_step_at||job.updated)}}</td></tr></tbody></table><div v-if="!jobResults?.jobs.length" class="empty-state small">此筛选下没有任务。</div></section>
      <nav v-if="jobResults&&jobResults.total>20" class="job-pagination" aria-label="任务分页"><button class="button secondary" :disabled="jobPage<=1" @click="jobPage--">上一页</button><span>第 {{jobPage}} / {{Math.ceil(jobResults.total/20)}} 页</span><button class="button secondary" :disabled="jobPage*20>=jobResults.total" @click="jobPage++">下一页</button></nav>
    </template>
  </div>
</template>
