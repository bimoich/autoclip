const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { loadTs } = require('./load-ts.cjs')

const root = path.resolve(__dirname, '..')
const src = (...parts) => path.join(root, 'src', ...parts)

test('validatePublishDraft enforces Fail-Closed private allowlist and scheduling windows', () => {
  const { validatePublishDraft, FALLBACK_CAPABILITIES } = loadTs(src('publish/publishCapabilities.ts'), {})
  const nowMs = Date.parse('2026-12-13T10:00:00Z')

  // Private + X/Instagram -> blocked with exact platform list
  const resPrivate = validatePublishDraft({
    platforms: ['youtube', 'x', 'instagram'],
    visibility: 'private',
    when: 'now',
    capabilities: FALLBACK_CAPABILITIES,
    nowMs,
  })
  assert.equal(resPrivate.ok, false)
  assert.deepEqual(Array.from(resPrivate.privacyBlockedPlatforms), ['x', 'instagram'])

  // Private + YouTube/TikTok/Bilibili -> allowed (TikTok Zernio requires consent)
  const resAllowed = validatePublishDraft({
    platforms: ['youtube', 'bilibili'],
    visibility: 'private',
    when: 'now',
    capabilities: FALLBACK_CAPABILITIES,
    nowMs,
  })
  assert.equal(resAllowed.ok, true)
  assert.deepEqual(Array.from(resAllowed.privacyBlockedPlatforms), [])

  // Bilibili schedule < 2h -> scheduleTooSoonPlatforms
  const resSoon = validatePublishDraft({
    platforms: ['bilibili'],
    visibility: 'private',
    when: 'later',
    scheduledAt: '2026-12-13T10:30:00Z',
    capabilities: FALLBACK_CAPABILITIES,
    nowMs,
  })
  assert.equal(resSoon.ok, false)
  assert.equal(resSoon.scheduleTooSoonPlatforms.length, 1)
  assert.equal(resSoon.scheduleTooSoonPlatforms[0].platform, 'bilibili')

  // Zernio schedule > 7d -> scheduleTooFarPlatforms
  const resFar = validatePublishDraft({
    platforms: ['youtube'],
    visibility: 'public',
    when: 'later',
    scheduledAt: '2026-12-25T10:00:00Z',
    zernioPlatforms: ['youtube'],
    capabilities: FALLBACK_CAPABILITIES,
    nowMs,
  })
  assert.equal(resFar.ok, false)
  assert.equal(resFar.scheduleTooFarPlatforms.length, 1)
  assert.equal(resFar.scheduleTooFarPlatforms[0].platform, 'youtube')

  // Direct Bluesky schedule -> scheduleUnsupportedPlatforms
  const resBsky = validatePublishDraft({
    platforms: ['bluesky'],
    visibility: 'public',
    when: 'later',
    scheduledAt: '2026-12-14T10:00:00Z',
    bskyConfigured: true,
    capabilities: FALLBACK_CAPABILITIES,
    nowMs,
  })
  assert.equal(resBsky.ok, false)
  assert.deepEqual(Array.from(resBsky.scheduleUnsupportedPlatforms), ['bluesky'])

  // Zernio TikTok without consent -> missingTiktokConsent
  const resConsent = validatePublishDraft({
    platforms: ['tiktok'],
    visibility: 'private',
    when: 'now',
    zernioPlatforms: ['tiktok'],
    tiktokConsent: false,
    capabilities: FALLBACK_CAPABILITIES,
    nowMs,
  })
  assert.equal(resConsent.ok, false)
  assert.equal(resConsent.needsTiktokConsent, true)
  assert.equal(resConsent.missingTiktokConsent, true)
})

