import test from 'node:test'
import assert from 'node:assert/strict'
import { backoffMs, createCoalescer, createPoller, HEAVY_REFRESH_GAP_MS, isHidden, jitter, MAX_BACKOFF_MS, nextDelay } from './polling.js'

function fakeTimers() {
  const t = { now: 0, list: [], id: 0 }
  t.set = (fn, ms) => { const id = ++t.id; t.list.push({ id, at: t.now + ms, fn }); return id }
  t.clear = id => { t.list = t.list.filter(x => x.id !== id) }
  t.advance = async ms => {
    for (let i = 0; i < 5; i++) await Promise.resolve()
    const end = t.now + ms
    for (;;) {
      const due = t.list.filter(x => x.at <= end).sort((a, b) => a.at - b.at)[0]
      if (!due) break
      t.list = t.list.filter(x => x !== due)
      t.now = due.at
      due.fn()
      for (let i = 0; i < 5; i++) await Promise.resolve()
    }
    t.now = end
  }
  return t
}
const mid = () => 0.5  // no jitter

test('jitter stays within +-10 percent', () => {
  assert.equal(jitter(1000, () => 0), 900)
  assert.equal(jitter(1000, () => 0.5), 1000)
  assert.equal(jitter(1000, () => 0.999999), 1100)
  for (let i = 0; i < 200; i++) { const v = jitter(30000); assert.ok(v >= 27000 && v <= 33000) }
})

test('backoff doubles and is capped at 5 minutes', () => {
  assert.equal(backoffMs(30000, 0), 30000)
  assert.equal(backoffMs(30000, 1), 60000)
  assert.equal(backoffMs(30000, 3), 240000)
  assert.equal(backoffMs(30000, 4), MAX_BACKOFF_MS)
  assert.equal(backoffMs(2000, 99), MAX_BACKOFF_MS)
  assert.equal(nextDelay(30000, 2, mid), 120000)
  assert.equal(backoffMs(3000, -3), 3000)
})

test('isHidden reads visibilityState', () => {
  assert.equal(isHidden({ visibilityState: 'hidden' }), true)
  assert.equal(isHidden({ visibilityState: 'visible', hidden: false }), false)
  assert.equal(isHidden(null), false)
})

test('poller keeps the cadence while visible', async () => {
  const t = fakeTimers()
  let n = 0
  const p = createPoller({ run: () => { n += 1 }, baseMs: 1000, setTimer: t.set, clearTimer: t.clear, rand: mid })
  p.start()
  await t.advance(0)
  assert.equal(n, 1)
  await t.advance(3500)
  assert.equal(n, 4)
  p.stop()
  await t.advance(5000)
  assert.equal(n, 4)
})

test('poller pauses while hidden (no runs, no timer) and refreshes once on show', async () => {
  const t = fakeTimers()
  let n = 0
  let hidden = false
  const p = createPoller({ run: () => { n += 1 }, baseMs: 1000, hidden: () => hidden, setTimer: t.set, clearTimer: t.clear, rand: mid })
  p.start()
  await t.advance(2500)
  assert.equal(n, 3)
  hidden = true
  p.hide()
  assert.equal(p.scheduled, false)
  await t.advance(60000)
  assert.equal(n, 3)  // nothing while hidden
  hidden = false
  await p.show()
  assert.equal(n, 4)  // one refresh on show
  await t.advance(1000)
  assert.equal(n, 5)  // and the cadence resumes
})

test('a timer that fires after the tab hid does not run and does not reschedule', async () => {
  const t = fakeTimers()
  let n = 0
  let hidden = false
  const p = createPoller({ run: () => { n += 1 }, baseMs: 1000, hidden: () => hidden, setTimer: t.set, clearTimer: t.clear, rand: mid, immediate: false })
  p.start()
  hidden = true  // hidden without hide() having been called
  await t.advance(5000)
  assert.equal(n, 0)
  assert.equal(p.scheduled, false)
})

test('errors back off, a success resets', async () => {
  const t = fakeTimers()
  let fail = true
  const times = []
  const p = createPoller({ run: () => { times.push(t.now); if (fail) throw new Error('x') }, baseMs: 1000, setTimer: t.set, clearTimer: t.clear, rand: mid })
  p.start()
  await t.advance(20000)
  assert.deepEqual(times, [0, 2000, 6000, 14000])  // 1 s after the first failure is 2 s, then 4 s, 8 s
  assert.equal(p.failures, 4)
  fail = false
  await t.advance(16000)  // next run at 14000+16000
  assert.equal(p.failures, 0)
  const last = times[times.length - 1]
  await t.advance(1000)
  assert.equal(times[times.length - 1], last + 1000)  // back to the base cadence
})

test('one read at a time: a slow read is not overlapped', async () => {
  const t = fakeTimers()
  let running = 0
  let max = 0
  let release = []
  const p = createPoller({
    run: () => { running += 1; max = Math.max(max, running); return new Promise(r => release.push(() => { running -= 1; r() })) },
    baseMs: 100, setTimer: t.set, clearTimer: t.clear, rand: mid,
  })
  p.start()
  await t.advance(1000)
  assert.equal(max, 1)
  p.show()  // a visibility refresh while the read is still running does not start a second one
  await t.advance(0)
  assert.equal(max, 1)
  release.forEach(r => r())
})

