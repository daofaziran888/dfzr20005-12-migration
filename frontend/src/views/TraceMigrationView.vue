<template>
  <section class="page">
    <header class="page-head">
      <div>
        <h2>溯源批次迁移</h2>
        <p class="page-desc">
          把溯源记录迁移到 V2 批次身份库：回填、旧号/新号解析、客诉进件与读法切换都在这里核对。
        </p>
      </div>
      <div class="page-actions">
        <button class="btn" data-testid="backfill-start" type="button" @click="run(startBackfill)">
          开始回填
        </button>
        <button class="btn" data-testid="backfill-resume" type="button" @click="run(resumeBackfill)">
          恢复回填
        </button>
        <button class="btn" data-testid="backfill-pause" type="button" @click="run(pauseBackfill)">
          暂停回填
        </button>
      </div>
    </header>

    <div class="stat-row">
      <article class="stat-card">
        <span class="stat-label">有效新号</span>
        <strong class="stat-value" data-testid="effective-numbers">{{ stats.effective_numbers }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">批次身份总数</span>
        <strong class="stat-value">{{ stats.batches }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">回填进度</span>
        <strong class="stat-value">{{ stats.backfill.processed }}/{{ stats.backfill.total }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">回填状态</span>
        <strong class="stat-value" data-testid="backfill-status">{{ stats.backfill.status }}</strong>
      </article>
    </div>

    <p class="status-legend">
      <span>有效：{{ stats.by_state['有效'] ?? 0 }}</span>
      <span>待核：{{ stats.by_state['待核'] ?? 0 }}</span>
      <span>已撤回：{{ stats.by_state['已撤回'] ?? 0 }}</span>
    </p>

    <div class="filter-bar">
      <label class="filter-item">
        <span>读法</span>
        <select v-model="readMode" data-testid="read-mode">
          <option value="dual">新旧兼容</option>
          <option value="v1">旧包装号</option>
          <option value="v2">V2 批次身份</option>
        </select>
      </label>
      <button class="btn" data-testid="apply-read-mode" type="button" @click="changeReadMode">
        切换读法
      </button>
    </div>

    <h3>号码解析 / 旧包装查询</h3>
    <div class="filter-bar">
      <label class="filter-item">
        <span>追溯编号</span>
        <input v-model="queryCode" data-testid="resolve-code" placeholder="TRAC-1-1-1 或 TRC2-…" />
      </label>
      <label class="filter-item">
        <span>灌装批次（核定用）</span>
        <input v-model="queryFilling" data-testid="resolve-filling" />
      </label>
      <button class="btn primary" data-testid="resolve-submit" type="button" @click="doResolve">
        解析
      </button>
    </div>
    <p v-if="resolution" data-testid="resolve-result" class="page-desc">
      [{{ resolution.status }}] {{ resolution.message }}
      <span v-if="resolution.batch"> · 批次编号 {{ resolution.batch.v2_number }}</span>
    </p>

    <h3>客诉进件（{{ stats.intakes['待核'] ?? 0 }} 条待核）</h3>
    <table class="data-table">
      <thead>
        <tr>
          <th>进件号</th><th>原包装号</th><th>进件状态</th><th>批次编号</th>
          <th>读法</th><th>说明</th><th>核定</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="item in intakes" :key="item.id" :data-testid="`intake-${item.id}`">
          <td>{{ item.id }}</td>
          <td>{{ item.original_code }}</td>
          <td>{{ item.state }}</td>
          <td>{{ item.v2_number ?? '—' }}</td>
          <td>{{ item.read_mode }}</td>
          <td>{{ item.message }}</td>
          <td>
            <input v-model="clarifyValues[item.id]" :data-testid="`clarify-${item.id}`" placeholder="填 V2 批次编号" />
            <button class="link" type="button" @click="clarify(item)">核定并继续</button>
          </td>
        </tr>
        <tr v-if="!intakes.length">
          <td colspan="7" class="empty-state">暂无客诉进件</td>
        </tr>
      </tbody>
    </table>

    <h3>批次身份</h3>
    <table class="data-table">
      <thead>
        <tr>
          <th>id</th><th>旧编号</th><th>V2 批次编号</th><th>状态</th>
          <th>确认情况</th><th>溯源记录</th><th>来源</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="batch in batches" :key="batch.id" :data-testid="`batch-${batch.id}`">
          <td>{{ batch.id }}</td>
          <td>{{ batch.legacy_code }}</td>
          <td>{{ batch.v2_number }}</td>
          <td>{{ batch.state }}</td>
          <td>{{ batch.confirmation }}</td>
          <td>{{ batch.trace_row_id ?? '—' }}</td>
          <td>{{ batch.origin }}</td>
        </tr>
        <tr v-if="!batches.length">
          <td colspan="7" class="empty-state">尚未回填批次身份</td>
        </tr>
      </tbody>
    </table>

    <footer class="page-foot">
      <span>共 {{ batchTotal }} 个批次身份</span>
      <span v-if="errorMessage" class="error-text">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'

import {
  clarifyIntake,
  loadBatches,
  loadIntakes,
  loadStats,
  pauseBackfill,
  resolveCode,
  resumeBackfill,
  startBackfill,
  switchReadMode,
  type BackfillStatus,
  type IdentityBatch,
  type IdentityStats,
  type Intake,
  type ResolveResult,
} from '@/api/trace-identity'

const stats = ref<IdentityStats>({
  batches: 0,
  by_state: {},
  effective_numbers: 0,
  intakes: {},
  backfill: { status: '未开始', processed: 0, total: 0, remaining: 0, read_mode: 'dual', updated_at: null },
  read_mode: 'dual',
})
const batches = ref<IdentityBatch[]>([])
const batchTotal = ref(0)
const intakes = ref<Intake[]>([])
const readMode = ref('dual')
const queryCode = ref('')
const queryFilling = ref('')
const resolution = ref<ResolveResult | null>(null)
const clarifyValues = ref<Record<number, string>>({})
const errorMessage = ref('')

async function reload() {
  errorMessage.value = ''
  try {
    stats.value = await loadStats()
    readMode.value = stats.value.read_mode
    const [batchPage, intakePage] = await Promise.all([
      loadBatches({ size: '200' }),
      loadIntakes({ size: '200' }),
    ])
    batches.value = batchPage.items
    batchTotal.value = batchPage.total
    intakes.value = intakePage.items
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '迁移数据读取失败'
  }
}

async function run(action: () => Promise<BackfillStatus>) {
  errorMessage.value = ''
  try {
    await action()
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '回填操作失败'
  }
}

async function changeReadMode() {
  errorMessage.value = ''
  try {
    await switchReadMode(readMode.value)
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '读法切换失败'
  }
}

async function doResolve() {
  errorMessage.value = ''
  try {
    resolution.value = await resolveCode(queryCode.value, queryFilling.value)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '解析失败'
  }
}

async function clarify(item: Intake) {
  errorMessage.value = ''
  try {
    const value = (clarifyValues.value[item.id] ?? '').trim()
    await clarifyIntake(item.id, value ? { v2_number: value } : {})
    clarifyValues.value[item.id] = ''
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '核定失败'
  }
}

onMounted(reload)
</script>
