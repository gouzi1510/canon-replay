<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import { apiDelete, apiGet, apiPost, apiPut } from '../api'

const list = ref<any[]>([])
const msg = ref('')
const err = ref('')
const busy = ref(false)
const newName = ref('')
const prompt = ref<any>(null)
const jobs = ref<Record<string, any>>({})
const runningSid = ref('')
let timer: number | undefined

function fmt(ts: number) {
  if (!ts) return '—'
  const d = new Date(ts * 1000)
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}

async function load() {
  try {
    const r = await apiGet('/api/chat/sessions/archives')
    list.value = Array.isArray(r) ? r : r.items || []
  } catch (e: any) {
    err.value = e?.message || '读取存档列表失败'
  }
}

async function loadPrompt() {
  try {
    prompt.value = await apiGet('/api/chat/sessions/compress-prompt')
  } catch {
    prompt.value = null
  }
}

async function pollStatus() {
  try {
    const r = await apiGet('/api/chat/sessions/compress-status')
    jobs.value = r.jobs || {}
    runningSid.value = r.running || ''
  } catch {
    /* 轮询失败忽略 */
  }
}

async function save() {
  const name = newName.value.trim()
  if (!name) {
    err.value = '请先给存档起个名字'
    return
  }
  busy.value = true
  msg.value = ''
  err.value = ''
  try {
    const r = await apiPost('/api/chat/sessions/archives', { name })
    msg.value = r.message || (r.skipped ? '内容与已有存档相同，未重复保存' : '已保存')
    if (!r.skipped) newName.value = ''
    await load()
  } catch (e: any) {
    err.value = e?.message || '保存失败'
  } finally {
    busy.value = false
  }
}

async function restore(sid: string) {
  if (!window.confirm('恢复存档会清掉当前会话内容，且不可撤销。继续？')) return
  busy.value = true
  try {
    const r = await apiPost(`/api/chat/sessions/archives/${sid}/restore`)
    msg.value = r.message || '已恢复'
    await load()
  } catch (e: any) {
    err.value = e?.message || '恢复失败'
  } finally {
    busy.value = false
  }
}

async function rename(a: any) {
  const name = window.prompt('新的存档名', a.name)
  if (!name || name === a.name) return
  try {
    await apiPut(`/api/chat/sessions/archives/${a.id}/rename`, { name })
    await load()
  } catch (e: any) {
    err.value = e?.message || '重命名失败'
  }
}

async function remove(a: any) {
  if (!window.confirm(`删除存档「${a.name}」？不可恢复。`)) return
  try {
    await apiDelete(`/api/chat/sessions/archives/${a.id}`)
    msg.value = '已删除'
    await load()
  } catch (e: any) {
    err.value = e?.message || '删除失败'
  }
}

async function compress(a: any) {
  busy.value = true
  msg.value = ''
  err.value = ''
  try {
    const r = await apiPost(`/api/chat/sessions/archives/${a.id}/compress`)
    msg.value = r.message || '压缩完成'
    await load()
  } catch (e: any) {
    err.value = e?.message || '压缩失败'
  } finally {
    busy.value = false
    await pollStatus()
  }
}

async function cancelCompress(sid: string) {
  try {
    await apiPost(`/api/chat/sessions/archives/${sid}/compress-cancel`)
    await pollStatus()
  } catch (e: any) {
    err.value = e?.message || '取消失败'
  }
}

async function savePrompt() {
  if (!prompt.value) return
  try {
    const r = await apiPut('/api/chat/sessions/compress-prompt', {
      system: prompt.value.system,
      user: prompt.value.user,
      max_chars: prompt.value.max_chars
    })
    prompt.value = { ...prompt.value, ...r }
    msg.value = '压缩提示词已保存'
  } catch (e: any) {
    err.value = e?.message || '保存失败'
  }
}