test('coalescer: first poke fires, a burst collapses to one trailing run, at most one per 15 s', async () => {
  const t = fakeTimers()
  const fired = []
  const c = createCoalescer({ fire: v => fired.push([t.now, v]), now: () => t.now, setTimer: t.set, clearTimer: t.clear })
  assert.equal(c.poke(1), 'fired')
  t.now = 1000
  assert.equal(c.poke(2), 'delayed')
  assert.equal(c.poke(3), 'delayed')
  assert.equal(c.poke(4), 'delayed')
  await t.advance(HEAVY_REFRESH_GAP_MS)
  assert.deepEqual(fired, [[0, 1], [HEAVY_REFRESH_GAP_MS, 4]])  // the latest value, once
  for (let i = 0; i < 50; i++) { t.now += 1000; c.poke(10 + i) }
  const stamps = fired.map(f => f[0])
  for (let i = 1; i < stamps.length; i++) assert.ok(stamps[i] - stamps[i - 1] >= HEAVY_REFRESH_GAP_MS)
})

test('coalescer: hidden holds everything, flush on show fires once', () => {
  const t = fakeTimers()
  let hidden = true
  const fired = []
  const c = createCoalescer({ fire: v => fired.push(v), now: () => t.now, hidden: () => hidden, setTimer: t.set, clearTimer: t.clear })
  assert.equal(c.poke('a'), 'held')
  assert.equal(c.poke('b'), 'held')
  assert.deepEqual(fired, [])
  hidden = false
  c.flush()
  assert.deepEqual(fired, ['b'])
  c.flush()
  assert.deepEqual(fired, ['b'])  // nothing pending now
})

test('coalescer: cancel drops the pending run', async () => {
  const t = fakeTimers()
  const fired = []
  const c = createCoalescer({ fire: v => fired.push(v), now: () => t.now, setTimer: t.set, clearTimer: t.clear })
  c.poke(1)
  t.now = 10
  c.poke(2)
  c.cancel()
  await t.advance(60000)
  assert.deepEqual(fired, [1])
})

test('a cadence that follows the answer (baseMs as a function)', async () => {
  const t = fakeTimers()
  let cadence = 5000
  const times = []
  const p = createPoller({ run: () => { times.push(t.now); cadence = times.length < 2 ? 5000 : 60000 }, baseMs: () => cadence, setTimer: t.set, clearTimer: t.clear, rand: mid })
  p.start()
  await t.advance(130000)
  assert.deepEqual(times, [0, 5000, 65000, 125000])
  p.stop()
})

test('pollWhileVisible: no reads while hidden, one on show, one in flight at a time, cleanup removes the listener', async () => {
  const { pollWhileVisible } = await import('./polling.js')
  const t = fakeTimers()
  const listeners = new Set()
  const doc = { hidden: false, visibilityState: 'visible', addEventListener: (_, f) => listeners.add(f), removeEventListener: (_, f) => listeners.delete(f) }
  let calls = 0
  let release
  const run = () => { calls += 1; return new Promise(r => { release = r }) }
  const stop = pollWhileVisible(run, 1000, { immediate: false, doc, setTimer: t.set, clearTimer: t.clear, rand: mid })
  assert.equal(calls, 0)
  await t.advance(1000)
  assert.equal(calls, 1)
  await t.advance(5000)          // the first read is still running: no second request
  assert.equal(calls, 1)
  release()
  await t.advance(0)
  doc.hidden = true; doc.visibilityState = 'hidden'
  listeners.forEach(f => f())
  await t.advance(10000)
  assert.equal(calls, 1)        // hidden: nothing
  doc.hidden = false; doc.visibilityState = 'visible'
  listeners.forEach(f => f())
  assert.equal(calls, 2)        // shown: one refresh at once
  release()
  stop()
  assert.equal(listeners.size, 0)
  await t.advance(10000)
  assert.equal(calls, 2)
})

test('no component polls the server with a bare setInterval (use usePolling / pollWhileVisible)', async () => {
  const fs = await import('node:fs')
  const path = await import('node:path')
  const root = path.resolve(path.dirname(new URL(import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, '$1')), '..')
  // Allowed: the top-bar clock and the View as expiry countdown (no request) and the dataset run completion probe (bounded, user-started, cleared on finish).
  const allowed = new Set(['components/TopBarRight.jsx', 'components/ds/ViewAs.jsx', 'pages/Datasets.jsx'])
  const found = []
  const walk = d => { for (const e of fs.readdirSync(d, { withFileTypes: true })) {
    const p = path.join(d, e.name)
    if (e.isDirectory()) { if (e.name !== 'wasm') walk(p); continue }
    if (!/\.(jsx?|mjs)$/.test(e.name) || /\.test\./.test(e.name)) continue
    const rel = path.relative(root, p).split(path.sep).join('/')
    if (/\bsetInterval\(/.test(fs.readFileSync(p, 'utf8')) && !allowed.has(rel)) found.push(rel)
  } }
  walk(root)
  assert.deepEqual(found, [])
})
