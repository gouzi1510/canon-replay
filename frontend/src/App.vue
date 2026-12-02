<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useAuthStore } from './stores/auth'
import { AUTH_EVENT } from './api'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()

const NAV = [
  { path: '/chat', label: '聊天对话', icon: '💬' },
  { path: '/model', label: '模型设置', icon: '⚙️' },
  { path: '/archives', label: '会话存档', icon: '🗂️' },
  { path: '/worldbook', label: '世界书', icon: '📖' }
]

// 登录页是全屏页，不套侧栏壳层（与源站 meta.fullPage 同一思路）
const isFullPage = computed(() => route.name === 'login')

// ===== 抽屉侧栏（手机滑出 / 桌面固定） =====
const drawerOpen = ref(false)
function openDrawer() { drawerOpen.value = true }
function closeDrawer() { drawerOpen.value = false }

watch(drawerOpen, (open) => {
  document.body.classList.toggle('drawer-locked', open)
})

function handleKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape' && drawerOpen.value) closeDrawer()
}
function handleResize() {
  if (drawerOpen.value && window.matchMedia('(min-width: 768px)').matches) closeDrawer()
}

// ===== toast =====
const toast = ref('')
let toastTimer: number | undefined
function showToast(text: string) {
  toast.value = text
  if (toastTimer) window.clearTimeout(toastTimer)
  toastTimer = window.setTimeout(() => (toast.value = ''), 4000)
}

// ===== 后端在线状态（轻量探活，掉线顶部红字） =====
const backendOnline = ref(true)
let watchTimer: number | undefined
async function probeBackend() {
  try {
    const r = await fetch('/api/health', { method: 'GET' })
    backendOnline.value = r.ok
  } catch {
    backendOnline.value = false
  }
}

function logout() {
  auth.logout()
  closeDrawer()
  router.push('/login')
}

onMounted(() => {
  if (auth.token) auth.refresh()
  window.addEventListener('keydown', handleKeydown)
  window.addEventListener('resize', handleResize)
  window.addEventListener(AUTH_EVENT, (e: any) => {
    const { reason, detail } = e.detail || {}
    if (reason === 'expired') {
      auth.logout()
      router.push('/login')
      showToast(detail || '登录已失效，请重新登录')
    } else {
      showToast(detail || '请先登录')
    }
  })
  probeBackend()
  watchTimer = window.setInterval(probeBackend, 15000)
})
onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleKeydown)
  window.removeEventListener('resize', handleResize)
  document.body.classList.remove('drawer-locked')
  if (watchTimer) window.clearInterval(watchTimer)
})
</script>

<template>
  <Transition name="banner">
    <div v-if="!isFullPage && !backendOnline" class="backend-down">后端未启动</div>
  </Transition>

  <!-- 登录页等全屏页：独立渲染，不套壳层 -->
  <RouterView v-if="isFullPage" />

  <div v-else>
    <!-- 手机端顶部导航栏 -->
    <header class="mobile-header">
      <button class="menu-toggle" aria-label="打开菜单" @click="openDrawer">
        <span class="hamburger"><i></i><i></i><i></i></span>
      </button>
      <div class="brand-mini">
        <img class="seal seal-face" src="/brand-anim.gif" alt="canon-replay" draggable="false" />
        <span>canon-replay</span>
      </div>
    </header>

    <!-- 抽屉遮罩 -->
    <div class="sidebar-overlay" :class="{ active: drawerOpen }" @click="closeDrawer"></div>

    <!-- 侧边栏（手机滑出 / 桌面固定） -->
    <aside
      class="sidebar-drawer"
      :class="{ active: drawerOpen }"
      role="dialog"
      aria-label="主导航"
      :aria-modal="drawerOpen"
    >
      <button class="drawer-close" aria-label="关闭菜单" @click="closeDrawer">✕</button>
      <div class="brand">
        <img class="seal seal-face" src="/seal-anim.gif" alt="canon-replay" draggable="false" />
        <div>
          <strong>canon-replay</strong>
          <small>章节重演 · 控制台</small>
        </div>
      </div>
      <nav @click="closeDrawer">
        <RouterLink v-for="n in NAV" :key="n.path" :to="n.path">
          <span class="nav-ic">{{ n.icon }}</span><span>{{ n.label }}</span>
        </RouterLink>
      </nav>
      <div class="auth-box">
        <template v-if="auth.username">
          <div class="auth-user">
            <b>{{ auth.username }}</b>
            <span>已登录{{ auth.isSuper ? ' · 超级管理员' : '' }}</span>
          </div>
          <button class="auth-btn secondary" type="button" @click="logout">退出登录</button>
        </template>
        <template v-else>
          <span>未登录，<b style="cursor:pointer" @click="router.push('/login')">去登录</b></span>
        </template>
      </div>
    </aside>

    <main>
      <RouterView />
    </main>
  </div>

  <div id="cr-toast" :class="{ show: !!toast }">{{ toast }}</div>
</template>
