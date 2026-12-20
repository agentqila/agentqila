import React, { useState } from 'react'
import { Link } from 'react-router-dom'
import useLoad from '../components/ds/useLoad'
import InfoTip from '../components/ds/InfoTip'
import Collapsible from '../components/ds/Collapsible'
import CopyField from '../components/ds/CopyField'
import LoadNotes from '../components/ds/LoadNotes'
import NoData from '../components/ds/NoData'
import { fetchJson } from '../runsShared'
import {
  ACTIONS, COMPARE, DASHBOARD_NOTE, ENV_VARS, PRIVILEGES, RELEASE_RULES, RISKS, SHUTDOWN, STATUS_CHECK, TEST_REQUEST, WARNING,
  unknownNote, setupState, settingsRows, startCommand,
} from '../ds/debugSetup'
import Alert from '../components/ds/Alert'
import DebugSwitch from '../components/ds/DebugSwitch'
import { clock } from '../ds/debugSwitch'
import PageFrame from '../components/ds/PageFrame'

const INPUT = 'bg-white/5 border border-white/10 rounded px-2 py-1 text-xs text-gray-200 w-28'
const TONE = { danger: 'border-red-400/50 text-red-300 bg-red-500/10', warn: 'border-amber-400/40 text-amber-300 bg-amber-500/10', plain: 'border-white/15 text-gray-300 bg-white/5' }

function Shells({ items, testid }) {
  const [shell, setShell] = useState('powershell')
  return (
    <div className="space-y-1" data-testid={testid}>
      <div className="flex gap-1" role="group" aria-label="Shell">
        {[['powershell', 'Windows PowerShell'], ['bash', 'bash (Linux, macOS, Git Bash)']].map(([id, label]) => (
          <button key={id} type="button" aria-pressed={shell === id} onClick={() => setShell(id)}
            className={`px-2 py-1 text-xs font-mono rounded ${shell === id ? 'bg-cyan-500/20 text-cyan-300' : 'text-gray-400 hover:text-white'}`}>{label}</button>
        ))}
      </div>
      <CopyField value={items[shell]} multiline testid={`${testid}-copy`} />
    </div>
  )
}

/* Debug setup (route /debug/setup): always visible, readable by any signed-in user. Documentation plus one state read
   (GET /api/debug/setup) plus the switch card: an organisation admin turns debug mode on (typed confirmation, automatic off timer, audit row) and
   off, live, through PUT /api/debug/setup/switch. CC_PROXY_DEBUG in the environment still decides and locks the switch. */
