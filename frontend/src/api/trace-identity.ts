import { request } from './client'

export type BackfillStatus = {
  status: string
  processed: number
  total: number
  remaining: number
  read_mode: string
  updated_at: string | null
}

export type IdentityBatch = {
  id: number
  legacy_code: string
  v2_number: string
  state: string
  confirmation: string
  apiary_id: number
  extract_id: number
  filling_id: number
  trace_row_id: number | null
  origin: string
}

export type Intake = {
  id: number
  original_code: string
  normalized_code: string
  code_kind: string
  state: string
  batch_id: number | null
  filling_id: number | null
  v2_number: string | null
  customer: string
  content: string
  message: string
  read_mode: string
}

export type ResolveResult = {
  input: string
  normalized: string
  status: string
  kind: string | null
  message: string
  batch: IdentityBatch | null
  candidates: IdentityBatch[]
}

export type IdentityStats = {
  batches: number
  by_state: Record<string, number>
  effective_numbers: number
  intakes: Record<string, number>
  backfill: BackfillStatus
  read_mode: string
}

async function read<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await request(path, init)
  const payload = await response.json()
  if (!response.ok) {
    throw new Error(payload?.detail ?? '迁移接口调用失败')
  }
  return payload as T
}

export const loadStats = () => read<IdentityStats>('/api/trace-identity/stats')

export const loadBatches = (params: Record<string, string>) =>
  read<{ items: IdentityBatch[]; total: number }>(
    `/api/trace-identity/batches?${new URLSearchParams(params)}`,
  )

export const loadIntakes = (params: Record<string, string>) =>
  read<{ items: Intake[]; total: number }>(
    `/api/trace-identity/intakes?${new URLSearchParams(params)}`,
  )

export const startBackfill = (reset = false) =>
  read<BackfillStatus>('/api/trace-identity/backfill/start', {
    method: 'POST',
    body: JSON.stringify({ reset }),
  })

export const resumeBackfill = () =>
  read<BackfillStatus>('/api/trace-identity/backfill/resume', { method: 'POST', body: '{}' })

export const pauseBackfill = () =>
  read<BackfillStatus>('/api/trace-identity/backfill/pause', { method: 'POST', body: '{}' })

export const resolveCode = (code: string, fillingId = '') => {
  const params = new URLSearchParams({ code })
  if (fillingId) params.set('filling_id', fillingId)
  return read<ResolveResult>(`/api/trace-identity/resolve?${params}`)
}

export const switchReadMode = (mode: string) =>
  read<{ mode: string }>('/api/trace-identity/read-mode', {
    method: 'POST',
    body: JSON.stringify({ mode }),
  })

export const clarifyIntake = (id: number, payload: { v2_number?: string; filling_id?: number }) =>
  read<{ ok: boolean; message: string; entry: Intake }>(
    `/api/trace-identity/intakes/${id}/clarify`,
    { method: 'POST', body: JSON.stringify(payload) },
  )
