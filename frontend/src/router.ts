import { createRouter, createWebHashHistory } from 'vue-router'
import { getToken } from './api'

const routes = [
  { path: '/login', name: 'login', component: () => import('./views/LoginView.vue'), meta: { public: true } },
  { path: '/', redirect: '/chat' },
  { path: '/model', name: 'model', component: () => import('./views/ModelView.vue') },
  { path: '/chat', name: 'chat', component: () => import('./views/ChatView.vue') },
  { path: '/archives', name: 'archives', component: () => import('./views/ArchivesView.vue') },
  { path: '/worldbook', name: 'worldbook', component: () => import('./views/WorldbookView.vue') },
  { path: '/:pathMatch(.*)*', redirect: '/chat' }
]

export const router = createRouter({
  history: createWebHashHistory(),
  routes
})

router.beforeEach((to) => {
  if (to.meta.public) return true
  if (!getToken()) return { path: '/login', query: { redirect: to.fullPath } }
  return true
})
