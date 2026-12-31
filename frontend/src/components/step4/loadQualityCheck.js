import { isDemoMode } from '../../demo/config'

// The backend runs the report quality check just after the report's last log line, so the
// first read can come too early. Retry a few times; a report older than the check stays null.
// The static demo replays recorded API tapes with no quality check in them, so it never asks.
export const QUALITY_CHECK_TRIES = 5
export const QUALITY_CHECK_RETRY_MS = 2000

const wait = (ms) => new Promise(resolve => setTimeout(resolve, ms))

/**
 * @param {() => Promise<{success: boolean, data: object|null}>} fetchCheck - one API read
 * @param {() => boolean} stillWanted - false once the page has moved to another report
 * @returns {Promise<object|null>} the stored check, or null
 */
export async function loadQualityCheck(fetchCheck, stillWanted, tries = QUALITY_CHECK_TRIES, demo = isDemoMode) {
  if (demo) return null
  for (let attempt = 1; attempt <= tries; attempt++) {
    if (attempt > 1) await wait(QUALITY_CHECK_RETRY_MS)
    if (!stillWanted()) return null
    try {
      const res = await fetchCheck()
      if (res?.success && res.data) return res.data
    } catch (err) {
      console.warn('Failed to fetch report quality check:', err)
    }
  }
  return null
}
