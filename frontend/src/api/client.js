import axios from 'axios'
import * as mock from './mock.js'
import { getActiveIntent } from '@/utils/intentBridge'
import { reportFrontendError, setErrorLoggerOrigin } from './frontendErrorLogger'
import { isTauri, getTauriBackendUrl } from '@/utils/tauri'

const runtimeEnv = {
  ...(typeof import.meta !== 'undefined' && import.meta?.env ? import.meta.env : {}),
  ...(globalThis.__NEURA_TEST_ENVIRONMENT__ || {}),
}

// base URL from env, with fallback
// Use 'proxy' value in development to route through Vite's dev server proxy (avoids CORS)
const envBaseUrl = runtimeEnv.VITE_API_BASE_URL
// IMPORTANT: use an `/api` prefix when proxying so SPA routes like `/connections`
// do not collide with backend endpoints during full-page navigations/deep links.
// In production builds, 0.0.0.0 is not reachable from browsers — resolve to the
// actual hostname the user is accessing the frontend from.
function resolveBaseUrl(url) {
  if (!url || url === 'proxy') return url
  if (url.startsWith('/')) return url  // Already a relative path, use as-is
  if (typeof window === 'undefined') return url
  try {
    const localHosts = new Set(['0.0.0.0', '127.0.0.1', 'localhost', '::1'])
    const hasScheme = /^([a-z][a-z\d+\-.]*:)?\/\//i.test(url)
    const candidate = hasScheme ? url : `${window.location.protocol}//${url}`

    const parsed = new URL(candidate)
    if (localHosts.has(parsed.hostname)) {
      parsed.hostname = window.location.hostname
    }
    if (!parsed.port && runtimeEnv.VITE_API_PORT) {
      parsed.port = String(runtimeEnv.VITE_API_PORT)
    }
    return parsed.origin
  } catch (_) { /* not a full URL, keep as-is */ }
  return url
}
export let API_BASE = envBaseUrl === 'proxy' ? '/api' : (resolveBaseUrl(envBaseUrl) || 'http://127.0.0.1:9070')

// Canonical API version base (plan.md): clients target `/api/v1` only.
export let API_V1_BASE =
  API_BASE.endsWith('/api/v1') ? API_BASE : `${API_BASE.replace(/\/$/, '')}/api/v1`

/** Get the current API base URL (may change after initApiForTauri). */
export function getApiBase() { return API_BASE }

/**
 * Re-initialize API base URL for Tauri desktop mode.
 * Call once at app startup before any API requests.
 */
export async function initApiForTauri() {
  if (!isTauri()) return
  const tauriUrl = await getTauriBackendUrl()
  if (tauriUrl) {
    API_BASE = tauriUrl
    API_V1_BASE = `${tauriUrl}/api/v1`
    api.defaults.baseURL = API_V1_BASE
    setErrorLoggerOrigin(tauriUrl)
    console.log(`[tauri] API base URL set to: ${API_V1_BASE}`)
  }
}

// Normalize relative API paths to an absolute URL (when API_BASE is a full origin)
// or a dev-proxy-prefixed path (when API_BASE is '/api').
const isAbsoluteUrl = (url) => /^([a-z][a-z\d+\-.]*:)?\/\//i.test(url)
const joinUrl = (base, path) => {
  const b = base.endsWith('/') ? base.slice(0, -1) : base
  const p = path.startsWith('/') ? path : `/${path}`
  return `${b}${p}`
}
export const toApiUrl = (url) => {
  if (!url) return url
  if (isAbsoluteUrl(url)) return url
  // Avoid double-prefixing if callers already included a base (legacy behavior).
  if (url === API_BASE || url.startsWith(`${API_BASE}/`)) return url
  if (url === API_V1_BASE || url.startsWith(`${API_V1_BASE}/`)) return url

  // Static roots stay at the app root, not under `/api/v1`.
  if (url.startsWith('/uploads') || url.startsWith('/excel-uploads') || url.startsWith('/ws')) {
    return joinUrl(API_BASE, url)
  }

  // If caller already versioned the path, keep it.
  if (url.startsWith('/api/v1')) {
    return joinUrl(API_BASE, url)
  }

  return joinUrl(API_V1_BASE, url)
}


// preconfigured axios instance

export const api = axios.create({
  baseURL: API_V1_BASE,
  timeout: 1_800_000, // 30 min, same as the backend request timeout
})

const IDEMPOTENCY_HEADER = 'Idempotency-Key'
const IDEMPOTENCY_LEGACY_HEADER = 'X-Idempotency-Key'

const generateIdempotencyKey = () => {
  if (typeof crypto !== 'undefined' && crypto.randomUUID) {
    return crypto.randomUUID()
  }
  const rand = Math.random().toString(36).slice(2)
  return `idem-${Date.now().toString(36)}-${rand}`
}

const buildIntentHeaders = (intent) => {
  if (!intent) return {}
  const headers = {
    'X-Intent-Id': intent.id,
    'X-Intent-Type': intent.type,
  }
  if (intent.label) {
    headers['X-Intent-Label'] = encodeURIComponent(intent.label)
  }
  if (intent.reversibility) {
    headers['X-Reversibility'] = intent.reversibility
  }
  if (intent.workflowId) headers['X-Workflow-Id'] = intent.workflowId
  if (intent.workflowStep) headers['X-Workflow-Step'] = intent.workflowStep
  if (intent.userSession) headers['X-User-Session'] = intent.userSession
  if (intent.userAction) headers['X-User-Action'] = intent.userAction
  return headers
}

const createFallbackIntent = (method) => {
  const id = `fallback_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`
  const typeMap = {
    post: 'create',
    put: 'update',
    patch: 'update',
    delete: 'delete',
  }
  return {
    id,
    type: typeMap[method] || 'execute',
    label: `Auto-generated intent for ${method.toUpperCase()} request`,
    reversibility: 'system_managed',
  }
}

const applyIntentAndIdempotency = (headers, method) => {
  const next = { ...(headers || {}) }
  if (!['post', 'put', 'patch', 'delete'].includes(method)) {
    return next
  }

  let intent = getActiveIntent()
  if (!intent) {
    // In development, generate a fallback intent instead of throwing
    // This allows the app to function while UX governance is being implemented
    if (typeof console !== 'undefined') {
      console.warn('[UX GOVERNANCE] Missing active intent for mutating request. Using fallback intent.')
    }
    intent = createFallbackIntent(method)
  }
  const intentHeaders = buildIntentHeaders(intent)
  Object.entries(intentHeaders).forEach(([key, value]) => {
    if (value && !next[key]) {
      next[key] = value
    }
  })

  const existing =
    next[IDEMPOTENCY_HEADER] ||
    next[IDEMPOTENCY_LEGACY_HEADER]
  if (!existing) {
    const key = generateIdempotencyKey()
    next[IDEMPOTENCY_HEADER] = key
    next[IDEMPOTENCY_LEGACY_HEADER] = key
  }

  return next
}

export const fetchWithIntent = async (url, options = {}) => {
  const method = (options.method || 'get').toLowerCase()
  const headers = applyIntentAndIdempotency(options.headers, method)
  try {
    return await fetch(toApiUrl(url), { ...options, headers })
  } catch (error) {
    const err = error instanceof Error ? error : new Error('Network error')
    err.userMessage = getUserFriendlyError(err)
    reportFrontendError({
      source: 'fetchWithIntent',
      message: err.message || 'Network error',
      stack: err.stack,
      route: typeof window !== 'undefined' ? window.location.pathname : undefined,
      requestUrl: toApiUrl(url),
      method,
      context: {
        userMessage: err.userMessage,
      },
    })
    throw err
  }
}

// User-friendly error message mapping
const USER_FRIENDLY_ERRORS = {
  // Authentication
  401: 'Authentication required. Please check your API key.',
  403: 'Access denied. You do not have permission for this action.',

  // Network/Server
  'Network Error': 'Unable to connect to the server. Please check your internet connection.',
  'Failed to fetch': 'Unable to connect to the server. Please check your internet connection.',
  'NetworkError': 'Unable to connect to the server. Please check your internet connection.',
  'Load failed': 'Unable to connect to the server. Please check your internet connection.',
  'timeout': 'Request timed out. Please try again.',
  502: 'Server is temporarily unavailable. Please try again in a moment.',
  503: 'Service is temporarily unavailable. Please try again later.',
  504: 'Server took too long to respond. Please try again.',
}

// Error message patterns to make user-friendly
const ERROR_PATTERNS = [
  { pattern: /invalid content type/i, message: 'Please upload a valid file type.' },
  { pattern: /context.*(length|window|exceeded|too long)/i, message: 'The document is too large to process. Please try a smaller file.' },
  { pattern: /quota.*exceeded/i, message: 'AI service quota exceeded. Please try again later or check your API plan.' },
  { pattern: /rate.?limit/i, message: 'Too many requests. Please wait a moment and try again.' },
  { pattern: /circuit.?breaker/i, message: 'AI service is temporarily unavailable. Please try again in a few minutes.' },
  { pattern: /invalid.?api.?key/i, message: 'Invalid API key. Please check your configuration.' },
  { pattern: /connection.*refused/i, message: 'Unable to connect to database. Please verify connection settings.' },
  { pattern: /template.*not.*found/i, message: 'Template not found. It may have been deleted.' },
  { pattern: /job.*not.*found/i, message: 'Job not found. It may have been deleted or expired.' },
]

function getUserFriendlyError(error) {
  if (error?.name === 'AbortError') {
    return 'Request was cancelled.'
  }
  // Handle axios errors
  if (error.response) {
    const status = error.response.status
    const detail = error.response.data?.detail
    const responseMessage = error.response.data?.message

    // Check for status code messages
    if (USER_FRIENDLY_ERRORS[status]) {
      return USER_FRIENDLY_ERRORS[status]
    }

    if (typeof responseMessage === 'string' && responseMessage.trim()) {
      return responseMessage
    }

    if (Array.isArray(detail) && detail.length) {
      const firstMessage = detail.find((entry) => typeof entry?.msg === 'string')?.msg
      if (firstMessage) {
        return firstMessage
      }
    }

    if (detail && typeof detail === 'object') {
      const structuredMessage = [
        detail.message,
        detail.detail,
        detail.error,
        detail.reason,
      ].find((value) => typeof value === 'string' && value.trim())

      if (structuredMessage) {
        return structuredMessage
      }
    }

    // Check detail message patterns
    if (detail && typeof detail === 'string') {
      for (const { pattern, message } of ERROR_PATTERNS) {
        if (pattern.test(detail)) {
          return message
        }
      }
      return detail // Return original if no pattern matches
    }
  }

  // Handle network errors
  if (error.message) {
    for (const [key, message] of Object.entries(USER_FRIENDLY_ERRORS)) {
      if (error.message.includes(key)) {
        return message
      }
    }

    // Check message patterns
    for (const { pattern, message } of ERROR_PATTERNS) {
      if (pattern.test(error.message)) {
        return message
      }
    }
  }

  return error.message || 'An unexpected error occurred. Please try again.'
}

// Retry configuration for transient errors on idempotent methods
const _MAX_RETRIES = 2
const _RETRY_DELAY_MS = 1000
const _RETRIABLE_STATUS_CODES = new Set([502, 503, 504, 408])
const _RETRIABLE_METHODS = new Set(['get', 'head', 'options'])

const _isRetriable = (error) => {
  if (!error.config) return false
  const method = (error.config.method || 'get').toLowerCase()
  // Only retry idempotent methods — never retry POST/PUT/DELETE
  if (!_RETRIABLE_METHODS.has(method)) return false
  // Network error (no response at all)
  if (!error.response) return true
  // Server errors that are likely transient
  return _RETRIABLE_STATUS_CODES.has(error.response.status)
}

// Add response interceptor for error handling and retry
api.interceptors.response.use(
  (response) => response,
  async (error) => {
    const config = error.config || {}
    config.__retryCount = config.__retryCount || 0

    // Retry transient errors on idempotent methods
    if (_isRetriable(error) && config.__retryCount < _MAX_RETRIES) {
      config.__retryCount += 1
      const delay = _RETRY_DELAY_MS * config.__retryCount
      await new Promise((r) => setTimeout(r, delay))
      return api.request(config)
    }
    // Preserve original error but add user-friendly message
    error.userMessage = getUserFriendlyError(error)
    const requestUrl = error?.config?.url
    if (!String(requestUrl || '').includes('/audit/frontend-error')) {
      reportFrontendError({
        source: 'axios.response',
        message: error?.message || 'API request failed',
        stack: error?.stack,
        route: typeof window !== 'undefined' ? window.location.pathname : undefined,
        requestUrl,
        method: error?.config?.method,
        statusCode: error?.response?.status,
        context: {
          userMessage: error.userMessage,
          responseData: error?.response?.data,
          retriesExhausted: config.__retryCount || 0,
        },
      })
    }
    return Promise.reject(error)
  }
)

