import { createApp } from 'vue'
import { createPinia } from 'pinia'
import { createRouter, createWebHistory } from 'vue-router'
import App from './App.vue'
import RunsView from './views/RunsView.vue'
import NewRunView from './views/NewRunView.vue'
import RunView from './views/RunView.vue'
import SamplesView from './views/SamplesView.vue'
import SampleView from './views/SampleView.vue'
import DatasetsView from './views/DatasetsView.vue'
import SourcesView from './views/SourcesView.vue'
import ProductionsView from './views/ProductionsView.vue'
import './style.css'

const router = createRouter({ history: createWebHistory(), routes: [
  { path: '/productions', component: ProductionsView, meta: { section: '持续生产' } },
  { path: '/', component: RunsView, meta: { section: '研究任务' } },
  { path: '/runs/new', component: NewRunView, meta: { section: '新建研究' } },
  { path: '/runs/:id', component: RunView, meta: { section: '研究详情' } },
  { path: '/samples', component: SamplesView, meta: { section: '样本资料库' } },
  { path: '/samples/:id', component: SampleView, meta: { section: '样本审阅' } },
  { path: '/datasets', component: DatasetsView, meta: { section: '数据集导出' } },
  { path: '/sources', component: SourcesView, meta: { section: '来源与设置' } },
] })

createApp(App).use(createPinia()).use(router).mount('#app')
