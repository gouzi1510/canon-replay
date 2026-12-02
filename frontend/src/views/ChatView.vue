<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from 'vue'
import { apiGet, apiPost, getToken, unwrap } from '../api'

interface Msg {
  role: string
  content: string
  reasoning?: string
  panel?: any
  pending?: boolean
}

const messages = ref<Msg[]>([])
const input = ref('')
const mode = ref<'normal' | 'continue'>('normal')
const streaming = ref(false)
const statusText = ref('')
const panel = ref<any>({})
const imageData = ref('')
const fileRef = ref<HTMLInputElement | null>(null)
const err = ref('')
const scrollBox = ref<HTMLElement | null>(null)
const SESSION = 'web'

const canSend = computed(() => !streaming.value && (input.value.trim() || imageData.value))

async function scrollDown() {
  await nextTick()
  const el = scrollBox.value
  if (el) el.scrollTop = el.scrollHeight
}

async function loadHistory() {
  try {
    const r = await apiGet(`/api/chat/conversations/${SESSION}`)
    messages.value = (r.messages || []).map((m: any) => ({
      role: m.role,
      content: m.content,
      reasoning: m.reasoning || '',
      panel: m.panel || null
    }))
    if (r.panel) panel.value = r.panel
    scrollDown()
  } catch (e: any) {
    err.value = e?.message || '读取历史失败'
  }
}

async function loadPanel() {
  try {
    const r = await apiGet('/api/chat/panel')
    panel.value = r.panel || {}
  } catch {
    /* 面板读不到不影响聊天 */
  }
}

function pickImage() {
  fileRef.value?.click()
}

function onFile(e: Event) {
  const f = (e.target as HTMLInputElement).files?.[0]
  if (!f) return
  if (!/^image\/(png|jpeg|jpg|webp)$/.test(f.type)) {
    err.value = '图片格式不支持：只接受 png / jpeg / webp'
    return
  }
  const reader = new FileReader()
  reader.onload = () => {
    imageData.value = String(reader.result || '')
    err.value = ''
  }
  reader.readAsDataURL(f)
}

async function send() {
  if (!canSend.value) return
  const question = input.value.trim()
  const image = imageData.value
  input.value = ''
  imageData.value = ''
  err.value = ''
  streaming.value = true
  statusText.value = '正在思考…'

  if (!question && image) {
    messages.value.push({ role: 'user', content: '［图片］' })
  } else {
    messages.value.push({ role: 'user', content: question })
  }
  const bot: Msg = { role: 'assistant', content: '', reasoning: '', pending: true }
  messages.value.push(bot)
  scrollDown()

  try {
    await streamChat(
      { question, image: image || undefined, session_id: SESSION, mode: mode.value },
      (event, data) => {
        if (event === 'token') {
          bot.content += data.content || ''
        } else if (event === 'reasoning') {
          bot.reasoning = (bot.reasoning || '') + (data.content || '')
        } else if (event === 'status') {
          statusText.value = data.content || data.message || '处理中…'
        } else if (event === 'error') {
          err.value = data.content || data.message || '生成出错'
        }
        scrollDown()
      }
    )
  } catch (e: any) {
    err.value = e?.message || '连接中断'
  } finally {
    bot.pending = false
    streaming.value = false
    statusText.value = ''
    scrollDown()
    loadPanel()
  }
}

/**
 * POST + SSE：EventSource 只支持 GET，所以用 fetch 读 ReadableStream 自己切帧。
 * 帧格式与后端 _sse() 一致：event: <名>\ndata: <json>\n\n
 */
async function streamChat(body: any, onEvent: (event: string, data: any) => void) {
  const token = getToken()
  const resp = await fetch('/api/chat/stream', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      ...(token ? { Authorization: `Bearer ${token}` } : {})
    },
    body: JSON.stringify(body)
  })
  if (!resp.ok) {
    const text = await resp.text()
    let msg = `请求失败（HTTP ${resp.status}）`
    try {
      const j = JSON.parse(text)
      msg = j.detail || j.message || msg
    } catch {
      /* 非 JSON 错误体，用默认文案 */
    }
    throw new Error(msg)
  }
  if (!resp.body) throw new Error('浏览器不支持流式读取')

  const reader = resp.body.getReader()
  const decoder = new TextDecoder('utf-8')
  let buf = ''

  while (true) {
    const { value, done } = await reader.read()
    if (done) break
    buf += decoder.decode(value, { stream: true })
    let idx: number
    while ((idx = buf.indexOf('\n\n')) >= 0) {
      const raw = buf.slice(0, idx)
      buf = buf.slice(idx + 2)
      const evt = parseFrame(raw)
      if (evt) {
        let payload = evt.data
        try {
          payload = await unwrap(payload)
        } catch {
          /* 解不开就按原样交给上层 */
        }
        onEvent(evt.event, payload || {})
      }
    }
  }
}

