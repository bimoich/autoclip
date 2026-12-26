import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Select } from 'antd'
import { t } from '../../i18n'
import { Btn, Icon, ProgressLine, Segmented, fmtDuration } from '../../ui'
import { projectApi } from '../../services/api'
import { platformLabel, readApiDetail, type PublishVisibility } from '../../publish/uploadPost'
import {
  PlatformAuthDialog,
  PlatformConnectorsDialog,
  type AuthDialogTarget,
} from '../../publish/PlatformConnectors'
import {
  publishRecordsApi,
  type BatchScheduleItemInput,
  type BatchScheduleResponse,
} from '../../publish/publishRecordsApi'
import { resolveChannelForPlatform } from '../../publish/publishCapabilities'
import {
  DEFAULT_ROTATION_SLOTS,
  defaultWhen,
  nextMatchingSlots,
  resolveBatchSlots,
  toDatetimeLocalValue,
  validateBatchPreflight,
  validateRotationSlots,
  type BatchScheduleMode,
} from './publishHelpers'
import { usePublishConnectors } from './usePublishConnectors'
import { exportPoster, studioApi } from '../studio/api'
import { platformLabel as strategyLabel } from '../studio/platformLabel'
import type { Draft, OutputVariant, RenderJob } from '../studio/types'
import '../../styles/publish-calendar.css'

interface BatchScheduleDrawerProps {
  open: boolean
  onClose: () => void
  projectId?: string
  variants?: OutputVariant[]
  drafts?: Draft[]
  jobs?: RenderJob[]
  onScheduled?: () => void
}

const WEEKDAY_OPTIONS = [
  { day: 1, key: 'publish.calendar.mon' },
  { day: 2, key: 'publish.calendar.tue' },
  { day: 3, key: 'publish.calendar.wed' },
  { day: 4, key: 'publish.calendar.thu' },
  { day: 5, key: 'publish.calendar.fri' },
  { day: 6, key: 'publish.calendar.sat' },
  { day: 0, key: 'publish.calendar.sun' },
] as const

function variantSlotKey(v: OutputVariant): string {
  return v.id || `studio-${v.render_job_id}`
}