api.interceptors.request.use((config) => {
  const method = (config.method || 'get').toLowerCase()
  if (['post', 'put', 'patch', 'delete'].includes(method)) {
    config.headers = applyIntentAndIdempotency(config.headers, method)
  }
  return config
})



// helper: simulate latency in mock mode

export const sleep = (ms = 400) => new Promise(r => setTimeout(r, ms))



// whether to use mock API (defaults to false for production safety)

export const isMock = runtimeEnv.VITE_USE_MOCK === 'true'

const normalizeKind = (kind) => (kind === 'excel' ? 'excel' : 'pdf')

const TEMPLATE_ROUTES = {
  pdf: {
    verify: () => `/templates/verify`,
    mappingPreview: (id) => `/templates/${encodeURIComponent(id)}/mapping/preview`,
    corrections: (id) => `/templates/${encodeURIComponent(id)}/mapping/corrections-preview`,
    approve: (id) => `/templates/${encodeURIComponent(id)}/mapping/approve`,
    generator: (id) => `/templates/${encodeURIComponent(id)}/generator-assets/v1`,
    chartSuggest: (id) => `/templates/${encodeURIComponent(id)}/charts/suggest`,
    savedCharts: (id) => `/templates/${encodeURIComponent(id)}/charts/saved`,
    manifest: (id) => `/templates/${encodeURIComponent(id)}/artifacts/manifest`,
    head: (id, name) =>
      `/templates/${encodeURIComponent(id)}/artifacts/head?name=${encodeURIComponent(name)}`,
    keys: (id) => `/templates/${encodeURIComponent(id)}/keys/options`,
    discover: () => `/reports/discover`,
    run: () => `/reports/run`,
    runJob: () => `/reports/jobs/run-report`,
    uploadsBase: '/uploads',
    manifestBase: '/templates',
  },
  excel: {
    verify: () => `/excel/verify`,
    mappingPreview: (id) => `/excel/${encodeURIComponent(id)}/mapping/preview`,
    corrections: (id) => `/excel/${encodeURIComponent(id)}/mapping/corrections-preview`,
    approve: (id) => `/excel/${encodeURIComponent(id)}/mapping/approve`,
    generator: (id) => `/excel/${encodeURIComponent(id)}/generator-assets/v1`,
    chartSuggest: (id) => `/excel/${encodeURIComponent(id)}/charts/suggest`,
    savedCharts: (id) => `/excel/${encodeURIComponent(id)}/charts/saved`,
    manifest: (id) => `/excel/${encodeURIComponent(id)}/artifacts/manifest`,
    head: (id, name) =>
      `/excel/${encodeURIComponent(id)}/artifacts/head?name=${encodeURIComponent(name)}`,
    keys: (id) => `/excel/${encodeURIComponent(id)}/keys/options`,
    discover: () => `/excel/reports/discover`,
    run: () => `/excel/reports/run`,
    runJob: () => `/excel/jobs/run-report`,
    uploadsBase: '/excel-uploads',
    manifestBase: '/excel',
  },
}

const getTemplateRoutes = (kind) => TEMPLATE_ROUTES[normalizeKind(kind)]

const prepareKeyValues = (values) => {
  if (!values || typeof values !== 'object') return undefined
  const payload = {}
  Object.entries(values).forEach(([token, raw]) => {
    if (!token) return
    if (Array.isArray(raw)) {
      const normalized = raw
        .map((value) => (value == null ? '' : String(value).trim()))
        .filter(Boolean)
      if (!normalized.length) return
      payload[token] = normalized.length === 1 ? normalized[0] : normalized
      return
    }
    if (raw === undefined || raw === null) return
    const text = typeof raw === 'string' ? raw.trim() : raw
    if (typeof text === 'string') {
      if (!text) return
      payload[token] = text
      return
    }
    payload[token] = raw
  })
  return Object.keys(payload).length ? payload : undefined
}



/* ------------------------ NEW: small utilities ------------------------ */



// Build absolute URLs for artifacts the API returns (e.g. /uploads/...)

export const withBase = (pathOrUrl) =>
  isAbsoluteUrl(pathOrUrl) ? pathOrUrl : toApiUrl(pathOrUrl)


/**
 * Shared utility for handling NDJSON streaming responses.
 * Use this for new streaming endpoints to avoid code duplication.
 *
 * @param {Response} res - Fetch response with streaming body
 * @param {Object} options - Options object
 * @param {Function} options.onEvent - Called for each parsed event
 * @param {string} options.errorMessage - Error message prefix for failures
 * @returns {Promise<Object>} The final result event payload
 *
 * @example
 * const result = await handleStreamingResponse(res, {
 *   onEvent: (event) => console.log(event),
 *   errorMessage: 'Operation failed',
 * })
 */
export async function handleStreamingResponse(res, { onEvent, errorMessage = 'Request failed' } = {}) {
  if (!res.ok || !res.body) {
    let detail
    try {
      const data = await res.json()
      detail = data?.detail
    } catch {
      detail = await res.text().catch(() => null)
    }
    throw new Error(detail || errorMessage)
  }

  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  let finalEvent = null

  while (true) {
    const { value, done } = await reader.read()
    if (done) break

    buffer += decoder.decode(value, { stream: true })

    let newlineIndex
    while ((newlineIndex = buffer.indexOf('\n')) >= 0) {
      const line = buffer.slice(0, newlineIndex).trim()
      buffer = buffer.slice(newlineIndex + 1)
      if (!line) continue

      let payload
      try {
        payload = JSON.parse(line)
      } catch {
        continue
      }

      onEvent?.(payload)

      if (payload.event === 'result') {
        finalEvent = payload
      } else if (payload.event === 'error') {
        try {
          await reader.cancel()
        } catch {
          /* ignore */
        }
        const err = new Error(payload.detail || errorMessage)
        err.detail = payload.detail
        throw err
      }
    }
  }

  // Handle any remaining data in buffer
  if (buffer.trim()) {
    let payload
    try {
      payload = JSON.parse(buffer.trim())
    } catch {
      // ignore unparseable trailing data
    }
    if (payload) {
      onEvent?.(payload)
      if (payload.event === 'result') {
        finalEvent = payload
      } else if (payload.event === 'error') {
        const err = new Error(payload.detail || errorMessage)
        err.detail = payload.detail
        throw err
      }
    }
  }

  if (!finalEvent) {
    throw new Error(`${errorMessage}: no result payload received`)
  }

  return finalEvent
}


/* ------------------------ REAL API calls (existing) ------------------------ */



// 1) Test a DB connection

export async function testConnection({ db_url, db_type, database }) {

  const { data } = await api.post('/connections/test', { db_url, db_type, database })

  return data // { ok, connection_id, normalized, latency_ms }

}



// 2) Upload + verify a PDF template (streaming progress or background queue)

export async function verifyTemplate({
  file,
  connectionId,
  refineIters = 0,
  page = 0,
  onProgress,
  onUploadProgress,
  kind = 'pdf',
  background = false,
} = {}) {
  const form = new FormData()
  form.append('file', file)
  const normalizedConnectionId = connectionId ?? ''
  form.append('connection_id', normalizedConnectionId)
  form.append('refine_iters', String(refineIters ?? 0))
  if (typeof page === 'number' && page > 0) {
    form.append('page', String(page))
  }

  const url = background
    ? `${getTemplateRoutes(kind).verify()}?background=true`
    : getTemplateRoutes(kind).verify()

  // Use XMLHttpRequest for upload progress tracking if onUploadProgress is provided
  if (onUploadProgress || background) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest()

      // Track upload progress
      xhr.upload.addEventListener('progress', (event) => {
        if (event.lengthComputable) {
          const percent = Math.round((event.loaded / event.total) * 100)
          onUploadProgress?.(percent, event.loaded, event.total)
          // Also emit as a stage event for unified progress handling
          onProgress?.({
            event: 'stage',
            stage: 'upload',
            label: `Uploading file... ${percent}%`,
            progress: Math.min(percent * 0.2, 20), // Upload is 0-20% of total
            status: percent >= 100 ? 'complete' : 'started',
          })
        }
      })

      xhr.upload.addEventListener('load', () => {
        onUploadProgress?.(100, file.size, file.size)
        onProgress?.({
          event: 'stage',
          stage: 'upload',
          label: 'Upload complete, processing...',
          progress: 20,
          status: 'complete',
        })
      })

      xhr.addEventListener('load', async () => {
        if (xhr.status >= 200 && xhr.status < 300) {
          if (background) {
            // Background mode returns JSON directly
            try {
              const data = JSON.parse(xhr.responseText)
              resolve(data)
            } catch (e) {
              reject(new Error('Failed to parse response'))
            }
          } else {
            // Streaming mode: process NDJSON from response
            // For XHR we get the full response at once, so parse all lines
            const lines = xhr.responseText.split('\n').filter(Boolean)
            let finalEvent = null

            for (const line of lines) {
              try {
                const payload = JSON.parse(line.trim())
                if (payload.event === 'stage') {
                  // Adjust progress to 20-100% range for processing stages
                  if (typeof payload.progress === 'number') {
                    payload.progress = 20 + (payload.progress * 0.8)
                  }
                  onProgress?.(payload)
                } else if (payload.event === 'result') {
                  finalEvent = payload
                  onProgress?.(payload)
                } else if (payload.event === 'error') {
                  const err = new Error(payload.detail || 'Verification failed')
                  err.detail = payload.detail
                  reject(err)
                  return
                }
              } catch {
                // Skip unparseable lines
              }
            }

            if (!finalEvent) {
              reject(new Error('Verification did not return a result payload'))
              return
            }

            const { template_id, schema, artifacts, schema_ext_url } = finalEvent
            const schemaExtRel = schema_ext_url || artifacts?.schema_ext_url || null
            const schemaExtUrl = schemaExtRel ? withBase(schemaExtRel) : null
            const llm2Rel = artifacts?.llm2_html_url || null
            const llm2Url = llm2Rel ? withBase(llm2Rel) : null

            resolve({
              template_id,
              schema,
              schema_ext_url: schemaExtUrl,
              llm2_html_url: llm2Url,
              artifacts: artifacts
                ? {
                    pdf_url: artifacts.pdf_url ? withBase(artifacts.pdf_url) : null,
                    png_url: artifacts.png_url ? withBase(artifacts.png_url) : null,
                    html_url: artifacts.html_url ? withBase(artifacts.html_url) : null,
                    llm2_html_url: llm2Url,
                    schema_ext_url: schemaExtUrl,
                  }
                : null,
            })
          }
        } else {
          let detail
          try {
            const data = JSON.parse(xhr.responseText)
            detail = data?.detail
          } catch {
            detail = xhr.responseText || null
          }
          reject(new Error(detail || 'Verify template failed'))
        }
      })

      xhr.addEventListener('error', () => {
        reject(new Error('Network error during upload'))
      })

      xhr.addEventListener('abort', () => {
        const err = new Error('Upload cancelled')
        err.cancelled = true
        reject(err)
      })

      xhr.open('POST', toApiUrl(url))

      // Apply intent + idempotency headers (XHR bypasses fetchWithIntent)
      const xhrHeaders = applyIntentAndIdempotency({}, 'post')
      Object.entries(xhrHeaders).forEach(([key, value]) => {
        if (value) xhr.setRequestHeader(key, value)
      })

      xhr.send(form)
    })
  }

  // Original fetch-based implementation for streaming without upload progress
  const res = await fetchWithIntent(url, {
    method: 'POST',
    body: form,
  })



  if (!res.ok || !res.body) {

    let detail

    try {

      const data = await res.json()

      detail = data?.detail

    } catch {

      detail = await res.text().catch(() => null)

    }

    throw new Error(detail || 'Verify template failed')

  }



  const reader = res.body.getReader()

  const decoder = new TextDecoder()
  let buffer = ''
  let finalEvent = null
  let contractStage = null
  let generatorStage = null

  while (true) {
    const { value, done } = await reader.read()
    if (done) break

    buffer += decoder.decode(value, { stream: true })



    let newlineIndex

    while ((newlineIndex = buffer.indexOf('\n')) >= 0) {

      const line = buffer.slice(0, newlineIndex).trim()

      buffer = buffer.slice(newlineIndex + 1)

      if (!line) continue



      let payload

      try {

        payload = JSON.parse(line)

      } catch {

        continue

      }



      if (payload.event === 'stage') {

        onProgress?.(payload)

      } else if (payload.event === 'result') {

        finalEvent = payload

        onProgress?.(payload)

      } else if (payload.event === 'error') {

        try {

          await reader.cancel()

        } catch {

          /* ignore */

        }

        const err = new Error(payload.detail || 'Verification failed')

        err.detail = payload.detail

        throw err

      }

    }

  }



  if (buffer.trim()) {
    let payload
    try {
      payload = JSON.parse(buffer.trim())
    } catch {
      // ignore unparseable trailing data
    }
    if (payload) {
      if (payload.event === 'stage') {
        onProgress?.(payload)
      } else if (payload.event === 'result') {
        finalEvent = payload
        onProgress?.(payload)
      } else if (payload.event === 'error') {
        try {
          await reader.cancel()
        } catch {
          /* ignore */
        }
        const err = new Error(payload.detail || 'Verification failed')
        err.detail = payload.detail
        throw err
      }
    }
  }



  if (!finalEvent) {

    throw new Error('Verification did not return a result payload')

  }



  const { template_id, schema, artifacts, schema_ext_url } = finalEvent

  const schemaExtRel = schema_ext_url || artifacts?.schema_ext_url || null

  const schemaExtUrl = schemaExtRel ? withBase(schemaExtRel) : null

  const llm2Rel = artifacts?.llm2_html_url || null

  const llm2Url = llm2Rel ? withBase(llm2Rel) : null

  return {

    template_id,

    schema,

    schema_ext_url: schemaExtUrl,

    llm2_html_url: llm2Url,

    artifacts: artifacts

      ? {

          pdf_url: artifacts.pdf_url ? withBase(artifacts.pdf_url) : null,

          png_url: artifacts.png_url ? withBase(artifacts.png_url) : null,

          html_url: artifacts.html_url ? withBase(artifacts.html_url) : null,

          llm2_html_url: llm2Url,

          schema_ext_url: schemaExtUrl,

        }

      : null,

  }

}



