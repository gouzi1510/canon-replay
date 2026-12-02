<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { apiGet, apiPost, apiPut, getToken } from '../api'

const CATEGORIES = ['角色', '地区', '世界观', '事件', '剧情']

const entries = ref<any[]>([])
const enabled = ref(false)
const bookName = ref('')
const version = ref('')
const msg = ref('')
const err = ref('')
const busy = ref(false)
const tab = ref<'entries' | 'library' | 'polish' | 'plot' | 'prompt'>('entries')

const filterCat = ref('')
const keyword = ref('')
const selected = ref<any>(null)
const library = ref<any>({ items: [], dir: '', current: '' })
const plotState = ref<any>({})
const plotGraph = ref<any>({})
const promptPrev = ref<any>({})
const extractPrompts = ref<any>({})

const polishSources = ref<any[]>([])
const polishPicked = ref<number[]>([])
const polishCategory = ref('')
const polishResult = ref<any>(null)

const filtered = computed(() => {
  const kw = keyword.value.trim().toLowerCase()
  return entries.value.filter((e) => {
    if (filterCat.value && e.category !== filterCat.value) return false
    if (!kw) return true
    return (
      String(e.title || '').toLowerCase().includes(kw) ||
      String(e.brief || '').toLowerCase().includes(kw) ||
      String(e.content || '').toLowerCase().includes(kw)
    )
  })
})

function notify(m: string) {
  msg.value = m
  window.setTimeout(() => (msg.value = ''), 5000)
}

async function loadEntries() {
  try {
    const r = await apiGet('/api/worldbook/entries')
    entries.value = r.entries || []
    enabled.value = !!r.enabled
    bookName.value = r.name || ''
    version.value = r.version || ''
  } catch (e: any) {
    err.value = e?.message || '读取世界书失败'
  }
}

async function loadLibrary() {
  try {
    library.value = await apiGet('/api/worldbook/library')
  } catch (e: any) {
    err.value = e?.message || '读取书库失败'
  }
}

async function loadPlot() {
  try {
    plotState.value = await apiGet('/api/worldbook/plot')
    plotGraph.value = await apiGet('/api/worldbook/plot/graph')
  } catch (e: any) {
    err.value = e?.message || '读取剧情进度失败'
  }
}

async function loadPromptPreview() {
  try {
    promptPrev.value = await apiGet('/api/worldbook/prompt-preview')
  } catch (e: any) {
    err.value = e?.message || '读取提示词失败'
  }
}

async function loadExtractPrompts() {
  try {
    extractPrompts.value = await apiGet('/api/worldbook/extract-prompts')
  } catch {
    extractPrompts.value = {}
  }
}

async function toggleEnabled() {
  try {
    const r = await apiPost('/api/worldbook/enabled', { enabled: !enabled.value })
    enabled.value = !!r.enabled
    notify(enabled.value ? '世界书已启用' : '世界书已关闭（纯聊天模式）')
  } catch (e: any) {
    err.value = e?.message || '切换失败'
  }
}

async function renameBook() {
  const name = window.prompt('世界书名称', bookName.value)
  if (name === null) return
  try {
    const r = await apiPut('/api/worldbook/name', { name })
    bookName.value = r.name || ''
    notify('已改名')
  } catch (e: any) {
    err.value = e?.message || '改名失败'
  }
}

async function saveEntries() {
  busy.value = true
  try {
    const r = await apiPut('/api/worldbook/entries', { entries: entries.value })
    entries.value = r.entries || entries.value
    notify('世界书已保存')
  } catch (e: any) {
    err.value = e?.message || '保存失败'
  } finally {
    busy.value = false
  }
}

function newEntry() {
  const e: any = {
    uid: Date.now() % 100000,
    category: filterCat.value || CATEGORIES[0],
    title: '新条目',
    appearance: '',
    personality: '',
    brief: '',
    content: '',
    keys: [],
    constant: false,
    enabled: true,
    order: 100,
    parent: '',
    unlocks: [],
    unlock: '',
    until: '',
    linked: [],
    owner: ''
  }
  entries.value.push(e)
  selected.value = e
}

