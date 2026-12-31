import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import ReportQualityBadge from './ReportQualityBadge.vue'

// Shapes as backend/app/services/report_quality_check.check_report returns them.
const PASS = { version: 1, status: 'pass', findings: [] }
const WARN = {
  version: 1,
  status: 'warn',
  findings: [
    {
      check: 'forecast_framing',
      severity: 'warn',
      message: 'The title calls the report a forecast or prediction ("Forecast"); it is a simulated rehearsal.',
      excerpt: 'Revolut Mobile Ireland Launch: Six-Month Market Reaction Forecast',
    },
    {
      check: 'round_count',
      severity: 'warn',
      message: 'The report says 11 rounds, but the simulation executed 10.',
      excerpt: '19 simulated agents over 11 rounds',
    },
  ],
}
const FAIL = {
  version: 1,
  status: 'fail',
  findings: [
    {
      check: 'tool_markup',
      severity: 'fail',
      message: 'Raw tool-call markup from the model is in the report text.',
      excerpt: '<｜｜DSML｜｜ calls>',
    },
    WARN.findings[1],
  ],
}

const mountBadge = (qualityCheck) => mount(ReportQualityBadge, { props: { qualityCheck } })

describe('ReportQualityBadge', () => {
  it('says the check passed, with nothing to expand', () => {
    const w = mountBadge(PASS)
    expect(w.get('[data-test="quality-check"]').text()).toContain('Quality check passed')
    expect(w.find('[data-test="quality-toggle"]').exists()).toBe(false)
    expect(w.find('[data-test="quality-findings"]').exists()).toBe(false)
  })

  it('counts warnings in words, not only by colour', () => {
    const w = mountBadge(WARN)
    expect(w.get('[data-test="quality-toggle"]').text()).toContain('2 warnings')
    expect(w.get('[data-test="quality-check"]').classes()).toContain('quality-warn')
  })

  it('names the first failure and how many more findings there are', () => {
    const w = mountBadge(FAIL)
    const label = w.get('[data-test="quality-toggle"]').text()
    expect(label).toContain('Failed: Raw tool-call markup from the model is in the report text.')
    expect(label).toContain('(+1 more)')
  })

  it('expands and collapses the findings list, keeping aria-expanded in step', async () => {
    const w = mountBadge(FAIL)
    const toggle = w.get('[data-test="quality-toggle"]')
    expect(toggle.element.tagName).toBe('BUTTON')
    expect(toggle.attributes('aria-expanded')).toBe('false')
    expect(w.find('[data-test="quality-findings"]').exists()).toBe(false)

    await toggle.trigger('click')
    expect(toggle.attributes('aria-expanded')).toBe('true')
    const list = w.get('[data-test="quality-findings"]')
    expect(toggle.attributes('aria-controls')).toBe(list.attributes('id'))
    const items = list.findAll('li')
    expect(items).toHaveLength(2)
    expect(items[0].text()).toContain('Problem:')
    expect(items[0].text()).toContain('DSML')
    expect(items[1].text()).toContain('Warning:')
    expect(items[1].text()).toContain('over 11 rounds')

    await toggle.trigger('click')
    expect(toggle.attributes('aria-expanded')).toBe('false')
    expect(w.find('[data-test="quality-findings"]').exists()).toBe(false)
  })

  it.each([null, undefined, {}, { status: 'unknown' }])('shows nothing for a report without a check (%s)', (qc) => {
    const w = mountBadge(qc)
    expect(w.find('[data-test="quality-check"]').exists()).toBe(false)
    expect(w.text()).toBe('')
  })
})