// 3) Auto-generate headerG��column mapping

export async function mappingPreview(templateId, connectionId, options = {}) {
  const kind = options.kind || 'pdf'
  const params = { connection_id: connectionId ?? '' }
  if (Object.prototype.hasOwnProperty.call(options, 'forceRefresh')) {
    params.force_refresh = options.forceRefresh
  }
  const endpoint = getTemplateRoutes(kind).mappingPreview(templateId)
  const { data } = await api.post(endpoint, {}, { params })
  return data
}



export async function runCorrectionsPreview({
  templateId,
  userInput = '',
  page = 1,
  mappingOverride,
  sampleTokens,
  onEvent,
  signal,
  kind = 'pdf',
} = {}) {
  if (!templateId) {
    throw new Error('templateId is required for corrections preview')
  }
  if (signal?.aborted) {
    throw new DOMException('Aborted', 'AbortError')
  }

  const res = await fetchWithIntent(getTemplateRoutes(kind).corrections(templateId), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      user_input: userInput,
      page,
      ...(mappingOverride && Object.keys(mappingOverride).length > 0
        ? { mapping_override: mappingOverride }
        : {}),
      ...(Array.isArray(sampleTokens) && sampleTokens.length > 0
        ? { sample_tokens: sampleTokens }
        : {}),
    }),
    signal,
  })



  if (!res.ok || !res.body) {

    let detail

    try {

      const data = await res.json()

      detail = data?.detail

    } catch {

      detail = await res.text().catch(() => null)

    }

    throw new Error(detail || 'Corrections preview failed')

  }



  const reader = res.body.getReader()

  const decoder = new TextDecoder()

  let buffer = ''

  let finalEvent = null

  let contractStage = null



  while (true) {

    const { value, done } = await reader.read()

    if (done) break

    buffer += decoder.decode(value, { stream: true })



    let newlineIndex

    while ((newlineIndex = buffer.indexOf('\n')) >= 0) {

      const line = buffer.slice(0, newlineIndex).trim()

      buffer = buffer.slice(newlineIndex + 1)

      if (!line) continue



      let payload

      try {

        payload = JSON.parse(line)

      } catch {

        continue

      }



      onEvent?.(payload)



      if (payload.event === 'result') {

        finalEvent = payload

      } else if (payload.event === 'error') {

        try {

          await reader.cancel()

        } catch {

          /* ignore */

        }

        const err = new Error(payload.detail || 'Corrections preview failed')

        err.detail = payload.detail

        throw err

      }

    }

  }



  if (buffer.trim()) {
    let payload
    try {
      payload = JSON.parse(buffer.trim())
    } catch {
      // ignore unparseable trailing data
    }
    if (payload) {
      onEvent?.(payload)
      if (payload.event === 'result') {
        finalEvent = payload
      } else if (payload.event === 'error') {
        const err = new Error(payload.detail || 'Corrections preview failed')
        err.detail = payload.detail
        throw err
      }
    }
  }



  if (!finalEvent) {

    throw new Error('Corrections preview did not return a result payload')

  }



  const artifacts = finalEvent.artifacts || {}

  const processed = finalEvent.processed || {}
  return {
    ...finalEvent,
    artifacts: {
      template_html: artifacts.template_html ? withBase(artifacts.template_html) : null,
      page_summary: artifacts.page_summary ? withBase(artifacts.page_summary) : null,
    },
    processed,
  }

}



// 4) Approve & save the mapping (streaming progress)

export async function fetchArtifactManifest(templateId, { kind = 'pdf' } = {}) {
  const res = await fetchWithIntent(getTemplateRoutes(kind).manifest(templateId))
  if (!res.ok) {
    throw new Error(await res.text().catch(() => `Manifest fetch failed (${res.status})`))
  }
  const data = await res.json()
  return data?.manifest ?? data
}

export async function fetchArtifactHead(templateId, name, { kind = 'pdf' } = {}) {
  const url = getTemplateRoutes(kind).head(templateId, name)
  const res = await fetchWithIntent(url)
  if (!res.ok) {
    throw new Error(await res.text().catch(() => `Artifact head failed (${res.status})`))
  }
  return res.json()
}



export async function mappingApprove(
  templateId,
  mapping,
  {
    connectionId,
    userValuesText = '',
    userInstructions = '',
    keys,
    onProgress,
    signal,
    kind = 'pdf',
  } = {}
) {

  const payload = { mapping }

  if (connectionId) payload.connection_id = connectionId

  if (typeof userValuesText === 'string') payload.user_values_text = userValuesText

  if (typeof userInstructions === 'string') payload.user_instructions = userInstructions

  if (Array.isArray(keys)) {
    const normalizedKeys = Array.from(new Set(keys.map((token) => (typeof token === 'string' ? token.trim() : '')).filter(Boolean)))
    payload.keys = normalizedKeys
  } else if (keys === null) {
    payload.keys = []
  }



  if (signal?.aborted) {

    throw new DOMException('Aborted', 'AbortError')

  }



  const res = await fetchWithIntent(getTemplateRoutes(kind).approve(templateId), {

    method: 'POST',

    headers: { 'Content-Type': 'application/json' },

    body: JSON.stringify(payload),

    signal,

  })



  if (!res.ok || !res.body) {

    let detail

    try {

      const data = await res.json()

      detail = data?.detail

    } catch {

      detail = await res.text().catch(() => null)

    }

    throw new Error(detail || 'Approve mapping failed')

  }



  const reader = res.body.getReader()

  const decoder = new TextDecoder()

  let buffer = ''
  let finalEvent = null
  let contractStage = null
  let generatorStage = null



  while (true) {

    const { value, done } = await reader.read()

    if (done) break

    buffer += decoder.decode(value, { stream: true })



    let newlineIndex

    while ((newlineIndex = buffer.indexOf('\n')) >= 0) {

      const line = buffer.slice(0, newlineIndex).trim()

      buffer = buffer.slice(newlineIndex + 1)

      if (!line) continue



      let payloadEvent

      try {

        payloadEvent = JSON.parse(line)

      } catch {

        continue

      }



      if (payloadEvent.event === 'stage') {

        if (payloadEvent.stage === 'contract_build_v2') {

          contractStage = payloadEvent

        } else if (payloadEvent.stage === 'generator_assets_v1') {

          generatorStage = payloadEvent

        }

        onProgress?.(payloadEvent)

      } else if (payloadEvent.event === 'result') {

        finalEvent = payloadEvent

        onProgress?.(payloadEvent)

      } else if (payloadEvent.event === 'error') {

        try {

          await reader.cancel()

        } catch {

          /* ignore */

        }

        const err = new Error(payloadEvent.detail || 'Approve mapping failed')

        err.detail = payloadEvent.detail

        throw err

      }

    }

  }



  if (buffer.trim()) {
    let payloadEvent
    try {
      payloadEvent = JSON.parse(buffer.trim())
    } catch {
      // ignore unparseable trailing data
    }
    if (payloadEvent) {
      if (payloadEvent.event === 'stage') {
        if (payloadEvent.stage === 'contract_build_v2') {
          contractStage = payloadEvent
        } else if (payloadEvent.stage === 'generator_assets_v1') {
          generatorStage = payloadEvent
        }
        onProgress?.(payloadEvent)
      } else if (payloadEvent.event === 'result') {
        finalEvent = payloadEvent
        onProgress?.(payloadEvent)
      } else if (payloadEvent.event === 'error') {
        try {
          await reader.cancel()
        } catch {
          /* ignore */
        }
        const err = new Error(payloadEvent.detail || 'Approve mapping failed')
        err.detail = payloadEvent.detail
        throw err
      }
    }
  }


  if (!finalEvent) {

    throw new Error('Approve mapping did not return a result payload')

  }



  const {

    saved,

    final_html_path,

    final_html_url,

    template_html_url,

    thumbnail_url,

    contract_ready,

    token_map_size,

    user_values_supplied,

    manifest: manifestData,

    manifest_url,

  } = finalEvent

  const contractStagePayload = contractStage || finalEvent.contract_stage || null
  const generatorStagePayload = generatorStage || finalEvent.generator_stage || null

  const responseKeys = Array.isArray(finalEvent?.keys)
    ? Array.from(
        new Set(
          finalEvent.keys
            .map((token) => (typeof token === 'string' ? token.trim() : ''))
            .filter(Boolean),
        ),
      )
    : []
  const keysCount =
    typeof finalEvent?.keys_count === 'number' ? finalEvent.keys_count : responseKeys.length
  const artifactsRaw =
    finalEvent?.artifacts && typeof finalEvent.artifacts === 'object' && !Array.isArray(finalEvent.artifacts)
      ? finalEvent.artifacts
      : {}
  const artifacts = Object.fromEntries(
    Object.entries(artifactsRaw).map(([name, url]) => [
      name,
      typeof url === 'string' && url ? withBase(url) : url,
    ]),
  )


  let manifest = manifestData || null

  if (!manifest) {

    try {

      manifest = await fetchArtifactManifest(templateId, { kind })

    } catch (err) {

      console.warn('manifest fetch failed', err)

    }

  }

  let generatorStageNormalized = generatorStagePayload
  if (generatorStageNormalized?.artifacts) {
    const normalized = Object.fromEntries(
      Object.entries(generatorStageNormalized.artifacts).map(([name, url]) => [name, url ? withBase(url) : url])
    )
    generatorStageNormalized = { ...generatorStageNormalized, artifacts: normalized }
  }



  return {

    ok: true,

    saved,

    final_html_path,

    final_html_url: final_html_url ? withBase(final_html_url) : final_html_url ?? null,

    template_html_url: template_html_url ? withBase(template_html_url) : template_html_url ?? null,

    thumbnail_url: thumbnail_url ? withBase(thumbnail_url) : thumbnail_url ?? null,

    contract_ready: Boolean(contract_ready),

    token_map_size: token_map_size ?? 0,

    user_values_supplied: Boolean(user_values_supplied),

    manifest,

    manifest_url: manifest_url ? withBase(manifest_url) : null,

    contract_stage: contractStagePayload,

    generator_stage: generatorStageNormalized,

    artifacts,

    keys: responseKeys,

    keys_count: keysCount,

  }

}


