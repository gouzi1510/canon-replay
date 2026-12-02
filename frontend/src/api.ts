/**
 * 后端接口封装。
 *
 * 约定：
 *  - token 存 localStorage，键名 canon-replay.token；
 *  - 403 = 没登录（原地提示，不清状态）；401 = 登录失效（清状态跳登录页）。
 *    这套区分与后端 web_api/core/security.py 的约定一一对应，别改。
 */

const TOKEN_KEY = 'canon-replay.token'

export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

export function getToken(): string {
  try {
    return localStorage.getItem(TOKEN_KEY) || ''
  } catch {
    return ''
  }
}

export function setToken(token: string) {
  try {
    if (token) localStorage.setItem(TOKEN_KEY, token)
    else localStorage.removeItem(TOKEN_KEY)
  } catch {
    /* 无痕模式等场景下写不了，忽略即可 */
  }
}

export function clearToken() {
  setToken('')
}

/** 未登录事件的广播：路由守卫与页面用它弹提示 / 跳登录页。 */
export const AUTH_EVENT = 'canon-replay:auth'
export function emitAuth(reason: 'expired' | 'required', detail: string) {
  window.dispatchEvent(new CustomEvent(AUTH_EVENT, { detail: { reason, detail } }))
}

function authHeaders(): Record<string, string> {
  const h: Record<string, string> = { 'Content-Type': 'application/json' }
  const t = getToken()
  if (t) h['Authorization'] = `Bearer ${t}`
  return h
}

async function handle(resp: Response): Promise<any> {
  let data: any = null
  const text = await resp.text()
  if (text) {
    try {
      data = JSON.parse(text)
    } catch {
      data = text
    }
  }
  if (resp.ok) return unwrap(data)

  const detail =
    (data && typeof data === 'object' && (data.detail || data.message)) || `请求失败（HTTP ${resp.status}）`

  if (resp.status === 401) {
    clearToken()
    emitAuth('expired', String(detail))
  } else if (resp.status === 403) {
    emitAuth('required', String(detail))
  }
  throw new ApiError(resp.status, String(detail))
}

export async function apiGet(path: string, params?: Record<string, any>) {
  const url = new URL(path, location.origin)
  if (params) {
    for (const [k, v] of Object.entries(params)) {
      if (v === undefined || v === null || v === '') continue
      url.searchParams.set(k, String(v))
    }
  }
  const resp = await fetch(url.toString(), { headers: authHeaders() })
  return handle(resp)
}

export async function apiSend(method: 'POST' | 'PUT' | 'DELETE', path: string, body?: any) {
  const resp = await fetch(path, {
    method,
    headers: authHeaders(),
    body: body === undefined ? undefined : JSON.stringify(body)
  })
  return handle(resp)
}

export const apiPost = (path: string, body?: any) => apiSend('POST', path, body)
export const apiPut = (path: string, body?: any) => apiSend('PUT', path, body)
export const apiDelete = (path: string, body?: any) => apiSend('DELETE', path, body)

/**
 * 后端部分响应走传输加密信封（{"__enc": "ENC1:..."}）。
 * 当前后端未启用（缺 backend/.transport_key）时后端直接返回明文对象，
 * 这里兼容两种情况；启用后需要密钥，先从会话存储的 key 尝试解密。
 */
export async function unwrap(data: any): Promise<any> {
  if (data && typeof data === 'object' && '__enc' in data) {
    const keyB64 = localStorage.getItem('canon-replay.transport_key') || ''
    if (!keyB64) throw new Error('服务端启用了传输加密，但前端没有密钥')
    return openObj(String(data.__enc), keyB64)
  }
  return data
}

/** ENC1 信封解密（AES-256-GCM，与 backend/web_api/core/cipher.py 对应）。 */
export async function openObj(text: string, keyB64: string): Promise<any> {
  const MAGIC = 'ENC1:'
  if (!text.startsWith(MAGIC)) return JSON.parse(text)
  const raw = Uint8Array.from(atob(text.slice(MAGIC.length).replace(/-/g, '+').replace(/_/g, '/')), (c) =>
    c.charCodeAt(0)
  )
  const keyRaw = Uint8Array.from(atob(keyB64.replace(/-/g, '+').replace(/_/g, '/')), (c) => c.charCodeAt(0))
  const key = await crypto.subtle.importKey('raw', keyRaw, 'AES-GCM', false, ['decrypt'])
  const nonce = raw.slice(0, 12)
  const ct = raw.slice(12)
  const plain = await crypto.subtle.decrypt({ name: 'AES-GCM', iv: nonce }, key, ct)
  return JSON.parse(new TextDecoder().decode(plain))
}
