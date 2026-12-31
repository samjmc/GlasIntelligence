import { describe, it, expect, vi, afterEach } from 'vitest'
import { loadQualityCheck, QUALITY_CHECK_RETRY_MS, QUALITY_CHECK_TRIES } from './loadQualityCheck.js'

const CHECK = { status: 'pass', findings: [] }
const always = () => true

afterEach(() => vi.useRealTimers())

describe('loadQualityCheck', () => {
  it('returns the check from the first read when it is already stored', async () => {
    const fetchCheck = vi.fn().mockResolvedValue({ success: true, data: CHECK })
    expect(await loadQualityCheck(fetchCheck, always)).toEqual(CHECK)
    expect(fetchCheck).toHaveBeenCalledTimes(1)
  })

  it('retries while the check is not stored yet (report just finished)', async () => {
    vi.useFakeTimers()
    const fetchCheck = vi.fn()
      .mockResolvedValueOnce({ success: true, data: null })
      .mockRejectedValueOnce(new Error('network'))
      .mockResolvedValue({ success: true, data: CHECK })
    vi.spyOn(console, 'warn').mockImplementation(() => {})
    const result = loadQualityCheck(fetchCheck, always)
    await vi.advanceTimersByTimeAsync(QUALITY_CHECK_RETRY_MS * 2)
    expect(await result).toEqual(CHECK)
    expect(fetchCheck).toHaveBeenCalledTimes(3)
  })

  it('gives up with null for a report older than the check', async () => {
    vi.useFakeTimers()
    const fetchCheck = vi.fn().mockResolvedValue({ success: true, data: null })
    const result = loadQualityCheck(fetchCheck, always)
    await vi.advanceTimersByTimeAsync(QUALITY_CHECK_RETRY_MS * QUALITY_CHECK_TRIES)
    expect(await result).toBeNull()
    expect(fetchCheck).toHaveBeenCalledTimes(QUALITY_CHECK_TRIES)
  })

  it('never asks in the static demo, whose recorded tapes have no quality check', async () => {
    const fetchCheck = vi.fn().mockResolvedValue({ success: true, data: CHECK })
    expect(await loadQualityCheck(fetchCheck, always, QUALITY_CHECK_TRIES, true)).toBeNull()
    expect(fetchCheck).not.toHaveBeenCalled()
  })

  it('stops once the page has moved to another report', async () => {
    vi.useFakeTimers()
    let wanted = true
    const fetchCheck = vi.fn().mockImplementation(async () => {
      wanted = false
      return { success: true, data: null }
    })
    const result = loadQualityCheck(fetchCheck, () => wanted)
    await vi.advanceTimersByTimeAsync(QUALITY_CHECK_RETRY_MS * QUALITY_CHECK_TRIES)
    expect(await result).toBeNull()
    expect(fetchCheck).toHaveBeenCalledTimes(1)
  })
})