async function removeEntry(e: any) {
  if (!window.confirm(`删除条目「${e.title}」？`)) return
  entries.value = entries.value.filter((x) => x !== e)
  if (selected.value === e) selected.value = null
  await saveEntries()
}

async function clearAll() {
  if (!window.confirm('清空全部条目并关闭世界书？此操作不可撤销。')) return
  try {
    await apiPost('/api/worldbook/clear')
    entries.value = []
    enabled.value = false
    bookName.value = ''
    selected.value = null
    notify('已清空')
  } catch (e: any) {
    err.value = e?.message || '清空失败'
  }
}

async function exportCard() {
  const token = getToken()
  const url = `/api/worldbook/export?download=1${token ? `&token=${encodeURIComponent(token)}` : ''}`
  window.open(url, '_blank')
}

async function importCard(e: Event) {
  const f = (e.target as HTMLInputElement).files?.[0]
  if (!f) return
  const fd = new FormData()
  fd.append('file', f)
  const token = getToken()
  const resp = await fetch('/api/worldbook/import', {
    method: 'POST',
    headers: token ? { Authorization: `Bearer ${token}` } : {},
    body: fd
  })
  const text = await resp.text()
  let data: any = null
  try {
    data = JSON.parse(text)
  } catch {
    /* 非 JSON */
  }
  if (!resp.ok) {
    err.value = data?.detail || `导入失败（HTTP ${resp.status}）`
    return
  }
  notify(data?.message || '导入完成')
  await loadEntries()
}

async function loadFromLibrary(item: any) {
  busy.value = true
  try {
    const r = await apiPost('/api/worldbook/library/load', { file: item.file })
    notify(r.message || '已载入')
    await loadEntries()
  } catch (e: any) {
    err.value = e?.message || '载入失败'
  } finally {
    busy.value = false
  }
}

async function loadPolishSources() {
  try {
    const r = await apiGet('/api/worldbook/polish-sources')
    polishSources.value = r.rounds || []
  } catch (e: any) {
    err.value = e?.message || '读取对话来源失败'
  }
}

async function runPolish() {
  if (!polishPicked.value.length) {
    err.value = '请至少选一轮对话'
    return
  }
  busy.value = true
  err.value = ''
  try {
    const r = await apiPost('/api/worldbook/polish', {
      round_indexes: polishPicked.value,
      category: polishCategory.value
    })
    polishResult.value = r.sets || {}
    notify('润色完成，确认后再写入条目')
  } catch (e: any) {
    err.value = e?.message || '润色失败'
  } finally {
    busy.value = false
  }
}

function polishEntries(): any[] {
  const out: any[] = []
  const sets = polishResult.value || {}
  for (const [cat, list] of Object.entries(sets) as [string, any[]][]) {
    for (const it of list || []) {
      out.push({
        uid: Date.now() % 1000000 + out.length,
        category: cat,
        title: it.title || '未命名',
        appearance: it.appearance || '',
        personality: it.personality || '',
        brief: it.brief || '',
        content: it.content || '',
        keys: it.keys || [],
        constant: false,
        enabled: true,
        order: 100,
        unlocks: [],
        unlock: '',
        until: '',
        linked: [],
        owner: ''
      })
    }
  }
  return out
}

async function applyPolish() {
  const list = polishEntries()
  if (!list.length) {
    err.value = '没有可写入的结果'
    return
  }
  entries.value = entries.value.concat(list)
  polishResult.value = null
  await saveEntries()
}

async function saveExtractPrompt(cat: string, prompt: string) {
  try {
    const r = await apiPut('/api/worldbook/extract-prompts', { category: cat, prompt })
    extractPrompts.value = { ...extractPrompts.value, prompts: r.prompts }
    notify(`「${cat}」提示词已保存`)
  } catch (e: any) {
    err.value = e?.message || '保存失败'
  }
}

async function savePlot(patch: any) {
  try {
    plotState.value = await apiPut('/api/worldbook/plot', patch)
    notify('剧情进度已更新')
    await loadPlot()
  } catch (e: any) {
    err.value = e?.message || '更新失败'
  }
}

