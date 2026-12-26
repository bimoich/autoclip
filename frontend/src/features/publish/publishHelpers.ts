import { t } from '../../i18n'
import type { BilibiliJobView } from '../../publish/bilibiliApi'
import type { BlueskyPublishJobView, YouTubeDirectPublishJobView, ZernioPublishJobView } from '../../publish/connectorsApi'
import type { AuthDialogTarget } from '../../publish/PlatformConnectors'
import {
  validatePublishDraft,
  type CapabilityRegistry,
  type PublishPreflightResult,
} from '../../publish/publishCapabilities'
import type { PlatformResult, PublishJobView } from '../../publish/uploadPostApi'

export const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms))

export type Track = { kind: 'upload-post' | 'bilibili' | 'zernio' | 'bluesky' | 'youtube-direct'; jobId: string; later: boolean }

export type PublishPhase = 'idle' | 'running' | 'waiting' | 'done' | 'partial' | 'failed' | 'scheduled'

export type SettledOutcome = {
  failed: boolean
  scheduled: boolean
  accepted: boolean
  results: PlatformResult[]
  error?: string
}

export const PUBLISHABLE_CATALOG: readonly AuthDialogTarget[] = [
  'bilibili',
  'youtube',
  'tiktok',
  'instagram',
  'x',
  'linkedin',
  'threads',
  'bluesky',
]

export function isNotFound(error: unknown, detail: string): boolean {
  const response = (error as { response?: { status: number; data?: { detail?: string } } })?.response
  return response?.status === 404 && response.data?.detail === detail
}

export function translatedCoverHint(warning?: string | null, detail?: string | null): string | null {
  if (!warning) return null
  const head = t(String(warning))
  if (!detail) return head
  return `${head}：${t(String(detail))}`
}

export function coverPlatform(platforms: string[]): 'bilibili' | 'douyin' {
  if (platforms.includes('bilibili') && platforms.every((p) => p === 'bilibili')) return 'bilibili'
  if (platforms.some((p) => ['tiktok', 'instagram', 'youtube', 'facebook', 'threads', 'pinterest'].includes(p))) {
    return 'douyin'
  }
  return 'bilibili'
}

export function settleJob(
  job: PublishJobView | BilibiliJobView | ZernioPublishJobView | BlueskyPublishJobView | YouTubeDirectPublishJobView,
  later: boolean,
): {
  pending: boolean
  failed: boolean
  scheduled: boolean
  accepted: boolean
  results: PlatformResult[]
  error?: string
} {
  const warning = 'warning' in job && job.warning ? job.warning : undefined
  if (job.status === 'failed') {
    const accepted = Boolean('accepted_post_id' in job && job.accepted_post_id)
    return { pending: false, failed: true, scheduled: false, accepted, results: [], error: job.error }
  }
  if (job.status === 'queued' || job.status === 'running') {
    return { pending: true, failed: false, scheduled: false, accepted: false, results: [] }
  }
  const direct = 'results' in job && job.results ? job.results : []
  if (job.status === 'scheduled') {
    return { pending: false, failed: false, scheduled: true, accepted: true, results: direct, error: warning }
  }
  if (job.status === 'completed') {
    return {
      pending: false,
      failed: direct.some((item) => !item.success && !item.skipped),
      scheduled: later,
      accepted: direct.some((item) => item.success || item.fallback_to_inbox),
      results: direct,
      error: warning,
    }
  }
  if (job.status === 'submitted') {
    const remote = 'remote' in job ? job.remote : undefined
    const results = remote?.results?.length ? remote.results : direct
    if (later) return { pending: false, failed: false, scheduled: true, accepted: true, results, error: warning }
    if (!remote?.final) return { pending: true, failed: false, scheduled: false, accepted: true, results }
    const remoteStatus = 'status' in remote ? remote.status : undefined
    const remoteOk = 'ok' in remote ? remote.ok : undefined
    const remoteFailed = remoteStatus === 'failed'
      || remoteStatus === 'not_found'
      || remoteOk === false
      || results.some((item) => !item.success && !item.skipped)
    const accepted = results.some((item) => item.success || item.fallback_to_inbox)
      || remoteStatus === 'not_found'
    const remoteError = remoteFailed ? (remote.message || undefined) : undefined
    return {
      pending: false,
      failed: remoteFailed,
      scheduled: false,
      accepted,
      results,
      error: remoteError || warning,
    }
  }
  return { pending: true, failed: false, scheduled: false, accepted: false, results: [] }
}