export async function fetchTemplateKeyOptions(
  templateId,
  { connectionId, tokens, limit, startDate, endDate, kind = 'pdf' } = {},
) {
  if (!templateId) {
    throw new Error('templateId is required to fetch key options')
  }
  const params = new URLSearchParams()
  if (connectionId) params.set('connection_id', connectionId)
  if (Array.isArray(tokens) && tokens.length) params.set('tokens', tokens.join(','))
  else if (typeof tokens === 'string' && tokens.trim()) params.set('tokens', tokens.trim())
  if (typeof limit === 'number' && Number.isFinite(limit)) params.set('limit', String(limit))
  if (startDate) params.set('start_date', startDate)
  if (endDate) params.set('end_date', endDate)

  const query = params.size ? `?${params.toString()}` : ''
  const endpoint = getTemplateRoutes(kind).keys(templateId)
  const res = await fetchWithIntent(`${endpoint}${query}`)
  if (!res.ok) {
    const text = await res.text().catch(() => '')
    throw new Error(text || `Key options fetch failed (${res.status})`)
  }
  const data = await res.json().catch(() => ({}))
  const keys = data?.keys && typeof data.keys === 'object' ? data.keys : {}
  return {
    keys: Object.fromEntries(
      Object.entries(keys).map(([token, values]) => [
        token,
        Array.isArray(values)
          ? Array.from(
              new Set(
                values
                  .map((value) => (value == null ? '' : String(value)))
                  .map((value) => value.trim())
                  .filter(Boolean),
              ),
            )
          : [],
      ]),
    ),
    // optional display text per value, e.g. {"5": "5 (3 batches)"}; the value is what gets sent
    labels: data?.labels && typeof data.labels === 'object' ? data.labels : {},
  }
}


// 5) Step-5 Generator Assets (SQL + Schemas)

export async function postGeneratorAssetsV1(templateId, body, { onProgress, signal, kind = 'pdf' } = {}) {

  if (signal?.aborted) {

    throw new DOMException('Aborted', 'AbortError')

  }



  const res = await fetchWithIntent(getTemplateRoutes(kind).generator(templateId), {

    method: 'POST',

    headers: { 'Content-Type': 'application/json' },

    body: JSON.stringify(body),

    signal,

  })



  if (!res.ok || !res.body) {

    let detail

    try {

      const data = await res.json()

      detail = data?.detail

    } catch {

      detail = await res.text().catch(() => null)

    }

    throw new Error(detail || 'Generator assets request failed')

  }



  const reader = res.body.getReader()

  const decoder = new TextDecoder()

  let buffer = ''

  let finalEvent = null



  while (true) {

    const { value, done } = await reader.read()

    if (done) break

    buffer += decoder.decode(value, { stream: true })



    let newlineIndex

    while ((newlineIndex = buffer.indexOf('\n')) >= 0) {

      const line = buffer.slice(0, newlineIndex).trim()

      buffer = buffer.slice(newlineIndex + 1)

      if (!line) continue



      let payloadEvent

      try {

        payloadEvent = JSON.parse(line)

      } catch {

        continue

      }



      if (payloadEvent.event === 'stage') {

        onProgress?.(payloadEvent)

      } else if (payloadEvent.event === 'result') {

        finalEvent = payloadEvent

        onProgress?.(payloadEvent)

      } else if (payloadEvent.event === 'error') {

        try {

          await reader.cancel()

        } catch {

          /* ignore */

        }

        const err = new Error(payloadEvent.detail || 'Generator assets request failed')

        err.detail = payloadEvent.detail

        throw err

      }

    }

  }



  if (buffer.trim()) {

    try {

      const payloadEvent = JSON.parse(buffer.trim())

      if (payloadEvent.event === 'stage') {

        onProgress?.(payloadEvent)

      } else if (payloadEvent.event === 'result') {

        finalEvent = payloadEvent

        onProgress?.(payloadEvent)

      } else if (payloadEvent.event === 'error') {

        const err = new Error(payloadEvent.detail || 'Generator assets request failed')

        err.detail = payloadEvent.detail

        throw err

      }

    } catch {

      /* ignore trailing junk */

    }

  }



  if (!finalEvent) {

    throw new Error('Generator assets request did not return a result payload')

  }



  const artifactEntries = Object.entries(finalEvent.artifacts || {})

  const normalizedArtifacts = Object.fromEntries(

    artifactEntries.map(([name, url]) => [name, url ? withBase(url) : url])

  )



  return {

    ...finalEvent,

    artifacts: normalizedArtifacts,

  }

}



// 5) Convenience for turning verify artifacts into absolute URLs

export function normalizeArtifacts(artifacts) {
  if (!artifacts) return null

  return {

    ...artifacts,

    pdf_url:  withBase(artifacts.pdf_url),

    png_url:  withBase(artifacts.png_url),

    html_url: withBase(artifacts.html_url),

  }

}



/* ------------------------ NEW: Generate-page helpers ------------------------ */

const normalizeChartSuggestion = (chart, idx) => {
  if (!chart || typeof chart !== 'object') return null
  const type = typeof chart.type === 'string' ? chart.type.toLowerCase().trim() : ''
  const xField = typeof chart.xField === 'string' ? chart.xField.trim() : ''
  let yFields = chart.yFields
  if (typeof yFields === 'string') {
    yFields = [yFields]
  }
  if (!Array.isArray(yFields)) {
    yFields = []
  }
  const normalizedY = yFields
    .map((value) => (typeof value === 'string' ? value.trim() : String(value)))
    .filter(Boolean)
  if (!type || !xField || !normalizedY.length) return null
  return {
    id: chart.id ? String(chart.id) : `chart_${idx + 1}`,
    type,
    xField,
    yFields: normalizedY,
    groupField:
      typeof chart.groupField === 'string'
        ? chart.groupField
        : chart.groupField != null
          ? String(chart.groupField)
          : null,
    aggregation:
      typeof chart.aggregation === 'string'
        ? chart.aggregation
        : chart.aggregation != null
          ? String(chart.aggregation)
          : null,
    chartTemplateId:
      typeof chart.chartTemplateId === 'string'
        ? chart.chartTemplateId
        : chart.chartTemplateId != null
          ? String(chart.chartTemplateId)
          : null,
    title: typeof chart.title === 'string' ? chart.title : null,
    description: typeof chart.description === 'string' ? chart.description : null,
  }
}

const normalizeSuggestChartsResponse = (data) => {
  const rawCharts = Array.isArray(data?.charts) ? data.charts : []
  const charts = rawCharts.map((chart, idx) => normalizeChartSuggestion(chart, idx)).filter(Boolean)
  const sampleData = Array.isArray(data?.sample_data) ? data.sample_data : null
  return { charts, sampleData }
}

export async function suggestCharts({
  templateId,
  connectionId,
  startDate,
  endDate,
  keyValues,
  question,
  kind = 'pdf',
}) {
  if (!templateId) throw new Error('templateId is required for suggestCharts')
  if (isMock) {
    const mockResponse = await mock.suggestChartsMock({
      templateId,
      connectionId,
      startDate,
      endDate,
      keyValues,
      question,
      kind,
    })
    return normalizeSuggestChartsResponse(mockResponse)
  }
  const payload = {
    start_date: startDate,
    end_date: endDate,
    question: question || '',
    include_sample_data: true,
  }
  if (connectionId) payload.connection_id = connectionId
  const preparedKeyValues = prepareKeyValues(keyValues)
  if (preparedKeyValues) {
    payload.key_values = preparedKeyValues
  }
  const endpoint = getTemplateRoutes(kind).chartSuggest(templateId)
  const { data } = await api.post(endpoint, payload)
  return normalizeSuggestChartsResponse(data)
}

const normalizeSavedChart = (chart, idx = 0) => {
  if (!chart || typeof chart !== 'object') return null
  const templateId = chart.template_id || chart.templateId
  const specPayload = chart.spec || {}
  const normalizedSpec =
    normalizeChartSuggestion(
      {
        ...specPayload,
        id: specPayload.id || `saved_spec_${idx}`,
      },
      idx,
    ) || null
  return {
    id: chart.id,
    templateId,
    name: chart.name,
    spec: normalizedSpec,
    createdAt: chart.created_at || chart.createdAt,
    updatedAt: chart.updated_at || chart.updatedAt,
  }
}

export async function listSavedCharts({ templateId, kind = 'pdf' }) {
  if (!templateId) throw new Error('templateId is required for listSavedCharts')
  if (isMock) {
    const response = await mock.listSavedChartsMock({ templateId })
    const charts = Array.isArray(response?.charts) ? response.charts : []
    return charts.map((chart, idx) => normalizeSavedChart(chart, idx)).filter(Boolean)
  }
  const endpoint = getTemplateRoutes(kind).savedCharts(templateId)
  const { data } = await api.get(endpoint)
  const charts = Array.isArray(data?.charts) ? data.charts : []
  return charts.map((chart, idx) => normalizeSavedChart(chart, idx)).filter(Boolean)
}

export async function createSavedChart({ templateId, name, spec, kind = 'pdf' }) {
  if (!templateId) throw new Error('templateId is required for createSavedChart')
  if (!name) throw new Error('name is required for createSavedChart')
  if (!spec) throw new Error('spec is required for createSavedChart')
  if (isMock) {
    const response = await mock.createSavedChartMock({
      templateId,
      name,
      spec,
    })
    return normalizeSavedChart(response, 0)
  }
  const endpoint = getTemplateRoutes(kind).savedCharts(templateId)
  const { data } = await api.post(endpoint, {
    template_id: templateId,
    name,
    spec,
  })
  return normalizeSavedChart(data, 0)
}

export async function updateSavedChart({ templateId, chartId, name, spec, kind = 'pdf' }) {
  if (!templateId) throw new Error('templateId is required for updateSavedChart')
  if (!chartId) throw new Error('chartId is required for updateSavedChart')
  if (name == null && spec == null) {
    return null
  }
  if (isMock) {
    const response = await mock.updateSavedChartMock({
      templateId,
      chartId,
      name,
      spec,
    })
    return normalizeSavedChart(response, 0)
  }
  const endpoint = `${getTemplateRoutes(kind).savedCharts(templateId)}/${encodeURIComponent(chartId)}`
  const payload = {}
  if (name != null) payload.name = name
  if (spec != null) payload.spec = spec
  const { data } = await api.put(endpoint, payload)
  return normalizeSavedChart(data, 0)
}

export async function deleteSavedChart({ templateId, chartId, kind = 'pdf' }) {
  if (!templateId) throw new Error('templateId is required for deleteSavedChart')
  if (!chartId) throw new Error('chartId is required for deleteSavedChart')
  if (isMock) {
    const response = await mock.deleteSavedChartMock({
      templateId,
      chartId,
    })
    return response
  }
  const endpoint = `${getTemplateRoutes(kind).savedCharts(templateId)}/${encodeURIComponent(chartId)}`
  const { data } = await api.delete(endpoint)
  return data
}



// A) List approved templates (adjust if your API differs)

export async function listTemplates({ status, kind = 'all' } = {}) {
  if (isMock) {
    let templates = mock.listTemplates() || []
    if (status) {
      templates = templates.filter((tpl) => (tpl.status || '').toLowerCase() === String(status).toLowerCase())
    }
    if (kind === 'excel') return templates.filter((tpl) => (tpl.kind || 'pdf') === 'excel')
    if (kind === 'pdf') return templates.filter((tpl) => (tpl.kind || 'pdf') === 'pdf')
    return templates
  }
  const params = { limit: 200 }
  if (status) params.status = status
  const { data } = await api.get('/templates', { params })
  const templates = Array.isArray(data?.templates) ? data.templates : []
  if (kind === 'excel') return templates.filter((tpl) => (tpl.kind || 'pdf') === 'excel')
  if (kind === 'pdf') return templates.filter((tpl) => (tpl.kind || 'pdf') === 'pdf')
  return templates
}

export async function listApprovedTemplates({ kind = 'all' } = {}) {
  if (isMock) {
    const templates = (await mock.listTemplates()) || []
    if (kind === 'excel') return templates.filter((tpl) => (tpl.kind || 'pdf') === 'excel')
    if (kind === 'pdf') return templates.filter((tpl) => (tpl.kind || 'pdf') === 'pdf')
    return templates
  }
  const params = { status: 'approved', limit: 200 }
  const { data } = await api.get('/templates', { params })
  const templates = Array.isArray(data?.templates) ? data.templates : []
  if (kind === 'excel') return templates.filter((tpl) => (tpl.kind || 'pdf') === 'excel')
  if (kind === 'pdf') return templates.filter((tpl) => (tpl.kind || 'pdf') === 'pdf')
  return templates
}

export async function getTemplateCatalog() {
  if (isMock) {
    if (typeof mock.getTemplateCatalog === 'function') {
      return mock.getTemplateCatalog()
    }
    return []
  }
  const { data } = await api.get('/templates/catalog')
  if (Array.isArray(data?.templates)) {
    return data.templates
  }
  if (Array.isArray(data)) {
    return data
  }
  return []
}

