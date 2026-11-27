/**
 * dsh UI additions: a project/quota section in settings and an overlay banner
 * for the states the user must not miss (queued turn, exhausted or nearly
 * exhausted quota).
 *
 * The bundle runs as a classic script inside dsh's client runtime, so it only
 * touches the services it declares in `inject`. Data comes from the platform
 * API on the same origin; the browser never sees an instance token.
 */
import type { Context } from '@deepseek-ai/cordis'
import { createElement, useEffect, useState, type ReactElement } from 'react'

import { fetchStatus, parsePublicId, stopInstance, type StatusPayload } from './status'

export const name = 'platform-agent-client'

// The dynamic client runner only exposes services a plugin declares here.
export const inject = ['slots'] as const

const POLL_MS = 30_000

/** Stable hook for the end-to-end suite and for support screenshots. */
const PANEL_TESTID = 'platform-project-panel'

/** Settings-panel entry that opens the same return dialog as the floating button. */
const RETURN_EVENT = 'platform-return-portal'

function useStatus(): StatusPayload | null {
  const [status, setStatus] = useState<StatusPayload | null>(null)

  useEffect(() => {
    let active = true
    let timer: ReturnType<typeof setInterval> | null = null

    const load = async () => {
      const next = await fetchStatus()
      if (active) setStatus(next)
    }
    const start = () => {
      void load()
      timer = setInterval(() => void load(), POLL_MS)
    }
    const stop = () => {
      if (timer !== null) clearInterval(timer)
      timer = null
    }
    // A hidden tab does not need to poll; resume immediately when it returns.
    const onVisibility = () => {
      if (document.visibilityState === 'visible') start()
      else stop()
    }
    onVisibility()
    document.addEventListener('visibilitychange', onVisibility)

    return () => {
      active = false
      stop()
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [])

  return status
}

function quotaPercent(status: StatusPayload): number | null {
  const limit = status.quota.token_limit
  if (limit === null || limit <= 0) return null
  return Math.min(100, Math.round((status.quota.token_used / limit) * 100))
}

export function ProjectPanel(): ReactElement {
  const status = useStatus()
  if (status === null) {
    return createElement('div', { 'data-testid': PANEL_TESTID }, '平台状态加载中…')
  }
  const percent = quotaPercent(status)
  return createElement(
    'div',
    {
      'data-testid': PANEL_TESTID,
      style: { display: 'grid', gap: 8 },
    },
    createElement('strong', null, status.project.name),
    createElement('span', null, `项目 Key：${status.project.key}`),
    createElement(
      'span',
      null,
      `本月用量：${status.quota.token_used.toLocaleString()}` +
        (status.quota.token_limit === null
          ? '（不限额度）'
          : ` / ${status.quota.token_limit.toLocaleString()}`),
    ),
    percent === null
      ? null
      : createElement(
          'div',
          { style: { height: 6, background: '#e8eaee', borderRadius: 3 } },
          createElement('div', {
            style: {
              width: `${percent}%`,
              height: '100%',
              borderRadius: 3,
              background: percent >= 80 ? '#d4380d' : '#1677ff',
            },
          }),
        ),
    createElement('span', null, `实例状态：${status.instance.state}`),
    status.queue.state === 'queued'
      ? createElement('span', null, `排队中，位置 ${status.queue.position}`)
      : null,
    createElement(
      'button',
      {
        onClick: () => window.dispatchEvent(new Event(RETURN_EVENT)),
        style: {
          border: 0,
          background: 'transparent',
          color: '#1677ff',
          cursor: 'pointer',
          padding: 0,
          textAlign: 'left',
        },
      },
      '返回门户（停止实例）',
    ),
  )
}

/**
 * Floating "return to portal" action with a confirmation step.
 *
 * Stopping the instance kills the container and its sessions, so a click is
 * never enough: the dialog spells out that an in-flight reply will be cut,
 * and only the confirmed action calls the owner stop before navigating.
 */
export function ReturnPortal(): ReactElement {
  const [confirming, setConfirming] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    const open = () => setConfirming(true)
    window.addEventListener(RETURN_EVENT, open)
    return () => window.removeEventListener(RETURN_EVENT, open)
  }, [])

  const run = async () => {
    setBusy(true)
    setError(null)
    try {
      const publicId = parsePublicId(window.location.pathname)
      if (publicId !== null) await stopInstance(publicId)
      window.location.assign('/')
    } catch (err) {
      setError((err as Error).message)
      setBusy(false)
    }
  }

  const dialog = confirming
    ? createElement(
        'div',
        {
          key: 'return-dialog',
          style: {
            position: 'fixed',
            inset: 0,
            background: 'rgba(0, 0, 0, 0.35)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            zIndex: 1100,
          },
        },
        createElement(
          'div',
          {
            style: {
              background: '#fff',
              borderRadius: 8,
              padding: 20,
              width: 360,
              display: 'grid',
              gap: 12,
              boxShadow: '0 6px 16px rgba(0, 0, 0, 0.16)',
            },
          },
          createElement('strong', null, '返回门户？'),
          createElement(
            'span',
            null,
            '返回门户将停止当前实例，未完成的回复会中断。工作区文件会保留。',
          ),
          error === null ? null : createElement('span', { style: { color: '#a8071a' } }, error),
          createElement(
            'div',
            { style: { display: 'flex', gap: 8, justifyContent: 'flex-end' } },
            createElement(
              'button',
              {
                onClick: () => {
                  setConfirming(false)
                  setError(null)
                },
                disabled: busy,
                style: {
                  border: '1px solid #d9d9d9',
                  background: '#fff',
                  borderRadius: 6,
                  padding: '4px 16px',
                  cursor: 'pointer',
                },
              },
              '取消',
            ),
            createElement(
              'button',
              {
                onClick: () => void run(),
                disabled: busy,
                'data-testid': 'platform-return-confirm',
                style: {
                  border: 0,
                  background: '#1677ff',
                  color: '#fff',
                  borderRadius: 6,
                  padding: '4px 16px',
                  cursor: 'pointer',
                  opacity: busy ? 0.6 : 1,
                },
              },
              busy ? '正在停止…' : '确认返回',
            ),
          ),
        ),
      )
    : null

  return createElement(
    'div',
    null,
    createElement(
      'button',
      {
        'data-testid': 'platform-return-portal',
        onClick: () => setConfirming(true),
        style: {
          position: 'fixed',
          right: 20,
          bottom: 20,
          zIndex: 1000,
          padding: '8px 16px',
          borderRadius: 8,
          border: '1px solid #d9d9d9',
          background: '#fff',
          cursor: 'pointer',
          boxShadow: '0 2px 8px rgba(0, 0, 0, 0.12)',
          fontSize: 14,
        },
      },
      '返回门户',
    ),
    dialog,
  )
}

