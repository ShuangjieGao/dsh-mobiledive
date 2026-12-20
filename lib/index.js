/**
 * dsh-mobiledive —— 把 Mobiledive（gemini-decision-2 / SystemOne 快决策 + 设备控制）
 * 暴露为 DSH 工具。宿主侧使用标准 Cordis 插件接口 + 纯 Node 内置模块，不依赖任何原生包，
 * 同一份插件包可装在 Windows / macOS / Linux / Android Debian chroot 的 DSH 上。
 *
 * 所有平台差异都留在本机 `mobiledive serve` 的设备后端里：
 *   - Android/Debian chroot: scrcpy 流式采集 + nsenter 输入
 *   - Windows/macOS/Linux PC: adb 截屏 + adb input（连接 USB/无线 ADB 手机）
 *   - Mock: 单元测试/无设备演示
 */
import { spawn } from 'node:child_process'
import { promises as fs } from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { MobilediveClient } from './client.js'
import { normalizeConfig } from './config.js'

export const name = 'dsh-mobiledive'
export const inject = ['tools']

const TOOL_OUTPUT_SCHEMA = { type: 'object', additionalProperties: true }
const JSON_RENDER = (_args, value) => [{ type: 'text', text: JSON.stringify(value, null, 2) }]

function objectSchema(properties, required = []) {
  return { type: 'object', properties, required, additionalProperties: false }
}

function isLoopbackRequest(req) {
  const addr = req?.socket?.remoteAddress || ''
  return addr === '127.0.0.1' || addr === '::1' || addr === '::ffff:127.0.0.1'
}

