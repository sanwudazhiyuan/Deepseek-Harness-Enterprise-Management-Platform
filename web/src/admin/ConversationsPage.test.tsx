import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { ConversationsPage } from './ConversationsPage'

const { timeline } = vi.hoisted(() => ({ timeline: vi.fn() }))

vi.mock('./api', () => ({
  conversationApi: {
    list: vi.fn().mockResolvedValue({
      items: [
        {
          id: 'c1',
          project: { id: 'p1', key: 'p-key' },
          user: { id: 'u1', username: 'alice' },
          title: 'Contract review',
          started_at: '2026-11-10T10:00:00Z',
          last_event_at: '2026-11-10T10:05:00Z',
          message_count: 3,
          token_total: 120,
        },
      ],
    }),
    timeline,
    downloadArchive: vi.fn(),
  },
}))

afterEach(cleanup)

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <ConversationsPage />
    </QueryClientProvider>,
  )
}

describe('ConversationsPage', () => {
  it('renders the heading and the audit notice', () => {
    renderPage()
    expect(screen.getByRole('heading', { name: '会话' })).toBeInTheDocument()
    expect(screen.getByText(/查看会话内容会写入审计记录/)).toBeInTheDocument()
  })

  it('lists the loaded conversations with their owner and project', async () => {
    renderPage()
    expect(await screen.findByText('Contract review')).toBeInTheDocument()
    expect(screen.getByText('p-key · alice')).toBeInTheDocument()
  })

  it('asks for a reason before showing the transcript, then renders it', async () => {
    timeline.mockResolvedValueOnce({
      title: 'Contract review',
      project: { id: 'p1', key: 'p-key' },
      user: { id: 'u1', username: 'alice' },
      view_recorded: true,
      timeline: [
        {
          seq: 1,
          type: 'user/message',
          role: 'user',
          content: { content: [{ type: 'text', text: '请审查这份合同' }] },
          tool_name: null,
          ts: '2026-11-10T10:00:00Z',
        },
        {
          seq: 2,
          type: 'assistant/message',
          role: 'assistant',
          content: { content: [{ type: 'text', text: `## 结论

**合同有效**。` }] },
          tool_name: null,
          ts: '2026-11-10T10:00:03Z',
        },
        {
          seq: 3,
          type: 'tool/call',
          role: null,
          content: { name: 'read_file', arguments: { path: 'a.docx' } },
          tool_name: 'read_file',
          ts: '2026-11-10T10:00:05Z',
        },
      ],
    })

    renderPage()
    fireEvent.click(await screen.findByText('Contract review'))

    // The reason is mandatory: no transcript before it is recorded.
    expect(await screen.findByText('填写查看原因')).toBeInTheDocument()
    fireEvent.change(screen.getByLabelText('原因'), { target: { value: '客户投诉核查' } })
    fireEvent.click(screen.getByRole('button', { name: /记录并查看/ }))

    expect(await screen.findByText('请审查这份合同')).toBeInTheDocument()
    // Assistant turns are markdown: headings and emphasis render as elements.
    expect(screen.getByRole('heading', { name: '结论' })).toBeInTheDocument()
    expect(screen.getByText('合同有效').tagName).toBe('STRONG')
    expect(screen.getByText('本次查看已记入审计，原因：客户投诉核查')).toBeInTheDocument()
    // A tool call is named, not dumped as JSON, and its arguments stay behind
    // a disclosure.
    expect(screen.getByText('read_file · 调用')).toBeInTheDocument()
    expect(screen.getByText('调用参数')).toBeInTheDocument()
    expect(timeline).toHaveBeenCalledWith('c1', '客户投诉核查')
  })
})