export async function recommendTemplates({ requirement, limit = 5, domains, kinds } = {}) {
  const payload = {}
  const trimmedRequirement = typeof requirement === 'string' ? requirement.trim() : ''
  if (trimmedRequirement) {
    payload.requirement = trimmedRequirement
  }
  if (Array.isArray(domains) && domains.length) {
    payload.domains = domains
  }
  if (Array.isArray(kinds) && kinds.length) {
    payload.kinds = kinds
  }
  if (limit != null) {
    payload.limit = limit
  }
  if (isMock) {
    if (typeof mock.recommendTemplates === 'function') {
      return mock.recommendTemplates(payload)
    }
    return []
  }
  const { data } = await api.post('/templates/recommend', payload)
  if (Array.isArray(data?.recommendations)) {
    return data.recommendations
  }
  return data
}

export async function queueRecommendTemplates({ requirement, limit = 5, domains, kinds } = {}) {
  const payload = {}
  const trimmedRequirement = typeof requirement === 'string' ? requirement.trim() : ''
  if (trimmedRequirement) {
    payload.requirement = trimmedRequirement
  }
  if (Array.isArray(domains) && domains.length) {
    payload.domains = domains
  }
  if (Array.isArray(kinds) && kinds.length) {
    payload.kinds = kinds
  }
  if (limit != null) {
    payload.limit = limit
  }
  if (isMock) {
    return { status: 'queued', job_id: `mock-recommend-${Date.now()}` }
  }
  const { data } = await api.post('/templates/recommend?background=true', payload)
  return data
}

export async function deleteTemplate(templateId) {
  if (!templateId) throw new Error('Missing template id')
  if (isMock) {
    return { status: 'ok', template_id: templateId }
  }
  const { data } = await api.delete(`/templates/${encodeURIComponent(templateId)}`)
  return data
}

export async function getSimilarTemplates(templateId, limit = 3) {
  if (!templateId) throw new Error('Missing template id')
  if (isMock) {
    await sleep(300)
    return {
      similar: [
        { id: 'similar-1', name: 'Similar Template 1', kind: 'pdf', similarity_score: 0.85 },
        { id: 'similar-2', name: 'Similar Template 2', kind: 'excel', similarity_score: 0.72 },
      ],
    }
  }
  const { data } = await api.get(`/recommendations/templates/${encodeURIComponent(templateId)}/similar`, {
    params: { limit },
  })
  return data
}

export async function updateTemplateMetadata(templateId, payload = {}) {
  if (!templateId) throw new Error('Missing template id')
  const body = {}
  if (payload.name !== undefined) body.name = payload.name
  if (payload.description !== undefined) body.description = payload.description
  if (payload.tags !== undefined) body.tags = payload.tags
  if (payload.status !== undefined) body.status = payload.status
  if (isMock) {
    if (typeof mock.updateTemplateMetadata === 'function') {
      return mock.updateTemplateMetadata({ templateId, ...body })
    }
    return { status: 'ok', template: { id: templateId, ...body } }
  }
  const { data } = await api.patch(`/templates/${encodeURIComponent(templateId)}`, body)
  return data
}

export async function duplicateTemplate(templateId, newName = null) {
  if (!templateId) throw new Error('Missing template id')
  if (isMock) {
    await sleep(400)
    return {
      template_id: `${templateId}-copy-${Date.now()}`,
      name: newName || 'Template (Copy)',
      kind: 'pdf',
      status: 'approved',
      source_id: templateId,
    }
  }
  const form = new FormData()
  if (newName) {
    form.append('name', newName)
  }
  const { data } = await api.post(`/templates/${encodeURIComponent(templateId)}/duplicate`, form, {
    headers: { 'Content-Type': 'multipart/form-data' },
  })
  return data
}

export const templateExportZipUrl = (templateId) =>
  `${API_BASE}/templates/${encodeURIComponent(templateId)}/export`

export async function exportTemplateZip(templateId) {
  if (!templateId) throw new Error('Template ID is required')
  if (isMock) {
    await sleep(400)
    return { status: 'ok', mock: true }
  }
  // Trigger download via browser
  const url = templateExportZipUrl(templateId)
  const link = document.createElement('a')
  link.href = url
  link.download = `${templateId}.zip`
  document.body.appendChild(link)
  link.click()
  document.body.removeChild(link)
  return { status: 'ok' }
}

export async function importTemplateZip({ file, name, onUploadProgress } = {}) {
  if (!file) throw new Error('Select a template zip file')
  if (isMock) {
    await sleep(400)
    return {
      status: 'ok',
      template_id: 'mock-template',
      mock: true,
      name: name || file.name,
    }
  }
  const form = new FormData()
  form.append('file', file)
  if (name) {
    form.append('name', name)
  }
  const { data } = await api.post('/templates/import-zip', form, {
    headers: { 'Content-Type': 'multipart/form-data' },
    onUploadProgress: onUploadProgress
      ? (progressEvent) => {
          const percentCompleted = progressEvent.total
            ? Math.round((progressEvent.loaded * 100) / progressEvent.total)
            : 0
          onUploadProgress(percentCompleted)
        }
      : undefined,
  })
  return data
}

export async function createTemplateFromGallery({ galleryId, kind = 'pdf', connectionId } = {}) {
  if (!galleryId) throw new Error('galleryId is required')
  const normalizedKind = normalizeKind(kind)

  if (isMock) {
    if (typeof mock.createTemplateFromGalleryMock === 'function') {
      return mock.createTemplateFromGalleryMock({ galleryId, kind: normalizedKind, connectionId })
    }
    await sleep(200)
    return {
      template_id: `mock-gallery-${galleryId}-${Date.now()}`,
      kind: normalizedKind,
      status: 'approved',
    }
  }

  // Optional backend feature. If the server doesn't implement it (404), callers can fall back.
  const { data } = await api.post('/templates/create-from-gallery', {
    gallery_id: galleryId,
    kind: normalizedKind,
    connection_id: connectionId,
  })
  return data
}

export async function listSchedules() {
  if (isMock) {
    if (typeof mock.listSchedules === 'function') {
      return mock.listSchedules()
    }
    await sleep(200)
    return []
  }
  const { data } = await api.get('/reports/schedules')
  return Array.isArray(data?.schedules) ? data.schedules : []
}

export async function createSchedule(payload) {
  const apiPayload = {
    template_id: payload.templateId,
    connection_id: payload.connectionId,
    start_date: payload.startDate,
    end_date: payload.endDate,
    key_values: payload.keyValues,
    batch_ids: payload.batchIds,
    docx: !!payload.docx,
    xlsx: !!payload.xlsx,
    email_recipients: payload.emailRecipients,
    email_subject: payload.emailSubject,
    email_message: payload.emailMessage,
    frequency: payload.frequency || 'daily',
    interval_minutes: payload.intervalMinutes,
    run_time: payload.runTime || null,
    name: payload.name,
    active: payload.active,
  }
  if (isMock) {
    if (typeof mock.createSchedule === 'function') {
      return mock.createSchedule(apiPayload)
    }
    await sleep(200)
    return { schedule: { id: `mock-schedule-${Date.now()}`, ...apiPayload } }
  }
  const { data } = await api.post('/reports/schedules', apiPayload)
  return data?.schedule || data
}

export async function updateSchedule(scheduleId, payload) {
  if (!scheduleId) throw new Error('Missing schedule id')
  const apiPayload = {}
  if (payload.name !== undefined) apiPayload.name = payload.name
  if (payload.startDate !== undefined) apiPayload.start_date = payload.startDate
  if (payload.endDate !== undefined) apiPayload.end_date = payload.endDate
  if (payload.keyValues !== undefined) apiPayload.key_values = payload.keyValues
  if (payload.batchIds !== undefined) apiPayload.batch_ids = payload.batchIds
  if (payload.docx !== undefined) apiPayload.docx = !!payload.docx
  if (payload.xlsx !== undefined) apiPayload.xlsx = !!payload.xlsx
  if (payload.emailRecipients !== undefined) apiPayload.email_recipients = payload.emailRecipients
  if (payload.emailSubject !== undefined) apiPayload.email_subject = payload.emailSubject
  if (payload.emailMessage !== undefined) apiPayload.email_message = payload.emailMessage
  if (payload.frequency !== undefined) apiPayload.frequency = payload.frequency
  if (payload.intervalMinutes !== undefined) apiPayload.interval_minutes = payload.intervalMinutes
  if (payload.active !== undefined) apiPayload.active = payload.active
  if (payload.runTime !== undefined) apiPayload.run_time = payload.runTime || null

  if (isMock) {
    if (typeof mock.updateSchedule === 'function') {
      return mock.updateSchedule(scheduleId, apiPayload)
    }
    await sleep(200)
    return { schedule: { id: scheduleId, ...apiPayload } }
  }
  const { data } = await api.put(`/reports/schedules/${encodeURIComponent(scheduleId)}`, apiPayload)
  return data?.schedule || data
}

export async function deleteSchedule(scheduleId) {
  if (!scheduleId) throw new Error('Missing schedule id')
  if (isMock) {
    if (typeof mock.deleteSchedule === 'function') {
      return mock.deleteSchedule(scheduleId)
    }
    await sleep(200)
    return { status: 'ok', schedule_id: scheduleId }
  }
  const { data } = await api.delete(`/reports/schedules/${encodeURIComponent(scheduleId)}`)
  return data
}

export async function triggerSchedule(scheduleId) {
  if (!scheduleId) throw new Error('Missing schedule id')
  if (isMock) {
    await sleep(300)
    return { status: 'triggered', schedule_id: scheduleId, job_id: `mock-job-${Date.now()}` }
  }
  const { data } = await api.post(`/reports/schedules/${encodeURIComponent(scheduleId)}/trigger`)
  return data
}

export async function getSchedulerStatus() {
  if (isMock) {
    await sleep(100)
    return {
      status: 'ok',
      scheduler: { enabled: true, running: true, poll_interval_seconds: 60 },
      schedules: { total: 2, active: 1, next_run: null },
    }
  }
  const { data } = await api.get('/health/scheduler')
  return data
}

export async function getTemplateHtml(templateId) {
  if (!templateId) throw new Error('templateId is required')
  if (isMock) {
    return mock.getTemplateHtml(templateId)
  }
  const { data } = await api.get(`/templates/${encodeURIComponent(templateId)}/html`)
  return data
}

export async function editTemplateManual(templateId, html) {
  if (!templateId) throw new Error('templateId is required')
  if (typeof html !== 'string') throw new Error('Provide HTML text to save')
  if (isMock) {
    return mock.editTemplateManual(templateId, html)
  }
  const { data } = await api.post(`/templates/${encodeURIComponent(templateId)}/edit-manual`, { html })
  return data
}

export async function editTemplateAi(templateId, instructions, html) {
  if (!templateId) throw new Error('templateId is required')
  const text = typeof instructions === 'string' ? instructions.trim() : ''
  if (!text) throw new Error('Provide AI instructions before applying')
  if (isMock) {
    return mock.editTemplateAi(templateId, text, html)
  }
  const payload = { instructions: text }
  if (typeof html === 'string' && html.length) {
    payload.html = html
  }
  const { data } = await api.post(`/templates/${encodeURIComponent(templateId)}/edit-ai`, payload)
  return data
}

export async function undoTemplateEdit(templateId) {
  if (!templateId) throw new Error('templateId is required')
  if (isMock) {
    return mock.undoTemplateEdit(templateId)
  }
  const { data } = await api.post(`/templates/${encodeURIComponent(templateId)}/undo-last-edit`)
  return data
}

/**
 * Send a chat message for conversational template editing.
 * The AI will ask clarifying questions if needed before proposing changes.
 *
 * @param {string} templateId - The template ID
 * @param {Array<{role: string, content: string}>} messages - Conversation history
 * @param {string} [html] - Optional current HTML state
 * @returns {Promise<Object>} Chat response with message, ready_to_apply, proposed_changes, etc.
 */
export async function chatTemplateEdit(templateId, messages, html = null) {
  if (!templateId) throw new Error('templateId is required')
  if (!Array.isArray(messages) || messages.length === 0) {
    throw new Error('messages array is required')
  }
  if (isMock) {
    // Mock implementation
    await sleep(800)
    const lastMessage = messages[messages.length - 1]?.content || ''
    const isSimpleRequest = lastMessage.length > 50 || lastMessage.includes('change') || lastMessage.includes('update')
    return {
      status: 'ok',
      template_id: templateId,
      message: isSimpleRequest
        ? "I understand you want to make changes. Let me propose the following modifications..."
        : "Could you please provide more details about what changes you'd like to make to the template?",
      ready_to_apply: false,
      proposed_changes: null,
      follow_up_questions: isSimpleRequest ? null : [
        "What specific elements would you like to modify?",
        "What style changes do you have in mind?",
      ],
    }
  }
  const payload = { messages }
  if (html) {
    payload.html = html
  }
  const { data } = await api.post(`/templates/${encodeURIComponent(templateId)}/chat`, payload)
  return data
}