export default function DebugSetup() {
  const [res, reload] = useLoad(() => fetchJson('/api/debug/setup'), [], { soft: null })
  const [timeout, setTimeoutS] = useState('120')
  const [onTimeout, setOnTimeout] = useState('reject')
  const [maxPaused, setMaxPaused] = useState('8')
  const [dir, setDir] = useState('')
  const data = res.data
  const st = setupState(res.loading && !data ? null : data)
  const rows = settingsRows(data)
  const opts = { timeout, onTimeout, maxPaused, dir }
  const cmds = { powershell: startCommand('powershell', opts), bash: startCommand('bash', opts) }
  return (
    <div className="space-y-4" data-testid="debug-setup-page" data-state={st.key}>
      <PageFrame title="Debug setup" heading={<h1 className="text-lg font-bold text-white">Debug setup</h1>}
        about="What debug mode is, whether it is on, and how to switch it on. Readable by everyone who is signed in; only an organisation admin can switch it."
        actions={<Link to="/debug" className="cc-text-meta font-mono text-cyan-300 hover:underline" data-testid="setup-to-debug">Open the Debug page →</Link>} />
      <div className="rounded border border-amber-400/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-200" role="note" data-testid="debug-warning">{WARNING}</div>
      <LoadNotes loads={[['debug state', res]]} />
      <DebugSwitch data={data} loading={res.loading} onChanged={reload} />

      <section className="glass-card p-4 space-y-2" data-testid="setup-what">
        <h3 className="text-sm font-bold text-white">What debug mode is <InfoTip label="About debug mode">The proxy checks every model request against your breakpoints. A request that matches is held before it leaves for the provider, and the agent waits until a person decides. Every decision is checked against the privileges below and written to the audit log.</InfoTip></h3>
        <p className="text-xs text-gray-300">Pause a live model request at a breakpoint, then decide. <InfoTip label="About pausing a request">Debug mode lets you pause a live model request at a breakpoint, look at it, and then continue, step, reject or stop it. While a request is held the agent that sent it is waiting, with its connection open.</InfoTip></p>
        <ul className="list-disc pl-5 text-xs text-gray-400 space-y-0.5">{RISKS.map(r => <li key={r}>{r}</li>)}</ul>
        <div className="text-xs text-gray-300 pt-1">Who may use it <InfoTip label="About who may use it">The proxy decides each action; this page only describes it. Details: docs/security.md, "Permissions".</InfoTip></div>
        <table className="text-xs font-mono w-full" data-testid="setup-privileges">
          <thead><tr className="text-left text-gray-500"><th className="py-1 pr-3 font-normal">Privilege</th><th className="pr-3 font-normal">Needs</th><th className="font-normal">Lets you</th></tr></thead>
          <tbody>{PRIVILEGES.map(p => <tr key={p.id} className="border-t border-white/5 align-top"><td className="py-1 pr-3 text-cyan-300">{p.id}</td><td className="pr-3 text-gray-400">{p.needs}</td><td className="text-gray-300">{p.text}</td></tr>)}</tbody>
        </table>
      </section>

      <section className="glass-card p-4 space-y-2" data-testid="setup-state" aria-live="polite">
        <h3 className="text-sm font-bold text-white">Current state</h3>
        <div className="flex flex-wrap items-center gap-3">
          <span className={`px-2 py-1 rounded border text-xs font-mono font-bold ${TONE[st.tone]}`} data-testid="setup-state-chip">Debug mode: {st.label}</span>
          <span className="text-xs text-gray-300">{st.detail}</span>
          <button type="button" onClick={reload} className="text-[11px] font-mono text-gray-400 hover:text-white underline">Check again</button>
        </div>
        {rows.length ? (
          <dl className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-0.5 text-xs font-mono" data-testid="setup-settings">
            {rows.map(([k, v]) => <React.Fragment key={k}><dt className="text-gray-500">{k}</dt><dd className="text-gray-200">{v}</dd></React.Fragment>)}
          </dl>
        ) : null}
        {unknownNote(data) ? <Alert tone="warn"  testid="setup-unknown-note">{unknownNote(data)}</Alert> : null}
        <div className="text-[11px] text-gray-500">
          Who switched it, and when <InfoTip label="About the switch history">The console switch records who turned debug mode on or off and when; every change is also an audit row. A start with CC_PROXY_DEBUG=1 is not a console switch, so nothing is shown for it.</InfoTip>
          {' '}{data && data.switch && data.switch.by && data.switch.at ? <span data-testid="switch-history">{data.switch.by} at {clock(data.switch.at)}</span> : <NoData id="dbg-switch-history" compact />}
        </div>
      </section>

      <Collapsible title="Or start the proxy with debug mode on" summary="Environment variable, Windows PowerShell and bash" testid="setup-steps" defaultOpen>
        <ol className="list-decimal pl-5 space-y-4 text-xs text-gray-300">
          <li className="space-y-1.5" data-testid="step-start">
            <div className="font-bold text-white">1. Choose the settings and start the proxy with CC_PROXY_DEBUG=1 <InfoTip label="About step 1">An alternative to the switch above. While CC_PROXY_DEBUG is set, it decides and the switch is locked. Run it from the repository folder, in the shell the proxy normally starts from. If the proxy is already running, do step 2 first.</InfoTip></div>
            <div className="text-gray-400">Proxy already running? Do step 2 first.</div>
            <div className="flex flex-wrap items-center gap-3 text-[11px] font-mono text-gray-400">
              <label>Hold timer (s) <input className={INPUT} value={timeout} onChange={e => setTimeoutS(e.target.value.replace(/[^0-9.]/g, ''))} aria-label="Hold timer in seconds" /></label>
              <label>At the timer <select className={INPUT} value={onTimeout} onChange={e => setOnTimeout(e.target.value)} aria-label="Action at the timer"><option value="reject">reject</option><option value="release">release</option></select></label>
              <label>Most held <input className={INPUT} value={maxPaused} onChange={e => setMaxPaused(e.target.value.replace(/[^0-9]/g, ''))} aria-label="Most requests held at once" /></label>
              <label>Checkpoint folder (optional) <input className={`${INPUT} w-48`} value={dir} onChange={e => setDir(e.target.value)} aria-label="Checkpoint folder" placeholder="default" /></label>
            </div>
            <Shells items={cmds} testid="cmd-start" />
            <table className="text-[11px] font-mono w-full" data-testid="setup-env"><tbody>
              {ENV_VARS.map(v => <tr key={v.name} className="border-t border-white/5 align-top"><td className="py-1 pr-3 text-cyan-300 whitespace-nowrap">{v.name}</td><td className="text-gray-400">{v.note}</td></tr>)}
            </tbody></table>
            <div className="text-amber-300/90" data-testid="dashboard-note">{DASHBOARD_NOTE}</div>
          </li>
          <li className="space-y-1.5" data-testid="step-restart">
            <div className="font-bold text-white">2. Restart gracefully when the proxy is already running <InfoTip label="About step 2">This stops it cleanly (a hard kill can leave its run record marked live). <code>?force=1</code> restarts even when the cache checkpoint is not healthy, at the price of one re-cache per warm conversation; leave it out and the proxy answers 409 with the cost if a restart would lose cache. See docs/cache-recovery.md.</InfoTip></div>
            <div className="text-gray-400"><code>?force=1</code> costs one re-cache per warm conversation.</div>
            <Shells items={SHUTDOWN} testid="cmd-shutdown" />
          </li>
          <li className="space-y-1.5" data-testid="step-verify">
            <div className="font-bold text-white">3. Check that it is on <InfoTip label="About step 3">The state above flips to On (press Check again), the proxy status shows <code>enabled</code>, and the Debug page appears in the menu under Tools.</InfoTip></div>
            <Shells items={STATUS_CHECK} testid="cmd-status" />
          </li>
          <li className="space-y-1.5" data-testid="step-breakpoint">
            <div className="font-bold text-white">4. Add the first breakpoint <InfoTip label="About step 4">Open the Debug page and use Add under Breakpoints. Scope says which runs it covers: every run, one agent, or one session. Trigger says when it fires: every request, every tool call, or a condition such as a cost above a number. Start with scope "every run" on a development workspace and trigger "every request". Changing a breakpoint that covers every run needs run.debug.control on the organization.</InfoTip></div>
            <div className="text-gray-400">Open <Link to="/debug" className="text-cyan-300 hover:underline">the Debug page</Link> and use Add under Breakpoints.</div>
          </li>
          <li className="space-y-1.5" data-testid="step-test">
            <div className="font-bold text-white">5. Send a test request and watch it held <InfoTip label="About step 5">Send a request through the proxy (replace YOUR_MODEL and set ANTHROPIC_API_KEY). The command waits, because the proxy is holding it. This sends a real, small model request, so it costs a few tokens once you continue it.</InfoTip></div>
            <div className="text-gray-400">A real request: it costs a few tokens once continued.</div>
            <Shells items={TEST_REQUEST} testid="cmd-test" />
            <div className="text-gray-400">Then choose one: <InfoTip label="About held requests">The request shows on the Debug page under Held requests, with its time left.</InfoTip></div>
            <ul className="list-disc pl-5 space-y-0.5" data-testid="setup-actions">{ACTIONS.map(a => <li key={a.name}><strong className="text-white">{a.name}.</strong> <span className="text-gray-400">{a.text}</span></li>)}</ul>
          </li>
          <li className="space-y-1.5" data-testid="step-release">
            <div className="font-bold text-white">6. How held requests end, and how to switch it off <InfoTip label="About switching it off">With the switch above, press Turn off (or wait for its timer). When CC_PROXY_DEBUG is set, continue or reject what is held, restart the proxy as in step 2, and start it again in a shell where CC_PROXY_DEBUG is not set (PowerShell: <code>Remove-Item Env:CC_PROXY_DEBUG</code>; bash: <code>unset CC_PROXY_DEBUG</code>). The state above returns to Off and the Debug page leaves the menu.</InfoTip></div>
            <ul className="list-disc pl-5 space-y-0.5 text-gray-400">{RELEASE_RULES.map(r => <li key={r}>{r}</li>)}</ul>
            <div className="text-gray-400">To switch off: use the switch above; with CC_PROXY_DEBUG set, release what is held, then restart without it.</div>
          </li>
        </ol>
      </Collapsible>

      <Collapsible title="Debug or Debugger?" summary="Two different tools" testid="setup-compare" defaultOpen={false}>
        <table className="text-xs font-mono w-full">
          <thead><tr className="text-left text-gray-500"><th className="py-1 pr-3 font-normal" /><th className="pr-3 font-normal">Debug (<Link to="/debug" className="text-cyan-300 hover:underline">holds requests</Link>)</th><th className="font-normal">Debugger (<Link to="/debug/step" className="text-cyan-300 hover:underline">conditions</Link>)</th></tr></thead>
          <tbody>{COMPARE.map(r => <tr key={r.aspect} className="border-t border-white/5 align-top"><td className="py-1 pr-3 text-gray-500">{r.aspect}</td><td className="pr-3 text-gray-200">{r.debug}</td><td className="text-gray-300">{r.debugger}</td></tr>)}</tbody>
        </table>
      </Collapsible>
      <div className="text-[11px] font-mono text-gray-500">Guide: docs/debugging.md <InfoTip label="About this guide">The same guide, with the files each command was checked against: docs/debugging.md.</InfoTip> · Settings: <Link to="/settings" className="text-cyan-300 hover:underline">Settings</Link>. Rules that warn or block instead of holding: <Link to="/guard" className="text-cyan-300 hover:underline">Guard</Link>.</div>
    </div>
  )
}
