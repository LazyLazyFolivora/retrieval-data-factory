<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import { ArrowUpRight, Search } from 'lucide-vue-next'
import { api, collectionNames, date } from '../api'
import type { SampleSummary } from '../types'
const route=useRoute(), samples=ref<SampleSummary[]>([]), collection=ref(''), onlyIntegrative=ref(false), query=ref(''), error=ref(''), loading=ref(true)
onMounted(async()=>{try{samples.value=await api<SampleSummary[]>('/samples'+(route.query.run_id?'?run_id='+encodeURIComponent(String(route.query.run_id)):''))}catch(e){error.value=String(e)}finally{loading.value=false}})
const filtered=computed(()=>samples.value.filter(s=>(!onlyIntegrative.value||s.integrative)&&(!collection.value||s.collection===collection.value)&&s.question.toLowerCase().includes(query.value.toLowerCase())))
</script>
<template><div class="page"><div class="page-heading"><div><p class="eyebrow">QUESTION LIBRARY</p><h1>样本资料库</h1><p class="subtitle">从真实发现中构造的问题，与支持它的每一步检索。</p></div><RouterLink to="/datasets" class="button secondary">导出数据集 <ArrowUpRight :size="15" /></RouterLink></div>
<div class="section-heading"><div class="filter-group" aria-label="样本集合"><button v-for="kind in ['', 'core','auxiliary','incidental']" :key="kind" :class="{active:collection===kind}" @click="collection=kind">{{kind?collectionNames[kind]:'全部'}}<span>{{samples.filter(s=>!kind||s.collection===kind).length}}</span></button></div><label class="search-field"><Search :size="16"/><input v-model="query" aria-label="搜索问题" placeholder="搜索问题" /></label></div>
<label class="check-row"><input v-model="onlyIntegrative" type="checkbox"/>只看需要多方面取证的综合题</label><div v-if="error" class="error-panel" role="alert">{{error}}</div><div v-else-if="loading" class="empty-state panel">正在加载样本…</div><div v-else-if="!filtered.length" class="empty-state panel"><h2>这里还没有问题</h2><p>研究任务完成后，符合条件的样本会出现在这里。</p><RouterLink to="/runs/new" class="text-link">开始研究 →</RouterLink></div><section v-else class="panel sample-list"><RouterLink v-for="sample in filtered" :key="sample.id" :to="'/samples/'+sample.id" class="sample-item"><div><div class="sample-meta"><span>{{sample.integrative?'综合研究题':collectionNames[sample.collection]}}</span><span>{{sample.translated?'EN / 中文':'EN · 翻译待完成'}}</span><time>{{date(sample.created)}}</time></div><h2>{{sample.question}}</h2></div><ArrowUpRight :size="18" /></RouterLink></section></div></template>
