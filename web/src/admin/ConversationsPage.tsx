import { DownloadOutlined, FileTextOutlined, SearchOutlined } from '@ant-design/icons'
import { useQuery } from '@tanstack/react-query'
import {
  Alert,
  Button,
  Card,
  Checkbox,
  Empty,
  Form,
  Input,
  Modal,
  Tag,
  Typography,
  message,
} from 'antd'
import { useMemo, useState } from 'react'

import { ConversationTranscript } from './ConversationTranscript'
import { conversationApi, type ConversationRow, type TimelineRow } from './api'
import { extractText } from './conversationText'

function formatTime(value: string | null): string {
  if (value === null) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleString('zh-CN', { hour12: false })
}

interface ViewResult {
  title: string
  project: { id: string; key: string }
  user: { id: string; username: string }
  timeline: TimelineRow[]
}

function conversationText(rows: TimelineRow[]): string {
  return rows
    .map((row) => {
      const text = extractText(row.content)
      if (!text) return ''
      const who = row.role ?? row.tool_name ?? row.type
      return `[${who}] ${text}`
    })
    .filter(Boolean)
    .join('\n\n')
}

export function ConversationsPage() {
  const conversations = useQuery({
    queryKey: ['admin', 'conversations'],
    queryFn: conversationApi.list,
  })
  const [filter, setFilter] = useState('')
  const [selected, setSelected] = useState<ConversationRow | null>(null)
  const [view, setView] = useState<ViewResult | null>(null)
  const [recordedReason, setRecordedReason] = useState('')
  const [transcriptQuery, setTranscriptQuery] = useState('')
  const [showSystem, setShowSystem] = useState(false)
  const [markdown, setMarkdown] = useState(true)
  const [reasonOpen, setReasonOpen] = useState(false)
  const [error, setError] = useState('')
  const [form] = Form.useForm<{ reason: string }>()

  const items = useMemo(() => {
    const needle = filter.trim().toLowerCase()
    const rows = conversations.data?.items ?? []
    if (needle === '') return rows
    return rows.filter((row) =>
      `${row.title} ${row.user.username} ${row.project.key}`.toLowerCase().includes(needle),
    )
  }, [conversations.data, filter])

  const openConversation = (row: ConversationRow) => {
    // A new conversation starts with an empty reason: the modal is reused, and
    // the previous justification must never be submitted by accident.
    form.resetFields()
    setSelected(row)
    setView(null)
    setRecordedReason('')
    setTranscriptQuery('')
    setError('')
    setReasonOpen(true)
  }

  const load = async (value: string) => {
    if (selected === null) return
    try {
      const result = await conversationApi.timeline(selected.id, value)
      setView({
        title: result.title,
        project: result.project,
        user: result.user,
        timeline: result.timeline,
      })
      setRecordedReason(value)
      setError('')
      setReasonOpen(false)
    } catch (exc) {
      // The server refuses to serve a timeline it could not audit; surface
      // that instead of showing an empty pane.
      setError(exc instanceof Error ? exc.message : '查看失败')
      setReasonOpen(false)
    }
  }

  return (
    <Card className="conversation-page">
      <Typography.Title level={4}>会话</Typography.Title>
      <Typography.Paragraph type="secondary">
        按项目、用户或标题检索历史会话。查看会话内容会写入审计记录，需要填写原因。
      </Typography.Paragraph>

      <div className="conversation-layout">
        <aside className="conversation-list" aria-label="会话列表">
          <Input
            allowClear
            prefix={<SearchOutlined />}
            placeholder="搜索标题、用户或项目"
            value={filter}
            onChange={(event) => setFilter(event.target.value)}
            className="conversation-filter"
          />
          {conversations.isLoading ? (
            <Typography.Paragraph type="secondary">加载中…</Typography.Paragraph>
          ) : items.length === 0 ? (
            <Empty description="没有匹配的会话" image={Empty.PRESENTED_IMAGE_SIMPLE} />
          ) : (
            <ul className="conversation-items">
              {items.map((row) => (
                <li key={row.id}>
                  <button
                    type="button"
                    className={`conversation-item${selected?.id === row.id ? ' is-active' : ''}`}
                    onClick={() => openConversation(row)}
                  >
                    <span className="conversation-item__title">{row.title || '（无标题）'}</span>
                    <span className="conversation-item__meta">
                      {row.project.key} · {row.user.username}
                    </span>
                    <span className="conversation-item__meta">
                      {row.message_count} 条 · {row.token_total} tokens ·{' '}
                      {formatTime(row.last_event_at)}
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </aside>

        <section className="conversation-detail" aria-label="会话内容">
          {error ? <Alert type="error" message={error} showIcon style={{ marginBottom: 12 }} /> : null}
          {view === null ? (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description={
                <span>
                  选择左侧会话，填写查看原因后显示完整对话
                  <br />
                  <Typography.Text type="secondary">
                    每次查看都会写入 conversation.view 审计记录
                  </Typography.Text>
                </span>
              }
            />
          ) : (
            <>
              <header className="conversation-detail__header">
                <div>
                  <Typography.Title level={5} style={{ margin: 0 }}>
                    {view.title || '（无标题）'}
                  </Typography.Title>
                  <div className="conversation-detail__tags">
                    <Tag>{view.project.key}</Tag>
                    <Tag>{view.user.username}</Tag>
                    <Tag color="blue">{view.timeline.length} 个事件</Tag>
                    <Typography.Text type="secondary" className="conversation-detail__time">
                      最近活动 {formatTime(selected?.last_event_at ?? null)}
                    </Typography.Text>
                  </div>
                </div>
                <div className="conversation-detail__actions">
                  <Input
                    allowClear
                    size="small"
                    prefix={<SearchOutlined />}
                    placeholder="在会话内搜索"
                    value={transcriptQuery}
                    onChange={(event) => setTranscriptQuery(event.target.value)}
                  />
                  <Checkbox
                    checked={markdown}
                    onChange={(event) => setMarkdown(event.target.checked)}
                  >
                    Markdown 渲染
                  </Checkbox>
                  <Checkbox
                    checked={showSystem}
                    onChange={(event) => setShowSystem(event.target.checked)}
                  >
                    系统事件
                  </Checkbox>
                  <Button
                    size="small"
                    icon={<FileTextOutlined />}
                    onClick={() => {
                      const text = conversationText(view.timeline)
                      if (!text) {
                        void message.warning('这段会话没有可复制的文本')
                        return
                      }
                      void navigator.clipboard
                        .writeText(text)
                        .then(() => message.success('已复制整段会话'))
                        .catch(() => message.error('复制失败，请手动选择文本'))
                    }}
                  >
                    复制全文
                  </Button>
                  {selected ? (
                    <Button
                      size="small"
                      icon={<DownloadOutlined />}
                      href={conversationApi.downloadArchive(selected.id)}
                    >
                      下载归档
                    </Button>
                  ) : null}
                </div>
              </header>

              {recordedReason ? (
                <Alert
                  type="success"
                  showIcon
                  style={{ marginBottom: 12 }}
                  message={`本次查看已记入审计，原因：${recordedReason}`}
                />
              ) : null}

              <ConversationTranscript
                rows={view.timeline}
                query={transcriptQuery}
                showSystem={showSystem}
                markdown={markdown}
              />
            </>
          )}
        </section>
      </div>

      <Modal
        title="填写查看原因"
        open={reasonOpen}
        onCancel={() => setReasonOpen(false)}
        onOk={() => form.submit()}
        okText="记录并查看"
        destroyOnClose
      >
        <Typography.Paragraph type="secondary">
          本次查看会写入 conversation.view 审计记录，原因会原样保存。
        </Typography.Paragraph>
        <Form form={form} layout="vertical" onFinish={({ reason }) => void load(reason)}>
          <Form.Item
            name="reason"
            label="原因"
            rules={[{ required: true, min: 2, message: '请填写查看原因（至少 2 个字符）' }]}
          >
            <Input.TextArea rows={3} autoFocus />
          </Form.Item>
        </Form>
      </Modal>
    </Card>
  )
}