/** One shell.overlay registration carrying every floating platform element. */
export function ShellOverlay(): ReactElement {
  return createElement(
    'div',
    null,
    createElement(PlatformBanner),
    createElement(ReturnPortal),
  )
}

export function PlatformBanner(): ReactElement | null {
  const status = useStatus()
  const [dismissed, setDismissed] = useState(false)
  if (status === null || dismissed) return null

  const percent = quotaPercent(status)
  const queued = status.queue.state === 'queued'
  const exhausted = percent !== null && percent >= 100
  const nearLimit = percent !== null && percent >= 80 && !exhausted
  if (!queued && !exhausted && !nearLimit) return null

  const message = queued
    ? `当前回合排队中，位置 ${status.queue.position}`
    : exhausted
      ? '本月项目额度已用尽，请等待重置或联系管理员'
      : `项目额度已使用 ${percent}%`

  return createElement(
    'div',
    {
      'data-testid': 'platform-quota-banner',
      style: {
        position: 'fixed',
        top: 12,
        left: '50%',
        transform: 'translateX(-50%)',
        zIndex: 1000,
        background: exhausted ? '#fff1f0' : '#e6f4ff',
        border: `1px solid ${exhausted ? '#ffa39e' : '#91caff'}`,
        color: exhausted ? '#a8071a' : '#0958d9',
        padding: '8px 16px',
        borderRadius: 8,
        display: 'flex',
        gap: 12,
        alignItems: 'center',
      },
    },
    createElement('span', null, message),
    createElement(
      'button',
      {
        onClick: () => setDismissed(true),
        style: { border: 0, background: 'transparent', cursor: 'pointer' },
      },
      '关闭',
    ),
  )
}

type Slots = {
  inject: (name: string, callback: () => unknown) => void
  register: (options: Record<string, unknown>, component: () => unknown) => unknown
}

export function apply(ctx: Context): void {
  const slots = (ctx as unknown as { slots?: Slots }).slots
  if (slots === undefined) return
  slots.inject('settings.section', () =>
    slots.register(
      {
        name: 'settings.section',
        id: PANEL_TESTID,
        order: 90,
        label: () => '项目与配额',
      },
      ProjectPanel,
    ),
  )
  // shell.overlay is a list slot: registration without a stable id throws
// ("list slot ... requires options.id") and aborts the whole client module.
  slots.inject('shell.overlay', () =>
    slots.register({ name: 'shell.overlay', id: 'platform-shell-overlay' }, ShellOverlay),
  )
}