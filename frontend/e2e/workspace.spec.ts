import { expect, test } from '@playwright/test'

test('training export filters are sent only to a compatible backend',async({page})=>{
  await page.route('**/api/openapi.json',route=>route.fulfill({json:{components:{schemas:{ExportRequest:{properties:{training_purpose:{},include_task_variants:{}}}}}}}))
  await page.goto('/datasets')
  await page.getByLabel('导出用途').selectOption('planner')
  await page.getByLabel('保留同任务变体（按任务分配训练权重）').check()
  const request=page.waitForRequest(r=>r.url().endsWith('/datasets/export'))
  await page.getByRole('button',{name:'生成导出包'}).click()
  expect((await request).postDataJSON()).toMatchObject({training_purpose:'planner',include_task_variants:true})
})

test('legacy export omits unsupported training fields',async({page})=>{
  await page.goto('/datasets')
  await expect(page.getByText('当前后端未提供新版训练筛选，使用原有导出接口。')).toBeVisible()
  const request=page.waitForRequest(r=>r.url().endsWith('/datasets/export'))
  await page.getByRole('button',{name:'生成导出包'}).click()
  const payload=(await request).postDataJSON()
  expect(payload).not.toHaveProperty('training_purpose')
  expect(payload).not.toHaveProperty('include_task_variants')
})

test('sample distinguishes basic trajectory checks from training qualification',async({page})=>{
  await page.route('**/api/samples/handoff_fixture',route=>route.fulfill({json:{
    sample_id:'handoff_fixture',run_id:'fixture',question:'Which observations support this comparison?',public_context:{},
    reference_answer:'Working answer',collection:'core',task_type:'comparison',answer_quality:'needs_review',steps:[],requirements:[],
    validation:{planning_eligible:true,sufficiency:true,parameter_visibility:true,evidence_compositional:true,execution:{passed:true},necessity:[]},
    training_qualification:{planner_supervision:false,answer_supervision:false,status:'needs_revision',issues:['Question gives away a required finding']}
  }}))
  await page.goto('/samples/handoff_fixture')
  await expect(page.getByRole('heading',{name:'训练用途与信息缺口'})).toBeVisible()
  await expect(page.getByText('综合规划训练：未取得资格 · 答案监督：未取得资格')).toBeVisible()
  await expect(page.getByText('轨迹基础检查',{exact:true})).toBeVisible()
  await expect(page.getByText('Question gives away a required finding')).toBeVisible()
})

// UI fixtures only: these tests never ask a production model to generate data.
const budget={max_model_calls:28,max_tool_calls:32,max_total_tokens:350000,max_seconds:1200,max_candidates:6}
const run={id:'fixture',research_scope:'Fixture research scope',status:'budget_exhausted',phase:'research',request:{research_scope:'Fixture research scope',target_count:1,source_ids:['pubmed'],time_range:'',budget,translate:true,allow_delegation:false},stats:{},usage:{},counts:{core:0},created:'2026-11-25T00:00:00Z',updated:'2026-11-25T00:00:00Z'}
test.beforeEach(async({page})=>{
  await page.route('**/api/**',async route=>{
    const url=new URL(route.request().url()),path=url.pathname
    let data:unknown=[]
    if(path==='/api/health')data={status:'ok'}
    else if(path==='/api/runs')data=route.request().method()==='POST'?run:[run]
    else if(path==='/api/runs/fixture')data=run
    else if(path.endsWith('/events'))data={events:[],cursor:0}
    else if(path==='/api/sources')data=[{source_id:'pubmed',label:'PubMed',channel:'external',configured:true,enabled:true,capabilities:[]}]
    else if(path==='/api/datasets')data=[{export_id:'fixture_export',independent_samples:1,size_bytes:128,files:{'dataset.jsonl':1,'dataset.zh.jsonl':1},excluded:{},created:run.created}]
    else if(path==='/api/datasets/fixture_export/download'){
      const filename=url.searchParams.get('filename')??'dataset.zip'
      await route.fulfill({status:200,headers:{'Content-Type':'application/octet-stream','Content-Disposition':`attachment; filename="${filename}"`},body:'{"sample_id":"fixture"}\n'})
      return
    }
    else if(path==='/api/samples')data=url.searchParams.has('run_id')?[]:[{id:'sample_fixture',run_id:'fixture',collection:'core',question:'A question based on observed evidence',translated:true,created:run.created}]
    await route.fulfill({json:data})
  })
})

