import { describe, expect, it } from 'vitest'

import { compactNumber, integer, percent } from './format'

describe('compactNumber', () => {
  it('keeps small values readable', () => {
    expect(compactNumber(0)).toBe('0')
    expect(compactNumber(999)).toBe('999')
  })

  it('uses K and M with at most two decimals', () => {
    expect(compactNumber(1000)).toBe('1K')
    expect(compactNumber(1880)).toBe('1.88K')
    expect(compactNumber(1820000)).toBe('1.82M')
    expect(compactNumber(1250000000)).toBe('1.25B')
  })

  it('never prints a trailing .0', () => {
    expect(compactNumber(10500)).toBe('10.5K')
    expect(compactNumber(700)).toBe('700')
  })
})

describe('integer and percent', () => {
  it('groups digits and rounds', () => {
    expect(integer(1303)).toBe('1,303')
    expect(integer(12.6)).toBe('13')
  })

  it('prints percentages with one decimal', () => {
    expect(percent(0.4286)).toBe('42.9%')
    expect(percent(0)).toBe('0.0%')
    expect(percent(1)).toBe('100.0%')
  })
})