function resetPrompt() {
  if (!prompt.value) return
  prompt.value.system = prompt.value.default_system
  prompt.value.user = prompt.value.default_user
  prompt.value.max_chars = prompt.value.default_max_chars
}

onMounted(async () => {
  await load()
  await loadPrompt()
  await pollStatus()
  timer = window.setInterval(pollStatus, 3000)
})
onUnmounted(() => {
  if (timer) window.clearInterval(timer)
})
</script>

<template>
  <div class="page">
    <div class="page-header">
      <div>
        <span class="eyebrow">SESSION ARCHIVES</span>
        <h1>会话存档</h1>
        <p>把当前上下文命名保存；同名保存只存新增部分，恢复时自动沿继承链拼回。</p>
      </div>
      <div class="head-actions">
        <input
          v-model="newName"
          placeholder="存档名"
          style="width: 200px"
          @keyup.enter="save"
        />
        <button :disabled="busy" @click="save">保存当前会话</button>
      </div>
    </div>

    <div v-if="msg" class="card" style="padding: 10px 16px"><span class="ok-line">{{ msg }}</span></div>
    <div v-if="err" class="card" style="padding: 10px 16px"><span class="error">{{ err }}</span></div>

    <!-- 存档列表 -->
    <section class="card">
      <h2>存档列表 <span class="tag gray">{{ list.length }}</span></h2>
      <ul class="list">
        <li v-for="a in list" :key="a.id" style="align-items: flex-start">
          <div class="item-main">
            <div class="item-title">
              {{ a.name }}
              <span class="status off" v-if="jobs[a.id]"><i></i>压缩中 {{ jobs[a.id].chunk || 0 }}/{{ jobs[a.id].total || '?' }}</span>
            </div>
            <div class="item-meta">
              {{ a.count }} 条 · {{ a.chars }} 字 · {{ fmt(a.saved_at) }}
              <template v-if="a.parent_name"> · 继承于 {{ a.parent_name }}</template>
            </div>
            <div class="item-preview" v-if="a.preview">{{ a.preview }}</div>
            <div class="item-meta" v-if="jobs[a.id]">{{ jobs[a.id].status }} · {{ jobs[a.id].message }}</div>
          </div>
          <div class="item-actions">
            <button class="sm" :disabled="busy" @click="restore(a.id)">恢复</button>
            <button class="sm secondary" :disabled="busy || !!runningSid" @click="compress(a.id)">压缩</button>
            <button v-if="runningSid === a.id" class="sm danger-btn" @click="cancelCompress(a.id)">取消压缩</button>
            <button class="sm ghost" @click="rename(a)">改名</button>
            <button class="sm danger-btn" @click="remove(a)">删除</button>
          </div>
        </li>
        <li v-if="!list.length"><div class="empty">还没有存档，先在聊天页聊几句再保存。</div></li>
      </ul>
    </section>

    <!-- 压缩提示词 -->
    <section class="card" v-if="prompt">
      <h2>压缩上下文机器人提示词</h2>
      <div class="hint" style="margin-bottom: 10px">
        压缩时把早先的对话按块交给模型做摘要，最近 8 条原样保留。可用占位符：
        <span class="tag" v-for="ph in prompt.placeholders" :key="ph" style="margin: 2px 3px 2px 0">{{ ph }}</span>
      </div>
      <div class="field">
        <label>系统提示词</label>
        <textarea v-model="prompt.system" rows="5"></textarea>
      </div>
      <div class="field">
        <label>用户提示词</label>
        <textarea v-model="prompt.user" rows="5"></textarea>
      </div>
      <div class="field" style="max-width: 220px">
        <label>每块字数预算</label>
        <input type="number" v-model.number="prompt.max_chars" min="20" max="2000" />
      </div>
      <div class="row">
        <button @click="savePrompt">保存提示词</button>
        <button class="ghost" @click="resetPrompt">恢复默认</button>
      </div>
    </section>
  </div>
</template>