/**
 * Apply the HTML changes from a chat conversation.
 * Call this after the user confirms they want to apply the proposed changes.
 *
 * @param {string} templateId - The template ID
 * @param {string} html - The updated HTML to apply
 * @returns {Promise<Object>} Response with updated template info
 */
export async function applyChatTemplateEdit(templateId, html) {
  if (!templateId) throw new Error('templateId is required')
  if (typeof html !== 'string') throw new Error('html is required')
  if (isMock) {
    await sleep(400)
    return {
      status: 'ok',
      template_id: templateId,
      html,
      metadata: {
        lastEditType: 'chat',
        lastEditAt: new Date().toISOString(),
        lastEditNotes: 'AI chat-assisted HTML edit via template editor',
      },
      history: [],
      diff_summary: 'Changes applied via chat',
    }
  }
  const { data } = await api.post(`/templates/${encodeURIComponent(templateId)}/chat/apply`, { html })
  return data
}


/**
 * Send a chat message for conversational template creation (no template_id needed).
 * The AI will guide the user through creating a template from scratch.
 *
 * @param {Array<{role: string, content: string}>} messages - Conversation history
 * @param {string} [html] - Optional current HTML draft
 * @param {File} [samplePdf] - Optional sample PDF file for visual reference
 * @returns {Promise<Object>} Chat response with message, ready_to_apply, proposed_changes, etc.
 */
export async function chatTemplateCreate(messages, html = null, samplePdf = null, kind = 'pdf') {
  if (!Array.isArray(messages) || messages.length === 0) {
    throw new Error('messages array is required')
  }
  if (isMock) {
    await sleep(800)
    return {
      status: 'ok',
      message: samplePdf
        ? "I can see your sample PDF. I'll use its layout and styling as a reference. What would you like to keep or change from this design?"
        : "What kind of report template would you like to create? For example: invoice, sales summary, or inventory report.",
      ready_to_apply: false,
      proposed_changes: null,
      follow_up_questions: [
        "What type of report is this?",
        "What sections or columns do you need?",
      ],
    }
  }
  if (samplePdf) {
    const fd = new FormData()
    fd.append('messages_json', JSON.stringify(messages))
    if (html) fd.append('html', html)
    fd.append('sample_pdf', samplePdf)
    fd.append('kind', kind)
    const { data } = await api.post('/templates/chat-create', fd, {
      headers: { 'Content-Type': 'multipart/form-data' },
    })
    return data
  }
  const payload = { messages, kind }
  if (html) {
    payload.html = html
  }
  const { data } = await api.post('/templates/chat-create', payload)
  return data
}

/**
 * Persist a template that was created via the chat conversation.
 *
 * @param {string} name - Template name
 * @param {string} html - The finalized HTML
 * @param {string} [kind='pdf'] - Template kind (pdf or excel)
 * @returns {Promise<Object>} Response with template_id, name, kind
 */
export async function createTemplateFromChat(name, html, kind = 'pdf') {
  if (!name) throw new Error('name is required')
  if (typeof html !== 'string') throw new Error('html is required')
  if (isMock) {
    await sleep(400)
    const slug = name.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '')
    return {
      status: 'ok',
      template_id: slug || 'chat-template',
      name,
      kind,
    }
  }
  const { data } = await api.post('/templates/create-from-chat', { name, html, kind })
  return data
}


// B) Run a report for a date range (returns artifact URLs)

export async function runReport({
  templateId,
  connectionId,
  startDate,
  endDate,
  batchIds = null,
  keyValues,
  brandKitId,
  docx = false,
  xlsx = false,
  kind = 'pdf',
}) {
  const payload = {
    template_id: templateId,
    connection_id: connectionId,
    start_date: startDate,
    end_date: endDate,
  }
  if (Array.isArray(batchIds) && batchIds.length) {
    payload.batch_ids = batchIds
  }
  const preparedKeyValues = prepareKeyValues(keyValues)
  if (preparedKeyValues) {
    payload.key_values = preparedKeyValues
  }
  if (brandKitId) {
    payload.brand_kit_id = brandKitId
  }
  if (docx) {
    payload.docx = true
  }
  if (xlsx) {
    payload.xlsx = true
  }
  const { data } = await api.post(getTemplateRoutes(kind).run(), payload)
  return data
}

export async function runReportAsJob({
  templateId,
  templateName,
  connectionId,
  startDate,
  endDate,
  batchIds = null,
  keyValues,
  brandKitId,
  docx = false,
  xlsx = false,
  kind = 'pdf',
  emailRecipients,
  emailSubject,
  emailMessage,
  scheduleId,
}) {
  const payload = {
    template_id: templateId,
    template_name: templateName,
    connection_id: connectionId,
    start_date: startDate,
    end_date: endDate,
  }
  if (Array.isArray(batchIds) && batchIds.length) {
    payload.batch_ids = batchIds
  }
  const preparedKeyValues = prepareKeyValues(keyValues)
  if (preparedKeyValues) {
    payload.key_values = preparedKeyValues
  }
  if (brandKitId) payload.brand_kit_id = brandKitId
  if (docx) payload.docx = true
  if (xlsx) payload.xlsx = true
  if (Array.isArray(emailRecipients) && emailRecipients.length) {
    payload.email_recipients = emailRecipients
  }
  if (emailSubject) payload.email_subject = emailSubject
  if (emailMessage) payload.email_message = emailMessage
  if (scheduleId) payload.schedule_id = scheduleId
  if (isMock) {
    return mock.runReportAsJobMock(payload)
  }
  const { data } = await api.post(getTemplateRoutes(kind).runJob(), payload)
  return data
}

// C) Normalize a run responseG��s artifact URLs to absolute

export function normalizeRunArtifacts(run) {
  if (!run) return null
  return {
    ...run,
    html_url: withBase(run.html_url),
    pdf_url: withBase(run.pdf_url),
    docx_url: run.docx_url ? withBase(run.docx_url) : null,
    xlsx_url: run.xlsx_url ? withBase(run.xlsx_url) : null,
  }
}

export async function listReportRuns({ templateId, connectionId, scheduleId, limit = 20 } = {}) {
  if (isMock) {
    if (typeof mock.listReportRuns === 'function') {
      return mock.listReportRuns({ templateId, connectionId, scheduleId, limit })
    }
    return []
  }
  const params = new URLSearchParams()
  if (templateId) params.set('template_id', templateId)
  if (connectionId) params.set('connection_id', connectionId)
  if (scheduleId) params.set('schedule_id', scheduleId)
  if (limit) params.set('limit', String(limit))
  const endpoint = `/reports/runs${params.toString() ? `?${params.toString()}` : ''}`
  const { data } = await api.get(endpoint)
  return Array.isArray(data?.runs) ? data.runs : []
}

export async function getReportRun(runId) {
  if (!runId) throw new Error('Missing run id')
  if (isMock) {
    if (typeof mock.getReportRun === 'function') {
      return mock.getReportRun(runId)
    }
    return null
  }
  const { data } = await api.get(`/reports/runs/${encodeURIComponent(runId)}`)
  return data?.run || data
}

/**
 * Trigger on-demand DOCX generation for an existing report run.
 * The backend converts the run's PDF to DOCX (may take minutes for large reports).
 */
export async function generateDocx(runId) {
  if (!runId) throw new Error('Missing run id')
  const { data } = await api.post(`/reports/runs/${encodeURIComponent(runId)}/generate-docx`)
  return data?.run || data
}

/**
 * Queue DOCX generation as a background job (non-blocking).
 */
export async function generateDocxJob(runId) {
  if (!runId) throw new Error('Missing run id')
  const { data } = await api.post(`/reports/jobs/generate-docx/${encodeURIComponent(runId)}`)
  return data
}

// D) Discovery helper - delegates to discoverReports with simplified interface

export async function discoverBatches({
  templateId,
  connectionId,
  startDate,
  endDate,
  kind = 'pdf',
} = {}) {
  // Delegate to the working discoverReports implementation
  const result = await discoverReports({
    templateId,
    connectionId,
    startDate,
    endDate,
    kind,
  })
  // Return just the batches array for simplified API compatibility
  return { batches: result?.batches || [] }
}

export async function discoverReports({
  templateId,
  connectionId,
  startDate,
  endDate,
  keyValues,
  kind = 'pdf',
}) {
  const payload = {
    template_id: templateId,
    start_date: startDate,
    end_date: endDate,
  }
  if (connectionId) payload.connection_id = connectionId
  const preparedKeyValues = prepareKeyValues(keyValues)
  if (preparedKeyValues) {
    payload.key_values = preparedKeyValues
  }
  const { data } = await api.post(getTemplateRoutes(kind).discover(), payload)
  return data
}



/* ------------------------ Persistent state helpers ------------------------ */



export async function bootstrapState() {

  if (isMock) {

    return {

      status: 'ok',

      connections: [],

      templates: [],

      last_used: {},

    }

  }

  const { data } = await api.get('/state/bootstrap')

  return data

}

export async function listConnections() {

  if (isMock) {

    return { status: 'ok', connections: [] }

  }

  const { data } = await api.get('/connections')

  return data

}



export async function upsertConnection({ id, name, dbType, dbUrl, database, status, latencyMs, tags }) {

  if (isMock) {

    const record = {

      id: id || `conn_${Date.now()}`,

      name,

      db_type: dbType,

      status: status || 'connected',

      summary: database || dbUrl,

      lastConnected: new Date().toISOString(),

      lastLatencyMs: latencyMs ?? null,

      tags: tags || [],

      hasCredentials: true,

    }

    return record

  }

  const payload = {

    id,

    name,

    db_type: dbType,

    db_url: dbUrl,

    database,

    status,

    latency_ms: latencyMs,

    tags,

  }

  const { data } = await api.post('/connections', payload)

  return data?.connection

}



export async function deleteConnection(connectionId) {

  if (isMock) return { status: 'ok', connection_id: connectionId }

  const { data } = await api.delete(`/connections/${encodeURIComponent(connectionId)}`)

  return data

}



export async function healthcheckConnection(connectionId) {

  if (isMock) {

    return { status: 'ok', latency_ms: Math.floor(Math.random() * 120), connection_id: connectionId }

  }

  const { data } = await api.post(`/connections/${encodeURIComponent(connectionId)}/health`)

  return data

}

export async function getConnectionSchema(
  connectionId,
  { includeRowCounts = true, includeForeignKeys = true, sampleRows = 0 } = {},
) {
  if (!connectionId) throw new Error('Missing connection id')
  if (isMock) {
    if (typeof mock.getConnectionSchema === 'function') {
      return mock.getConnectionSchema({
        connectionId,
        includeRowCounts,
        includeForeignKeys,
        sampleRows,
      })
    }
    return { connection_id: connectionId, tables: [] }
  }
  const params = new URLSearchParams()
  if (includeRowCounts) params.set('include_row_counts', 'true')
  if (!includeForeignKeys) params.set('include_foreign_keys', 'false')
  if (sampleRows) params.set('sample_rows', String(sampleRows))
  const query = params.toString()
  const endpoint = `/connections/${encodeURIComponent(connectionId)}/schema${query ? `?${query}` : ''}`
  const { data } = await api.get(endpoint)
  return data
}

export async function getConnectionTablePreview(
  connectionId,
  { table, limit = 10, offset = 0 } = {},
) {
  if (!connectionId) throw new Error('Missing connection id')
  if (!table) throw new Error('Table name is required')
  if (isMock) {
    if (typeof mock.getConnectionTablePreview === 'function') {
      return mock.getConnectionTablePreview({ connectionId, table, limit, offset })
    }
    return { connection_id: connectionId, table, columns: [], rows: [] }
  }
  const params = new URLSearchParams()
  params.set('table', table)
  if (limit) params.set('limit', String(limit))
  if (offset) params.set('offset', String(offset))
  const endpoint = `/connections/${encodeURIComponent(connectionId)}/preview?${params.toString()}`
  const { data } = await api.get(endpoint)
  return data
}

