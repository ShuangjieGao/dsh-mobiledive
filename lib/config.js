const DEFAULT_CONFIG = {
  enabled: true,
  baseUrl: 'http://127.0.0.1:17853',
  token: '',
  tokenEnv: 'MOBILEDIVE_SERVER_TOKEN',
  autoStart: false,
  command: 'mobiledive',
  args: ['serve'],
  cwd: '',
  env: {},
  startupTimeoutMs: 15000,
  requestTimeoutMs: 20000,
  decideTimeoutMs: 30000,
  loopStartTimeoutMs: 15000,
  attachImages: true,
}

function asString(value, fallback) {
  if (value === undefined || value === null) return fallback
  return String(value)
}

function asNumber(value, fallback) {
  const n = Number(value)
  return Number.isFinite(n) && n >= 0 ? n : fallback
}

function asStringArray(value, fallback) {
  if (Array.isArray(value)) return value.map(String)
  if (typeof value === 'string' && value.trim()) return value.trim().split(/\s+/)
  return fallback
}

function asEnv(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return {}
  const out = {}
  for (const [k, v] of Object.entries(value)) {
    if (v !== undefined && v !== null) out[String(k)] = String(v)
  }
  return out
}

export function normalizeConfig(raw) {
  const cfg = raw && typeof raw === 'object' ? raw : {}
  const baseUrl = asString(cfg.baseUrl, DEFAULT_CONFIG.baseUrl).replace(/\/+$/, '')
  const tokenEnv = asString(cfg.tokenEnv, DEFAULT_CONFIG.tokenEnv)
  const envToken = tokenEnv ? process.env[tokenEnv] : ''
  return {
    enabled: cfg.enabled !== false,
    baseUrl: /^https?:\/\//i.test(baseUrl) ? baseUrl : DEFAULT_CONFIG.baseUrl,
    token: asString(cfg.token, '') || asString(envToken, ''),
    tokenEnv,
    autoStart: cfg.autoStart === true,
    command: asString(cfg.command, DEFAULT_CONFIG.command),
    args: asStringArray(cfg.args, DEFAULT_CONFIG.args),
    cwd: asString(cfg.cwd, ''),
    env: asEnv(cfg.env),
    startupTimeoutMs: asNumber(cfg.startupTimeoutMs, DEFAULT_CONFIG.startupTimeoutMs),
    requestTimeoutMs: asNumber(cfg.requestTimeoutMs, DEFAULT_CONFIG.requestTimeoutMs),
    decideTimeoutMs: asNumber(cfg.decideTimeoutMs, DEFAULT_CONFIG.decideTimeoutMs),
    loopStartTimeoutMs: asNumber(cfg.loopStartTimeoutMs, DEFAULT_CONFIG.loopStartTimeoutMs),
    attachImages: cfg.attachImages !== false,
  }
}

export { DEFAULT_CONFIG }