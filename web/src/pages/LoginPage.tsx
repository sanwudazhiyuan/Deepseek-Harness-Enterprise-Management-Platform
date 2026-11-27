import { Alert, Button, Card, Form, Input, Typography } from 'antd'
import { useNavigate } from 'react-router-dom'
import { useLogin } from '../api/hooks'

export function LoginPage() {
  const login = useLogin()
  const navigate = useNavigate()
  const [form] = Form.useForm<{ username: string; password: string }>()

  return (
    <div className="login-page">
      <Card className="login-card">
        <Typography.Title level={3}>DSH Platform</Typography.Title>
        <Typography.Paragraph type="secondary">使用平台账号登录</Typography.Paragraph>
        {login.isError ? <Alert type="error" message="用户名或密码错误" showIcon /> : null}
        <Form
          form={form}
          layout="vertical"
          onFinish={(values) => login.mutate(values, { onSuccess: () => navigate('/') })}
        >
          <Form.Item name="username" label="用户名" rules={[{ required: true }]}>
            <Input autoComplete="username" />
          </Form.Item>
          <Form.Item name="password" label="密码" rules={[{ required: true }]}>
            <Input.Password autoComplete="current-password" />
          </Form.Item>
          <Button type="primary" htmlType="submit" block loading={login.isPending}>
            登录
          </Button>
        </Form>
      </Card>
    </div>
  )
}