export async function getSystemHealth() {
  if (isMock) {
    return {
      status: 'healthy',
      version: '4.0',
      timestamp: new Date().toISOString(),
      response_time_ms: 15,
      checks: {
        uploads_dir: { status: 'healthy', writable: true },
        state_dir: { status: 'healthy', writable: true },
        llm: { status: 'configured', message: 'Claude Code CLI available', model: 'sonnet' },
        configuration: {
          api_key_configured: true,
          rate_limiting_enabled: true,
          rate_limit: '100/60s',
          request_timeout: 300,
          max_upload_size_mb: 50,
          debug_mode: false,
        },
      },
    }
  }
  const { data } = await api.get('/health/detailed')
  return data
}

export async function getTokenUsage() {
  if (isMock) {
    return {
      status: 'ok',
      usage: {
        total_input_tokens: 125000,
        total_output_tokens: 45000,
        total_tokens: 170000,
        estimated_cost_usd: 2.85,
        request_count: 156,
      },
    }
  }
  const { data } = await api.get('/health/token-usage')
  return data
}

export async function recordLastUsed({ connectionId, templateId }) {

  if (isMock) return { status: 'ok', last_used: { connection_id: connectionId, template_id: templateId } }

  const { data } = await api.post('/state/last-used', {

    connection_id: connectionId,

    template_id: templateId,

  })

  return data?.last_used

}

export async function listJobs({ statuses, types, limit = 25, activeOnly = false } = {}) {
  if (isMock) {
    const mockResponse = await mock.listJobsMock({ statuses, types, limit, activeOnly })
    return { jobs: Array.isArray(mockResponse?.jobs) ? mockResponse.jobs : [] }
  }
  const params = new URLSearchParams()
  if (Array.isArray(statuses)) {
    statuses.filter(Boolean).forEach((status) => params.append('status', status))
  }
  if (Array.isArray(types)) {
    types.filter(Boolean).forEach((type) => params.append('type', type))
  }
  if (limit) {
    params.set('limit', String(limit))
  }
  if (activeOnly) {
    params.set('active_only', 'true')
  }
  const query = params.toString()
  const endpoint = `/jobs${query ? `?${query}` : ''}`
  const { data } = await api.get(endpoint)
  return { jobs: Array.isArray(data?.jobs) ? data.jobs : [] }
}

export async function getJob(jobId) {
  if (!jobId) throw new Error('Missing job id')
  if (isMock) {
    return mock.getJobMock(jobId)
  }
  const { data } = await api.get(`/jobs/${encodeURIComponent(jobId)}`)
  return data?.job
}

export async function cancelJob(jobId, options = {}) {
  if (!jobId) throw new Error('Missing job id')
  const force = Boolean(options?.force)
  if (isMock) {
    return { status: 'cancelled', job_id: jobId, force }
  }
  const endpoint = `/jobs/${encodeURIComponent(jobId)}/cancel${force ? '?force=true' : ''}`
  const { data } = await api.post(endpoint)
  return data?.job || data
}

export async function retryJob(jobId) {
  if (!jobId) throw new Error('Missing job id')
  if (isMock) {
    await sleep(400)
    return {
      status: 'ok',
      message: 'Job retry queued successfully',
      original_job_id: jobId,
      new_job: { id: `job-retry-${Date.now()}`, status: 'pending' },
    }
  }
  const { data } = await api.post(`/jobs/${encodeURIComponent(jobId)}/retry`)
  return data
}


/* ------------------------ Document Analysis API ------------------------ */

/**
 * Upload and analyze a document (PDF or Excel) using AI.
 * Returns extracted tables, data points, and chart suggestions.
 *
 * @param {Object} options - Analysis options
 * @param {File} options.file - The file to analyze
 * @param {string} [options.connectionId] - Optional database connection for context
 * @param {string} [options.analysisType] - Type of analysis: 'comprehensive', 'tables', 'summary'
 * @param {Function} [options.onProgress] - Progress callback for streaming events
 * @param {AbortSignal} [options.signal] - AbortController signal for cancellation
 * @returns {Promise<Object>} Analysis result with tables, dataPoints, charts, summary
 */
export async function analyzeDocument({
  file,
  connectionId,
  analysisType = 'comprehensive',
  onProgress,
  signal,
} = {}) {
  if (!file) throw new Error('File is required for document analysis')

  if (signal?.aborted) {
    throw new DOMException('Aborted', 'AbortError')
  }

  const form = new FormData()
  form.append('file', file)
  if (connectionId) form.append('connection_id', connectionId)
  form.append('analysis_type', analysisType)

  const res = await fetchWithIntent(`${API_BASE}/analyze/upload`, {
    method: 'POST',
    body: form,
    signal,
  })

  return handleStreamingResponse(res, {
    onEvent: onProgress,
    errorMessage: 'Document analysis failed',
  })
}

/**
 * Get a previously completed analysis by ID.
 *
 * @param {string} analysisId - The analysis ID
 * @returns {Promise<Object>} The analysis result
 */
export async function getAnalysis(analysisId) {
  if (!analysisId) throw new Error('analysisId is required')
  const { data } = await api.get(`/analyze/${encodeURIComponent(analysisId)}`)
  return data
}

/**
 * Get extracted data from an analysis in a specific format.
 *
 * @param {string} analysisId - The analysis ID
 * @param {Object} options - Options
 * @param {string} [options.format] - Output format: 'json', 'csv', 'dataframe'
 * @param {string} [options.tableId] - Specific table ID to export
 * @returns {Promise<Object>} The extracted data
 */
export async function getAnalysisData(analysisId, { format = 'json', tableId } = {}) {
  if (!analysisId) throw new Error('analysisId is required')
  const params = new URLSearchParams()
  params.set('format', format)
  if (tableId) params.set('table_id', tableId)
  const { data } = await api.get(`/analyze/${encodeURIComponent(analysisId)}/data?${params}`)
  return data
}

/**
 * Get AI-suggested charts for an analysis.
 *
 * @param {string} analysisId - The analysis ID
 * @param {Object} options - Options
 * @param {string} [options.question] - Natural language question for chart focus
 * @param {number} [options.limit] - Maximum number of chart suggestions
 * @returns {Promise<Object>} Chart suggestions
 */
export async function getAnalysisChartSuggestions(analysisId, { question, limit = 5 } = {}) {
  if (!analysisId) throw new Error('analysisId is required')
  const payload = {}
  if (question) payload.question = question
  if (limit) payload.limit = limit
  const { data } = await api.post(`/analyze/${encodeURIComponent(analysisId)}/charts/suggest`, payload)
  return data
}

/**
 * Quick document extraction without full AI analysis.
 * Faster but returns only raw extracted tables.
 *
 * @param {Object} options - Extraction options
 * @param {File} options.file - The file to extract from
 * @returns {Promise<Object>} Extracted tables and metadata
 */
export async function extractDocument({ file } = {}) {
  if (!file) throw new Error('File is required for extraction')
  const form = new FormData()
  form.append('file', file)
  const { data } = await api.post('/analyze/extract', form, {
    headers: { 'Content-Type': 'multipart/form-data' },
  })
  return data
}


/* ------------------------ Analytics API ------------------------ */

/**
 * Get dashboard analytics data including metrics, trends, and recent activity.
 * @returns {Promise<Object>} Dashboard analytics data
 */
export async function getDashboardAnalytics() {
  if (isMock) {
    await sleep(300)
    return {
      summary: {
        totalConnections: 3,
        activeConnections: 2,
        totalTemplates: 8,
        approvedTemplates: 6,
        pdfTemplates: 5,
        excelTemplates: 3,
        totalJobs: 45,
        activeJobs: 2,
        completedJobs: 38,
        failedJobs: 5,
        totalSchedules: 4,
        activeSchedules: 3,
      },
      metrics: {
        successRate: 88.4,
        avgConnectionLatency: 45.2,
        jobsToday: 5,
        jobsThisWeek: 23,
        jobsThisMonth: 45,
      },
      topTemplates: [
        { id: 'tpl-1', name: 'Sales Report', kind: 'pdf', runCount: 15 },
        { id: 'tpl-2', name: 'Inventory', kind: 'excel', runCount: 12 },
      ],
      jobsTrend: [
        { date: '2024-01-14', label: 'Sun', total: 3, completed: 3, failed: 0 },
        { date: '2024-01-15', label: 'Mon', total: 8, completed: 7, failed: 1 },
        { date: '2024-01-16', label: 'Tue', total: 5, completed: 5, failed: 0 },
        { date: '2024-01-17', label: 'Wed', total: 6, completed: 5, failed: 1 },
        { date: '2024-01-18', label: 'Thu', total: 4, completed: 4, failed: 0 },
        { date: '2024-01-19', label: 'Fri', total: 7, completed: 6, failed: 1 },
        { date: '2024-01-20', label: 'Sat', total: 2, completed: 2, failed: 0 },
      ],
      recentActivity: [],
      timestamp: new Date().toISOString(),
    }
  }
  const { data } = await api.get('/analytics/dashboard')
  return data
}

/**
 * Get usage statistics over a time period.
 * @param {string} period - Time period: 'day', 'week', or 'month'
 * @returns {Promise<Object>} Usage statistics
 */
export async function getUsageStatistics(period = 'week') {
  if (isMock) {
    await sleep(200)
    return {
      period,
      totalJobs: 23,
      byStatus: { completed: 20, failed: 2, cancelled: 1 },
      byKind: { pdf: 15, excel: 8 },
      templateBreakdown: [],
    }
  }
  const { data } = await api.get(`/analytics/usage?period=${period}`)
  return data
}

/**
 * Get report generation history with filtering.
 * @param {Object} options - Filter options
 * @returns {Promise<Object>} Report history with pagination
 */
export async function getReportHistory({ limit = 50, offset = 0, status, templateId } = {}) {
  if (isMock) {
    await sleep(200)
    return { history: [], total: 0, limit, offset, hasMore: false }
  }
  const params = new URLSearchParams()
  params.set('limit', String(limit))
  params.set('offset', String(offset))
  if (status) params.set('status', status)
  if (templateId) params.set('template_id', templateId)
  const { data } = await api.get(`/analytics/reports/history?${params}`)
  return data
}


/* ------------------------ Activity Log API ------------------------ */

/**
 * Get activity log with optional filtering.
 * @param {Object} options - Filter options
 * @returns {Promise<Object>} Activity log entries
 */
export async function getActivityLog({ limit = 50, offset = 0, entityType, action } = {}) {
  if (isMock) {
    await sleep(200)
    return { activities: [], limit, offset }
  }
  const params = new URLSearchParams()
  params.set('limit', String(limit))
  params.set('offset', String(offset))
  if (entityType) params.set('entity_type', entityType)
  if (action) params.set('action', action)
  const { data } = await api.get(`/analytics/activity?${params}`)
  return data
}

/**
 * Log an activity event.
 * @param {Object} activity - Activity data
 * @returns {Promise<Object>} Created activity entry
 */
export async function logActivity({ action, entityType, entityId, entityName, details } = {}) {
  if (isMock) {
    await sleep(100)
    return { activity: { id: `act-${Date.now()}`, action, entityType, entityId, timestamp: new Date().toISOString() } }
  }
  const params = new URLSearchParams()
  params.set('action', action)
  params.set('entity_type', entityType)
  if (entityId) params.set('entity_id', entityId)
  if (entityName) params.set('entity_name', entityName)
  const { data } = await api.post(`/analytics/activity?${params}`, details || {})
  return data
}

/**
 * Clear all activity log entries.
 * @returns {Promise<Object>} Number of entries cleared
 */
export async function clearActivityLog() {
  if (isMock) {
    await sleep(100)
    return { cleared: 0 }
  }
  const { data } = await api.delete('/analytics/activity')
  return data
}


/* ------------------------ Favorites API ------------------------ */

/**
 * Get all favorites with enriched details.
 * @returns {Promise<Object>} Favorites with template and connection details
 */
export async function getFavorites() {
  if (isMock) {
    await sleep(200)
    return { templates: [], connections: [] }
  }
  const { data } = await api.get('/analytics/favorites')
  return data
}

/**
 * Add an item to favorites.
 * @param {string} entityType - 'templates' or 'connections'
 * @param {string} entityId - ID of the item
 * @returns {Promise<Object>} Result
 */
export async function addFavorite(entityType, entityId) {
  if (isMock) {
    await sleep(100)
    return { added: true, entityType, entityId }
  }
  const { data } = await api.post(`/analytics/favorites/${entityType}/${encodeURIComponent(entityId)}`)
  return data
}

/**
 * Remove an item from favorites.
 * @param {string} entityType - 'templates' or 'connections'
 * @param {string} entityId - ID of the item
 * @returns {Promise<Object>} Result
 */