test('renders workspace and submits a scope through the API',async({page})=>{
  const errors:string[]=[];page.on('pageerror',e=>errors.push(String(e)))
  await page.goto('/')
  await expect(page.getByRole('heading',{name:'研究任务',exact:true})).toBeVisible()
  await page.getByRole('link',{name:'新建研究',exact:true}).click()
  await page.getByLabel('研究范围',{exact:true}).fill('A multi-entity research scope')
  const request=page.waitForRequest(r=>r.url().endsWith('/api/runs')&&r.method()==='POST')
  await page.getByRole('button',{name:'开始研究',exact:true}).click()
  const submitted=(await request).postDataJSON()
  expect(submitted.research_scope).toBe('A multi-entity research scope')
  expect(submitted.research_mode).toBe('integrative')
  await expect(page).toHaveURL(/\/runs\/fixture$/)
  expect(errors).toEqual([])
})

test('changing from a filtered sample list reloads all samples',async({page})=>{
  await page.goto('/samples?run_id=empty')
  await expect(page.getByRole('heading',{name:'这里还没有问题'})).toBeVisible()
  await page.getByRole('link',{name:'样本资料库',exact:true}).click()
  await expect(page.getByRole('heading',{name:'A question based on observed evidence'})).toBeVisible()
})

test('resuming an exhausted run sends the edited total budget',async({page})=>{
  await page.goto('/runs/fixture')
  await page.getByLabel('模型调用',{exact:true}).fill('40')
  const request=page.waitForRequest(r=>r.url().endsWith('/resume'))
  await page.getByRole('button',{name:'恢复研究',exact:true}).click()
  expect((await request).postDataJSON().budget.max_model_calls).toBe(40)
})

test('mobile workspace stays within the viewport',async({page})=>{
  await page.setViewportSize({width:390,height:844})
  await page.goto('/')
  await expect(page.getByText('Fixture research scope',{exact:true})).toBeVisible()
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth)).toBe(true)
})

test('exports link to the correct English and Chinese JSONL resources',async({page})=>{
  await page.goto('/datasets')
  for(const [name,filename] of [['英文 JSONL','dataset.jsonl'],['中文 JSONL','dataset.zh.jsonl']]){
    const link=page.getByRole('link',{name,exact:true})
    await expect(link).toHaveAttribute('download',filename)
    const href=await link.getAttribute('href')
    expect(href).toBe(`/api/datasets/fixture_export/download?filename=${filename}`)
    const resource=await page.evaluate(async url=>{
      const response=await fetch(url!)
      return {status:response.status,body:await response.text(),disposition:response.headers.get('content-disposition')}
    },href)
    expect(resource.status).toBe(200)
    expect(resource.disposition).toContain(filename)
    expect(JSON.parse(resource.body).sample_id).toBe('fixture')
  }
})

test('integrative progress excludes ordinary core samples',async({page})=>{
  await page.route('**/api/runs/fixture',route=>route.fulfill({json:{...run,request:{...run.request,research_mode:'integrative',target_count:2},counts:{core:3,integrative:1}}}))
  await page.goto('/runs/fixture')
  await expect(page.locator('.progress-top')).toContainText('已完成综合问题 1 / 2')
})

test('integrative export filter is sent to the backend',async({page})=>{
  await page.goto('/datasets')
  await page.getByLabel('只导出通过多方面取证检查的综合题',{exact:true}).check()
  const pending=page.waitForRequest(r=>r.url().endsWith('/api/datasets/export')&&r.method()==='POST')
  await page.getByRole('button',{name:'生成导出包',exact:false}).click()
  expect((await pending).postDataJSON().integrative_only).toBe(true)
})

