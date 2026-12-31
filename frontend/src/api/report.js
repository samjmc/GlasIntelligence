import service, { requestWithRetry } from './index'

/**
 * Start report generation
 * @param {Object} data - { simulation_id, force_regenerate? }
 */
export const generateReport = (data) => {
  return requestWithRetry(() => service.post('/api/report/generate', data), 3, 1000)
}

/**
 * Get report generation status
 * @param {string} reportId
 */
export const getReportStatus = (taskId, simulationId) => {
  return service.post('/api/report/generate/status', { task_id: taskId, simulation_id: simulationId })
}

/**
 * Get Agent log (incremental)
 * @param {string} reportId
 * @param {number} fromLine - Line number to start fetching from
 */
export const getAgentLog = (reportId, fromLine = 0) => {
  return service.get(`/api/report/${reportId}/agent-log`, { params: { from_line: fromLine } })
}

/**
 * Get console log (incremental)
 * @param {string} reportId
 * @param {number} fromLine - Line number to start fetching from
 */
export const getConsoleLog = (reportId, fromLine = 0) => {
  return service.get(`/api/report/${reportId}/console-log`, { params: { from_line: fromLine } })
}

/**
 * Get report details
 * @param {string} reportId
 */
export const getReport = (reportId) => {
  return service.get(`/api/report/${reportId}`)
}

/**
 * Structured report payload v1 (quant tables, grounding, scenarios)
 */
export const getReportPayload = (reportId) => {
  return service.get(`/api/report/${reportId}/payload`)
}

/**
 * Automatic quality check of a finished report ({ status, findings } or null for older reports)
 */
export const getReportQualityCheck = (reportId) => {
  return service.get(`/api/report/${reportId}/quality-check`)
}

/**
 * Chat with Report Agent
 * @param {Object} data - { simulation_id, message, chat_history? }
 */
export const chatWithReport = (data) => {
  return requestWithRetry(() => service.post('/api/report/chat', data), 3, 1000)
}
