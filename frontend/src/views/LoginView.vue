<script setup lang="ts">
import { reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useAuthStore } from '../stores/auth'

const auth = useAuthStore()
const route = useRoute()
const router = useRouter()
const form = reactive({ username: '', password: '' })
const loading = ref(false)

async function submit() {
  if (!form.username.trim() || !form.password.trim()) {
    auth.error = '请输入账号与口令'
    return
  }
  loading.value = true
  const ok = await auth.login(form.username.trim(), form.password)
  loading.value = false
  if (ok) {
    form.username = ''
    form.password = ''
    router.push((route.query.redirect as string) || '/chat')
  }
}
</script>

<template>
  <div class="login-screen">
    <div class="login-card">
      <div class="login-brand">
        <img class="seal seal-face" src="/seal-anim.gif" alt="canon-replay" draggable="false" />
        <div class="login-title">
          <strong>canon-replay</strong>
          <small>原作锚定 · 章节级互动重演</small>
        </div>
      </div>
      <form class="login-form" @submit.prevent="submit">
        <div class="form-group">
          <label>账号</label>
          <input v-model="form.username" type="text" placeholder="token" autocomplete="username" />
        </div>
        <div class="form-group">
          <label>口令</label>
          <input v-model="form.password" type="password" placeholder="key" autocomplete="current-password" />
        </div>
        <p v-if="auth.error" class="login-error">{{ auth.error }}</p>
        <button class="btn-block" type="submit" :disabled="loading">
          {{ loading ? '登录中…' : '登录' }}
        </button>
        <p class="login-hint">默认账号 admin / 123456<br />部署到公网前请用环境变量 WEB_USERNAME / WEB_PASSWORD 覆盖</p>
      </form>
    </div>
  </div>
</template>

<style scoped>
.login-screen {
  min-height: 100vh;
  min-height: 100dvh;
  display: grid; place-items: center;
  background: #172c26; color: #f6f2e6;
  padding:
    calc(16px + env(safe-area-inset-top))
    16px
    calc(16px + env(safe-area-inset-bottom));
}
.login-card {
  width: 100%; max-width: 340px;
  padding: 28px 22px;
  background: #1a302a;
  border: 1px solid #2a4d43;
  border-radius: var(--radius, 10px);
  box-shadow: 0 12px 36px rgba(0, 0, 0, 0.35);
}
.login-brand {
  display: flex; gap: 12px; align-items: center;
  margin-bottom: 22px;
}
.login-brand .seal { width: 46px; height: 46px; font-size: 22px; }
.login-title strong { display: block; font-size: var(--font-xl, 24px); letter-spacing: 1px; }
.login-title small {
  display: block; margin-top: 3px;
  color: #a8bab3; font-size: var(--font-xs, 12px); letter-spacing: 1px;
}
.login-form { display: grid; gap: 14px; }
.login-form .form-group { display: grid; gap: 5px; }
.login-form label { margin: 0; color: #c6d4cd; font-size: var(--font-sm, 14px); font-weight: 600; }
.login-form input {
  border: 1px solid #3b524b; background: #132420; color: #f6f2e6;
  padding: 11px 13px;
  border-radius: 6px;
  outline: none;
  font-size: var(--font-base, 15px);
}
.login-form input::placeholder { color: #6a7e76; }
.login-form input:focus { border-color: #7d968b; box-shadow: 0 0 0 3px #223d36; }
.login-error { color: #e07b7b; font-size: var(--font-sm, 14px); text-align: center; margin-top: -4px; }
.btn-block { width: 100%; }
.login-hint {
  margin-top: -4px;
  color: #8fa79c; font-size: var(--font-xs, 12px);
  text-align: center; line-height: 1.6;
}
</style>