export function defaultWhen(): string {
  const date = new Date()
  date.setDate(date.getDate() + 1)
  date.setHours(9, 0, 0, 0)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`
}

export type BatchScheduleMode = 'fixed' | 'rotating'

export const DEFAULT_ROTATION_SLOTS: readonly string[] = [
  '07:00',
  '10:00',
  '12:30',
  '15:30',
  '18:30',
  '21:00',
]

const SLOT_TIME_RE = /^([01]\d|2[0-3]):([0-5]\d)$/

export function parseSlotTime(raw: string): { hour: number; minute: number } | null {
  const match = SLOT_TIME_RE.exec((raw || '').trim())
  if (!match) return null
  return { hour: Number(match[1]), minute: Number(match[2]) }
}

export interface RotationSlotsValidation {
  ok: boolean
  error?: 'empty' | 'invalid_format' | 'duplicate'
  invalidIndex?: number
  duplicateValue?: string
}

export function validateRotationSlots(slots: string[]): RotationSlotsValidation {
  if (!slots.length) return { ok: false, error: 'empty' }
  const seen = new Set<string>()
  for (let i = 0; i < slots.length; i += 1) {
    const trimmed = (slots[i] || '').trim()
    if (!parseSlotTime(trimmed)) {
      return { ok: false, error: 'invalid_format', invalidIndex: i }
    }
    if (seen.has(trimmed)) {
      return { ok: false, error: 'duplicate', duplicateValue: trimmed }
    }
    seen.add(trimmed)
  }
  return { ok: true }
}

export function toDatetimeLocalValue(isoOrDate: string | Date): string {
  const date = isoOrDate instanceof Date ? isoOrDate : new Date(isoOrDate)
  if (Number.isNaN(date.getTime())) return ''
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`
}

export interface NextMatchingSlotsOptions {
  mode?: BatchScheduleMode
  slotTimes?: readonly string[]
  startSlotOffset?: number
}

export function nextMatchingSlots(
  startRaw: string,
  weekdays: number[],
  count: number,
  options: NextMatchingSlotsOptions = {},
): string[] {
  if (count <= 0 || !weekdays.length) return []
  const base = new Date(startRaw)
  if (Number.isNaN(base.getTime())) return []

  const mode = options.mode ?? 'fixed'
  const parsedSlots: Array<{ hour: number; minute: number }> = []
  let offset = 0
  if (mode === 'rotating') {
    const rawSlots = options.slotTimes ?? DEFAULT_ROTATION_SLOTS
    for (const raw of rawSlots) {
      const parsed = parseSlotTime(raw)
      if (!parsed) return []
      parsedSlots.push(parsed)
    }
    if (!parsedSlots.length) return []
    const rawOffset = options.startSlotOffset ?? 0
    offset = ((rawOffset % parsedSlots.length) + parsedSlots.length) % parsedSlots.length
  }

  const allowed = new Set(weekdays)
  const results: string[] = []
  const cursor = new Date(base)
  const maxDays = Math.max(365, count * 8)

  for (let dayOffset = 0; dayOffset < maxDays && results.length < count; dayOffset += 1) {
    if (allowed.has(cursor.getDay())) {
      if (mode === 'rotating') {
        const slot = parsedSlots[(offset + results.length) % parsedSlots.length]
        const dt = new Date(cursor.getFullYear(), cursor.getMonth(), cursor.getDate(), slot.hour, slot.minute, 0, 0)
        results.push(dt.toISOString())
      } else {
        results.push(cursor.toISOString())
      }
    }
    cursor.setDate(cursor.getDate() + 1)
  }
  return results
}

export interface ResolvedBatchSlot<T> {
  item: T
  key: string
  label: string
  autoIso: string
  overrideRaw?: string
  effectiveIso: string
  isOverridden: boolean
  isInvalid: boolean
}

export function resolveBatchSlots<T>(
  entries: Array<{ item: T; key: string; label: string }>,
  baseIsos: string[],
  overrides: Record<string, string>,
): Array<ResolvedBatchSlot<T>> {
  return entries.map((entry, idx) => {
    const autoIso = baseIsos[idx] || ''
    const overrideRaw = overrides[entry.key]
    const isOverridden = overrideRaw !== undefined && overrideRaw !== ''
    if (isOverridden) {
      const parsed = new Date(overrideRaw)
      const valid = !Number.isNaN(parsed.getTime())
      return {
        ...entry,
        autoIso,
        overrideRaw,
        effectiveIso: valid ? parsed.toISOString() : '',
        isOverridden: true,
        isInvalid: !valid,
      }
    }
    const valid = Boolean(autoIso) && !Number.isNaN(Date.parse(autoIso))
    return {
      ...entry,
      autoIso,
      effectiveIso: valid ? autoIso : '',
      isOverridden: false,
      isInvalid: !valid,
    }
  })
}