export async function removeFavorite(entityType, entityId) {
  if (isMock) {
    await sleep(100)
    return { removed: true, entityType, entityId }
  }
  const { data } = await api.delete(`/analytics/favorites/${entityType}/${encodeURIComponent(entityId)}`)
  return data
}

/**
 * Check if an item is a favorite.
 * @param {string} entityType - 'templates' or 'connections'
 * @param {string} entityId - ID of the item
 * @returns {Promise<Object>} Result with isFavorite boolean
 */
export async function checkFavorite(entityType, entityId) {
  if (isMock) {
    await sleep(50)
    return { isFavorite: false, entityType, entityId }
  }
  const { data } = await api.get(`/analytics/favorites/${entityType}/${encodeURIComponent(entityId)}`)
  return data
}


/* ------------------------ User Preferences API ------------------------ */

/**
 * Get user preferences from server.
 * @returns {Promise<Object>} User preferences
 */
export async function getUserPreferences() {
  if (isMock) {
    await sleep(100)
    return { preferences: {} }
  }
  const { data } = await api.get('/analytics/preferences')
  return data
}

/**
 * Update user preferences.
 * @param {Object} updates - Preference updates
 * @returns {Promise<Object>} Updated preferences
 */
export async function updateUserPreferences(updates) {
  if (isMock) {
    await sleep(100)
    return { preferences: updates }
  }
  const { data } = await api.put('/analytics/preferences', updates)
  return data
}

/**
 * Set a single user preference.
 * @param {string} key - Preference key
 * @param {any} value - Preference value
 * @returns {Promise<Object>} Updated preferences
 */
export async function setUserPreference(key, value) {
  if (isMock) {
    await sleep(100)
    return { preferences: { [key]: value } }
  }
  const { data } = await api.put(`/analytics/preferences/${encodeURIComponent(key)}`, { value })
  return data
}


/* ------------------------ SMTP Settings API ------------------------ */

/**
 * Get saved SMTP settings (password masked).
 */
export async function getSmtpSettings() {
  if (isMock) {
    await sleep(100)
    return { smtp: {} }
  }
  const { data } = await api.get('/analytics/settings/smtp')
  return data
}

/**
 * Save SMTP settings.
 */
export async function saveSmtpSettings(settings) {
  if (isMock) {
    await sleep(200)
    return { smtp: settings, message: 'SMTP settings saved' }
  }
  const { data } = await api.put('/analytics/settings/smtp', settings)
  return data
}

/**
 * Test SMTP connection.
 */
export async function testSmtpConnection() {
  if (isMock) {
    await sleep(500)
    return { status: 'connected', message: 'SMTP connection successful' }
  }
  const { data } = await api.post('/analytics/settings/smtp/test')
  return data
}


/* ------------------------ Export/Backup API ------------------------ */

/**
 * Export all configuration as JSON.
 * @returns {Promise<Object>} Exported configuration
 */
export async function exportConfiguration() {
  if (isMock) {
    await sleep(200)
    return {
      version: '1.0',
      exportedAt: new Date().toISOString(),
      data: {
        connections: [],
        templates: [],
        schedules: [],
        favorites: { templates: [], connections: [] },
        preferences: {},
      },
    }
  }
  const { data } = await api.get('/analytics/export/config')
  return data
}

/**
 * Download configuration as a JSON file.
 */
export async function downloadConfiguration() {
  const config = await exportConfiguration()
  const blob = new Blob([JSON.stringify(config, null, 2)], { type: 'application/json' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = `neurareport-config-${Date.now()}.json`
  document.body.appendChild(link)
  link.click()
  document.body.removeChild(link)
  URL.revokeObjectURL(url)
  return config
}


/* ------------------------ Global Search API ------------------------ */

/**
 * Search across templates, connections, and jobs.
 * @param {string} query - Search query
 * @param {Object} options - Search options
 * @returns {Promise<Object>} Search results
 */
export async function globalSearch(query, { types, limit = 20 } = {}) {
  if (!query || query.trim().length < 1) {
    return { query: '', results: [], total: 0 }
  }
  if (isMock) {
    await sleep(150)
    return { query, results: [], total: 0 }
  }
  const params = new URLSearchParams()
  params.set('q', query)
  if (types) params.set('types', types)
  if (limit) params.set('limit', String(limit))
  const { data } = await api.get(`/analytics/search?${params}`)
  return data
}


// ==================== Notifications API ====================

/**
 * Get notifications.
 * @param {Object} options - Options
 * @returns {Promise<Object>} Notifications data
 */
export async function getNotifications({ limit = 50, unreadOnly = false } = {}) {
  if (isMock) {
    await sleep(100)
    return { notifications: [], unreadCount: 0, total: 0 }
  }
  const params = new URLSearchParams()
  params.set('limit', String(limit))
  if (unreadOnly) params.set('unread_only', 'true')
  const { data } = await api.get(`/analytics/notifications?${params}`)
  return data
}

/**
 * Get unread notification count.
 * @returns {Promise<Object>} Unread count
 */
export async function getUnreadNotificationCount() {
  if (isMock) {
    return { unreadCount: 0 }
  }
  const { data } = await api.get('/analytics/notifications/unread-count')
  return data
}

/**
 * Create a notification.
 * @param {Object} notification - Notification data
 * @returns {Promise<Object>} Created notification
 */
export async function createNotification({ title, message, type = 'info', link, entityType, entityId }) {
  if (isMock) {
    await sleep(100)
    return { notification: { id: Date.now(), title, message, type, read: false } }
  }
  const { data } = await api.post('/analytics/notifications', {
    title,
    message,
    type,
    link,
    entityType,
    entityId,
  })
  return data
}

/**
 * Mark a notification as read.
 * @param {string} notificationId - Notification ID
 * @returns {Promise<Object>} Result
 */
export async function markNotificationRead(notificationId) {
  if (isMock) {
    await sleep(50)
    return { marked: true }
  }
  const { data } = await api.put(`/analytics/notifications/${notificationId}/read`)
  return data
}

/**
 * Mark all notifications as read.
 * @returns {Promise<Object>} Result with count
 */
export async function markAllNotificationsRead() {
  if (isMock) {
    await sleep(50)
    return { markedCount: 0 }
  }
  const { data } = await api.put('/analytics/notifications/read-all')
  return data
}

/**
 * Delete a notification.
 * @param {string} notificationId - Notification ID
 * @returns {Promise<Object>} Result
 */
export async function deleteNotification(notificationId) {
  if (isMock) {
    await sleep(50)
    return { deleted: true }
  }
  const { data } = await api.delete(`/analytics/notifications/${notificationId}`)
  return data
}

/**
 * Clear all notifications.
 * @returns {Promise<Object>} Result with count
 */
export async function clearAllNotifications() {
  if (isMock) {
    await sleep(50)
    return { clearedCount: 0 }
  }
  const { data } = await api.delete('/analytics/notifications')
  return data
}


// ==================== Template Tags API ====================

/**
 * Update tags for a template.
 * @param {string} templateId - Template ID
 * @param {string[]} tags - Array of tags
 * @returns {Promise<Object>} Updated tags
 */
export async function updateTemplateTags(templateId, tags) {
  if (isMock) {
    await sleep(100)
    return { template_id: templateId, tags }
  }
  const { data } = await api.put(`/templates/${encodeURIComponent(templateId)}/tags`, { tags })
  return data
}

/**
 * Get all unique tags across all templates.
 * @returns {Promise<Object>} Tags data with counts
 */
export async function getAllTemplateTags() {
  if (isMock) {
    await sleep(100)
    return { tags: [], tagCounts: {}, total: 0 }
  }
  const { data } = await api.get('/templates/tags/all')
  return data
}


// ==================== Bulk Operations API ====================

/**
 * Bulk delete templates.
 * @param {string[]} templateIds - Template IDs to delete
 * @returns {Promise<Object>} Result with deleted and failed counts
 */
export async function bulkDeleteTemplates(templateIds) {
  if (isMock) {
    await sleep(200)
    return { deleted: templateIds, deletedCount: templateIds.length, failed: [], failedCount: 0 }
  }
  const { data } = await api.post('/analytics/bulk/templates/delete', { templateIds })
  return data
}

/**
 * Bulk update template status.
 * @param {string[]} templateIds - Template IDs
 * @param {string} status - New status
 * @returns {Promise<Object>} Result with updated and failed counts
 */
export async function bulkUpdateTemplateStatus(templateIds, status) {
  if (isMock) {
    await sleep(200)
    return { updated: templateIds, updatedCount: templateIds.length, failed: [], failedCount: 0 }
  }
  const { data } = await api.post('/analytics/bulk/templates/update-status', { templateIds, status })
  return data
}

/**
 * Bulk add tags to templates.
 * @param {string[]} templateIds - Template IDs
 * @param {string[]} tags - Tags to add
 * @returns {Promise<Object>} Result with updated and failed counts
 */
export async function bulkAddTemplateTags(templateIds, tags) {
  if (isMock) {
    await sleep(200)
    return { updated: templateIds, updatedCount: templateIds.length, failed: [], failedCount: 0 }
  }
  const { data } = await api.post('/analytics/bulk/templates/add-tags', { templateIds, tags })
  return data
}

/**
 * Bulk cancel jobs.
 * @param {string[]} jobIds - Job IDs to cancel
 * @returns {Promise<Object>} Result with cancelled and failed counts
 */
export async function bulkCancelJobs(jobIds) {
  if (isMock) {
    await sleep(200)
    return { cancelled: jobIds, cancelledCount: jobIds.length, failed: [], failedCount: 0 }
  }
  const { data } = await api.post('/analytics/bulk/jobs/cancel', { jobIds })
  return data
}

/**
 * Bulk delete jobs from history.
 * @param {string[]} jobIds - Job IDs to delete
 * @returns {Promise<Object>} Result with deleted and failed counts
 */
export async function bulkDeleteJobs(jobIds) {
  if (isMock) {
    await sleep(200)
    return { deleted: jobIds, deletedCount: jobIds.length, failed: [], failedCount: 0 }
  }
  const { data } = await api.post('/analytics/bulk/jobs/delete', { jobIds })
  return data
}


// ==================== Logger Integration API ====================

/**
 * Discover available Logger databases on the network.
 * @returns {Promise<Object>} Discovery results with databases array
 */
export async function discoverLoggerDatabases() {
  if (isMock) {
    await sleep(300)
    return { databases: [] }
  }
  const { data } = await api.get('/logger/discover')
  return data
}

/**
 * Get devices from a Logger database.
 * @param {string} connectionId - Connection ID of the Logger database
 * @returns {Promise<Object>} Devices list
 */
export async function getLoggerDevices(connectionId) {
  const { data } = await api.get(`/logger/${encodeURIComponent(connectionId)}/devices`)
  return data
}

/**
 * Get device schemas from a Logger database.
 * @param {string} connectionId - Connection ID
 * @returns {Promise<Object>} Schemas with fields
 */
export async function getLoggerSchemas(connectionId) {
  const { data } = await api.get(`/logger/${encodeURIComponent(connectionId)}/schemas`)
  return data
}

/**
 * Get logging jobs from a Logger database.
 * @param {string} connectionId - Connection ID
 * @returns {Promise<Object>} Jobs list
 */
export async function getLoggerJobs(connectionId) {
  const { data } = await api.get(`/logger/${encodeURIComponent(connectionId)}/jobs`)
  return data
}

/**
 * Get execution history for a Logger job.
 * @param {string} connectionId - Connection ID
 * @param {string} jobId - Job ID
 * @param {number} [limit=50] - Max runs to return
 * @returns {Promise<Object>} Job runs list
 */
export async function getLoggerJobRuns(connectionId, jobId, limit = 50) {
  const { data } = await api.get(`/logger/${encodeURIComponent(connectionId)}/jobs/${encodeURIComponent(jobId)}/runs?limit=${limit}`)
  return data
}

/**
 * Get storage targets from a Logger database.
 * @param {string} connectionId - Connection ID
 * @returns {Promise<Object>} Storage targets list
 */
export async function getLoggerStorageTargets(connectionId) {
  const { data } = await api.get(`/logger/${encodeURIComponent(connectionId)}/storage-targets`)
  return data
}

/**
 * Get device tables from a Logger database.
 * @param {string} connectionId - Connection ID
 * @returns {Promise<Object>} Device tables list
 */
export async function getLoggerDeviceTables(connectionId) {
  const { data } = await api.get(`/logger/${encodeURIComponent(connectionId)}/device-tables`)
  return data
}

export default api
