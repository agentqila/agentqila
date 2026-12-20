import React, { useState } from 'react'
import { Pill, useIsAdmin } from './Wf'
import InfoTip from './InfoTip'
import { apiFetch } from '../../api'
import { ADMIN_ONLY, OFF_BODY, OFF_HELP, WHY_TEXT, confirmed, minutesLabel, onBody, sendSwitch, switchState } from '../../ds/debugSwitch'

const TONE = { danger: 'bad', warn: 'warn', plain: 'warn' }

/** The Debug setup switch: organisation admin only, a typed word to turn on, an automatic off timer, an audit row. `data` is the
 *  GET /api/debug/setup body (its `switch` block), `onChanged` reloads it. Same card in the Classic and the Modern shell (tokens only). */
export default function DebugSwitch({ data, onChanged, loading = false }) {
  const isAdmin = useIsAdmin()
  const sw = data && data.switch
  const st = switchState(sw)
  const lim = (sw && sw.limits) || { minutes: [15, 60, 240], default_minutes: 60, min_timeout_s: 5, max_timeout_s: 3600, max_paused: 64, on_timeout: ['reject', 'release'], confirm: 'DEBUG' }
  const [minutes, setMinutes] = useState(String(lim.default_minutes || 60))
  const [timeout, setTimeoutS] = useState('120')
  const [onTimeout, setOnTimeout] = useState('reject')
  const [maxPaused, setMaxPaused] = useState('8')
  const [typed, setTyped] = useState('')
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState({ text: '', bad: false })
  const on = st.key === 'on'
  const run = async body => {
    setBusy(true); setMsg({ text: '', bad: false })
    const r = await sendSwitch(apiFetch, body)
    setBusy(false)
    if (r.error) { setMsg({ text: r.error, bad: true }); return }
    setTyped('')
    setMsg({ text: body.enabled ? 'Debug mode is on. The proxy applies it within a few seconds.' : 'Debug mode is off. The proxy applies it within a few seconds.', bad: false })
    if (onChanged) onChanged(r.body)
  }
  const timeoutBad = Number(timeout) < lim.min_timeout_s || Number(timeout) > lim.max_timeout_s || !Number.isFinite(Number(timeout))
  const maxBad = !(Number(maxPaused) >= 1 && Number(maxPaused) <= lim.max_paused) || !Number.isInteger(Number(maxPaused))
  const problem = timeoutBad ? `The hold timer is ${lim.min_timeout_s} to ${lim.max_timeout_s} seconds.` : maxBad ? `Most held at once is 1 to ${lim.max_paused}.` : ''
  const canTurnOn = isAdmin && st.canSwitch && !on && !busy && !problem && confirmed(typed, sw)
  return (
    <section className="glass-card ise-card" data-testid="setup-switch" data-switch-state={st.key} aria-live="polite">
      <header className="ise-head">
        <div className="ise-title"><h2>Debug mode switch</h2>
          <Pill tone={TONE[st.tone] || 'warn'}>{loading && !sw ? 'Checking' : st.label}</Pill></div>
        {isAdmin && st.canSwitch ? (
          <span className="ise-switch">
            <button type="button" role="switch" aria-checked={on} aria-label="Debug mode" data-testid="switch-toggle"
              className={`cc-switch${on ? ' on' : ''}`} disabled={busy || !on} onClick={() => run(OFF_BODY)} title={on ? 'Turn debug mode off' : 'Type the word below, then press Turn on'}>
              <span className="cc-knob" /></button>
            <span className="ise-switch-l">{on ? 'On' : 'Off'}</span>
          </span>
        ) : null}
      </header>
      <p className="ise-status" data-testid="switch-detail">{st.detail}</p>
      <p className="ise-who" data-testid="switch-who">{isAdmin ? 'Every switch is written to the audit log and applies within seconds, with no restart.' : ADMIN_ONLY} <InfoTip label="Why this switch is narrow">{WHY_TEXT}</InfoTip></p>
      {st.key === 'locked' ? <p className="ise-msg" data-testid="switch-locked">Set by environment variable; change it there.</p> : null}
      {isAdmin && st.canSwitch && !on ? (
        <div className="ise-group" data-testid="switch-form">
          <h3>Turn it on</h3>
          <dl>
          <div className="ise-item"><dt>Turn off automatically after<span className="ise-help">It switches itself off, whatever else happens.</span></dt>
            <dd><select className="ise-field" aria-label="Turn off automatically after" value={minutes} onChange={e => setMinutes(e.target.value)} data-testid="switch-minutes">
              {(lim.minutes || []).map(m => <option key={m} value={m}>{minutesLabel(m)}</option>)}</select></dd></div>
          <div className="ise-item"><dt>Hold timer (seconds)<span className="ise-help">How long a request waits for a decision. {lim.min_timeout_s} to {lim.max_timeout_s}.</span></dt>
            <dd><input className="ise-field" type="number" min={lim.min_timeout_s} max={lim.max_timeout_s} step="1" aria-label="Hold timer in seconds" value={timeout} onChange={e => setTimeoutS(e.target.value)} data-testid="switch-timeout" /></dd></div>
          <div className="ise-item"><dt>At the timer<span className="ise-help">Reject refuses the request (the agent gets an error). Release sends it on.</span></dt>
            <dd><select className="ise-field" aria-label="Action at the timer" value={onTimeout} onChange={e => setOnTimeout(e.target.value)} data-testid="switch-on-timeout">
              {(lim.on_timeout || ['reject', 'release']).map(o => <option key={o} value={o}>{o}</option>)}</select></dd></div>
          <div className="ise-item"><dt>Most held at once<span className="ise-help">More are refused, not queued. 1 to {lim.max_paused}.</span></dt>
            <dd><input className="ise-field" type="number" min="1" max={lim.max_paused} step="1" aria-label="Most requests held at once" value={maxPaused} onChange={e => setMaxPaused(e.target.value)} data-testid="switch-max-paused" /></dd></div>
          <div className="ise-item"><dt>Type {lim.confirm} to confirm<span className="ise-help">This lets the proxy hold live requests from every agent of the install.</span></dt>
            <dd><div className="ise-row"><input className="ise-field" type="text" autoComplete="off" aria-label={`Type ${lim.confirm} to confirm`} value={typed} onChange={e => setTyped(e.target.value)} data-testid="switch-confirm" />
              <button type="button" className="cc-btn small primary" disabled={!canTurnOn} data-testid="switch-on"
                onClick={() => run(onBody({ confirm: typed, minutes, timeout, onTimeout, maxPaused }))}>{busy ? 'Working…' : 'Turn on'}</button></div></dd></div>
          </dl>
          {problem ? <div className="ise-msg bad" role="alert" data-testid="switch-problem">{problem}</div> : null}
        </div>
      ) : null}
      {isAdmin && on ? <p className="ise-msg" data-testid="switch-off-help">{OFF_HELP} <button type="button" className="cc-btn small" disabled={busy} onClick={() => run(OFF_BODY)} data-testid="switch-off">{busy ? 'Working…' : 'Turn off now'}</button></p> : null}
      {msg.text ? <div className={`ise-msg ${msg.bad ? 'bad' : 'ok'}`} role={msg.bad ? 'alert' : 'status'} data-testid="switch-msg">{msg.text}</div> : null}
    </section>
  )
}