test('StudioPublishPreview, PublishClipPage, and StudioResults wire unified 55/45 composer and BatchScheduleDrawer', () => {
  const previewSrc = fs.readFileSync(src('features/studio/StudioPublishPreview.tsx'), 'utf8')
  const clipPageSrc = fs.readFileSync(src('pages/PublishClipPage.tsx'), 'utf8')
  const resultsSrc = fs.readFileSync(src('features/studio/StudioResults.tsx'), 'utf8')
  const batchSrc = fs.readFileSync(src('features/publish/BatchScheduleDrawer.tsx'), 'utf8')

  assert.ok(previewSrc.includes('studio-publish-grid--split'))
  assert.ok(previewSrc.includes('studio-composer-left-card'))
  assert.ok(previewSrc.includes('studio-publish-panel--sticky'))
  assert.ok(previewSrc.includes('publish.composer.page_title'))
  assert.ok(previewSrc.includes('publish.composer.reuse_rendered_hint'))
  assert.ok(previewSrc.includes('handleDomesticLaunch'))

  assert.ok(clipPageSrc.includes('validatePublishDraft'))
  assert.ok(clipPageSrc.includes('publish.composer.remove_unsupported'))
  assert.ok(clipPageSrc.includes('publish.composer.switch_public'))
  assert.ok(clipPageSrc.includes('connectors.removePlatforms'))
  assert.ok(clipPageSrc.includes('studio-composer-domestic-grid'))

  assert.ok(resultsSrc.includes('BatchScheduleDrawer'))
  assert.ok(resultsSrc.includes('publish.batch.open_btn'))

  assert.ok(batchSrc.includes('publishRecordsApi.batchSchedule'))
  assert.ok(batchSrc.includes('publishRecordsApi.batchScheduleStatus'))
})

test('all 21 locales define publish.composer.* and publish.batch.* keys with valid placeholders', () => {
  const localesDir = src('i18n/locales')
  const files = fs.readdirSync(localesDir).filter((f) => f.endsWith('.json'))
  assert.equal(files.length, 21)
  for (const file of files) {
    const data = JSON.parse(fs.readFileSync(path.join(localesDir, file), 'utf8'))
    assert.ok(data['publish.composer.view_calendar'], `${file} missing view_calendar`)
    assert.ok(data['publish.composer.private_blocked']?.includes('{{platforms}}'), `${file} private_blocked placeholder`)
    assert.ok(data['publish.batch.subtitle']?.includes('{{count}}'), `${file} batch subtitle placeholder`)
    assert.ok(data['publish.batch.progress']?.includes('{{done}}') && data['publish.batch.progress']?.includes('{{total}}'), `${file} batch progress placeholders`)
  }
})

test('nextMatchingSlots handles fixed mode, rotating wrap-around, non-zero offset, weekday filter, and year boundary', () => {
  const {
    nextMatchingSlots,
    validateRotationSlots,
    DEFAULT_ROTATION_SLOTS,
  } = loadTs(src('features/publish/publishHelpers.ts'), {
    '../../i18n': { t: (k) => k },
    '../../publish/publishCapabilities': loadTs(src('publish/publishCapabilities.ts'), {}),
  })

  const fmtLocalHHMM = (iso) => {
    const d = new Date(iso)
    const pad = (n) => String(n).padStart(2, '0')
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
  }

  // Fixed mode preserves startAt hour/minute on matching weekdays
  // 2026-12-28 is Monday (1)
  const fixed = nextMatchingSlots('2026-12-28T09:15', [1, 3, 5], 3, { mode: 'fixed' })
  assert.deepEqual(Array.from(fixed, fmtLocalHHMM), [
    '2026-12-28 09:15',
    '2026-12-30 09:15',
    '2027-01-01 09:15',
  ])

  // Rotating wrap-around (7 clips, 6 slots, every day)
  const rot7 = nextMatchingSlots('2026-12-28T09:00', [0, 1, 2, 3, 4, 5, 6], 7, {
    mode: 'rotating',
    slotTimes: DEFAULT_ROTATION_SLOTS,
    startSlotOffset: 0,
  })
  assert.deepEqual(Array.from(rot7, fmtLocalHHMM), [
    '2026-12-28 07:00',
    '2026-12-29 10:00',
    '2026-12-30 12:30',
    '2026-12-31 15:30',
    '2027-01-01 18:30',
    '2027-01-02 21:00',
    '2027-01-03 07:00',
  ])

  // Non-zero offset (offset 3 -> 15:30 first) + weekday filter (advances per clip, not per calendar day)
  const rotOffset = nextMatchingSlots('2026-12-28T23:45', [1, 3, 5], 4, {
    mode: 'rotating',
    slotTimes: DEFAULT_ROTATION_SLOTS,
    startSlotOffset: 3,
  })
  assert.deepEqual(Array.from(rotOffset, fmtLocalHHMM), [
    '2026-12-28 15:30',
    '2026-12-30 18:30',
    '2027-01-01 21:00',
    '2027-01-04 07:00',
  ])

  // Invalid start or empty weekdays -> []
  assert.deepEqual(Array.from(nextMatchingSlots('not-a-date', [1, 3, 5], 3)), [])
  assert.deepEqual(Array.from(nextMatchingSlots('2026-12-28T09:00', [], 3)), [])

  // Slot validation
  assert.equal(validateRotationSlots([]).error, 'empty')
  assert.equal(validateRotationSlots(['07:00', '25:00']).error, 'invalid_format')
  assert.equal(validateRotationSlots(['07:00', '10:00', '07:00']).error, 'duplicate')
  assert.equal(validateRotationSlots(['07:00', '18:30']).ok, true)
})

