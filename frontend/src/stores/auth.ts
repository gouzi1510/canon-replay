import { defineStore } from 'pinia'
import { apiGet, apiPost, clearToken, getToken, setToken } from '../api'

export const useAuthStore = defineStore('auth', {
  state: () => ({
    token: getToken(),
    username: '',
    isSuper: false,
    error: ''
  }),
  getters: {
    logged: (s) => !!s.token
  },
  actions: {
    async login(username: string, password: string) {
      this.error = ''
      try {
        const r = await apiPost('/api/auth/login', { username, password })
        this.token = r.token
        this.username = r.username
        this.isSuper = !!r.is_super
        setToken(r.token)
        return true
      } catch (e: any) {
        this.error = e?.message || '登录失败'
        return false
      }
    },
    async refresh() {
      if (!this.token) return
      try {
        const r = await apiGet('/api/auth/me')
        this.username = r.username
        this.isSuper = !!r.is_super
      } catch {
        this.logout()
      }
    },
    logout() {
      this.token = ''
      this.username = ''
      this.isSuper = false
      clearToken()
    }
  }
})
