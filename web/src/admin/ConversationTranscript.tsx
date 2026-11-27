import { CopyOutlined } from '@ant-design/icons'
import { Button, Empty, Tooltip, Typography, message } from 'antd'
import type { ReactNode } from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'

import { eventBody, eventKind, extractText, toolCall } from './conversationText'
import type { TimelineRow } from './api'

function formatTime(value: string | null): string {
  if (value === null) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleString('zh-CN', { hour12: false })
}

/** Case-insensitive match highlighting, one <mark> per hit. */
function highlight(text: string, query: string): ReactNode {
  const needle = query.trim()
  if (needle === '') return text
  const parts: ReactNode[] = []
  const lower = text.toLowerCase()
  const target = needle.toLowerCase()
  let from = 0
  let hit = lower.indexOf(target)
  let key = 0
  while (hit !== -1) {
    if (hit > from) parts.push(text.slice(from, hit))
    parts.push(<mark key={key++}>{text.slice(hit, hit + target.length)}</mark>)
    from = hit + target.length
    hit = lower.indexOf(target, from)
  }
  parts.push(text.slice(from))
  return parts
}

function matchesRow(row: TimelineRow, query: string): boolean {
  const needle = query.trim().toLowerCase()
  if (needle === '') return true
  return `${row.type} ${row.role ?? ''} ${row.tool_name ?? ''} ${JSON.stringify(row.content)}`
    .toLowerCase()
    .includes(needle)
}

async function copyText(text: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(text)
    void message.success('已复制')
  } catch {
    void message.error('复制失败，请手动选择文本')
  }
}

function Meta({
  label,
  row,
  copy,
}: {
  label: string
  row: TimelineRow
  copy?: string
}) {
  return (
    <div className="transcript-meta">
      <span className="transcript-badge">{label}</span>
      <span className="transcript-seq">#{row.seq}</span>
      <span className="transcript-time">{formatTime(row.ts)}</span>
      {copy ? (
        <Tooltip title="复制这段内容">
          <Button
            type="text"
            size="small"
            aria-label={`复制第 ${row.seq} 条`}
            icon={<CopyOutlined />}
            onClick={() => void copyText(copy)}
          />
        </Tooltip>
      ) : null}
    </div>
  )
}

/**
 * One event.
 *
 * Prose is shown inline because it is what an auditor reads; tool traffic and
 * structured events stay behind a disclosure, because a long session carries
 * hundreds of them and dumping every payload makes the dialogue unreadable.
 */
function EventRow({
  row,
  query,
  markdown,
}: {
  row: TimelineRow
  query: string
  markdown: boolean
}) {
  const kind = eventKind(row)
  const label =
    kind === 'tool' ? row.tool_name ?? '工具' : kind === 'user' ? '用户' : kind === 'assistant' ? '助手' : row.type

  if (kind === 'tool' && row.type === 'tool/call') {
    const call = toolCall(row.content)
    const args = call === null ? null : JSON.stringify(call.args, null, 2)
    return (
      <article className="transcript-row transcript-row--tool">
        <Meta label={`${label} · 调用`} row={row} copy={call?.summary || undefined} />
        {call?.summary ? (
          <div className="transcript-text transcript-text--mono">{highlight(call.summary, query)}</div>
        ) : null}
        {args ? (
          <details className="transcript-details">
            <summary>调用参数</summary>
            <pre>{highlight(args, query)}</pre>
          </details>
        ) : null}
      </article>
    )
  }

  if (kind === 'tool') {
    const text = extractText(row.content)
    const firstLine = text.split('\n').find((line) => line.trim() !== '') ?? ''
    const body = eventBody(row.content).json
    return (
      <article className="transcript-row transcript-row--tool">
        <Meta label={`${label} · 结果`} row={row} copy={text || undefined} />
        <details className="transcript-details">
          <summary>
            {firstLine ? `输出：${highlight(firstLine.slice(0, 80), query)}` : '输出'}
            {text === '' ? '' : `（${text.length} 字符）`}
          </summary>
          {text ? <pre>{highlight(text, query)}</pre> : null}
          {body && text === '' ? <pre>{highlight(body, query)}</pre> : null}
        </details>
      </article>
    )
  }

  const { text, json } = eventBody(row.content)
  // Assistant turns are markdown (headings, lists, fenced code); rendering
  // them is what makes a long answer readable. While a search is active the
  // plain form wins so every hit can be marked up — a rendered tree would
  // lose the exact text the highlight is built from.
  const renderMarkdown = kind === 'assistant' && markdown && query.trim() === ''
  return (
    <article className={`transcript-row transcript-row--${kind}`}>
      <Meta label={label} row={row} copy={text || undefined} />
      {text && renderMarkdown ? (
        <div className="transcript-markdown">
          <ReactMarkdown remarkPlugins={[remarkGfm]}>{text}</ReactMarkdown>
        </div>
      ) : null}
      {text && !renderMarkdown ? (
        <div className="transcript-text">{highlight(text, query)}</div>
      ) : null}
      {json ? (
        <details className="transcript-details">
          <summary>原始数据</summary>
          <pre>{highlight(json, query)}</pre>
        </details>
      ) : null}
      {text === '' && json === null ? (
        <Typography.Text type="secondary">（空事件）</Typography.Text>
      ) : null}
    </article>
  )
}

export function ConversationTranscript({
  rows,
  query,
  showSystem,
  markdown,
}: {
  rows: TimelineRow[]
  query: string
  showSystem: boolean
  markdown: boolean
}) {
  if (rows.length === 0) {
    return <Empty description="这段会话没有事件" image={Empty.PRESENTED_IMAGE_SIMPLE} />
  }
  // Control events (turn/step markers) are the loudest and least informative
  // rows in a long session; they stay one click away instead of pushing the
  // dialogue off the screen.
  const visible = showSystem ? rows : rows.filter((row) => eventKind(row) !== 'other')
  const shown = visible.filter((row) => matchesRow(row, query))
  if (shown.length === 0) {
    return <Empty description="没有匹配的事件" image={Empty.PRESENTED_IMAGE_SIMPLE} />
  }
  return (
    <div className="transcript">
      {shown.map((row) => (
        <EventRow key={row.seq} row={row} query={query} markdown={markdown} />
      ))}
    </div>
  )
}