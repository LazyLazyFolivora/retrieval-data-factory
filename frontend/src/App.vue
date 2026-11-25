<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import { ArrowUpRight, BookOpen, Database, Layers3, Search, Workflow, Repeat2 } from 'lucide-vue-next'
import { api } from './api'
import { useNotifications } from './store'
const route = useRoute()
const notice = useNotifications()
const connected = ref(false)
onMounted(async () => { try { await api('/health'); connected.value = true } catch { connected.value = false } })
const nav = [ { path: '/productions', label: '持续生产', icon: Repeat2 }, { path: '/', label: '研究任务', icon: Workflow }, { path: '/samples', label: '样本资料库', icon: BookOpen }, { path: '/datasets', label: '数据集导出', icon: Layers3 }, { path: '/sources', label: '来源与设置', icon: Database } ]
</script>

<template>
  <div class="app-shell">
    <a class="skip-link" href="#main">跳到主要内容</a>
    <aside class="sidebar">
      <RouterLink to="/" class="brand" aria-label="Research Factory 首页"><span class="brand-symbol"><Search :size="20" :stroke-width="1.5" /></span><span>Research Factory<small>检索规划数据工厂</small></span></RouterLink>
      <div class="sidebar-label">工作空间</div>
      <nav aria-label="主要导航"><RouterLink v-for="item in nav" :key="item.path" :to="item.path" :class="{ selected: item.path === '/' ? route.path === '/' || route.path.startsWith('/runs') : route.path.startsWith(item.path) }"><component :is="item.icon" :size="18" :stroke-width="1.5" /><span>{{ item.label }}</span></RouterLink></nav>
      <div class="sidebar-bottom"><span class="connection"><i :class="{ online: connected }" />{{ connected ? '工作空间已连接' : '正在等待后端' }}</span><a href="/api/docs" target="_blank" rel="noreferrer">接口文档 <ArrowUpRight :size="14" /></a><p>真实检索 · 可追溯轨迹</p></div>
    </aside>
    <div class="main-shell"><header class="topbar"><span>工作空间 <span class="slash">/</span> {{ route.meta.section }}</span><span class="topbar-caption">Research, with a trace.</span></header><main id="main" tabindex="-1"><RouterView :key="route.fullPath" /></main><footer class="app-footer">Research Factory <span>问题、证据与每一步选择。</span></footer></div>
    <Transition name="toast"><div v-if="notice.message" :class="['toast', { danger: notice.error }]" :role="notice.error ? 'alert' : 'status'">{{ notice.message }}<button aria-label="关闭通知" @click="notice.message = ''">×</button></div></Transition>
  </div>
</template>
