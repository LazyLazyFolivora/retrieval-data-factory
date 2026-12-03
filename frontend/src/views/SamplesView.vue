<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ArrowUpRight, Search } from 'lucide-vue-next'
import { api, collectionNames, date } from '../api'
import type { SamplePage } from '../types'

const route=useRoute(), result=ref<SamplePage|null>(null), collection=ref(''), onlyIntegrative=ref(false)
const query=ref(''), search=ref(''), page=ref(1), error=ref(''), loading=ref(true)
let debounce:ReturnType<typeof setTimeout>|undefined, request=0
const totalPages=computed(()=>Math.max(1,Math.ceil((result.value?.total??0)/30)))
async function load(){
  const current=++request
  loading.value=true;error.value=''
  const params=new URLSearchParams({page:String(page.value),page_size:'30'})
  if(route.query.run_id)params.set('run_id',String(route.query.run_id))
  if(collection.value)params.set('collection',collection.value)
  if(onlyIntegrative.value)params.set('integrative','true')
  if(search.value)params.set('query',search.value)
  try{const data=await api<SamplePage>('/samples?'+params);if(current===request)result.value=data}
  catch(e){if(current===request)error.value=String(e)}
  finally{if(current===request)loading.value=false}
}
watch([collection,onlyIntegrative,search,()=>route.query.run_id],()=>{if(page.value!==1)page.value=1;else void load()})
watch(page,()=>{void load()})
watch(query,value=>{clearTimeout(debounce);debounce=setTimeout(()=>{search.value=value.trim()},300)})
onMounted(()=>{void load()})
onUnmounted(()=>{clearTimeout(debounce);request++})
</script>

<template><div class="page"><div class="page-heading"><div><p class="eyebrow">QUESTION LIBRARY</p><h1>样本资料库</h1><p class="subtitle">从真实发现中构造的问题，与支持它的每一步检索。</p></div><RouterLink to="/datasets" class="button secondary">导出数据集 <ArrowUpRight :size="15" /></RouterLink></div>
<div class="section-heading"><div class="filter-group" aria-label="样本集合"><button v-for="kind in ['', 'core','auxiliary','incidental']" :key="kind" :class="{active:collection===kind}" @click="collection=kind">{{kind?collectionNames[kind]:'全部'}}<span>{{kind?(result?.counts[kind]??0):Object.values(result?.counts??{}).reduce((a,b)=>a+b,0)}}</span></button></div><label class="search-field"><Search :size="16"/><input v-model="query" aria-label="搜索问题" placeholder="搜索问题" /></label></div>
<label class="check-row"><input v-model="onlyIntegrative" type="checkbox"/>只看需要多方面取证的综合题</label><div v-if="error" class="error-panel" role="alert">{{error}}</div><div v-else-if="loading" class="empty-state panel">正在加载样本…</div><div v-else-if="!result?.samples.length" class="empty-state panel"><h2>这里还没有问题</h2><p>研究任务完成后，符合条件的样本会出现在这里。</p><RouterLink to="/runs/new" class="text-link">开始研究 →</RouterLink></div><section v-else class="panel sample-list"><RouterLink v-for="sample in result.samples" :key="sample.id" :to="'/samples/'+sample.id" class="sample-item"><div><div class="sample-meta"><span>{{sample.integrative?'综合研究题':collectionNames[sample.collection]}}</span><span>{{sample.translated?'EN / 中文':'EN · 翻译待完成'}}</span><time>{{date(sample.created)}}</time></div><h2>{{sample.question}}</h2></div><ArrowUpRight :size="18" /></RouterLink></section>
<nav v-if="result&&result.total>30" class="job-pagination" aria-label="样本分页"><button class="button secondary" :disabled="page<=1||loading" @click="page--">上一页</button><span>第 {{page}} / {{totalPages}} 页 · 共 {{result.total}} 条</span><button class="button secondary" :disabled="page>=totalPages||loading" @click="page++">下一页</button></nav></div></template>
