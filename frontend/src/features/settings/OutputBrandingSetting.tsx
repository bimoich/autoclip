import { useEffect, useState } from 'react'
import { settingsApi } from '../../services/api'
import { t } from '../../i18n'
import { beginExperience } from '../../analytics/experience'
import { acToast, Btn } from '../../ui'
import AppSwitchRow from './AppSwitchRow'

const DEFAULT_WATERMARK = 'Made with AutoClip'

export function readOutputBranding(): Promise<boolean> {
  return settingsApi.getOutputBranding().then(settings => settings.enabled)
}

export function writeOutputBranding(value: boolean): Promise<boolean> {
  const finish = beginExperience('output_branding_save', { section: 'app', brand_outro_enabled: value })
  return settingsApi.getOutputBranding().then(cur =>
    settingsApi.setOutputBranding({
      enabled: value,
      watermark_enabled: cur.watermark_enabled ?? true,
      watermark_text: cur.watermark_text ?? DEFAULT_WATERMARK,
    }),
  ).then(
    settings => {
      finish('completed', { brand_outro_enabled: settings.enabled })
      return settings.enabled
    },
    error => {
      finish('failed', {}, error)
      throw error
    },
  )
}

export function OutputBrandingSwitch({ label, hint }: { label: string; hint: string }) {
  return <AppSwitchRow label={label} hint={hint} read={readOutputBranding} write={writeOutputBranding} />
}

export default function OutputBrandingSetting() {
  const [wmEnabled, setWmEnabled] = useState(true)
  const [wmText, setWmText] = useState(DEFAULT_WATERMARK)
  const [saving, setSaving] = useState(false)
  const [loaded, setLoaded] = useState(false)

  useEffect(() => {
    let live = true
    settingsApi.getOutputBranding().then(s => {
      if (!live) return
      setWmEnabled(s.watermark_enabled ?? true)
      setWmText(s.watermark_text ?? DEFAULT_WATERMARK)
      setLoaded(true)
    }).catch(() => {
      if (live) setLoaded(true)
    })
    return () => { live = false }
  }, [])

  const saveWatermark = async (nextEnabled: boolean, nextText: string) => {
    setSaving(true)
    try {
      const cur = await settingsApi.getOutputBranding()
      const saved = await settingsApi.setOutputBranding({
        enabled: cur.enabled,
        watermark_enabled: nextEnabled,
        watermark_text: nextText.trim().slice(0, 60),
      })
      setWmEnabled(saved.watermark_enabled ?? nextEnabled)
      setWmText(saved.watermark_text ?? nextText.trim())
      acToast.success(t('已保存'))
    } catch {
      acToast.error(t('保存失败，请稍后重试'))
    } finally {
      setSaving(false)
    }
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
      <OutputBrandingSwitch
        label={t('自动添加品牌片尾')}
        hint={t('默认开启，为自动成片及修改后的导出添加 1.8 秒 AutoClip 动画。关闭后不影响已生成的视频。')}
      />
      <div className="ac-row" style={{ alignItems: 'flex-start', flexDirection: 'column', gap: 10, paddingTop: 10, borderTop: '1px solid var(--ac-line)' }}>
        <div style={{ display: 'flex', width: '100%', alignItems: 'center', justifyContent: 'space-between', gap: 12 }}>
          <div>
            <div style={{ fontWeight: 600, fontSize: 13.5, color: 'var(--ac-ink)' }}>{t('settings.branding.watermark_label')}</div>
            <div style={{ fontSize: 12.5, color: 'var(--ac-muted)', marginTop: 2 }}>{t('settings.branding.watermark_hint')}</div>
          </div>
          <label className="ac-switch">
            <input
              type="checkbox"
              checked={wmEnabled}
              disabled={!loaded || saving}
              aria-label={t('settings.branding.watermark_label')}
              onChange={e => {
                const next = e.target.checked
                setWmEnabled(next)
                void saveWatermark(next, wmText)
              }}
            />
            <span />
          </label>
        </div>
        {wmEnabled && (
          <div style={{ display: 'flex', width: '100%', gap: 8, alignItems: 'center' }}>
            <input
              type="text"
              className="ac-input"
              style={{ flex: 1 }}
              maxLength={60}
              value={wmText}
              disabled={!loaded || saving}
              placeholder={t('settings.branding.watermark_placeholder')}
              aria-label={t('settings.branding.watermark_text_aria')}
              onChange={e => setWmText(e.target.value)}
            />
            <Btn
              size="sm"
              loading={saving}
              disabled={!loaded || saving}
              onClick={() => void saveWatermark(wmEnabled, wmText)}
            >
              {t('保存')}
            </Btn>
          </div>
        )}
      </div>
    </div>
  )
}
