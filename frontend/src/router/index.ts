import { createRouter, createWebHistory } from 'vue-router'

import Overview from '@/views/Overview.vue'
import TraceMigrationView from '@/views/TraceMigrationView.vue'
import WorkbenchView from '@/views/WorkbenchView.vue'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', name: 'overview', component: Overview },
    // 固定路径放在 /:moduleKey 之前，避免被动态路由抢先匹配。
    { path: '/trace-migration', name: 'trace-migration', component: TraceMigrationView },
    { path: '/:moduleKey', name: 'module', component: WorkbenchView, props: true },
  ],
})

export default router
