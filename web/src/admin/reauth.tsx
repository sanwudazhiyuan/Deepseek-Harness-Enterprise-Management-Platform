import { Form, Input, Modal, message } from 'antd'
import { useCallback, useMemo, useState } from 'react'
import { ApiError } from '../api/client'
import { adminApi } from './api'

/**
 * Fresh-password confirmation for sensitive admin actions.
 *
 * The control plane answers `403 reauth_required` for role/status changes,
 * password resets, unlocks and disables whenever the admin has not confirmed
 * the password within the reauth window. `run` performs the action; when the
 * server asks for a confirmation it opens a password modal and replays the
 * action once after `POST /api/auth/reauth` succeeds.
 *
 * Usage:
 *   const reauth = useReauth()
 *   reauth.run(() => adminApi.patchUser(id, body), onSuccess)
 *   ... render {reauth.modal} once in the page
 */
export function useReauth() {
  const [form] = Form.useForm<{ password: string }>()
  const [pendingRetry, setPendingRetry] = useState<(() => Promise<void>) | null>(null)
  const [busy, setBusy] = useState(false)

  const run = useCallback(
    async (
      action: () => Promise<unknown>,
      onSuccess?: () => void,
      /**
       * Return true when the error was rendered by the caller (for example a
       * 409 reference breakdown modal); otherwise the generic toast is used.
       */
      onError?: (err: unknown) => boolean | void,
    ) => {
      const report = (err: unknown) => {
        if (onError?.(err)) return
        message.error((err as Error).message)
      }
      const attempt = async () => {
        await action()
        onSuccess?.()
      }
      try {
        await attempt()
      } catch (err) {
        if (err instanceof ApiError && err.code === 'reauth_required') {
          setPendingRetry(() => async () => {
            try {
              await attempt()
            } catch (retryErr) {
              report(retryErr)
            }
          })
          return
        }
        report(err)
      }
    },
    [],
  )

  const close = useCallback(() => {
    setPendingRetry(null)
    form.resetFields()
  }, [form])

  const confirm = useCallback(async () => {
    const values = await form.validateFields()
    setBusy(true)
    try {
      await adminApi.reauth(values.password)
      const retry = pendingRetry
      close()
      await retry?.()
    } catch (err) {
      message.error((err as Error).message)
    } finally {
      setBusy(false)
    }
  }, [form, pendingRetry, close])

  const modal = useMemo(
    () => (
      <Modal
        title="管理员密码确认"
        open={pendingRetry != null}
        onCancel={close}
        onOk={() => void confirm()}
        confirmLoading={busy}
        destroyOnClose
      >
        <Form form={form} layout="vertical" onFinish={() => void confirm()}>
          <Form.Item
            name="password"
            label="管理员密码"
            rules={[{ required: true, message: '请输入密码' }]}
          >
            <Input.Password autoComplete="current-password" />
          </Form.Item>
        </Form>
      </Modal>
    ),
    [pendingRetry, busy, close, confirm, form],
  )

  return { run, modal }
}