async function advanceChapter() {
  try {
    plotState.value = await apiPost('/api/worldbook/plot/advance')
    notify('已推进到下一章')
    await loadPlot()
  } catch (e: any) {
    err.value = e?.message || '推进失败'
  }
}

async function locateNodes(n: number) {
  try {
    plotState.value = await apiPut('/api/worldbook/plot/nodes', { nodes_done: n })
    notify(`已定位到第 ${n} 个节点`)
    await loadPlot()
  } catch (e: any) {
    err.value = e?.message || '定位失败'
  }
}

onMounted(async () => {
  await loadEntries()
  await loadLibrary()
  await loadPlot()
  await loadPromptPreview()
  await loadExtractPrompts()
})
</script>

<template>
  <div class="page">
    <div class="page-header">
      <div>
        <span class="eyebrow">WORLD BOOK</span>
        <h1>世界书</h1>
        <p>原作条目库：角色 / 地区 / 世界观 / 事件 / 剧情。</p>
      </div>
      <div class="head-actions">
        <span class="status" :class="{ off: !enabled }">
          <i></i>{{ enabled ? '已启用' : '已关闭' }}
        </span>
        <span class="tag gray">{{ entries.length }} 条</span>
        <span class="tag gold" v-if="bookName">{{ bookName }}</span>
        <button class="secondary sm" @click="toggleEnabled">{{ enabled ? '关闭世界书' : '启用世界书' }}</button>
        <button class="secondary sm" @click="renameBook">改名</button>
        <label class="btn-file" style="padding: 6px 10px; font-size: 12px">
          导入卡
          <input type="file" accept="application/json" style="display: none" @change="importCard" />
        </label>
        <button class="secondary sm" @click="exportCard">导出卡</button>
        <button class="sm" :disabled="busy" @click="saveEntries">保存</button>
      </div>
    </div>

    <div class="seg cols-5" style="margin-bottom: 14px">
      <button :class="{ on: tab === 'entries' }" @click="tab = 'entries'">条目</button>
      <button :class="{ on: tab === 'library' }" @click="tab = 'library'">书库</button>
      <button :class="{ on: tab === 'polish' }" @click="tab = 'polish'; loadPolishSources()">AI 润色</button>
      <button :class="{ on: tab === 'plot' }" @click="tab = 'plot'">剧情进度</button>
      <button :class="{ on: tab === 'prompt' }" @click="tab = 'prompt'">提示词</button>
    </div>

    <div v-if="msg" class="card" style="padding: 10px 16px"><span class="ok-line">{{ msg }}</span></div>
    <div v-if="err" class="card" style="padding: 10px 16px"><span class="error">{{ err }}</span></div>

    <!-- ── 条目 ───────────────────────────────── -->
    <div v-show="tab === 'entries'" class="wb-grid">
      <div class="card">
        <div class="row" style="margin-bottom: 10px">
          <input v-model="keyword" placeholder="搜索名称 / 简介 / 正文" class="grow" />
          <button class="sm" @click="newEntry">新增</button>
        </div>
        <select v-model="filterCat" style="margin-bottom: 10px">
          <option value="">全部分类</option>
          <option v-for="c in CATEGORIES" :key="c" :value="c">{{ c }}</option>
        </select>
        <div class="entry-list-scroll">
          <div
            v-for="e in filtered"
            :key="e.uid"
            class="entry-item"
            :class="{ on: selected === e }"
            @click="selected = e"
          >
            <span class="tag">{{ e.category }}</span>
            <span class="entry-title">{{ e.title }}</span>
            <span class="hint" v-if="!e.enabled">停用</span>
          </div>
          <div v-if="!filtered.length" class="empty">没有条目</div>
        </div>
      </div>

      <div class="card" v-if="selected">
        <div class="row" style="margin-bottom: 10px">
          <select v-model="selected.category" style="width: 120px">
            <option v-for="c in CATEGORIES" :key="c" :value="c">{{ c }}</option>
          </select>
          <input v-model="selected.title" class="grow" placeholder="名称" />
          <button class="sm danger-btn" @click="removeEntry(selected)">删除</button>
        </div>
        <div class="field">
          <label>一句话简介</label>
          <input v-model="selected.brief" />
        </div>
        <div class="grid2">
          <div class="field" v-if="selected.category === '角色'">
            <label>外貌</label>
            <textarea v-model="selected.appearance" rows="3"></textarea>
          </div>
          <div class="field" v-if="selected.category === '角色'">
            <label>性格</label>
            <textarea v-model="selected.personality" rows="3"></textarea>
          </div>
        </div>
        <div class="field">
          <label>具体细节</label>
          <textarea v-model="selected.content" rows="6"></textarea>
        </div>
        <div class="grid2">
          <div class="field">
            <label>关键词（逗号分隔）</label>
            <input
              :value="(selected.keys || []).join(', ')"
              @input="selected.keys = String(($event.target as HTMLInputElement).value).split(/[,，]/).map(s => s.trim()).filter(Boolean)"
            />
          </div>
          <div class="field">
            <label>隶属章节（逗号分隔）</label>
            <input
              :value="(selected.unlocks || []).join(', ')"
              @input="selected.unlocks = String(($event.target as HTMLInputElement).value).split(/[,，]/).map(s => s.trim()).filter(Boolean); selected.unlock = selected.unlocks[0] || ''"
            />
          </div>
        </div>
        <div class="row wrap" style="gap: 20px">
          <div class="switch-row" style="gap: 8px">
            <span class="param-name">常驻注入</span>
            <label class="switch">
              <input type="checkbox" v-model="selected.constant" />
              <span class="switch-track"></span>
            </label>
          </div>
          <div class="switch-row" style="gap: 8px">
            <span class="param-name">启用</span>
            <label class="switch">
              <input type="checkbox" v-model="selected.enabled" />
              <span class="switch-track"></span>
            </label>
          </div>
          <div class="field" style="max-width: 110px; margin: 0">
            <label>排序</label>
            <input type="number" v-model.number="selected.order" />
          </div>
        </div>
      </div>
      <div class="card muted v-empty" v-else>从左侧选一条条目进行编辑，或点「新增」。</div>
    </div>

    <!-- ── 书库 ─────────────────────────────── -->
    <div v-show="tab === 'library'">
      <section class="card">
        <h2>书库</h2>
        <div class="hint" style="margin-bottom: 10px">{{ library.dir }}</div>
        <ul class="list">
          <li v-for="it in library.items" :key="it.file">
            <span class="tag gray">{{ it.kind === 'dir' ? '多卷' : '单卷' }}</span>
            <div class="item-main">
              <div class="item-title">{{ it.title }} <span class="tag" v-if="it.current">当前</span></div>
              <div class="item-meta">{{ it.entries }} 条 · {{ (it.size / 1024).toFixed(0) }} KB</div>
            </div>
            <div class="item-actions">
              <button class="sm" :disabled="busy" @click="loadFromLibrary(it)">载入</button>
            </div>
          </li>
          <li v-if="!library.items?.length"><div class="item-main"><div class="item-meta">书库为空</div></div></li>
        </ul>
      </section>
    </div>

    <!-- ── AI 润色 ───────────────────────────── -->
    <div v-show="tab === 'polish'">
      <section class="card">
        <h2>选择要整理的对话</h2>
        <div class="hint" style="margin-bottom: 12px">
          勾选轮次后交给提取机器人整理；结果先预览，确认后才写入条目库。
        </div>
        <div class="row" style="margin-bottom: 12px">
          <select v-model="polishCategory" style="width: 160px">
            <option value="">全部类目</option>
            <option v-for="c in CATEGORIES" :key="c" :value="c">{{ c }}</option>
          </select>
          <button :disabled="busy" @click="runPolish">{{ busy ? '整理中…' : '开始润色' }}</button>
        </div>
        <ul class="list">
          <li v-for="r in polishSources" :key="r.index" style="align-items: flex-start">
            <input
              type="checkbox"
              :value="r.index"
              v-model="polishPicked"
              style="width: auto; flex: 0 0 auto; margin-top: 4px"
            />
            <div class="item-main">
              <div class="item-meta">第 {{ r.index + 1 }} 轮 · {{ r.chars }} 字</div>
              <div class="item-title">{{ r.q }}</div>
              <div class="item-preview">{{ r.a }}</div>
            </div>
          </li>
          <li v-if="!polishSources.length"><div class="item-main"><div class="item-meta">聊天页还没有可整理的对话</div></div></li>
        </ul>
      </section>

      <section class="card" v-if="polishResult">
        <h2>润色结果</h2>
        <div v-for="(list, cat) in polishResult" :key="cat" style="margin-bottom: 14px">
          <h3>{{ cat }}（{{ (list as any[]).length }}）</h3>
          <ul class="list">
            <li v-for="(it, i) in list as any[]" :key="i">
              <div class="item-main">
                <div class="item-title">{{ it.title }}</div>
                <div class="item-meta">{{ it.brief || it.content }}</div>
              </div>
            </li>
          </ul>
        </div>
        <div class="row">
          <button @click="applyPolish">写入条目库</button>
          <button class="ghost" @click="polishResult = null">丢弃</button>
        </div>
      </section>
    </div>

    <!-- ── 剧情进度 ─────────────────────────── -->
    <div v-show="tab === 'plot'">
      <section class="card">
        <h2>当前进度</h2>
        <div class="grid3">
          <div class="field">
            <label>当前章节</label>
            <input :value="plotState.current || ''" @change="savePlot({ current: ($event.target as HTMLInputElement).value })" />
          </div>
          <div class="field">
            <label>事件忠诚度 0~10</label>
            <input type="number" min="0" max="10" :value="plotState.loyalty ?? 0" @change="savePlot({ loyalty: Number(($event.target as HTMLInputElement).value) })" />
          </div>
          <div class="field">
            <label>叙事节奏</label>
            <select :value="plotState.pace || 'normal'" @change="savePlot({ pace: ($event.target as HTMLInputElement).value })">
              <option value="normal">正常</option>
              <option value="slow">缓慢</option>
              <option value="mid">适中</option>
              <option value="fast">紧凑</option>
            </select>
          </div>
        </div>
        <div class="row wrap">
          <button class="secondary" @click="advanceChapter">推进到下一章</button>
          <span class="muted">已完成：{{ (plotState.done || []).join('、') || '（无）' }}</span>
        </div>
      </section>

      <section class="card">
        <h2>剧情图谱</h2>
        <div class="hint" style="margin-bottom: 10px">
          主线章节与当前章的事件节点。点节点即声明「演到第 X 个」。
        </div>
        <pre class="code">{{ JSON.stringify(plotGraph, null, 2) }}</pre>
      </section>
    </div>

    <!-- ── 提示词 ───────────────────────────── -->
    <div v-show="tab === 'prompt'">
      <section class="card">
        <h2>当前上下文</h2>
        <div class="hint" style="margin-bottom: 8px">系统提示词（人设）</div>
        <pre class="code">{{ promptPrev.system_prompt || '（空）' }}</pre>
        <div class="hint" style="margin: 12px 0 8px">世界书注入块</div>
        <pre class="code">{{ promptPrev.worldbook_block || '（空）' }}</pre>
      </section>

      <section class="card" v-if="extractPrompts.prompts">
        <h2>提取机器人提示词</h2>
        <div class="hint" style="margin-bottom: 8px">修改后失焦即保存。</div>
        <div v-for="(p, cat) in extractPrompts.prompts" :key="cat" class="field">
          <label>{{ cat }}</label>
          <textarea
            :value="p"
            rows="4"
            @change="saveExtractPrompt(String(cat), ($event.target as HTMLTextAreaElement).value)"
          ></textarea>
        </div>
      </section>
    </div>

    <div class="wb-toolbar">
      <button class="danger-btn" @click="clearAll">清空全部条目</button>
    </div>
  </div>
</template>

<style scoped>
.v-empty { line-height: 1.7; }
</style>