export default function BatchScheduleDrawer({
  open,
  onClose,
  projectId: initialProjectId,
  variants: providedVariants,
  drafts: providedDrafts,
  jobs: providedJobs,
  onScheduled,
}: BatchScheduleDrawerProps) {
  const navigate = useNavigate()
  const runId = useRef(0)
  const selfManaged = providedVariants === undefined

  const [projectsList, setProjectsList] = useState<Array<{ id: string; name: string }>>([])
  const [activeProjectId, setActiveProjectId] = useState<string>(initialProjectId || '')
  const [loadedVariants, setLoadedVariants] = useState<OutputVariant[]>([])
  const [loadedDrafts, setLoadedDrafts] = useState<Draft[]>([])
  const [loadedJobs, setLoadedJobs] = useState<RenderJob[]>([])
  const [loadingWorkspace, setLoadingWorkspace] = useState(false)

  useEffect(() => {
    if (!open) return
    if (initialProjectId) setActiveProjectId(initialProjectId)
  }, [open, initialProjectId])

  useEffect(() => {
    if (!open || !selfManaged) return
    let cancelled = false
    projectApi.getProjects()
      .then((list) => {
        if (cancelled) return
        const raw = list || []
        const items = raw.map((p) => ({ id: p.id, name: p.name || p.id }))
        setProjectsList(items)
        const best =
          raw.find((p) => p.status === 'completed' && ((p.total_clips || 0) > 0 || (p.settings?.studio_draft_count || 0) > 0 || (p.processing_config?.studio_draft_count || 0) > 0))
          || raw.find((p) => p.status === 'completed')
          || raw[0]
        setActiveProjectId((cur) => cur || initialProjectId || best?.id || '')
      })
      .catch(() => { /* ignore transient list load failure */ })
    return () => { cancelled = true }
  }, [open, selfManaged, initialProjectId])

  useEffect(() => {
    if (!open || !selfManaged || !activeProjectId) return
    let cancelled = false
    setLoadingWorkspace(true)
    studioApi.get(activeProjectId)
      .then((ws) => {
        if (cancelled) return
        setLoadedVariants(ws.output_variants || [])
        setLoadedDrafts(ws.drafts || [])
        setLoadedJobs(ws.jobs || [])
      })
      .catch(() => {
        if (!cancelled) {
          setLoadedVariants([])
          setLoadedDrafts([])
          setLoadedJobs([])
        }
      })
      .finally(() => {
        if (!cancelled) setLoadingWorkspace(false)
      })
    return () => { cancelled = true }
  }, [open, selfManaged, activeProjectId])

  const projectId = activeProjectId || initialProjectId || ''
  const variants = selfManaged ? loadedVariants : providedVariants
  const drafts = selfManaged ? loadedDrafts : (providedDrafts || [])
  const jobs = selfManaged ? loadedJobs : (providedJobs || [])

  const completedVariants = useMemo(
    () => variants.filter((v) => v.status === 'completed' && v.render_job_id),
    [variants],
  )

  const [checkedIds, setCheckedIds] = useState<string[]>([])
  const [visibility, setVisibility] = useState<PublishVisibility>('private')
  const [scheduleMode, setScheduleMode] = useState<BatchScheduleMode>('fixed')
  const [rotationSlots, setRotationSlots] = useState<string[]>(() => [...DEFAULT_ROTATION_SLOTS])
  const [startSlotOffset, setStartSlotOffset] = useState(0)
  const [slotOverrides, setSlotOverrides] = useState<Record<string, string>>({})
  const [startAt, setStartAt] = useState(defaultWhen)
  const [selectedWeekdays, setSelectedWeekdays] = useState<number[]>([1, 3, 5])
  const [tiktokConsent, setTiktokConsent] = useState(false)
  const [authDialogTarget, setAuthDialogTarget] = useState<AuthDialogTarget | null>(null)
  const [connectorsOpen, setConnectorsOpen] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [batchState, setBatchState] = useState<BatchScheduleResponse | null>(null)

  const initializedKeyRef = useRef<string>('')
  useEffect(() => {
    if (!open) {
      initializedKeyRef.current = ''
      runId.current += 1
      return
    }
    const initKey = `${projectId}:${completedVariants.length > 0 ? 'ready' : 'empty'}`
    if (initializedKeyRef.current === initKey) return
    initializedKeyRef.current = initKey
    setCheckedIds(completedVariants.map((v) => v.id))
    setError(null)
    setBatchState(null)
    setSlotOverrides({})
  }, [open, projectId, completedVariants])

  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (
        e.key === 'Escape'
        && !submitting
        && !authDialogTarget
        && !connectorsOpen
        && !document.querySelector('.ac-dialog[aria-modal="true"]')
      ) {
        onClose()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, submitting, authDialogTarget, connectorsOpen, onClose])

  const handleLoadError = useCallback((msg: string) => setError(msg), [])
  const handleClearError = useCallback(() => setError(null), [])

  const connectors = usePublishConnectors({
    projectId,
    clipId: completedVariants[0]?.render_job_id ? `studio-${completedVariants[0].render_job_id}` : '',
    embedded: true,
    runId,
    onLoadError: handleLoadError,
    onClearError: handleClearError,
    onOpenAuthDialog: setAuthDialogTarget,
  })

  const selectedVariants = useMemo(
    () => completedVariants.filter((v) => checkedIds.includes(v.id)),
    [completedVariants, checkedIds],
  )

  const rotationValidation = useMemo(
    () => (scheduleMode === 'rotating' ? validateRotationSlots(rotationSlots) : { ok: true }),
    [scheduleMode, rotationSlots],
  )

  const safeOffset = rotationSlots.length > 0 ? Math.min(startSlotOffset, rotationSlots.length - 1) : 0

  const scheduleSlots = useMemo(() => {
    const isos = nextMatchingSlots(startAt, selectedWeekdays, selectedVariants.length, {
      mode: scheduleMode,
      slotTimes: rotationSlots,
      startSlotOffset: safeOffset,
    })
    const entries = selectedVariants.map((variant, idx) => {
      const draft = drafts.find((d) => d.id === variant.draft_id)
      const label = variant.post?.title || draft?.title || `#${idx + 1}`
      return { item: variant, key: variantSlotKey(variant), label }
    })
    return resolveBatchSlots(entries, isos, slotOverrides)
  }, [selectedVariants, drafts, startAt, selectedWeekdays, scheduleMode, rotationSlots, safeOffset, slotOverrides])

  const preflight = useMemo(
    () =>
      validateBatchPreflight({
        slots: scheduleSlots,
        platforms: connectors.selected,
        visibility,
        tiktokConsent,
        bskyConfigured: connectors.bskyConfigured,
        zernioPlatforms: connectors.zernioPlatforms,
        ytDirectConfigured: connectors.ytDirectConfigured,
        capabilities: connectors.capabilities,
        rotationValidation,
      }),
    [
      scheduleSlots,
      connectors.selected,
      connectors.bskyConfigured,
      connectors.zernioPlatforms,
      connectors.ytDirectConfigured,
      connectors.capabilities,
      visibility,
      tiktokConsent,
      rotationValidation,
    ],
  )

  const toggleVariant = (id: string) => {
    setCheckedIds((cur) => (cur.includes(id) ? cur.filter((x) => x !== id) : [...cur, id]))
  }

  const toggleWeekday = (day: number) => {
    setSelectedWeekdays((cur) => {
      if (cur.includes(day)) {
        return cur.length > 1 ? cur.filter((d) => d !== day) : cur
      }
      return [...cur, day]
    })
  }

  const handleSubmit = async () => {
    if (submitting || !projectId || !selectedVariants.length || !connectors.selected.length || !preflight.ok) return
    setSubmitting(true)
    setError(null)
    try {
      const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'
      const items: BatchScheduleItemInput[] = []
      const byChannel = new Map<string, string[]>()
      for (const plat of connectors.selected) {
        const ch = resolveChannelForPlatform(plat, {
          bskyConfigured: connectors.bskyConfigured,
          zernioPlatforms: connectors.zernioPlatforms,
          ytDirectConfigured: connectors.ytDirectConfigured,
        })
        byChannel.set(ch, [...(byChannel.get(ch) || []), plat])
      }

      for (const { item: variant, effectiveIso: scheduledIso } of scheduleSlots) {
        const draft = drafts.find((d) => d.id === variant.draft_id)
        const job = jobs.find((j) => j.job_id === variant.render_job_id)
        const title = variant.post?.title || draft?.title || job?.title || ''
        const descParts = [
          variant.post?.description || '',
          (variant.post?.tags || []).map((tag) => `#${tag}`).join(' '),
        ].filter(Boolean)
        const aspect = job?.result?.width && job?.result?.height
          ? (job.result.width > job.result.height ? '16:9' : job.result.width < job.result.height ? '9:16' : '1:1')
          : undefined

        for (const [channel, platforms] of byChannel.entries()) {
          items.push({
            project_id: projectId,
            clip_id: `studio-${variant.render_job_id}`,
            output_variant_id: variant.id,
            channel,
            platforms,
            visibility,
            scheduled_date: scheduledIso,
            timezone: tz,
            title,
            description: descParts.join('\n\n'),
            user: channel === 'upload_post' ? connectors.user : undefined,
            aspect,
            tiktok_consent: tiktokConsent,
            tid: channel === 'bilibili' ? connectors.biliTid : undefined,
            extra: channel === 'youtube_direct' && connectors.ytChannelId
              ? { youtube_channel_id: connectors.ytChannelId }
              : undefined,
          })
        }
      }

      const session = ++runId.current
      const started = await publishRecordsApi.batchSchedule(items)
      if (runId.current !== session) return
      setBatchState(started)
      onScheduled?.()

      let latest = started
      for (let i = 0; i < 300; i += 1) {
        if (runId.current !== session) break
        if (latest.status === 'completed' || latest.status === 'partial' || latest.status === 'failed') break
        await new Promise((resolve) => window.setTimeout(resolve, 1500))
        if (runId.current !== session) break
        latest = await publishRecordsApi.batchScheduleStatus(started.batch_id)
        if (runId.current !== session) break
        setBatchState(latest)
      }
      if (runId.current === session) onScheduled?.()
    } catch (err) {
      setError(readApiDetail(err, t('publish.batch.submit_failed')))
    } finally {
      setSubmitting(false)
    }
  }

  if (!open) return null

  const doneCount = (batchState?.completed || 0) + (batchState?.failed || 0)
  const percent = batchState?.total ? Math.round((doneCount / batchState.total) * 100) : 0
  const localTz = Intl.DateTimeFormat().resolvedOptions().timeZone || 'Local'

  return (
    <>
      <div className="ac-batch-backdrop" role="presentation" onClick={() => { if (!submitting) onClose() }}>
        <aside
          className="ac-batch-modal"
          role="dialog"
          aria-modal="true"
          aria-label={t('publish.batch.title')}
          onClick={(e) => e.stopPropagation()}
        >
          <div className="ac-batch-head">
            <div className="ac-batch-head-left">
              <h2>{t('publish.batch.title')}</h2>
              <span className="ac-batch-meta-pill">
                {t('publish.batch.subtitle', { count: selectedVariants.length })}
              </span>
            </div>
            <button
              type="button"
              className="ac-cal-btn ac-cal-btn--icon"
              disabled={submitting}
              onClick={onClose}
              aria-label={t('关闭')}
            >
              ✕
            </button>
          </div>

          <div className="ac-batch-body">
            <div className="ac-batch-grid">
              <section className="ac-batch-col">
              {selfManaged && projectsList.length > 0 && (
                <div className="ac-batch-field">
                  <div className="ac-batch-sec-head">
                    <span className="ac-batch-sec-title">{t('publish.calendar.project')}</span>
                  </div>
                  <Select
                    className="ac-cal-select"
                    popupClassName="ac-cal-select-popup"
                    popupMatchSelectWidth={false}
                    style={{ width: '100%' }}
                    aria-label={t('publish.calendar.project')}
                    value={activeProjectId}
                    disabled={submitting}
                    suffixIcon={<Icon.ChevronDown size={14} />}
                    onChange={(val) => setActiveProjectId(val)}
                    options={projectsList.map((p) => ({ value: p.id, label: p.name }))}
                  />
                </div>
              )}

              <div className="ac-batch-sec-head">
                <span className="ac-batch-sec-title">{t('publish.batch.select_variants')}</span>
                <span className="ac-batch-sec-hint">{selectedVariants.length} / {completedVariants.length}</span>
              </div>
              {loadingWorkspace ? (
                <p className="ac-batch-sec-hint" style={{ margin: '12px 0' }}>{t('还在处理中')}</p>
              ) : completedVariants.length === 0 ? (
                <p className="ac-batch-sec-hint" style={{ margin: '12px 0' }}>{t('暂时没有可用成片')}</p>
              ) : (
                <div className="ac-batch-var-list">
                  {completedVariants.map((v) => {
                    const draft = drafts.find((d) => d.id === v.draft_id)
                    const job = jobs.find((j) => j.job_id === v.render_job_id)
                    const checked = checkedIds.includes(v.id)
                    const key = variantSlotKey(v)
                    const slot = scheduleSlots.find((s) => s.key === key)
                    const slotIssue = slot ? preflight.slotIssueByKey[slot.key] : undefined
                    const thumbUrl = v.cover ? studioApi.variantCover(projectId, v.id) : (job ? exportPoster(projectId, job) : '')
                    const dur = job?.result?.duration ? fmtDuration(job.result.duration) : ''
                    const aspectTag = job?.result?.width && job?.result?.height
                      ? (job.result.width > job.result.height ? '16:9' : job.result.width < job.result.height ? '9:16' : '1:1')
                      : ''
                    const rawLabel = (!v.strategy_id || v.strategy_id === 'original') ? '' : strategyLabel(v.strategy_id)
                    const variantLabel = (!rawLabel || rawLabel === t('所选平台')) ? aspectTag : rawLabel
                    const inputVal = slot
                      ? (slot.isOverridden ? (slot.overrideRaw || '') : toDatetimeLocalValue(slot.autoIso))
                      : ''
                    return (
                      <div
                        key={v.id}
                        className={`ac-batch-var-item${checked ? ' is-checked' : ''}`}
                        onClick={() => { if (!submitting) toggleVariant(v.id) }}
                      >
                        <button
                          type="button"
                          className={`ac-batch-chk${checked ? ' is-checked' : ''}`}
                          aria-pressed={checked}
                          aria-label={v.post?.title || draft?.title || variantLabel || t('成片')}
                          disabled={submitting}
                          onClick={(e) => {
                            e.stopPropagation()
                            toggleVariant(v.id)
                          }}
                        >
                          {checked ? '✓' : ''}
                        </button>
                        <span className="ac-batch-thumb">
                          {thumbUrl ? <img src={thumbUrl} alt="" onError={(e) => { e.currentTarget.style.display = 'none' }} /> : null}
                        </span>
                        <span className="ac-batch-var-info">
                          <span className="ac-batch-var-name">
                            {v.post?.title || draft?.title || variantLabel || t('成片')}
                          </span>
                          <span className="ac-batch-var-meta">
                            {[variantLabel, dur].filter(Boolean).join(' · ')}
                          </span>
                        </span>
                        {slot ? (
                          <div className="ac-batch-slot-ctrl" onClick={(e) => e.stopPropagation()}>
                            <div className="ac-batch-slot-row">
                              <input
                                type="datetime-local"
                                className={`ac-batch-slot-input${slot.isOverridden ? ' is-overridden' : ''}${slotIssue ? ' is-invalid' : ''}`}
                                aria-label={t('publish.batch.override_slot_aria', { clip: slot.label })}
                                value={inputVal}
                                disabled={submitting}
                                onChange={(e) => {
                                  const val = e.target.value
                                  setSlotOverrides((cur) => ({ ...cur, [key]: val }))
                                }}
                              />
                              {slot.isOverridden && (
                                <button
                                  type="button"
                                  className="ac-batch-slot-reset"
                                  disabled={submitting}
                                  title={t('publish.batch.reset_override')}
                                  onClick={() => {
                                    setSlotOverrides((cur) => {
                                      const next = { ...cur }
                                      delete next[key]
                                      return next
                                    })
                                  }}
                                >
                                  {t('publish.batch.reset_override')}
                                </button>
                              )}
                            </div>
                            {slotIssue && (
                              <span className="ac-batch-slot-err">
                                {slotIssue.kind === 'past'
                                  ? t('publish.batch.slot_past_inline')
                                  : slotIssue.kind === 'invalid'
                                    ? t('publish.batch.slot_invalid_inline')
                                    : slotIssue.kind === 'too_soon'
                                      ? t('publish.batch.slot_too_soon_inline')
                                      : t('publish.batch.slot_too_far_inline')}
                              </span>
                            )}
                          </div>
                        ) : (
                          <span className="ac-batch-slot-pill">—</span>
                        )}
                      </div>
                    )
                  })}
                </div>
              )}
            </section>

            <section className="ac-batch-col ac-batch-cfg">
              <div className="ac-batch-field">
                <div className="ac-batch-sec-head">
                  <span className="ac-batch-sec-title">{t('publish.batch.weekdays_label')}</span>
                  <span className="ac-batch-sec-hint">{localTz}</span>
                </div>
                <div className="ac-batch-days">
                  {WEEKDAY_OPTIONS.map((item) => {
                    const active = selectedWeekdays.includes(item.day)
                    return (
                      <button
                        key={item.day}
                        type="button"
                        className={`ac-batch-day-pill${active ? ' is-on' : ''}`}
                        disabled={submitting}
                        onClick={() => toggleWeekday(item.day)}
                      >
                        {t(item.key)}
                      </button>
                    )
                  })}
                </div>
              </div>

              <div className="ac-batch-field">
                <div className="ac-batch-seg-row">
                  <span className="ac-batch-sec-title">{t('publish.batch.schedule_mode')}</span>
                  <Segmented
                    size="sm"
                    ariaLabel={t('publish.batch.schedule_mode')}
                    value={scheduleMode}
                    onChange={setScheduleMode}
                    options={[
                      { value: 'fixed', label: t('publish.batch.mode_fixed') },
                      { value: 'rotating', label: t('publish.batch.mode_rotating') },
                    ]}
                  />
                </div>
              </div>

              {scheduleMode === 'rotating' && (
                <>
                  <div className="ac-batch-field">
                    <div className="ac-batch-sec-head">
                      <span className="ac-batch-sec-title">{t('publish.batch.rotation_slots')}</span>
                      <Btn
                        size="sm"
                        variant="text"
                        disabled={submitting}
                        onClick={() => setRotationSlots((cur) => [...cur, '12:00'])}
                      >
                        + {t('publish.batch.add_slot')}
                      </Btn>
                    </div>
                    <div className="ac-batch-rot-list">
                      {rotationSlots.map((slotVal, idx) => (
                        <span key={idx} className="ac-batch-rot-chip">
                          <input
                            type="text"
                            className="ac-batch-rot-input"
                            aria-label={t('publish.batch.slot_index_aria', { index: idx + 1 })}
                            value={slotVal}
                            placeholder="HH:MM"
                            disabled={submitting}
                            onChange={(e) => {
                              const nextVal = e.target.value
                              setRotationSlots((cur) => cur.map((s, i) => (i === idx ? nextVal : s)))
                            }}
                          />
                          {rotationSlots.length > 1 && (
                            <button
                              type="button"
                              className="ac-batch-rot-rm"
                              disabled={submitting}
                              aria-label={t('publish.batch.remove_slot')}
                              onClick={() => {
                                setRotationSlots((cur) => {
                                  if (cur.length <= 1) return cur
                                  const next = cur.filter((_, i) => i !== idx)
                                  setStartSlotOffset((off) => Math.min(off, next.length - 1))
                                  return next
                                })
                              }}
                            >
                              ×
                            </button>
                          )}
                        </span>
                      ))}
                    </div>
                    {!rotationValidation.ok && (
                      <span className="ac-batch-slot-err" role="alert">
                        {rotationValidation.error === 'duplicate'
                          ? t('publish.batch.slot_duplicate', { time: rotationValidation.duplicateValue || '' })
                          : t('publish.batch.slot_format_invalid')}
                      </span>
                    )}
                  </div>

                  <div className="ac-batch-field">
                    <div className="ac-batch-sec-head">
                      <span className="ac-batch-sec-title">{t('publish.batch.start_slot_label')}</span>
                    </div>
                    <Select
                      className="ac-cal-select"
                      popupClassName="ac-cal-select-popup"
                      popupMatchSelectWidth={false}
                      style={{ width: '100%' }}
                      aria-label={t('publish.batch.start_slot_label')}
                      value={safeOffset}
                      disabled={submitting}
                      suffixIcon={<Icon.ChevronDown size={14} />}
                      onChange={(val) => setStartSlotOffset(val)}
                      options={rotationSlots.map((s, idx) => ({
                        value: idx,
                        label: `${idx + 1}. ${s}`,
                      }))}
                    />
                  </div>
                </>
              )}

              <div className="ac-batch-field">
                <div className="ac-batch-sec-head">
                  <span className="ac-batch-sec-title">{t('publish.batch.start_time')}</span>
                </div>
                <input
                  className="ac-input ac-batch-datetime"
                  type="datetime-local"
                  aria-label={t('publish.batch.start_time')}
                  value={startAt}
                  disabled={submitting}
                  onChange={(e) => setStartAt(e.target.value)}
                />
              </div>

              <div className="ac-batch-field">
                <div className="ac-batch-seg-row">
                  <span className="ac-batch-sec-title">{t('可见范围')}</span>
                  <Segmented
                    size="sm"
                    ariaLabel={t('可见范围')}
                    value={visibility}
                    onChange={setVisibility}
                    options={[{ value: 'private', label: t('仅自己') }, { value: 'public', label: t('公开') }]}
                  />
                </div>
                {visibility === 'private' && selectedVariants.length > 0 && (
                  <div className="ac-batch-warn-note" role="status" style={{ marginTop: 6 }}>
                    {t('publish.batch.private_schedule_warning')}
                  </div>
                )}
              </div>

              <div className="ac-batch-field">
                <div className="ac-batch-sec-head">
                  <span className="ac-batch-sec-title">{t('选择要发布的平台')}</span>
                  <Btn size="sm" variant="text" onClick={() => setConnectorsOpen(true)}>
                    {t('publish.connectors.manage_accounts')}
                  </Btn>
                </div>
                <div className="ac-dest-pills" role="group" aria-label={t('选择要发布的平台')}>
                  {connectors.allCatalogPlatforms.map((p) => {
                    const isConnected = connectors.destinationSet.has(p)
                    const isSelected = connectors.selected.includes(p)
                    const isConflict = isSelected && preflight.privacyBlockedPlatforms.includes(p)
                    return (
                      <button
                        key={p}
                        type="button"
                        className={`ac-dest-pill${isConnected ? '' : ' ac-dest-pill--unconnected'}${isConflict ? ' ac-dest-pill--conflict' : ''}`}
                        aria-pressed={isConnected ? isSelected : undefined}
                        onClick={() => connectors.toggle(p)}
                        disabled={submitting}
                      >
                        {isConnected ? <i className="ac-dot ac-dot--ok" aria-hidden /> : <span aria-hidden>+</span>}
                        <span>{platformLabel(p)}</span>
                      </button>
                    )
                  })}
                </div>
              </div>

              {connectors.selected.includes('youtube') && connectors.ytDirectConfigured && connectors.ytDirectChannels.length > 0 && (
                <div className="ac-batch-field">
                  <div className="ac-batch-sec-head">
                    <span className="ac-batch-sec-title">{t('publish.connectors.yt_channel_select_label')}</span>
                  </div>
                  <Select
                    className="ac-cal-select"
                    popupClassName="ac-cal-select-popup"
                    popupMatchSelectWidth={false}
                    style={{ width: '100%' }}
                    aria-label={t('publish.connectors.yt_channel_select_label')}
                    value={connectors.ytChannelId}
                    disabled={submitting}
                    suffixIcon={<Icon.ChevronDown size={14} />}
                    onChange={(val) => connectors.setYtChannelId(val)}
                    options={connectors.ytDirectChannels.map((ch) => ({
                      value: ch.channel_id,
                      label: ch.channel_title || ch.channel_id,
                    }))}
                  />
                </div>
              )}

              {preflight.needsTiktokConsent && (
                <label className="studio-branding-option">
                  <input
                    type="checkbox"
                    checked={tiktokConsent}
                    disabled={submitting}
                    onChange={(e) => setTiktokConsent(e.target.checked)}
                  />
                  <span>{t('publish.connectors.tiktok_consent_label')}</span>
                </label>
              )}

              {!preflight.ok && (
                <div className="publish-preflight-alert" role="alert">
                  {preflight.privacyBlockedPlatforms.length > 0 && (
                    <div className="publish-preflight-item">
                      <p>
                        {t('publish.composer.private_blocked', {
                          platforms: preflight.privacyBlockedPlatforms.map(platformLabel).join(' · '),
                        })}
                      </p>
                      <div className="publish-preflight-actions">
                        <Btn size="sm" onClick={() => connectors.removePlatforms(preflight.privacyBlockedPlatforms)}>
                          {t('publish.composer.remove_unsupported')}
                        </Btn>
                        <Btn size="sm" variant="cta" onClick={() => setVisibility('public')}>
                          {t('publish.composer.switch_public')}
                        </Btn>
                      </div>
                    </div>
                  )}
                  {preflight.scheduleUnsupportedPlatforms.length > 0 && (
                    <div className="publish-preflight-item">
                      <p>
                        {t('publish.composer.schedule_unsupported', {
                          platforms: preflight.scheduleUnsupportedPlatforms.map(platformLabel).join(' · '),
                        })}
                      </p>
                    </div>
                  )}
                  {preflight.slotIssues.map((issue) => (
                    <div key={issue.key} className="publish-preflight-item">
                      <p>
                        {issue.kind === 'past'
                          ? t('publish.batch.clip_slot_past', { clip: issue.label })
                          : issue.kind === 'invalid'
                            ? t('publish.batch.clip_slot_invalid', { clip: issue.label })
                            : issue.kind === 'too_soon'
                              ? t('publish.batch.clip_slot_too_soon', {
                                  clip: issue.label,
                                  platforms: (issue.platforms || []).map(platformLabel).join(' · '),
                                })
                              : t('publish.batch.clip_slot_too_far', {
                                  clip: issue.label,
                                  platforms: (issue.platforms || []).map(platformLabel).join(' · '),
                                })}
                      </p>
                    </div>
                  ))}
                  {preflight.slotIssues.length === 0 && preflight.scheduleTooSoonPlatforms.length > 0 && (
                    <div className="publish-preflight-item">
                      <p>
                        {t('publish.composer.schedule_too_soon', {
                          platforms: preflight.scheduleTooSoonPlatforms.map((i) => platformLabel(i.platform)).join(' · '),
                        })}
                      </p>
                    </div>
                  )}
                  {preflight.slotIssues.length === 0 && preflight.scheduleTooFarPlatforms.length > 0 && (
                    <div className="publish-preflight-item">
                      <p>
                        {t('publish.composer.schedule_too_far', {
                          platforms: preflight.scheduleTooFarPlatforms.map((i) => platformLabel(i.platform)).join(' · '),
                        })}
                      </p>
                    </div>
                  )}
                </div>
              )}

              {batchState ? (
                <div className="ac-batch-queue-note" role="status">
                  <ProgressLine percent={percent} />
                  <p style={{ margin: '8px 0 0' }}>
                    {t('publish.batch.progress', { done: doneCount, total: batchState.total })}
                  </p>
                </div>
              ) : connectors.selected.length === 0 ? (
                <div className="ac-batch-warn-note" role="status">
                  {t('publish.batch.select_platform_hint')}
                </div>
              ) : (
                <div className="ac-batch-queue-note">
                  {t('publish.batch.persistent_note')}
                </div>
              )}

              {error && <p role="alert" style={{ color: 'var(--ac-error)', fontSize: 13, margin: 0 }}>{error}</p>}
            </section>
          </div>
          </div>

          <div className="ac-batch-foot">
            <span className="ac-batch-foot-summary">
              {t('publish.batch.subtitle', { count: selectedVariants.length })}
            </span>
            <div className="ac-batch-foot-actions">
              <Btn size="sm" disabled={submitting} onClick={onClose}>{t('关闭')}</Btn>
              {batchState ? (
                <Btn
                  variant="cta"
                  onClick={() => {
                    onClose()
                    navigate(`/calendar?project_id=${encodeURIComponent(projectId)}`)
                  }}
                >
                  {t('publish.composer.view_calendar')}
                </Btn>
              ) : (
                <Btn
                  variant="cta"
                  loading={submitting}
                  disabled={!projectId || !selectedVariants.length || !connectors.selected.length || !preflight.ok}
                  onClick={() => void handleSubmit()}
                >
                  {t('publish.batch.submit', { count: selectedVariants.length })}
                </Btn>
              )}
            </div>
          </div>
        </aside>
      </div>

      <PlatformAuthDialog
        open={authDialogTarget !== null}
        platform={authDialogTarget}
        overview={connectors.overview}
        onClose={() => setAuthDialogTarget(null)}
        onAuthorized={connectors.handleAuthorized}
      />
      <PlatformConnectorsDialog
        open={connectorsOpen}
        onClose={() => setConnectorsOpen(false)}
        onAuthorized={connectors.handleAuthorized}
      />
    </>
  )
}