export interface BatchSlotIssue {
  key: string
  label: string
  kind: 'invalid' | 'past' | 'too_soon' | 'too_far'
  platforms?: string[]
}

export interface BatchPreflightResult extends PublishPreflightResult {
  slotIssues: BatchSlotIssue[]
  slotIssueByKey: Record<string, BatchSlotIssue>
  invalidRotationSlots?: RotationSlotsValidation
}

export function validateBatchPreflight(input: {
  slots: Array<{ key: string; label: string; effectiveIso: string; isInvalid: boolean }>
  platforms: string[]
  visibility: 'private' | 'public'
  tiktokConsent?: boolean
  bskyConfigured?: boolean
  zernioPlatforms?: string[]
  ytDirectConfigured?: boolean
  capabilities?: CapabilityRegistry
  nowMs?: number
  rotationValidation?: RotationSlotsValidation
}): BatchPreflightResult {
  const nowMs = input.nowMs ?? Date.now()
  const baseCheck = validatePublishDraft({
    platforms: input.platforms,
    visibility: input.visibility,
    when: 'later',
    scheduledAt: input.slots[0]?.effectiveIso || undefined,
    tiktokConsent: input.tiktokConsent,
    bskyConfigured: input.bskyConfigured,
    zernioPlatforms: input.zernioPlatforms,
    ytDirectConfigured: input.ytDirectConfigured,
    capabilities: input.capabilities,
    nowMs,
  })

  const tooSoonMap = new Map<string, number>()
  const tooFarMap = new Map<string, number>()
  const slotIssues: BatchSlotIssue[] = []
  const slotIssueByKey: Record<string, BatchSlotIssue> = {}

  for (const slot of input.slots) {
    if (slot.isInvalid || !slot.effectiveIso) {
      const issue: BatchSlotIssue = { key: slot.key, label: slot.label, kind: 'invalid' }
      slotIssues.push(issue)
      slotIssueByKey[slot.key] = issue
      continue
    }
    const slotMs = Date.parse(slot.effectiveIso)
    if (!Number.isFinite(slotMs) || slotMs <= nowMs) {
      const issue: BatchSlotIssue = { key: slot.key, label: slot.label, kind: 'past' }
      slotIssues.push(issue)
      slotIssueByKey[slot.key] = issue
      continue
    }
    const check = validatePublishDraft({
      platforms: input.platforms,
      visibility: input.visibility,
      when: 'later',
      scheduledAt: slot.effectiveIso,
      tiktokConsent: input.tiktokConsent,
      bskyConfigured: input.bskyConfigured,
      zernioPlatforms: input.zernioPlatforms,
      ytDirectConfigured: input.ytDirectConfigured,
      capabilities: input.capabilities,
      nowMs,
    })
    for (const item of check.scheduleTooSoonPlatforms) {
      tooSoonMap.set(item.platform, item.minLeadSec)
    }
    for (const item of check.scheduleTooFarPlatforms) {
      tooFarMap.set(item.platform, item.maxWindowSec)
    }
    if (check.scheduleTooSoonPlatforms.length > 0) {
      const issue: BatchSlotIssue = {
        key: slot.key,
        label: slot.label,
        kind: 'too_soon',
        platforms: check.scheduleTooSoonPlatforms.map((i) => i.platform),
      }
      slotIssues.push(issue)
      slotIssueByKey[slot.key] = issue
    } else if (check.scheduleTooFarPlatforms.length > 0) {
      const issue: BatchSlotIssue = {
        key: slot.key,
        label: slot.label,
        kind: 'too_far',
        platforms: check.scheduleTooFarPlatforms.map((i) => i.platform),
      }
      slotIssues.push(issue)
      slotIssueByKey[slot.key] = issue
    }
  }

  const scheduleTooSoonPlatforms = Array.from(tooSoonMap.entries()).map(([platform, minLeadSec]) => ({
    platform,
    minLeadSec,
  }))
  const scheduleTooFarPlatforms = Array.from(tooFarMap.entries()).map(([platform, maxWindowSec]) => ({
    platform,
    maxWindowSec,
  }))
  const rotationOk = !input.rotationValidation || input.rotationValidation.ok
  const ok =
    rotationOk
    && baseCheck.privacyBlockedPlatforms.length === 0
    && baseCheck.scheduleUnsupportedPlatforms.length === 0
    && !baseCheck.missingTiktokConsent
    && scheduleTooSoonPlatforms.length === 0
    && scheduleTooFarPlatforms.length === 0
    && slotIssues.length === 0

  return {
    ...baseCheck,
    scheduleTooSoonPlatforms,
    scheduleTooFarPlatforms,
    slotIssues,
    slotIssueByKey,
    invalidRotationSlots: rotationOk ? undefined : input.rotationValidation,
    ok,
  }
}
