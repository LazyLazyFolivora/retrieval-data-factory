<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { Download, Package } from 'lucide-vue-next'
import { api, date, downloadUrl, number, post } from '../api'
import type { Dataset, ProductionExportSummary } from '../types'

const datasets=ref<Dataset[]>([]), productions=ref<ProductionExportSummary[]>([])
const selected=ref(''), busy=ref(false), error=ref('')
async function load(){
  try{await Promise.all([
    api<Dataset[]>('/datasets').then(value=>{datasets.value=value}),
    api<ProductionExportSummary[]>('/productions/export-summaries').then(value=>{productions.value=value;if(!selected.value&&value[0])selected.value=value[0].id}),
  ])}
  catch(e){error.value=String(e)}
}
onMounted(load)
async function exportTraining(all = false){
  if(!all && !selected.value)return
  busy.value=true;error.value=''
  try{
    const result=all
      ? await post<{export_id:string}>('/datasets/export',{training_purpose:'planner_minimal'})
      : await post<{export_id:string}>('/productions/'+selected.value+'/export')
    await load()
    window.location.href=downloadUrl(result.export_id)
  }
  catch(e){error.value=String(e)}finally{busy.value=false}
}
const fileLabels:Record<string,string>={'dataset.jsonl':'训练数据 JSONL','dataset.zip':'完整 ZIP'}
</script>

<template>
  <div class="page production-page">
    <div class="page-heading"><div><p class="eyebrow">TRAINING DATA</p><h1>数据集导出</h1><p class="subtitle">下载可直接用于检索规划训练的最小集合。</p></div></div>
    <section class="panel production-create">
      <div class="create-intro"><div class="create-icon"><Package :size="21" :stroke-width="1.5"/></div><div><h2>下载训练集</h2><p>每条记录包含问题、公开上下文、参考动作与参数，以及逐步可见的检索返回。</p></div></div>
      <div class="dataset-export-form"><label class="field-label">选择批次<select v-model="selected"><option v-for="item in productions" :key="item.id" :value="item.id">{{date(item.created)}} · {{number(item.trainable)}} 条可训练轨迹</option></select></label><button class="button secondary" :disabled="busy" @click="exportTraining(true)"><Download :size="17"/>{{busy?'正在准备…':'一键导出所有批次'}}</button><button class="button primary" :disabled="busy||!selected||!productions.find(p=>p.id===selected)?.trainable" @click="exportTraining()"><Download :size="17"/>{{busy?'正在准备…':'生成并下载当前批次'}}</button></div>
      <p class="field-help">英文原始问题 · 核心与自然单步样本 · 按任务去重 · 固定训练/验证/测试划分。不会打包答案、构题笔记或原始材料。</p>
    </section>
    <div v-if="error" class="error-panel" role="alert">{{error}}</div>
    <div class="section-heading lower"><h2>已有导出</h2></div>
    <section class="panel"><div v-if="!datasets.length" class="empty-state small"><Package :size="30" :stroke-width="1"/><p>还没有导出文件。</p></div><article v-for="dataset in datasets" :key="dataset.export_id" class="export-row"><div><h3>{{number(dataset.independent_samples)}} 个独立任务 <span class="muted">· {{(dataset.size_bytes/1024).toFixed(1)}} KB</span></h3><p class="field-help">{{date(dataset.created)}} · {{Object.entries(dataset.files).map(([name,n])=>`${name} (${n})`).join(' / ')}}</p></div><div class="download-links"><a v-for="filename in Object.keys(dataset.files)" :key="filename" :href="downloadUrl(dataset.export_id,filename)" :download="filename" class="text-link">{{fileLabels[filename]??filename}}</a><a :href="downloadUrl(dataset.export_id)" download="dataset.zip" class="button secondary"><Download :size="16"/>下载 ZIP</a></div></article></section>
  </div>
</template>
