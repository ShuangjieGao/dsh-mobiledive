import http from 'node:http'
import https from 'node:https'

function makeAgents() {
  return {
    http: new http.Agent({ keepAlive: true, maxSockets: 4, maxFreeSockets: 2, timeout: 60000 }),
    https: new https.Agent({ keepAlive: true, maxSockets: 4, maxFreeSockets: 2, timeout: 60000 }),
  }
}

export class MobilediveClient {
  constructor(config) {
    this.config = config
    this.baseUrl = new URL(config.baseUrl)
    this.basePath = this.baseUrl.pathname.replace(/\/+$/, '')
    this.agents = makeAgents()
  }

  _headers(extra = {}) {
    const headers = {
      Accept: 'application/json',
      Connection: 'keep-alive',
      'User-Agent': 'dsh-mobiledive/0.1.0',
      ...extra,
    }
    if (this.config.token) headers.Authorization = `Bearer ${this.config.token}`
    return headers
  }

  request(method, path, body, options = {}) {
    const url = new URL(this.basePath + path, this.baseUrl)
    const isHttps = url.protocol === 'https:'
    const transport = isHttps ? https : http
    const payload = body === undefined ? null : Buffer.from(JSON.stringify(body), 'utf8')
    const timeoutMs = Math.max(100, Number(options.timeoutMs || this.config.requestTimeoutMs))
    const headers = this._headers(payload ? {
      'Content-Type': 'application/json',
      'Content-Length': payload.length,
    } : {})
    return new Promise((resolve, reject) => {
      const req = transport.request({
        protocol: url.protocol,
        hostname: url.hostname,
        port: url.port || (isHttps ? 443 : 80),
        path: url.pathname + url.search,
        method,
        headers,
        agent: isHttps ? this.agents.https : this.agents.http,
        signal: options.signal,
      }, (res) => {
        const chunks = []
        res.on('data', (chunk) => chunks.push(chunk))
        res.on('end', () => {
          const raw = Buffer.concat(chunks)
          let parsed = null
          const text = raw.toString('utf8')
          try {
            parsed = text ? JSON.parse(text) : {}
          } catch {
            parsed = { ok: false, error: text.slice(0, 500) }
          }
          if (res.statusCode >= 400) {
            const message = parsed && typeof parsed.error === 'string'
              ? parsed.error
              : `HTTP ${res.statusCode} ${text.slice(0, 300)}`
            const err = new Error(message)
            err.status = res.statusCode
            err.body = parsed
            reject(err)
            return
          }
          resolve(parsed)
        })
      })
      req.setTimeout(timeoutMs, () => {
        req.destroy(new Error(`请求 mobiledive 超时（${timeoutMs}ms）：${method} ${path}`))
      })
      req.on('error', reject)
      if (payload) req.write(payload)
      req.end()
    })
  }

  get(path, options = {}) {
    return this.request('GET', path, undefined, options)
  }

  post(path, body, options = {}) {
    return this.request('POST', path, body, options)
  }

  close() {
    try { this.agents.http.destroy() } catch { /* ignore */ }
    try { this.agents.https.destroy() } catch { /* ignore */ }
  }
}