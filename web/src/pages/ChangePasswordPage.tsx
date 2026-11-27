import { Alert, Button, Card, Form, Input, Typography } from 'antd'
import { useNavigate } from 'react-router-dom'
import { useChangePassword } from '../api/hooks'

interface FormValues {
  current_password: string
  new_password: string
  confirm: string
}

/**
 * Forced password rotation for freshly provisioned accounts.
 *
 * The control plane answers 403 password_change_required on every route
 * except auth until must_change_password clears, so the route guard sends
 * authenticated users here first.
 */
export function ChangePasswordPage() {
  const change = useChangePassword()
  const navigate = useNavigate()
  const [form] = Form.useForm<FormValues>()
  return (
    <div className="login-page">
      <Card className="login-card">
        <Typography.Title level={3}>设置新密码</Typography.Title>
        <Typography.Paragraph type="secondary">
          首次登录需要修改初始密码后才能使用平台。
        </Typography.Paragraph>
        {change.isError ? (
          <Alert
            type="error"
            message={(change.error as Error).message || '修改失败'}
            showIcon
          />
        ) : null}
        <Form
          form={form}
          layout="vertical"
          onFinish={(values) =>
            change.mutate(
              { current_password: values.current_password, new_password: values.new_password },
              { onSuccess: () => navigate('/', { replace: true }) },
            )
          }
        >
          <Form.Item name="current_password" label="当前密码" rules={[{ required: true }]}>
            <Input.Password autoComplete="current-password" />
          </Form.Item>
          <Form.Item
            name="new_password"
            label="新密码"
            rules={[{ required: true, min: 12, message: '至少 12 位' }]}
          >
            <Input.Password autoComplete="new-password" />
          </Form.Item>
          <Form.Item
            name="confirm"
            label="确认新密码"
            dependencies={['new_password']}
            rules={[
              { required: true },
              ({ getFieldValue }) => ({
                validator: (_, value) =>
                  value === getFieldValue('new_password')
                    ? Promise.resolve()
                    : Promise.reject(new Error('两次输入不一致')),
              }),
            ]}
          >
            <Input.Password autoComplete="new-password" />
          </Form.Item>
          <Button type="primary" htmlType="submit" block loading={change.isPending}>
            保存并进入
          </Button>
        </Form>
      </Card>
    </div>
  )
}