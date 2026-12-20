import assert from 'node:assert/strict'
import http from 'node:http'
import { apply, name } from '../lib/index.js'

const requests = []
const server = http.createServer((req, res) => {
  const chunks = []
  req.on('data', (c) => chunks.push(c))
  req.on('end', () => {
    const text = Buffer.concat(chunks).toString('utf8')
    const body = text ? JSON.parse(text) : null
    requests.push({ method: req.method, url: req.url, body })
    const send = (obj, status = 200) => {
      const raw = JSON.stringify(obj)
      res.writeHead(status, { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(raw) })
      res.end(raw)
    }
    if (req.url === '/health') {
      send({ ok: true, service: 'mobiledive', version: '0.2.0', device: { ready: true, backend: 'mock' }, decision: { model: 'gemini-decision-2', key_configured: true } })
    } else if (req.url.startsWith('/frame')) {
      send({
        ok: true,
        frame: { frame_id: 'f42', width: 1280, height: 800, age_ms: 12.3, capture_ms: 3.1 },
        image: { base64: Buffer.from('fake-jpeg-bytes').toString('base64'), mime: 'image/jpeg', bytes: 15 },
        timings: { capture_ms: 3.1 },
      })
    } else if (req.url === '/decide') {
      send({
        ok: true,
        model: 'gemini-decision-2',
        answers: { next: { choice: 'a', confidence: 0.87, probabilities: { a: 0.87, b: 0.13 } } },
        timings: { total_ms: 1500, inference_ms: 1450, prepare_ms: 10, capture_ms: 2 },
        frame: { frame_id: 'f42', width: 1280, height: 800, age_ms: 5 },
      })
    } else if (req.url === '/act') {
      send({ ok: true, action: `tap(${body?.args?.x},${body?.args?.y})`, output: '已点击', dispatch_ms: 4.2 })
    } else if (req.url === '/loop/start') {
      send({ ok: true, job: { id: 'loop-test', status: 'running', name: body?.spec?.name, total_steps: 1, valid_steps: 1, last_step: { step: 1, choice: 'left', confidence: 0.85, action: 'swipe', ok: true, inference_ms: 1400 } } })
    } else if (req.url?.startsWith('/loop/status')) {
      send({ ok: true, job: { id: 'loop-test', status: 'completed', total_steps: 3, valid_steps: 3, message: '命中停止选项', result: { inference_ms: { p50: 1400, mean: 1420, max: 1500 }, step_time_ms: { p50: 1600, mean: 1650, max: 1800 }, steps: [{ step: 3, choice: 'done', confidence: 0.9, action: 'done', ok: true, inference_ms: 1300 }] } } })
    } else if (req.url === '/loop/stop') {
      send({ ok: true, job: { id: 'loop-test', status: 'running' } })
    } else if (req.url === '/loops') {
      send({ ok: true, jobs: [{ id: 'loop-test', status: 'completed', total_steps: 3, message: 'ok' }] })
    } else {
      send({ ok: false, error: 'not found' }, 404)
    }
  })
})

await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
const { port } = server.address()
const baseUrl = `http://127.0.0.1:${port}`

const tools = new Map()
const routes = []
let disposed = false
const ctx = {
  tools: {
    register(def) {
      tools.set(def.name, def)
      return () => { disposed = true }
    },
  },
  effect(fn) {
    const d = fn()
    return () => { if (typeof d === 'function') d() }
  },
  get(service) {
    if (service !== 'attachments') return undefined
    return {
      async saveImage({ data, mediaType, name: fileName }) {
        return { attachmentId: 'att-test', mediaType, bytes: data.length, width: 1280, height: 800, name: fileName }
      },
    }
  },
  inject(names, callback) {
    callback({
      webServer: {
        register(route) {
          routes.push(route)
          return () => {}
        },
      },
      effect(fn) { return fn() },
    })
  },
}

apply(ctx, { baseUrl, autoStart: false })
assert.equal(name, 'dsh-mobiledive')
assert.deepEqual([...tools.keys()].sort(), ['mobiledive_act', 'mobiledive_decide', 'mobiledive_loop', 'mobiledive_screenshot', 'mobiledive_status'])

const status = await tools.get('mobiledive_status').execute({}, {})
assert.equal(status.device.backend, 'mock')

const shot = await tools.get('mobiledive_screenshot').execute({}, {})
assert.equal(shot.frame.frame_id, 'f42')
assert.ok(shot.attachment)
const shotBlocks = tools.get('mobiledive_screenshot').output.render({}, shot)
assert.equal(shotBlocks[1].type, 'image')
assert.equal(shotBlocks[1].attachment.attachmentId, 'att-test')

const decision = await tools.get('mobiledive_decide').execute({ question: '选?', choices: { a: 'A', b: 'B' } }, {})
assert.equal(decision.answers.next.choice, 'a')
const decideText = tools.get('mobiledive_decide').output.render({}, decision)[0].text
assert.match(decideText, /choice=a confidence=0.87/)

const act = await tools.get('mobiledive_act').execute({ action: 'tap', x: 100, y: 200 }, {})
assert.equal(act.ok, true)
assert.deepEqual(requests.find((r) => r.url === '/act').body.args, { x: 100, y: 200 })
assert.ok(act.attachment)
const actBlocks = tools.get('mobiledive_act').output.render({ action: 'tap' }, act)
assert.equal(actBlocks[1].type, 'image')
assert.equal(actBlocks[1].attachment.attachmentId, 'att-test')
const frameRequests = requests.filter((r) => r.url.startsWith('/frame')).length
const actNoShot = await tools.get('mobiledive_act').execute({ action: 'tap', x: 100, y: 200, screenshot: false }, {})
assert.equal(actNoShot.attachment, undefined)
assert.equal(requests.filter((r) => r.url.startsWith('/frame')).length, frameRequests)

const loop = await tools.get('mobiledive_loop').execute({ op: 'start', spec: { name: 't', choices: { left: '左', done: '结束' }, actions: { left: { action: 'swipe', args: { x1: 1, y1: 2, x2: 3, y2: 4 } } }, stop_choices: ['done'] } }, {})
assert.equal(loop.job.id, 'loop-test')
const loopStatus = await tools.get('mobiledive_loop').execute({ op: 'status', job_id: 'loop-test' }, {})
assert.equal(loopStatus.job.status, 'completed')
const loopText = tools.get('mobiledive_loop').output.render({}, loopStatus)[0].text
assert.match(loopText, /p50=1400/)

const listed = await tools.get('mobiledive_loop').execute({ op: 'list' }, {})
assert.equal(listed.jobs.length, 1)
await tools.get('mobiledive_loop').execute({ op: 'stop', job_id: 'loop-test' }, {})

assert.equal(routes.length, 1)
let routeBody = null
await routes[0].handler(
  { method: 'GET', socket: { remoteAddress: '127.0.0.1' } },
  { statusCode: 0, setHeader() {}, end(text) { routeBody = JSON.parse(text) } },
)
assert.equal(routeBody.plugin, 'dsh-mobiledive')
assert.equal(routeBody.daemon.device.backend, 'mock')

server.close()
console.log('SMOKE_OK', JSON.stringify({ tools: [...tools.keys()], requests: requests.length, disposed }))