test('resolveBatchSlots preserves per-clip overrides across regeneration and validateBatchPreflight catches middle clip issues', () => {
  const caps = loadTs(src('publish/publishCapabilities.ts'), {})
  const {
    nextMatchingSlots,
    resolveBatchSlots,
    validateBatchPreflight,
  } = loadTs(src('features/publish/publishHelpers.ts'), {
    '../../i18n': { t: (k) => k },
    '../../publish/publishCapabilities': caps,
  })

  const entries = [
    { item: { id: 'v1' }, key: 'v1', label: 'Clip A' },
    { item: { id: 'v2' }, key: 'v2', label: 'Clip B' },
    { item: { id: 'v3' }, key: 'v3', label: 'Clip C' },
  ]
  const base1 = nextMatchingSlots('2026-12-28T09:00', [1, 3, 5], 3, { mode: 'fixed' })
  const overrides = { v2: '2026-12-29T14:00' }

  const resolved1 = resolveBatchSlots(entries, base1, overrides)
  assert.equal(resolved1[0].isOverridden, false)
  assert.equal(resolved1[1].isOverridden, true)
  assert.equal(resolved1[1].effectiveIso, new Date('2026-12-29T14:00').toISOString())
  assert.equal(resolved1[2].isOverridden, false)

  // Regenerating base slots keeps override on v2
  const base2 = nextMatchingSlots('2026-12-30T11:00', [1, 3, 5], 3, { mode: 'fixed' })
  const resolved2 = resolveBatchSlots(entries, base2, overrides)
  assert.equal(resolved2[0].effectiveIso, base2[0])
  assert.equal(resolved2[1].effectiveIso, new Date('2026-12-29T14:00').toISOString())

  // Resetting v2 restores autoIso
  const resolvedReset = resolveBatchSlots(entries, base2, {})
  assert.equal(resolvedReset[1].isOverridden, false)
  assert.equal(resolvedReset[1].effectiveIso, base2[1])

  // Preflight: middle clip violates Bilibili 2h lead time while first & last are safe
  const nowMs = Date.parse('2026-12-28T10:00:00Z')
  const preflightTooSoon = validateBatchPreflight({
    slots: [
      { key: 'v1', label: 'Clip A', effectiveIso: '2026-12-29T10:00:00Z', isInvalid: false },
      { key: 'v2', label: 'Clip B', effectiveIso: '2026-12-28T10:30:00Z', isInvalid: false },
      { key: 'v3', label: 'Clip C', effectiveIso: '2026-12-30T10:00:00Z', isInvalid: false },
    ],
    platforms: ['bilibili'],
    visibility: 'public',
    capabilities: caps.FALLBACK_CAPABILITIES,
    nowMs,
  })
  assert.equal(preflightTooSoon.ok, false)
  assert.equal(preflightTooSoon.slotIssues.length, 1)
  assert.equal(preflightTooSoon.slotIssues[0].label, 'Clip B')
  assert.equal(preflightTooSoon.slotIssues[0].kind, 'too_soon')

  // Preflight: past override blocks submit and names the clip
  const preflightPast = validateBatchPreflight({
    slots: [
      { key: 'v1', label: 'Clip A', effectiveIso: '2026-12-29T10:00:00Z', isInvalid: false },
      { key: 'v2', label: 'Clip B', effectiveIso: '2026-12-28T09:00:00Z', isInvalid: false },
    ],
    platforms: ['youtube'],
    visibility: 'public',
    capabilities: caps.FALLBACK_CAPABILITIES,
    nowMs,
  })
  assert.equal(preflightPast.ok, false)
  assert.equal(preflightPast.slotIssueByKey.v2.kind, 'past')
  assert.equal(preflightPast.slotIssueByKey.v2.label, 'Clip B')
})