function parseFrame(raw: string): { event: string; data: any } | null {
  let event = 'message'
  let data = ''
  for (const line of raw.split('\n')) {
    if (line.startsWith('event:')) event = line.slice(6).trim()
    else if (line.startsWith('data:')) data += line.slice(5).trim()
  }
  if (!data) return null
  try {
    return { event, data: JSON.parse(data) }
  } catch {
    return { event, data: { content: data } }
  }
}

async function stop() {
  try {
    await apiPost('/api/chat/stop', { session_id: SESSION })
  } catch (e: any) {
    err.value = e?.message || '停止失败'
  }
}

async function regenerate() {
  try {
    const r = await apiPost('/api/chat/regenerate-prepare')
    const q = String(r.question || '')
    await loadHistory()
    if (q) {
      input.value = q
      await send()
    }
  } catch (e: any) {
    err.value = e?.message || '无法重新生成'
  }
}

async function deleteTurn(index: number) {
  try {
    await apiPost('/api/chat/messages/delete-turn', { index })
    await loadHistory()
  } catch (e: any) {
    err.value = e?.message || '删除失败'
  }
}

onMounted(async () => {
  await loadHistory()
  await loadPanel()
})
</script>

<template>
  <div class="chat-page">
    <div class="page-header">
      <div>
        <div class="eyebrow">CHAPTER REPLAY</div>
        <h1>聊天对话</h1>
        <p>与 GM 共演原作章节，玩家介入改写走向。</p>
      </div>
      <div class="head-actions">
        <select v-model="mode" style="width: 130px">
          <option value="normal">普通对话</option>
          <option value="continue">续写</option>
        </select>
        <button class="secondary" :disabled="streaming" @click="regenerate">重新生成</button>
        <button v-if="streaming" class="secondary" @click="stop">停止</button>
      </div>
    </div>

    <div class="chat-layout" :class="{ 'no-aside': !panel || !Object.keys(panel).length }">
      <!-- 状态面板（桌面端左侧栏，世界书启用且有快照时出现） -->
      <aside v-if="panel && Object.keys(panel).length" class="panel-aside">
        <div class="card">
          <h3>状态面板</h3>
          <pre class="code">{{ JSON.stringify(panel, null, 2) }}</pre>
        </div>
      </aside>

      <div class="chat-panel">
        <div class="context-bar">
          <span class="context-label">会话</span>
          <b>GM · web</b>
          <span class="context-count">{{ messages.length }} 条消息</span>
        </div>

        <div class="messages" ref="scrollBox">
          <div v-if="!messages.length" class="empty">
            还没有对话。说点什么，或先在「世界书」里载入一本书。
          </div>
          <div v-for="(m, i) in messages" :key="i" class="message" :class="m.role">
            <b>
              <img v-if="m.role !== 'user'" class="msg-avatar" src="/wb-avatar.png" alt="" draggable="false" />
              {{ m.role === 'user' ? '我' : 'GM' }}
            </b>
            <details v-if="m.reasoning" class="think">
              <summary>深度思考</summary>
              <pre class="code">{{ m.reasoning }}</pre>
            </details>
            <p>{{ m.content }}<span v-if="m.pending" class="typing-cursor">▌</span></p>
            <div v-if="m.role === 'user' && !m.pending" class="msg-actions">
              <button class="ghost sm" @click="deleteTurn(i)">删除这一轮</button>
            </div>
          </div>
          <div v-if="statusText" class="stage">{{ statusText }}</div>
        </div>

        <div class="composer">
          <input
            ref="fileRef"
            type="file"
            accept="image/png,image/jpeg,image/webp"
            style="display: none"
            @change="onFile"
          />
          <button class="icon-btn" title="附图（仅识图模型可用）" @click="pickImage">📎</button>
          <textarea
            v-model="input"
            rows="2"
            placeholder="输入内容，Ctrl+Enter 发送"
            @keydown.ctrl.enter.prevent="send"
          ></textarea>
          <button class="send-btn" :disabled="!canSend" @click="send">发送</button>
        </div>
        <div v-if="imageData" class="attach-strip">
          <img :src="imageData" alt="附图" />
          <button class="ghost sm" @click="imageData = ''">移除附图</button>
        </div>
      </div>
    </div>

    <p v-if="err" class="error" style="padding: 8px 14px">{{ err }}</p>
  </div>
</template>