test('continuous production selects visible sources and sends autonomous parallel configuration',async({page})=>{
  let created=false, status='running'
  const production={id:'production_fixture',config:{domain:'Biomedical research',concurrency:2,daily_token_budget:5000000},counts:{integrative:0,active_scopes:0,productive_scopes:0,finished_scopes:0,pending_scopes:0},usage:{today_tokens:0,reserved_tokens:0,total_tokens:0,model_calls:0,tool_calls:0},jobs:[],created:run.created,worker_slots:3,model_concurrency:2}
  await page.route('**/api/sources',route=>route.fulfill({json:[{source_id:'pubmed',label:'PubMed',enabled:true,configured:true}]}))
  await page.route('**/api/productions**',async route=>{
    if(route.request().method()==='POST'){
      if(route.request().url().endsWith('/pause'))status='paused'
      else if(route.request().url().endsWith('/resume'))status='running'
      else created=true
      await route.fulfill({json:{...production,status}})
    }else await route.fulfill({json:created?[{...production,status}]:[]})
  })
  await page.goto('/productions')
  await expect(page.getByLabel('PubMed',{exact:true})).toBeChecked()
  await expect(page.locator('.source-check')).toBeVisible()
  const pending=page.waitForRequest(r=>r.url().endsWith('/api/productions')&&r.method()==='POST')
  await page.getByRole('button',{name:'启动持续生产',exact:false}).click()
  const body=(await pending).postDataJSON()
  expect(body.concurrency).toBe(2)
  expect(body.max_scopes).toBe(0)
  expect(body.source_ids).toEqual(['pubmed'])
  expect(body.domain).toContain('Biomedical')
  await expect(page.getByLabel('生产计划',{exact:true})).toHaveValue('production_fixture')
  await page.getByRole('button',{name:'暂停生产',exact:true}).click()
  await expect(page.getByRole('button',{name:'恢复生产',exact:true})).toBeVisible()
  await page.getByRole('button',{name:'恢复生产',exact:true}).click()
  await expect(page.getByRole('button',{name:'暂停生产',exact:true})).toBeVisible()
})


test('identity strategy is optional and sent only to a capable backend', async ({page}) => {
  await page.route('**/api/openapi.json', route => route.fulfill({json:{components:{schemas:{RunRequest:{properties:{orchestration_mode:{}}}}}}}))
  await page.goto('/runs/new')
  await page.getByLabel('研究范围',{exact:true}).fill('Identity and research evidence scope')
  await page.getByLabel('编排策略').selectOption('identity_evidence')
  const request=page.waitForRequest(r=>r.url().endsWith('/api/runs')&&r.method()==='POST')
  await page.getByRole('button',{name:'开始研究',exact:true}).click()
  expect((await request).postDataJSON().orchestration_mode).toBe('identity_evidence')
})


test('new strategy catalog submits a semantic mode', async ({page}) => {
  await page.route('**/api/openapi.json', route=>route.fulfill({json:{components:{schemas:{RunRequest:{properties:{orchestration_mode:{}}}}}}}))
  await page.route('**/api/strategies', route=>route.fulfill({json:[{strategy_id:'comparative_investigation',label:'多实体比较与条件筛选',available:true,graph_operations:[]}]}))
  await page.goto('/runs/new')
  await page.getByLabel('研究范围',{exact:true}).fill('Compare related biological entities')
  await page.getByLabel('编排策略').selectOption('comparative_investigation')
  const pending=page.waitForRequest(r=>r.url().endsWith('/api/runs')&&r.method()==='POST')
  await page.getByRole('button',{name:'开始研究',exact:true}).click()
  expect((await pending).postDataJSON().orchestration_mode).toBe('comparative_investigation')
})

test('selected graph strategy can be unchecked after graph source is removed', async ({page}) => {
  await page.route('**/api/strategies',route=>route.fulfill({json:[{strategy_id:'bridge_investigation',label:'多跳连接',available:true,graph_operations:['graph.paths']}]}))
  await page.route('**/api/sources',route=>route.fulfill({json:[{source_id:'primekg',label:'PrimeKG',configured:true,enabled:true,capabilities:[{capability_id:'graph.paths'}]},{source_id:'pubmed',label:'PubMed',configured:true,enabled:true,capabilities:[]}]}))
  await page.goto('/productions')
  const strategy=page.getByLabel('多跳连接',{exact:true})
  await strategy.check()
  await expect(strategy).toBeChecked()
  await page.getByLabel('PrimeKG',{exact:true}).uncheck()
  await page.getByRole('button',{name:'启动持续生产',exact:false}).click()
  await expect(page.getByRole('alert')).toContainText('所选策略需要')
  await strategy.uncheck()
  await expect(strategy).not.toBeChecked()
})