function clampInt(value, fallback, lo, hi) {
  const n = Number(value)
  if (!Number.isFinite(n)) return fallback
  return Math.max(lo, Math.min(hi, Math.trunc(n)))
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

/** Owns the optional child `mobiledive serve` process on the local host. */
class DaemonManager {
  constructor(config, client, log) {
    this.config = config
    this.client = client
    this.log = log
    this.child = null
    this.stderrTail = ''
    this.stdoutTail = ''
    this.healthyUntil = 0
    this.starting = null
  }

  async health(timeoutMs = 1500) {
    return this.client.get('/health', { timeoutMs })
  }

  async ensure() {
    if (!this.config.autoStart) return
    if (Date.now() < this.healthyUntil) return
    let reachable = false
    try {
      const h = await this.health(2000)
      if (h?.ok) {
        this.healthyUntil = Date.now() + 5000
        return
      }
      reachable = true
    } catch {
      /* not running; below */
    }
    if (!this.starting) {
      this.starting = this._spawnAndWait(!reachable).finally(() => { this.starting = null })
    }
    await this.starting
  }

  async _spawnAndWait(spawnIfMissing = true) {
    const { command, args, cwd, env, startupTimeoutMs } = this.config
    if (!this.child || this.child.exitCode !== null) {
      if (!spawnIfMissing) {
        // An existing daemon already answers /health (e.g. still opening scrcpy);
        // wait for it instead of spawning a duplicate that would fail to bind.
        await this._waitHealth(startupTimeoutMs)
        return
      }
      this.log('starting daemon:', command, ...args)
      this.stderrTail = ''
      this.stdoutTail = ''
      const child = spawn(command, args, {
        cwd: cwd || undefined,
        env: { ...process.env, ...env },
        stdio: ['ignore', 'pipe', 'pipe'],
        windowsHide: true,
      })
      this.child = child
      const appendTail = (prev, chunk) => (prev + chunk.toString()).slice(-2000)
      child.stdout?.on('data', (chunk) => {
        const text = chunk.toString().trim()
        if (text) this.log('daemon:', text)
        this.stdoutTail = appendTail(this.stdoutTail, chunk)
      })
      child.stderr?.on('data', (chunk) => {
        this.stderrTail = appendTail(this.stderrTail, chunk)
      })
      child.on('error', (err) => {
        this.log('daemon spawn error:', err?.message || err)
      })
      child.on('exit', (code, signal) => {
        this.log('daemon exited:', code, signal || '')
        if (this.child === child) this.child = null
        this.healthyUntil = 0
      })
    }
    await this._waitHealth(startupTimeoutMs)
    if (this.child && this.child.exitCode !== null) {
      throw new Error(`mobiledive serve 启动后立即退出（code=${this.child.exitCode}）${this.stderrTail ? '：' + this.stderrTail.trim() : ''}`)
    }
  }

  async _waitHealth(startupTimeoutMs) {
    const deadline = Date.now() + startupTimeoutMs
    let lastErr = ''
    while (Date.now() < deadline) {
      const child = this.child
      if (child && child.exitCode !== null) {
        this.child = null
        throw new Error(`mobiledive serve 启动后立即退出（code=${child.exitCode}）${this.stderrTail ? '：' + this.stderrTail.trim() : ''}`)
      }
      try {
        const h = await this.health(2000)
        if (h?.ok) {
          this.healthyUntil = Date.now() + 5000
          return true
        }
        lastErr = h?.device?.reason || 'health.ok=false'
      } catch (err) {
        lastErr = err?.message || String(err)
      }
      await sleep(300)
    }
    throw new Error(`等待 mobiledive serve 启动超时（${startupTimeoutMs}ms，最后错误：${lastErr}）${this.stderrTail ? '；stderr: ' + this.stderrTail.trim() : ''}`)
  }

  stop() {
    const child = this.child
    this.child = null
    if (!child || child.exitCode !== null) return
    try { child.kill() } catch { /* ignore */ }
  }
}

export function apply(ctx, rawConfig) {
  const config = normalizeConfig(rawConfig)
  const log = (...args) => {
    try { console.info('[mobiledive]', ...args) } catch { /* ignore */ }
  }
  if (!config.enabled) {
    log('disabled by config')
    return
  }

  const client = new MobilediveClient(config)
  const daemon = new DaemonManager(config, client, log)
  const disposers = []

  const registerTool = (definition) => {
    const dispose = ctx.tools.register(definition)
    if (typeof dispose === 'function') disposers.push(dispose)
  }

  const ensureService = async () => {
    if (!config.autoStart) return
    try {
      await daemon.ensure()
    } catch (err) {
      throw new Error(`无法启动本机 mobiledive serve：${err?.message || err}`)
    }
  }

  const wrapError = (err) => {
    const message = err?.message || String(err)
    if (err?.code === 'ECONNREFUSED' || err?.code === 'ECONNRESET' || /ECONNREFUSED/.test(message)) {
      return new Error(
        `无法连接 Mobiledive 服务（${config.baseUrl}）。请先运行 \`mobiledive serve\`，或在插件配置中设置 autoStart=true 并提供 command/args。原始错误：${message}`
      )
    }
    return err instanceof Error ? err : new Error(message)
  }

  const captureFrame = async (args = {}, exec = null) => {
    const params = new URLSearchParams()
    if (args.fresh_ms !== undefined) params.set('fresh_ms', String(args.fresh_ms))
    if (args.max_side !== undefined) params.set('max_side', String(clampInt(args.max_side, 1024, 128, 2048)))
    if (args.quality !== undefined) params.set('quality', String(clampInt(args.quality, 72, 30, 95)))
    if (Array.isArray(args.crop)) {
      if (args.crop.length !== 4) throw new Error('crop 必须是 [x1,y1,x2,y2]')
      params.set('crop', args.crop.map((v) => String(clampInt(v, 0, 0, 1000))).join(','))
    }
    const qs = params.toString()
    const data = await client.get(`/frame${qs ? '?' + qs : ''}`, {
      timeoutMs: config.requestTimeoutMs,
      signal: exec?.signal,
    })
    const bytes = Buffer.from(data?.image?.base64 || '', 'base64')
    if (!bytes.length) throw new Error('Mobiledive 返回了空截图')
    const result = {
      ok: true,
      frame: data.frame || {},
      image: { mime: data.image?.mime || 'image/jpeg', bytes: bytes.length },
      timings: data.timings || {},
    }
    const mime = result.image.mime
    const ext = mime === 'image/png' ? 'png' : 'jpg'
    let attachment = null
    if (config.attachImages) {
      const attachments = typeof ctx.get === 'function' ? ctx.get('attachments') : null
      if (attachments && typeof attachments.saveImage === 'function') {
        try {
          attachment = await attachments.saveImage({
            data: bytes,
            mediaType: mime,
            name: `mobiledive-${result.frame.frame_id || Date.now()}.${ext}`,
          })
        } catch (err) {
          log('saveImage failed, falling back to temp file:', err?.message || err)
        }
      }
    }
    if (attachment) {
      result.attachment = attachment
    } else {
      const dir = path.join(os.tmpdir(), 'mobiledive')
      await fs.mkdir(dir, { recursive: true })
      const file = path.join(dir, `screenshot-${Date.now()}.${ext}`)
      await fs.writeFile(file, bytes)
      result.path = file
    }
    return result
  }

  // ------------------------------------------------------------------ status
  registerTool({
    name: 'mobiledive_status',
    description: '查看 Mobiledive 设备后端（scrcpy/adb/mock）、gemini-decision-2 决策模型和本地服务状态。',
    parameters: objectSchema({}),
    output: { schema: TOOL_OUTPUT_SCHEMA, render: JSON_RENDER },
    async execute() {
      try {
        await ensureService()
        return await client.get('/health', { timeoutMs: config.requestTimeoutMs })
      } catch (err) {
        throw wrapError(err)
      }
    },
  })

  // -------------------------------------------------------------- screenshot
  registerTool({
    name: 'mobiledive_screenshot',
    description: '抓取手机当前屏幕，返回截图（在支持附件的 DSH 上会直接作为图片展示）以及帧号/尺寸/新鲜度。',
    parameters: objectSchema({
      fresh_ms: { type: 'integer', description: '等待一帧更新的超时毫秒数，默认 0（直接取最新帧）' },
      max_side: { type: 'integer', description: '截图压缩后的最长边像素，默认 1024' },
      quality: { type: 'integer', description: 'JPEG 质量 30-95，默认 72' },
      crop: { type: 'array', items: { type: 'integer' }, description: '可选裁剪框 [x1,y1,x2,y2]，0-1000 归一化坐标' },
    }),
    output: {
      schema: TOOL_OUTPUT_SCHEMA,
      render(_args, value) {
        const f = value.frame || {}
        const img = value.image || {}
        const saved = value.attachment ? '已作为图片附件附加' : (value.path ? `已保存：${value.path}` : '未保存图片附件')
        return [{
          type: 'text',
          text: `屏幕截图：${f.width}x${f.height} · frame=${f.frame_id || '?'} · age=${f.age_ms ?? '?'}ms · ${img.mime || ''} ${img.bytes || 0}B\n${saved}`,
        }, ...(value.attachment ? [{ type: 'image', attachment: value.attachment }] : [])]
      },
    },
    async execute(args, exec) {
      try {
        await ensureService()
        return await captureFrame(args, exec)
      } catch (err) {
        throw wrapError(err)
      }
    },
  })

  // ----------------------------------------------------------------- decide
  registerTool({
    name: 'mobiledive_decide',
    description: '用快速 SystemOne 决策模型（默认 gemini-decision-2）看手机当前屏幕做一次选择：choice（多选一）/ noul（是/否）/ score（评分）。适合“下一步选哪个方向/按钮/选项”“上一步是否成功”等毫秒~秒级判断。',
    parameters: objectSchema({
      question: { type: 'string', description: '决策问题，例如“下一步应该选择哪个方向？”' },
      question_id: { type: 'string', description: '答案键名，默认 next' },
      type: { type: 'string', enum: ['choice', 'noul', 'score'], description: '题型，默认 choice' },
      choices: {
        type: 'object',
        additionalProperties: true,
        description: 'choice 题的选项映射，例如 {"left":"向左滑","right":"向右滑","up":"向上滑","down":"向下滑"}',
      },
      context: { type: 'string', description: '附加上下文（棋盘/任务说明/规则等）' },
      fresh_ms: { type: 'integer', description: '截图前等待更新帧的超时毫秒数' },
      image_side: { type: 'integer', description: '上传给决策模型的图片最长边，默认取服务端配置（720）' },
      crop: { type: 'array', items: { type: 'integer' }, description: '可选裁剪框 [x1,y1,x2,y2]，0-1000 归一化坐标' },
      text_only: { type: 'boolean', description: 'true 时只看 context 文本、不截屏' },
    }),
    output: {
      schema: TOOL_OUTPUT_SCHEMA,
      render(_args, value) {
        const lines = [`decision[${value.model || '?'}]:`]
        for (const [qid, ans] of Object.entries(value.answers || {})) {
          const parts = []
          if (ans.choice) parts.push(`choice=${ans.choice}`)
          if (ans.noul !== null && ans.noul !== undefined) parts.push(`noul=${ans.noul}`)
          parts.push(`confidence=${ans.confidence}`)
          lines.push(`  ${qid}: ${parts.join(' ')}`)
          if (ans.probabilities && Object.keys(ans.probabilities).length) {
            lines.push(`    probabilities=${JSON.stringify(ans.probabilities)}`)
          }
        }
        const t = value.timings || {}
        lines.push(`timings: total=${t.total_ms}ms inference=${t.inference_ms}ms prepare=${t.prepare_ms}ms capture=${t.capture_ms}ms`)
        if (value.frame) lines.push(`frame=${value.frame.frame_id} age=${value.frame.age_ms}ms ${value.frame.width}x${value.frame.height}`)
        return [{ type: 'text', text: lines.join('\n') }]
      },
    },
    async execute(args, exec) {
      try {
        await ensureService()
        const body = {}
        for (const key of ['question', 'question_id', 'type', 'choices', 'context', 'fresh_ms', 'text_only']) {
          if (args[key] !== undefined) body[key] = args[key]
        }
        if (args.image_side !== undefined) body.image_side = clampInt(args.image_side, 720, 128, 2048)
        if (Array.isArray(args.crop)) {
          if (args.crop.length !== 4) throw new Error('crop 必须是 [x1,y1,x2,y2]')
          body.crop = args.crop.map((v) => clampInt(v, 0, 0, 1000))
        }
        return await client.post('/decide', body, {
          timeoutMs: config.decideTimeoutMs,
          signal: exec?.signal,
        })
      } catch (err) {
        throw wrapError(err)
      }
    },
  })

  // -------------------------------------------------------------------- act
  registerTool({
    name: 'mobiledive_act',
    description: '对手机执行一个动作：tap / swipe / type_text / press_key / open_app / wait / done。坐标使用 0-1000 归一化屏幕坐标。动作完成后默认自动附带最新屏幕截图（screenshot=true），直接看返回截图决定下一步，不要再单独调用 mobiledive_screenshot 确认。',
    parameters: objectSchema({
      action: { type: 'string', enum: ['tap', 'swipe', 'type_text', 'press_key', 'open_app', 'wait', 'done'] },
      x: { type: 'integer', description: 'tap 的 x（0-1000）' },
      y: { type: 'integer', description: 'tap 的 y（0-1000）' },
      x1: { type: 'integer', description: 'swipe 起点 x（0-1000）' },
      y1: { type: 'integer', description: 'swipe 起点 y（0-1000）' },
      x2: { type: 'integer', description: 'swipe 终点 x（0-1000）' },
      y2: { type: 'integer', description: 'swipe 终点 y（0-1000）' },
      text: { type: 'string', description: 'type_text 的文本' },
      key: { type: 'string', description: 'press_key 的按键：back / home / recents / enter / del / wake / power / volume_up / volume_down / notification；息屏时用 wake 点亮屏幕' },
      package: { type: 'string', description: 'open_app 的包名' },
      seconds: { type: 'number', description: 'wait 的秒数' },
      summary: { type: 'string', description: 'done 的总结' },
      screenshot: { type: 'boolean', description: '动作完成后是否自动附带最新截图，默认 true；仅在明确不需要确认画面时传 false' },
      reason: { type: 'string', description: '简短原因（可选）' },
      confirm: { type: 'boolean', description: '确认执行命中敏感词（如支付/删除/发送）的动作' },
    }, ['action']),
    output: {
      schema: TOOL_OUTPUT_SCHEMA,
      render(_args, value) {
        if (value.needs_confirm) {
          return [{ type: 'text', text: `需要用户确认：${value.question}\n如已确认，请带 confirm=true 再次调用 mobiledive_act。` }]
        }
        const blocks = [{
          type: 'text',
          text: `${value.ok ? '成功' : '失败'}：${value.action || ''} → ${value.output || value.result || ''}${value.dispatch_ms !== undefined ? `（${value.dispatch_ms}ms）` : ''}${value.attachment ? '\n动作后的最新画面已附在下方。' : (value.screenshot_error ? `\n动作后截图失败：${value.screenshot_error}` : '')}`,
        }]
        if (value.attachment) blocks.push({ type: 'image', attachment: value.attachment })
        return blocks
      },
    },
    async execute(args, exec) {
      try {
        await ensureService()
        const action = String(args.action || '')
        const body = { action }
        if (args.reason) body.reason = args.reason
        if (args.confirm) body.confirm = true
        if (action === 'tap') {
          if (args.x === undefined || args.y === undefined) throw new Error('tap 需要 x 和 y')
          body.args = { x: args.x, y: args.y }
        } else if (action === 'swipe') {
          for (const k of ['x1', 'y1', 'x2', 'y2']) {
            if (args[k] === undefined) throw new Error('swipe 需要 x1, y1, x2, y2')
          }
          body.args = { x1: args.x1, y1: args.y1, x2: args.x2, y2: args.y2 }
        } else if (action === 'type_text') {
          if (args.text === undefined) throw new Error('type_text 需要 text')
          body.args = { text: args.text }
        } else if (action === 'press_key') {
          if (!args.key) throw new Error('press_key 需要 key')
          body.args = { key: args.key }
        } else if (action === 'open_app') {
          if (!args.package) throw new Error('open_app 需要 package')
          body.args = { package: args.package }
        } else if (action === 'wait') {
          body.args = { seconds: args.seconds === undefined ? 1 : args.seconds }
        } else if (action === 'done') {
          body.args = { summary: args.summary || '任务完成' }
        } else {
          throw new Error(`未知动作：${action}`)
        }
        const result = await client.post('/act', body, {
          timeoutMs: config.requestTimeoutMs,
          signal: exec?.signal,
        })
        if (result && result.ok && !result.needs_confirm && action !== 'done' && args.screenshot !== false) {
          try {
            const shot = await captureFrame({ fresh_ms: 500, max_side: 1024, quality: 72 }, exec)
            result.screenshot = { frame: shot.frame, image: shot.image }
            if (shot.attachment) result.attachment = shot.attachment
            else if (shot.path) result.path = shot.path
          } catch (err) {
            result.screenshot_error = err?.message || String(err)
          }
        }
        return result
      } catch (err) {
        throw wrapError(err)
      }
    },
  })

  // ------------------------------------------------------------------- loop
  registerTool({
    name: 'mobiledive_loop',
    description: '运行/查询/停止服务端的快速 choice 循环：每步用 gemini-decision-2 看屏选一个选项并执行对应固定动作（不经 DSH 大模型，适合 1024 这类重复选择任务）。op=start 时传 spec；op=status/stop 时传 job_id。',
    parameters: objectSchema({
      op: { type: 'string', enum: ['start', 'status', 'stop', 'list'] },
      job_id: { type: 'string', description: 'loop job id（status/stop 需要）' },
      spec: {
        type: 'object',
        additionalProperties: true,
        description: 'start 的循环描述：{name, question, context, choices:{id:描述}, actions:{id:{action:"swipe",args:{x1,y1,x2,y2}}}, stop_choices:[], max_steps, max_seconds, min_confidence, image_side, crop:[x1,y1,x2,y2], wait_frame_timeout, post_action_delay}',
      },
      wait_seconds: { type: 'number', description: 'start 后最多等待多少秒再返回进度（默认 0，立即返回 job_id）' },
      full: { type: 'boolean', description: 'status 时是否返回全部 steps（默认 false，只给最近 20 步）' },
    }, ['op']),
    output: {
      schema: TOOL_OUTPUT_SCHEMA,
      render(_args, value) {
        if (Array.isArray(value.jobs)) {
          return [{ type: 'text', text: `loops: ${value.jobs.length}\n${JSON.stringify(value.jobs.map((j) => ({ id: j.id, status: j.status, total_steps: j.total_steps, message: j.message })), null, 2)}` }]
        }
        const job = value.job || value
        const lines = [
          `loop ${job.id || '?'} status=${job.status || '?'} name=${job.name || ''}`,
          `steps=${job.total_steps ?? 0} valid=${job.valid_steps ?? 0} wall=${job.wall_seconds ?? '?'}s  model=${job.model || ''}`,
        ]
        if (job.message) lines.push(`message: ${job.message}`)
        if (job.error) lines.push(`error: ${job.error}`)
        const last = job.last_step || (job.result && job.result.steps && job.result.steps.at(-1))
        if (last) {
          lines.push(`last step #${last.step}: choice=${last.choice} confidence=${last.confidence} action=${last.action || '-'} ok=${last.ok} inference=${last.inference_ms}ms`)
        }
        const r = job.result
        if (r) {
          if (r.inference_ms) lines.push(`inference_ms: p50=${r.inference_ms.p50} mean=${r.inference_ms.mean} max=${r.inference_ms.max}`)
          if (r.step_time_ms) lines.push(`step_time_ms: p50=${r.step_time_ms.p50} mean=${r.step_time_ms.mean} max=${r.step_time_ms.max}`)
        }
        const recent = job.recent_steps || (r && r.steps) || []
        if (recent.length) {
          const tail = recent.slice(-5).map((s) => `  #${s.step} ${s.choice}(${s.confidence}) -> ${s.action || '-'} ${s.ok ? 'ok' : 'fail'} ${s.inference_ms}ms`).join('\n')
          lines.push(`recent steps:\n${tail}`)
        }
        return [{ type: 'text', text: lines.join('\n') }]
      },
    },
    async execute(args, exec) {
      try {
        await ensureService()
        const op = String(args.op || '')
        if (op === 'start') {
          const spec = args.spec && typeof args.spec === 'object' && !Array.isArray(args.spec) ? args.spec : null
          if (!spec) throw new Error('loop start 需要 spec 对象')
          const started = await client.post('/loop/start', { spec }, {
            timeoutMs: config.loopStartTimeoutMs,
            signal: exec?.signal,
          })
          const jobId = started?.job?.id
          const waitSeconds = Math.max(0, Math.min(120, Number(args.wait_seconds || 0)))
          if (!jobId || !waitSeconds) return started
          const deadline = Date.now() + waitSeconds * 1000
          let latest = started
          while (Date.now() < deadline) {
            await sleep(500)
            latest = await client.get(`/loop/status?id=${encodeURIComponent(jobId)}`, {
              timeoutMs: config.requestTimeoutMs,
              signal: exec?.signal,
            })
            const st = latest?.job?.status
            if (st && st !== 'queued' && st !== 'running') break
          }
          return latest
        }
        if (op === 'status') {
          if (!args.job_id) throw new Error('loop status 需要 job_id')
          const qs = args.full ? '&full=1' : ''
          return await client.get(`/loop/status?id=${encodeURIComponent(args.job_id)}${qs}`, {
            timeoutMs: config.requestTimeoutMs,
            signal: exec?.signal,
          })
        }
        if (op === 'stop') {
          if (!args.job_id) throw new Error('loop stop 需要 job_id')
          return await client.post('/loop/stop', { id: args.job_id }, {
            timeoutMs: config.requestTimeoutMs,
            signal: exec?.signal,
          })
        }
        if (op === 'list') {
          return await client.get('/loops', { timeoutMs: config.requestTimeoutMs, signal: exec?.signal })
        }
        throw new Error(`未知 loop op：${op}`)
      } catch (err) {
        throw wrapError(err)
      }
    },
  })

  const dispose = () => {
    for (const d of disposers.splice(0)) {
      try { d() } catch { /* ignore */ }
    }
    try { daemon.stop() } catch { /* ignore */ }
    try { client.close() } catch { /* ignore */ }
  }
  try {
    ctx.effect(() => dispose, 'mobiledive: dispose')
  } catch {
    /* 测试上下文可能没有 effect */
  }

  // 诊断路由：GET /api/mobiledive/status
  try {
    ctx.inject(['webServer'], (host) => {
      try {
        const web = host?.webServer
        const register = web && typeof web.register === 'function' ? web.register.bind(web) : null
        if (!register) return
        host.effect(() => register({
          kind: 'exact',
          path: '/api/mobiledive/status',
          handler: async (req, res) => {
            if (!isLoopbackRequest(req)) {
              res.statusCode = 403
              res.end()
              return
            }
            if (req.method && req.method !== 'GET' && req.method !== 'HEAD') {
              res.statusCode = 405
              res.setHeader('allow', 'GET, HEAD')
              res.end()
              return
            }
            let daemonHealth = null
            let daemonError = ''
            try {
              if (config.autoStart) {
                try { await daemon.ensure() } catch (err) { daemonError = err?.message || String(err) }
              }
              daemonHealth = await client.get('/health', { timeoutMs: 5000 })
            } catch (err) {
              daemonError = err?.message || String(err)
            }
            res.statusCode = 200
            res.setHeader('content-type', 'application/json; charset=utf-8')
            res.setHeader('cache-control', 'no-store')
            res.end(JSON.stringify({
              ok: true,
              plugin: name,
              config: {
                enabled: config.enabled,
                baseUrl: config.baseUrl,
                autoStart: config.autoStart,
                command: config.command,
                args: config.args,
                attachImages: config.attachImages,
              },
              daemon: daemonHealth,
              daemonError,
            }))
          },
        }), 'mobiledive: status route')
      } catch (error) {
        log('status route register failed:', error?.message || error)
      }
    })
  } catch {
    /* host without webServer */
  }

  log(`ready; tools=5; daemon=${config.baseUrl}; autoStart=${config.autoStart}`)
}

export default { name, inject, apply }