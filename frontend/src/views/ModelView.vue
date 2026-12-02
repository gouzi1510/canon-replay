<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { apiGet, apiPost, apiPut } from '../api'

const PROVIDERS = [
  { key: 'ollama', label: '本地 Ollama', fixed: 'http://127.0.0.1:11434' },
  { key: 'llamacpp', label: '本地 llama.cpp', fixed: 'http://127.0.0.1:11444' },
  { key: 'openai', label: '云端 OpenAI 兼容', fixed: '' }
]

const cfg = ref<any>({
  provider: 'ollama',
  model: '',
  base_url: '',
  has_api_key: false,
  temperature: 0.8,
  repeat_penalty: 1.1,
  num_ctx: 32768,
  memory_rounds: 20,
  reasoning: false,
  think_level: 'off',
  think_levels: [],
  vision: false
})
const schema = ref<any>({ fields: [], think_levels: [], think_labels: {} })
const modelList = ref<string[]>([])
const modelNames = ref<Record<string, string>>({})
const modelLevels = ref<Record<string, string[]>>({})
const apiKey = ref('')
const history = ref<any[]>([])
const botModel = ref<any>({})
const botKey = ref('')   // API Key 不回显，单独一个输入框，留空表示不修改

const msg = ref('')
const err = ref('')
const busy = ref(false)
const listMsg = ref('')

// ===== 手风琴：默认只展开「接入与模型」「生成参数」，其余收起 =====
const open = ref<Record<string, boolean>>({ conn: true, params: true, bot: false, hist: false })
const anim = ref<Record<string, boolean>>({})
const pressed = ref<Record<string, boolean>>({})
function toggleSec(key: string) {
  open.value[key] = !open.value[key]
  // 头像切 GIF 播一段再回待机 PNG；卡片配一次回弹动画
  anim.value[key] = true
  pressed.value[key] = true
  window.setTimeout(() => (anim.value[key] = false), 1400)
  window.setTimeout(() => (pressed.value[key] = false), 600)
}

const provider = computed(() => cfg.value.provider || 'ollama')
const isCloud = computed(() => provider.value === 'openai')
const fields = computed(() => schema.value.fields || [])
const thinkLevels = computed(() => schema.value.think_levels || [])

function labelOf(key: string) {
  const f = fields.value.find((x: any) => x.key === key)
  return f ? f.label : key
}
function specOf(key: string) {
  return fields.value.find((x: any) => x.key === key) || { min: 0, max: 1, step: 0.01, hint: '' }
}
function displayOf(m: string) {
  return modelNames.value[m] || m
}
function thinkLabel(v: string) {
  if (v === 'off') return '关闭'
  if (v === 'on') return '开启（默认力度）'
  return schema.value.think_labels?.[v] || v
}

async function load() {
  err.value = ''
  try {
    const r = await apiGet('/api/config/model')
    cfg.value = { ...cfg.value, ...r }
    const s = await apiGet('/api/config/model/schema')
    schema.value = s
    await loadModels()
    const h = await apiGet('/api/config/model/history')
    history.value = h.items || []
    const b = await apiGet('/api/config/bot-model')
    botModel.value = b
  } catch (e: any) {
    err.value = e?.message || '读取模型配置失败'
  }
}

async function loadModels() {
  listMsg.value = ''
  try {
    const r = await apiGet('/api/config/models', { provider: provider.value })
    modelList.value = r.models || []
    modelNames.value = r.model_names || {}
    modelLevels.value = r.model_levels || {}
    if (!r.ok && r.message) listMsg.value = r.message
  } catch (e: any) {
    listMsg.value = e?.message || '读取模型列表失败'
    modelList.value = []
  }
}

function onProviderChange() {
  // 换提供方：地址按后端约定固定死，云端才允许手填
  const p = PROVIDERS.find((x) => x.key === provider.value)
  if (p && p.fixed) cfg.value.base_url = p.fixed
  loadModels()
}

