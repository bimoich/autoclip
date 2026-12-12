import React, { useEffect, useRef, useState } from 'react'
import { t } from '../i18n'
import { Btn, StatusDot, acToast } from '../ui'
import { openExternalLink } from '../utils/externalLinks'
import { connectorsApi, notifyConnectorsChanged, type ConnectorsOverview } from './connectorsApi'
import { readApiDetail } from './uploadPost'

export const YouTubeAuthPanel: React.FC<{
  channel?: ConnectorsOverview['channels']['youtube_direct']
  error: string | null
  setError: (msg: string | null) => void
  refreshOverview: () => Promise<ConnectorsOverview | null>
  onAuthorized?: (platform: string, overview?: ConnectorsOverview) => void
  onClose: () => void
}> = ({ channel, error, setError, refreshOverview, onAuthorized, onClose }) => {
  const [clientId, setClientId] = useState('')
  const [clientSecret, setClientSecret] = useState('')
  const [connecting, setConnecting] = useState(false)
  const [waitingBrowser, setWaitingBrowser] = useState(false)
  const [switchingId, setSwitchingId] = useState<string | null>(null)
  const [clearing, setClearing] = useState(false)
  const pollTimerRef = useRef<number | null>(null)

  useEffect(() => {
    return () => {
      if (pollTimerRef.current !== null) window.clearInterval(pollTimerRef.current)
    }
  }, [])

  const stopPolling = () => {
    if (pollTimerRef.current !== null) {
      window.clearInterval(pollTimerRef.current)
      pollTimerRef.current = null
    }
    setWaitingBrowser(false)
  }

  const startConnect = async () => {
    const cid = clientId.trim()
    const csec = clientSecret.trim()
    if (!channel?.has_oauth_client && (!cid || !csec)) {
      setError(t('publish.connectors.yt_client_missing'))
      return
    }
    setConnecting(true)
    setError(null)
    try {
      const started = await connectorsApi.startYouTubeDirectAuth({
        ...(cid ? { client_id: cid } : {}),
        ...(csec ? { client_secret: csec } : {}),
      })
      setClientSecret('')
      await openExternalLink(started.auth_url)
      setWaitingBrowser(true)

      stopPolling()
      setWaitingBrowser(true)
      pollTimerRef.current = window.setInterval(async () => {
        try {
          const poll = await connectorsApi.pollYouTubeDirectAuth(started.session_id)
          if (poll.status === 'completed') {
            stopPolling()
            acToast.success(t('publish.connectors.yt_connected', { name: poll.channel_title || poll.channel_id }))
            notifyConnectorsChanged()
            const next = await refreshOverview()
            onAuthorized?.('youtube', next ?? undefined)
            onClose()
          } else if (poll.status === 'failed' || poll.status === 'expired') {
            stopPolling()
            setError(poll.error || t('publish.connectors.yt_auth_failed'))
          }
        } catch (err) {
          stopPolling()
          setError(readApiDetail(err, t('发布失败')))
        }
      }, 2000)
    } catch (err) {
      setError(readApiDetail(err, t('发布失败')))
    } finally {
      setConnecting(false)
    }
  }

  const selectChannel = async (channelId: string) => {
    setSwitchingId(channelId)
    setError(null)
    try {
      await connectorsApi.saveYouTubeDirectConfig({ active_channel_id: channelId })
      notifyConnectorsChanged()
      await refreshOverview()
    } catch (err) {
      setError(readApiDetail(err, t('发布失败')))
    } finally {
      setSwitchingId(null)
    }
  }

  const disconnect = async (channelId?: string) => {
    setClearing(true)
    setError(null)
    try {
      await connectorsApi.clearYouTubeDirectConfig(channelId)
      acToast.success(t('publish.connectors.disconnected'))
      notifyConnectorsChanged()
      await refreshOverview()
    } catch (err) {
      setError(readApiDetail(err, t('发布失败')))
    } finally {
      setClearing(false)
    }
  }

  const channels = channel?.channels || []
  const quota = channel?.daily_quota

  return (
    <div className="ac-auth-panel">
      {channel?.configured && (
        <div className="ac-auth-actions ac-auth-actions--spread">
          <StatusDot
            tone={channel.needs_reconnect ? 'error' : 'ok'}
            label={
              channel.needs_reconnect
                ? t('publish.connectors.needs_reconnect')
                : t('已连接 {{name}}', { name: channel.channel_title || channel.channel_id })
            }
          />
          {channel.source === 'file' && (
            <Btn size="sm" variant="danger" loading={clearing} onClick={() => void disconnect()}>
              {t('publish.connectors.disconnect')}
            </Btn>
          )}
        </div>
      )}

      {quota && channel?.configured && (
        <small style={{ color: 'var(--ac-ink-2)' }}>
          {t('publish.connectors.yt_quota_usage', { count: quota.count, limit: quota.limit })}
        </small>
      )}

      {channels.length > 0 && (
        <div className="ac-auth-field">
          <label>
            <span>{t('publish.connectors.yt_channels_label')}</span>
          </label>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
            {channels.map((ch) => {
              const isActive = ch.channel_id === channel?.channel_id
              return (
                <div
                  key={ch.channel_id}
                  className="ac-auth-actions ac-auth-actions--spread"
                  style={{ padding: '6px 10px', borderRadius: 8, border: '1px solid var(--ac-line)' }}
                >
                  <span>
                    {isActive ? '● ' : ''}
                    {ch.channel_title || ch.channel_id}
                  </span>
                  <div style={{ display: 'flex', gap: 6 }}>
                    {!isActive && (
                      <Btn
                        size="sm"
                        loading={switchingId === ch.channel_id}
                        onClick={() => void selectChannel(ch.channel_id)}
                      >
                        {t('publish.connectors.yt_use_channel')}
                      </Btn>
                    )}
                    {channel?.source === 'file' && channels.length > 1 && (
                      <Btn size="sm" variant="text" onClick={() => void disconnect(ch.channel_id)}>
                        {t('publish.connectors.disconnect')}
                      </Btn>
                    )}
                  </div>
                </div>
              )
            })}
          </div>
        </div>
      )}

      <div className="ac-auth-field">
        <label htmlFor="ac-yt-client-id">
          <span>{t('publish.connectors.yt_client_id_label')}</span>
        </label>
        <input
          id="ac-yt-client-id"
          className="ac-input ac-input--mono"
          placeholder={channel?.client_id_masked || 'xxxx.apps.googleusercontent.com'}
          spellCheck={false}
          value={clientId}
          onChange={(e) => setClientId(e.target.value)}
        />
      </div>

      <div className="ac-auth-field">
        <label htmlFor="ac-yt-client-secret">
          <span>{t('publish.connectors.yt_client_secret_label')}</span>
        </label>
        <input
          id="ac-yt-client-secret"
          className="ac-input ac-input--mono"
          type="password"
          autoComplete="new-password"
          spellCheck={false}
          placeholder={channel?.client_secret_masked || 'GOCSPX-…'}
          value={clientSecret}
          onChange={(e) => setClientSecret(e.target.value)}
        />
        <small>{t('publish.connectors.yt_local_note')}</small>
      </div>

      {waitingBrowser && (
        <p style={{ fontSize: 12, color: 'var(--ac-ink-2)', margin: 0 }}>
          {t('publish.connectors.yt_waiting_browser')}
        </p>
      )}
      {error && <p className="ac-auth-card-error" role="alert">{error}</p>}

      <div className="ac-auth-actions">
        <Btn size="sm" variant="cta" loading={connecting || waitingBrowser} onClick={() => void startConnect()}>
          {channels.length > 0
            ? t('publish.connectors.yt_add_channel_btn')
            : t('publish.connectors.yt_connect_btn')}
        </Btn>
        {waitingBrowser && (
          <Btn size="sm" onClick={stopPolling}>
            {t('取消')}
          </Btn>
        )}
      </div>
    </div>
  )
}
