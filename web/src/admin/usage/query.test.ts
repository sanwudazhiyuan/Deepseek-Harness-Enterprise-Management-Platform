import { describe, expect, it } from 'vitest'

import { usageReportQuery } from '../api'

describe('usageReportQuery', () => {
  it('always carries the range and the grouping', () => {
    const params = usageReportQuery({
      from: '2026-11-20',
      to: '2026-11-26',
      projectIds: [],
      modelKeys: [],
      groupBy: 'model',
    })
    expect(params.toString()).toBe('from=2026-11-20&to=2026-11-26&group_by=model')
    // An empty selection must not become an empty parameter: the server reads
    // an absent filter as "every value".
    expect(params.has('project_id')).toBe(false)
    expect(params.has('model_key')).toBe(false)
  })

  it('repeats parameters for multi-value filters', () => {
    const params = usageReportQuery({
      from: '2026-11-20',
      to: '2026-11-26',
      projectIds: ['p-1', 'p-2'],
      modelKeys: ['m-1'],
      groupBy: 'project',
    })
    expect(params.getAll('project_id')).toEqual(['p-1', 'p-2'])
    expect(params.getAll('model_key')).toEqual(['m-1'])
    expect(params.get('group_by')).toBe('project')
  })
})