function applyModel(m: string) {
  cfg.value.model = m
  const lv = modelLevels.value[m] || modelLevels.value[m.split(':')[0]] || []
  if (lv.length && !lv.includes(cfg.value.think_level)) {
    cfg.value.think_level = lv.includes('medium') ? 'medium' : lv[0]
  }
}

async function save() {
  busy.value = true
  msg.value = ''
  err.value = ''
  try {
    const body: any = {
      provider: cfg.value.provider,
      model: cfg.value.model,
      temperature: Number(cfg.value.temperature),
      repeat_penalty: Number(cfg.value.repeat_penalty),
      num_ctx: Number(cfg.value.num_ctx),
      memory_rounds: Number(cfg.value.memory_rounds),
      reasoning: !!cfg.value.reasoning,
      think_level: cfg.value.reasoning ? cfg.value.think_level : 'off'
    }
    if (isCloud.value) {
      body.base_url = cfg.value.base_url
      if (apiKey.value) body.api_key = apiKey.value
    }
    const r = await apiPut('/api/config/model', body)
    cfg.value = { ...cfg.value, ...(r.config || {}) }
    apiKey.value = ''
    const bits: string[] = []
    if (r.changed?.length) bits.push(`已写入 ${r.changed.length} 项`)
    if (r.unloaded?.length) bits.push(`卸载 ${r.unloaded.join('、')}`)
    if (r.llamacpp?.stopped) bits.push('已停止 llama-server（参数变更需重新加载）')
    msg.value = bits.length ? `保存成功：${bits.join('；')}` : '保存成功（配置无变化）'
  } catch (e: any) {
    err.value = e?.message || '保存失败'
  } finally {
    busy.value = false
  }
}

async function reset() {
  if (!window.confirm('确定把模型配置恢复为默认值？')) return
  busy.value = true
  try {
    const r = await apiPost('/api/config/model/reset')
    cfg.value = { ...cfg.value, ...(r.config || {}) }
    msg.value = '已恢复默认'
  } catch (e: any) {
    err.value = e?.message || '恢复默认失败'
  } finally {
    busy.value = false
  }
}

async function test() {
  msg.value = ''
  err.value = ''
  try {
    const r = await apiPost('/api/config/model/test')
    if (r.ok) msg.value = `连通性正常：${r.message}`
    else err.value = r.message || '连通性检测未通过'
  } catch (e: any) {
    err.value = e?.message || '检测失败'
  }
}

function useHistory(item: any) {
  cfg.value.model = item.model
  if (item.base_url) cfg.value.base_url = item.base_url
  open.value.conn = true
  msg.value = `已填入历史条目：${item.model}`
}

async function removeHistory(item: any) {
  try {
    const r = await apiPost('/api/config/model/history/remove', { provider: item.provider, model: item.model })
    history.value = r.items || []
  } catch (e: any) {
    err.value = e?.message || '删除历史失败'
  }
}

async function saveBotModel() {
  try {
    // 后端只认 source / cloud_model / cloud_api_key / cloud_api_url 四个键；
    // api_key 留空 = 不修改（后端是合并写，不能把空串发过去覆盖已存的密钥）
    const body: any = {
      source: botModel.value.source || 'cloud',
      cloud_model: botModel.value.cloud_model || '',
      cloud_api_url: botModel.value.cloud_api_url || ''
    }
    if (botKey.value.trim()) body.cloud_api_key = botKey.value.trim()
    const r = await apiPut('/api/config/bot-model', body)
    botModel.value = { ...r }
    botKey.value = ''
    msg.value = '后台机器人模型出口已保存'
  } catch (e: any) {
    err.value = e?.message || '保存后台机器人配置失败'
  }
}

onMounted(load)
</script>

