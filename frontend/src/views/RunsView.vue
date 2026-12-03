<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { ArrowRight, Plus, RotateCcw, Search, Workflow } from 'lucide-vue-next'
import { api, collectionNames, date, number, post } from '../api'
import type { Run, SamplePage, SampleSummary } from '../types'
import StatusBadge from '../components/StatusBadge.vue'
const runs = ref<Run[]>([]), samples = ref<SampleSummary[]>([]), sampleCounts = ref<Record<string,{core:number;integrative_core:number}>>({}), loading = ref(true), error = ref(''), query = ref('')
const recovering = ref(false), recoveryMessage = ref('')
let timer: ReturnType<typeof setInterval>
async function load() { try { const [listed, page, counts] = await Promise.all([api<Run[]>('/runs'), api<SamplePage>('/samples?page_size=3'), api<Record<string,{core:number;integrative_core:number}>>('/samples/counts')]); runs.value=listed; samples.value=page.samples; sampleCounts.value=counts; error.value = '' } catch (e) { error.value = String(e) } finally { loading.value = false } }
onMounted(() => { void load(); timer = setInterval(() => { if (!document.hidden) void load() }, 4000) })
onUnmounted(() => clearInterval(timer))
const filtered = computed(() => runs.value.filter(r => r.research_scope.toLowerCase().includes(query.value.toLowerCase())))
const active = computed(() => runs.value.filter(r => ['running','pausing','queued'].includes(r.status)).length)
const core = computed(() => Object.values(sampleCounts.value).reduce((n, counts) => n + counts.core, 0))
const tokens = computed(() => runs.value.reduce((n, r) => n + (r.stats.total_tokens ?? 0), 0))
const count = (run: Run) => run.request.research_mode==='integrative' ? (sampleCounts.value[run.id]?.integrative_core??0) : (sampleCounts.value[run.id]?.core??0)
async function recoverInterrupted() {
  recovering.value = true; recoveryMessage.value = ''; error.value = ''
  try {
    const result = await post<{resumed:number}>('/runs/resume-interrupted', {})
    recoveryMessage.value = result.resumed ? `已恢复 ${result.resumed} 个中断任务。` : '当前没有可恢复的中断任务。'
    await load()
  } catch (e) { error.value = String(e) } finally { recovering.value = false }
}
</script>
<template>
  <div class="page">
    <div class="page-heading"><div><p class="eyebrow">RESEARCH WORKSPACE</p><h1>研究任务</h1><p class="subtitle">给定研究范围，让真实检索成为问题与轨迹的起点。</p></div><RouterLink to="/runs/new" class="button primary"><Plus :size="17" />新建研究</RouterLink></div>
    <div class="metrics-panel"><div><span>多步核心样本</span><div>{{ number(core) }}<small>独立问题</small></div></div><div><span>正在推进的研究</span><div>{{ number(active) }}<small>个任务</small></div></div><div><span>累计模型用量</span><div>{{ number(tokens) }}<small>tokens</small></div></div></div>
    <div class="section-heading"><h2>全部研究 <span class="count">{{ runs.length }}</span></h2><div class="progress-actions"><button class="button secondary" :disabled="recovering" @click="recoverInterrupted"><RotateCcw :size="16" />{{ recovering ? '正在恢复…' : '恢复中断任务' }}</button><label class="search-field"><Search :size="16" /><input v-model="query" placeholder="搜索研究范围" aria-label="搜索研究范围" /></label></div></div>
    <p v-if="recoveryMessage" role="status" class="field-help">{{ recoveryMessage }}</p>
    <div v-if="error" class="error-panel" role="alert">无法加载工作空间：{{ error }} <button @click="load">重试</button></div>
    <div v-if="loading" class="empty-state panel">正在加载研究任务…</div>
    <div v-else-if="!runs.length" class="empty-state panel"><Workflow :size="36" :stroke-width="1" /><h2>从一个研究方向开始</h2><p>不需要准备具体题目。Agent 会自主探索资料，<br />构造需要组合证据的研究问题。</p><RouterLink to="/runs/new" class="button primary">创建第一项研究 <ArrowRight :size="16" /></RouterLink></div>
    <div v-else class="panel table-wrap"><table><thead><tr><th>研究范围</th><th>状态</th><th>目标产出</th><th>最近更新</th><th><span class="sr-only">打开</span></th></tr></thead><tbody><tr v-for="run in filtered" :key="run.id"><td class="wide-cell"><RouterLink :to="'/runs/'+run.id" class="row-link">{{ run.research_scope }}</RouterLink><small>{{ run.request.time_range || '按研究范围探索' }}</small></td><td><StatusBadge :status="run.status" /></td><td class="numeric">{{ count(run) }} <span class="muted">/ {{ run.request.target_count }}</span></td><td class="muted nowrap">{{ date(run.updated) }}</td><td><RouterLink :to="'/runs/'+run.id" class="icon-button" aria-label="打开研究详情"><ArrowRight :size="17" /></RouterLink></td></tr></tbody></table><div v-if="!filtered.length" class="empty-state small">没有匹配的研究。</div></div>
    <div v-if="samples.length" class="section-heading lower"><h2>最近入库</h2><RouterLink to="/samples" class="text-link">查看全部 <ArrowRight :size="14" /></RouterLink></div>
    <div v-if="samples.length" class="panel sample-preview"><RouterLink v-for="sample in samples.slice(0,3)" :key="sample.id" :to="'/samples/'+sample.id"><div><span class="eyebrow">{{ collectionNames[sample.collection] }}</span><p>{{ sample.question }}</p></div><ArrowRight :size="17" /></RouterLink></div>
  </div>
</template>
