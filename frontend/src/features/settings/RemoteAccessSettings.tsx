import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { t } from '../../i18n'
import api from '../../services/api'
import { Btn, Row, Section, Segmented, acToast } from '../../ui'

interface RemoteAccessConfig {
  enabled: boolean
  port: number
  allowed_hosts: string[]
  public_url: string
  has_token: boolean
  token_masked: string
  pairing_url: string
  qr_image: string
  restart_required: boolean
}

export default function RemoteAccessSettings() {
  useTranslation()
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [rotating, setRotating] = useState(false)
  const [enabled, setEnabled] = useState(false)
  const [publicUrl, setPublicUrl] = useState('')
  const [port, setPort] = useState(8000)
  const [hasToken, setHasToken] = useState(false)
  const [pairingUrl, setPairingUrl] = useState('')
  const [qrImage, setQrImage] = useState('')
  const [restartRequired, setRestartRequired] = useState(false)

  const applyConfig = (cfg: RemoteAccessConfig) => {
    setEnabled(Boolean(cfg.enabled))
    setPublicUrl(cfg.public_url || '')
    setPort(Number(cfg.port) || 8000)
    setHasToken(Boolean(cfg.has_token))
    setPairingUrl(cfg.pairing_url || '')
    setQrImage(cfg.qr_image || '')
    setRestartRequired(Boolean(cfg.restart_required))
  }

  useEffect(() => {
    let active = true
    api
      .get('/remote-access/config')
      .then((res) => {
        if (active && res) applyConfig(res as unknown as RemoteAccessConfig)
      })
      .catch(() => undefined)
      .finally(() => {
        if (active) setLoading(false)
      })
    return () => {
      active = false
    }
  }, [])

  const handleSave = async () => {
    setSaving(true)
    try {
      const normalizedPort = Math.min(65535, Math.max(1024, Math.floor(Number(port) || 8000)))
      const res = (await api.put('/remote-access/config', {
        enabled,
        port: normalizedPort,
        public_url: publicUrl.trim(),
      })) as unknown as RemoteAccessConfig
      applyConfig(res)
      acToast.success(t('settings.remote.saved'))
    } catch {
      acToast.error(t('settings.remote.save_failed'))
    } finally {
      setSaving(false)
    }
  }

  const handleRotateToken = async () => {
    setRotating(true)
    try {
      const res = (await api.put('/remote-access/config', {
        rotate_token: true,
      })) as unknown as RemoteAccessConfig
      applyConfig(res)
      acToast.success(t('settings.remote.rotated'))
    } catch {
      acToast.error(t('settings.remote.save_failed'))
    } finally {
      setRotating(false)
    }
  }

  const handleCopyPairingUrl = async () => {
    if (!pairingUrl) return
    try {
      await navigator.clipboard.writeText(pairingUrl)
      acToast.success(t('settings.remote.copied'))
    } catch {
      acToast.error(t('settings.remote.copy_failed'))
    }
  }

  return (
    <Section title={t('settings.remote.title')} description={t('settings.remote.desc')}>
      <div className="ac-rows">
        <Row label={t('settings.remote.enable')} hint={t('settings.remote.enable_hint')}>
          <Segmented
            size="sm"
            ariaLabel={t('settings.remote.enable')}
            value={enabled ? 'on' : 'off'}
            onChange={(v) => setEnabled(v === 'on')}
            options={[
              { value: 'off', label: t('关闭') },
              { value: 'on', label: t('开启') },
            ]}
          />
        </Row>
        <Row label={t('settings.remote.public_url')} hint={t('settings.remote.public_url_hint')} wide>
          <input
            className="ac-input ac-input--mono"
            type="url"
            placeholder="https://autoclip.example.com"
            value={publicUrl}
            onChange={(e) => setPublicUrl(e.target.value)}
            disabled={loading}
          />
        </Row>
        <Row label={t('settings.remote.port')} hint={t('settings.remote.port_hint')}>
          <input
            className="ac-input ac-input--mono"
            type="number"
            min={1024}
            max={65535}
            style={{ width: 112 }}
            value={port}
            onChange={(e) => setPort(Number(e.target.value) || 8000)}
            disabled={loading}
          />
        </Row>
      </div>

      <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginTop: 16, flexWrap: 'wrap' }}>
        <Btn variant="cta" size="sm" loading={saving} disabled={loading} onClick={() => void handleSave()}>
          {t('settings.remote.save')}
        </Btn>
        {hasToken && (
          <Btn size="sm" loading={rotating} disabled={loading} onClick={() => void handleRotateToken()}>
            {t('settings.remote.rotate_token')}
          </Btn>
        )}
      </div>

      {enabled && pairingUrl && (
        <div
          style={{
            marginTop: 20,
            padding: 16,
            borderRadius: 14,
            border: '1px solid var(--ac-line)',
            background: 'var(--ac-card)',
            display: 'flex',
            alignItems: 'center',
            gap: 20,
            flexWrap: 'wrap',
          }}
        >
          {qrImage && (
            <img
              src={qrImage}
              alt={t('settings.remote.qr_alt')}
              width={160}
              height={160}
              style={{
                borderRadius: 10,
                border: '1px solid var(--ac-line)',
                background: '#ffffff',
                padding: 6,
                flex: '0 0 auto',
              }}
            />
          )}
          <div style={{ minWidth: 0, flex: 1 }}>
            <div style={{ fontSize: 14, fontWeight: 500, color: 'var(--ac-ink)' }}>
              {t('settings.remote.pair_title')}
            </div>
            <p className="ac-hint" style={{ marginTop: 4 }}>
              {t('settings.remote.pair_hint')}
            </p>
            <div style={{ marginTop: 12 }}>
              <Btn size="sm" onClick={() => void handleCopyPairingUrl()}>
                {t('settings.remote.copy_link')}
              </Btn>
            </div>
            <p className="ac-hint" style={{ marginTop: 10 }}>
              {restartRequired ? t('settings.remote.restart_required') : t('settings.remote.restart_hint')}
            </p>
          </div>
        </div>
      )}
    </Section>
  )
}
