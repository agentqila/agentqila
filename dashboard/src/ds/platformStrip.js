// The compact platform status strip: four SEPARATE answers, each with its own state word (ds/status.js):
//   Live updates  the event stream to this page (the browser's own knowledge)
//   Proxy         is it reachable (GET /api/platform/status), is its native core the build on disk, when it last saw a request
//   Policy        are the guard rules loaded and how old is the last load
//   Recording     the outbox backlog and the dedup index
// None of them stands for "the platform is healthy": a connected stream says nothing about enforcement or recording.
import { liveState } from './status.js'
import { ago } from './sources.js'

const secs = (s) => (s < 90 ? `${s} s` : s < 5400 ? `${Math.round(s / 60)} min` : `${Math.round(s / 3600)} h`)

/** One entry: {id, name, state, text, tip}. state: a status word, or 'loading' while the first answer is awaited. */
export function platformStrip({ connected, everConnected, platform, platformError, hadPlatform, sources, now = Date.now() / 1000 } = {}) {
  const ls = liveState(connected, everConnected)
  const live = { id: 'live', name: 'Live updates', state: ls === 'connected' ? 'Measured' : ls === 'reconnecting' ? 'Stale' : 'Unavailable', text: ls,
    tip: 'The live event stream to this page; proxy, enforcement and recording health are separate' }
  const none = (id, name) => ({ id, name, state: platformError ? 'Unavailable' : 'loading', text: platformError ? 'could not be read' : 'checking',
    tip: platformError ? `The platform status could not be read (${platformError}).` : 'Waiting for the first answer.' })
  if (!platform) return [live, none('proxy', 'Proxy'), none('policy', 'Policy'), none('recording', 'Recording')]
  if (platform.execution_mode === 'embedded') return [live,
    { id: 'proxy', name: 'Proxy', state: 'Not applicable', text: 'not used in embedded mode', tip: 'SDK hosts enforce policy in the agent process and upload directly to this dashboard.' },
    { id: 'policy', name: 'Runtime policy', state: 'Unavailable', text: 'host status not reported', tip: 'Policy is enforced inside each SDK host. This endpoint does not report live host policy health.' },
    { id: 'recording', name: 'Runtime recording', state: 'Unavailable', text: 'host backlog not reported', tip: 'SDK hosts upload records directly. Historical records do not establish current host backlog or health.' },
  ]
  const stale = !!platformError && hadPlatform !== false   // a refresh failed: the last answer is shown as stale
  const lift = (state) => (stale && state === 'Measured' ? 'Stale' : state)
  const cap = (s) => (s === 'measured' ? 'Measured' : s === 'stale' ? 'Stale' : 'Unavailable')
  const p = platform.proxy || {}, pol = platform.policy || {}, rec = platform.recording || {}

  const srcProxy = ((sources && sources.sources) || []).find((s) => s.id === 'proxy')
  const lastReq = srcProxy && srcProxy.detail && typeof srcProxy.detail.last_request_at === 'number' ? `last request ${ago(srcProxy.detail.last_request_at, now)}` : ''
  let proxy
  if (!p.reachable) proxy = { state: 'Unavailable', text: 'did not answer', tip: 'The proxy did not answer the dashboard within a second. Requests may still be flowing; this only says it could not be asked.' }
  else if (p.core_build_match === false) proxy = { state: 'Stale', text: ['reachable', 'core build differs from the source tree'].join(', '), tip: 'The proxy answered, but its native core was built from other sources than the tree on disk. Restart it after a rebuild.' }
  else proxy = { state: 'Measured', text: ['reachable', p.core_build_match === true ? 'up to date' : '', lastReq].filter(Boolean).join(', '), tip: 'The proxy answered the dashboard. This is reachability, not a judgement of its rules or recording.' }

  let policy
  if (pol.state === 'unavailable') policy = { state: 'Unavailable', text: pol.guard_enabled === false ? 'guard is off' : 'not reported', tip: 'The proxy did not report which rules are loaded.' }
  else {
    const bits = [pol.loaded_age_s != null ? `loaded ${secs(pol.loaded_age_s)} ago` : 'loaded at start-up', pol.rules_loaded === false ? 'no rules' : '']
    if (pol.rules_error || pol.load_failures) bits.push('some rules or settings failed to load')
    policy = { state: pol.rules_error || pol.load_failures ? 'Partial' : cap(pol.state), text: bits.filter(Boolean).join(', '), tip: 'When the proxy last loaded its guard rules and settings.' }
  }

  let recording
  if (rec.state === 'unavailable') recording = { state: 'Unavailable', text: 'not reported', tip: 'The proxy did not report its recording state.' }
  else {
    const bits = [`outbox backlog ${rec.backlog == null ? 'unknown' : rec.backlog}`]
    if (rec.backlog_age_s) bits.push(`oldest ${secs(rec.backlog_age_s)}`)
    if (rec.quarantined) bits.push(`${rec.quarantined} quarantined`)
    if (rec.idem_index && rec.idem_index !== 'valid') bits.push(`index ${rec.idem_index.replace(/_/g, ' ')}`)
    recording = { state: rec.errors && cap(rec.state) === 'Measured' ? 'Partial' : cap(rec.state), text: bits.join(', '), tip: 'Records waiting to be written, and the dedup index.' }
  }
  return [live, { id: 'proxy', name: 'Proxy', ...proxy, state: lift(proxy.state) }, { id: 'policy', name: 'Policy', ...policy, state: lift(policy.state) },
    { id: 'recording', name: 'Recording', ...recording, state: lift(recording.state) }]
}