<template>
  <div class="page">
    <div class="page-header">
      <div>
        <span class="eyebrow">MODEL SETTINGS</span>
        <h1>模型设置</h1>
        <p>接入方式、模型与生成参数。保存只改配置，不占用显存。</p>
      </div>
      <div class="head-actions">
        <button class="secondary sm" :disabled="busy" @click="test">连通性自检</button>
        <button class="secondary sm" :disabled="busy" @click="reset">恢复默认</button>
        <button :disabled="busy" @click="save">{{ busy ? '保存中…' : '保存' }}</button>
      </div>
    </div>

    <div v-if="msg" class="card" style="padding: 10px 16px"><span class="ok-line">{{ msg }}</span></div>
    <div v-if="err" class="card" style="padding: 10px 16px"><span class="error">{{ err }}</span></div>

    <div class="acc-stack">
      <!-- ══ 接入与模型（合并，默认展开）══ -->
      <section class="card acc-card" :class="{ pressed: pressed.conn }">
        <button class="param-toggle" type="button" :aria-expanded="open.conn" @click="toggleSec('conn')">
          <span class="param-name">接入与模型</span>
          <img class="toggle-face" :src="anim.conn ? '/toggle-anim.gif' : '/toggle-idle.png'" alt="" draggable="false" />
        </button>
        <template v-if="open.conn">
          <div class="grid3">
            <div class="field">
              <label>服务提供方</label>
              <select v-model="cfg.provider" @change="onProviderChange">
                <option v-for="p in PROVIDERS" :key="p.key" :value="p.key">{{ p.label }}</option>
              </select>
            </div>
            <div class="field">
              <label>接口地址</label>
              <input v-model="cfg.base_url" :readonly="!isCloud" :placeholder="isCloud ? 'https://…/v1' : ''" />
            </div>
            <div class="field" v-if="isCloud">
              <label>API Key</label>
              <input v-model="apiKey" type="password" :placeholder="cfg.has_api_key ? '已配置（留空表示不修改）' : '未配置'" />
            </div>
          </div>
          <div class="grid2">
            <div class="field">
              <label>当前模型</label>
              <select v-model="cfg.model" @change="applyModel(cfg.model)">
                <option value="">（未选择）</option>
                <option v-for="m in modelList" :key="m" :value="m">{{ displayOf(m) }} — {{ m }}</option>
              </select>
              <div class="hint" v-if="listMsg">{{ listMsg }}</div>
            </div>
            <div class="field">
              <label>手填模型名（列表里没有时）</label>
              <input v-model="cfg.model" placeholder="模型真名" />
            </div>
          </div>
          <div class="row wrap" style="gap: 6px">
            <span class="tag" v-if="cfg.vision">已保存的模型支持识图</span>
            <span class="tag gold" v-if="cfg.has_api_key">云端密钥已配置</span>
          </div>
        </template>
      </section>

      <!-- ══ 生成参数（默认展开）══ -->
      <section class="card acc-card" :class="{ pressed: pressed.params }">
        <button class="param-toggle" type="button" :aria-expanded="open.params" @click="toggleSec('params')">
          <span class="param-name">生成参数</span>
          <img class="toggle-face" :src="anim.params ? '/toggle-anim-params.gif' : '/toggle-idle-params.png'" alt="" draggable="false" />
        </button>
        <template v-if="open.params">
          <div v-for="f in fields" :key="f.key" class="param">
            <div class="param-head">
              <span class="param-name">{{ labelOf(f.key) }}</span>
              <input
                type="number"
                :min="specOf(f.key).min"
                :max="specOf(f.key).max"
                :step="specOf(f.key).step"
                v-model.number="cfg[f.key]"
                style="width: 108px; padding: 5px 8px; font-size: 13px; text-align: center"
              />
            </div>
            <input type="range" :min="f.min" :max="f.max" :step="f.step" v-model.number="cfg[f.key]" />
            <div class="param-hint">{{ f.hint }}（{{ f.min }} ~ {{ f.max }}）</div>
          </div>

          <div class="switch-row" style="margin-top: 6px">
            <div class="switch-text">
              <span class="param-name">深度思考</span>
              <span class="param-hint">开启后模型先输出思考过程，再给正文。</span>
            </div>
            <label class="switch">
              <input type="checkbox" v-model="cfg.reasoning" />
              <span class="switch-track"></span>
            </label>
          </div>

          <div class="field" v-if="cfg.reasoning" style="margin-top: 14px; max-width: 320px">
            <label>思考档位</label>
            <select v-model="cfg.think_level">
              <option value="on">开启（模型默认力度）</option>
              <option v-for="lv in thinkLevels" :key="lv" :value="lv">{{ thinkLabel(lv) }}</option>
            </select>
            <div class="hint">当前模型支持：{{ (cfg.think_levels || []).map((l: string) => thinkLabel(l)).join(' / ') || '未登记' }}</div>
          </div>
        </template>
      </section>

      <!-- ══ 后台机器人（默认收起）══ -->
      <section class="card acc-card" :class="{ pressed: pressed.bot }">
        <button class="param-toggle" type="button" :aria-expanded="open.bot" @click="toggleSec('bot')">
          <span class="param-name">后台机器人模型出口</span>
          <span class="row" style="gap: 10px">
            <span class="status" :class="{ off: !botModel.cloud_ready }" v-if="Object.keys(botModel).length">
              <i></i>{{ botModel.cloud_ready ? '云端已就绪' : '回落站内模型' }}
            </span>
            <img class="toggle-face" :src="anim.bot ? '/toggle-anim.gif' : '/toggle-idle.png'" alt="" draggable="false" />
          </span>
        </button>
        <template v-if="open.bot">
          <div class="hint">
            世界书的四类提取机器人与压缩摘要机器人使用这份配置；云端三件套没填齐时自动回落站内模型。
          </div>
          <div class="grid2">
            <div class="field">
              <label>走哪里</label>
              <select v-model="botModel.source">
                <option value="cloud">云端接口（三件套填齐才生效）</option>
                <option value="local">站内模型（跟聊天用同一个）</option>
              </select>
            </div>
            <div class="field">
              <label>云端模型名</label>
              <input v-model="botModel.cloud_model" placeholder="如 deepseek-chat / qwen-plus" />
            </div>
            <div class="field">
              <label>接口地址</label>
              <input v-model="botModel.cloud_api_url" placeholder="https://…/v1（OpenAI 兼容）" />
            </div>
            <div class="field">
              <label>API Key</label>
              <input v-model="botKey" type="password" :placeholder="botModel.has_api_key ? '已配置（留空表示不修改）' : '未配置'" />
            </div>
          </div>
          <div><button class="secondary" @click="saveBotModel">保存后台机器人配置</button></div>
        </template>
      </section>

      <!-- ══ 载入过的模型（默认收起）══ -->
      <section class="card acc-card" :class="{ pressed: pressed.hist }">
        <button class="param-toggle" type="button" :aria-expanded="open.hist" @click="toggleSec('hist')">
          <span class="param-name">载入过的模型 <span class="tag gray">{{ history.length }}</span></span>
          <img class="toggle-face" :src="anim.hist ? '/toggle-anim.gif' : '/toggle-idle.png'" alt="" draggable="false" />
        </button>
        <template v-if="open.hist">
          <div class="hint">只记录名字 / 接口 / 提供方，绝不记录 API Key。</div>
          <ul class="list">
            <li v-for="(h, i) in history" :key="i">
              <div class="item-main">
                <div class="item-title">{{ h.model }}</div>
                <div class="item-meta">{{ h.provider }} · {{ h.base_url || '—' }}</div>
              </div>
              <div class="item-actions">
                <button class="sm secondary" @click="useHistory(h)">填入</button>
                <button class="sm danger-btn" @click="removeHistory(h)">移除</button>
              </div>
            </li>
            <li v-if="!history.length"><div class="item-main"><div class="item-meta">暂无历史记录</div></div></li>
          </ul>
        </template>
      </section>
    </div>
  </div>
</template>
