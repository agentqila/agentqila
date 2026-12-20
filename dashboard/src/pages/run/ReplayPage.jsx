import React, { useMemo, useState } from 'react'
import InfoTip from '../../components/ds/InfoTip'
import PageFrame from '../../components/ds/PageFrame'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { useStore } from '../../store'
import NoData from '../../components/ds/NoData'
import Guide from '../../components/ds/Guide'
import useLoad from '../../components/ds/useLoad'
import DisabledAction from '../../components/run/DisabledAction'
import { fetchJson, arr, isUuid, cleanTurn, runTabUrl } from '../../runsShared'
import { capRows, nextShown } from '../../ds/viewCap'
import {
  CAP_CHOICES, LEVEL_CHOICES, PROMOTE_NOTE, REPLAY_PRIVILEGE, RULESET_CHOICES, SCOPE_CHOICES,
  confirmText, contentGate, fmtLatency, fmtMoney, measureRows, modelsSeen, recordedMeasures, recordedPerTurn,
  replayBlockedReason, scopeText, scopeTurns, turnsOf,
} from '../../ds/replayView'

const CARD = 'glass-card p-4'
const H = 'text-xs font-bold text-gray-200 font-mono uppercase tracking-wider'

function Choice({ name, value, options, onPick, disabled }) {
  return (
    <div role="group" aria-label={name} className="flex flex-wrap gap-1">
      {options.map((o) => (
        <button key={String(o.id)} type="button" aria-pressed={value === o.id} disabled={disabled} onClick={() => onPick(o.id)}
          className={`px-2 py-0.5 rounded border text-[11px] font-mono ${value === o.id ? 'border-cyan-500/40 bg-cyan-500/20 text-cyan-200' : 'border-white/10 text-gray-400 hover:text-white'} disabled:opacity-50`}>
          {value === o.id ? '[x] ' : ''}{o.label}
        </button>
      ))}
    </div>
  )
}

/* Replay with another model (Run, wireframe 'Replay'): sends the recorded requests to another model with tool results frozen.
   The replay engine, a price per model and the B-side measures are not built, so those parts show 'No data available'
   and the run button is disabled with its reason. Real parts: the stored-content gate (/api/content-storage + role) and the
   recorded (A) side from /api/runs/{id}/requests, fetched only on this page. */
export default function ReplayPage() {
  const { runId } = useParams()
  const [params] = useSearchParams()
  const valid = isUuid(runId)
  const role = useStore((s) => (s.user ? s.user.role : ''))
  const [storage] = useLoad(() => fetchJson('/api/content-storage'), [])
  // One fetch per run (no live refresh: the payload can be 3 MB), only on this page.
  const [reqs] = useLoad(() => (valid ? fetchJson(`/api/runs/${runId}/requests`) : Promise.resolve(null)), [runId, valid])
  const [model, setModel] = useState('')
  const [other, setOther] = useState('')
  const [level, setLevel] = useState('rec')
  const [rules, setRules] = useState('rec')
  const [scope, setScope] = useState('turn')
  const [selText, setSelText] = useState('')
  const [cap, setCap] = useState(5)
  const [shownTurns, setShownTurns] = useState(25)

  const requests = valid && reqs.data ? arr(reqs.data.requests) : null
  const all = useMemo(() => (requests ? turnsOf(requests) : []), [requests])
  const recordedModels = useMemo(() => (requests ? modelsSeen(requests) : []), [requests])
  const turn = cleanTurn(params.get('turn'))
  const turns = useMemo(() => scopeTurns(scope, { turn, selectedText: selText, all }), [scope, turn, selText, all])
  const a = useMemo(() => recordedMeasures(requests || [], turns), [requests, turns])
  const perTurn = useMemo(() => recordedPerTurn(requests || [], turns), [requests, turns])
  const gate = contentGate(storage.loading ? null : storage.data, role, storage.error)
  const modelName = (other.trim() || model || (recordedModels[0] ? recordedModels[0].model : '')) || 'the chosen model'
  const blocked = replayBlockedReason(gate, turns)
  const cappedTurns = capRows(perTurn, shownTurns)
  const extra = `${level !== 'rec' ? ` at compression level ${level}` : ''}${rules === 'cur' ? ' with the current rule set' : ''}`
  const canManage = role === 'admin'

  if (!valid) return <div className="text-xs text-red-400 font-mono">invalid run id</div>
  return (
    <PageFrame heading={<h1 className="text-lg font-bold text-white">Replay with another model</h1>} testid="replay-page"
      about={<>Where Replay starts <InfoTip label="Where the Replay button is">The button sits on the Run header and on each row of the Turns tab. Replay works on any recorded request, finished or not.</InfoTip></>}>
      <div className="max-w-5xl space-y-4">
      <div className="text-[11px] font-mono text-gray-500">
        <Link to="/runs" className="hover:text-cyan-300">Runs</Link>{' · '}
        <Link to={`/runs/${runId}`} className="hover:text-cyan-300" title={runId}>run {runId.slice(0, 8)}</Link>{' · '}
        <Link to={runTabUrl(runId, 'turns')} className="hover:text-cyan-300">Turns</Link>
      </div>

      <section className={CARD} data-testid="replay-honest">
        <div className="flex items-center justify-between gap-2">
          <h2 className={H}>How it works, honestly.</h2>
          <span className="px-1.5 rounded border border-white/10 text-[10px] font-mono text-gray-300">REVIEW ONLY</span>
        </div>
        <p className="text-xs text-gray-300 mt-2 leading-relaxed">
          Recorded requests, frozen tool results. <InfoTip label="How replay works">
          Replay sends the <strong className="text-white">recorded model requests</strong> to the model you pick, with the <strong className="text-white">recorded tool results frozen</strong>.
          Later turns therefore do not drift into new tool calls, and <strong className="text-white">tools are never run again</strong>. You compare what the other model would have answered at each step.
          A full re-run of the agent&apos;s behaviour (new tool calls, new decisions) needs the agent&apos;s own harness and is out of scope here.
        </InfoTip></p>
      </section>

      <section className={CARD} data-testid="replay-content">
        <div className="flex flex-wrap items-center gap-2 text-xs font-mono">
          <span className="text-gray-500">Stored content:</span>
          <span className="px-2 py-0.5 rounded border border-white/10 text-gray-200" data-testid="replay-content-state" data-state={gate.state}>
            {gate.state === 'loading' ? 'checking' : gate.state === 'stored' ? 'Stored (redacted by the proxy)' : gate.state === 'none' ? 'Not stored (or Sealed)' : gate.state === 'forbidden' ? 'Stored, your role cannot read it' : 'Unknown'}
          </span>
          {gate.note ? <span className="text-[11px] text-gray-500">{gate.note}</span> : null}
        </div>
        <p className="text-[10px] font-mono text-gray-600 mt-1">Planned modes <InfoTip label="Planned content modes">Encrypted-with-your-key and Sealed modes are not built yet (Settings, Content privacy lists them as Planned), so those two states cannot occur today.</InfoTip></p>
        {!gate.ok && gate.state !== 'loading' ? (
          <div className="mt-3 rounded border border-amber-500/20 bg-amber-500/5 p-3 space-y-1" data-testid="replay-disabled" role="status">
            <div className="text-[10px] uppercase tracking-wider text-amber-300 font-mono">Replay disabled</div>
            <div className="text-sm font-bold text-white">{gate.title}</div>
            <div className="text-xs text-gray-300">{gate.reason}</div>
            <Link to="/settings/privacy" className="text-[11px] font-mono text-cyan-300 hover:underline" data-testid="replay-privacy-link">Open Content privacy mode →</Link>
          </div>
        ) : null}
      </section>

      <section className={CARD} data-testid="replay-setup">
        <h2 className={H}>Setup</h2>
        <fieldset disabled={!gate.ok} className="mt-3 space-y-3 disabled:opacity-60">
          <div>
            <div className="flex items-baseline gap-2"><span className="text-xs text-gray-200 font-mono w-40">Model</span>
              <span className="text-[10px] font-mono text-gray-500">recorded: {recordedModels.length ? recordedModels.map((m) => m.model).join(', ') : requests ? 'none recorded' : 'loading'}</span></div>
            <div className="mt-1 flex flex-wrap items-center gap-2">
              <Choice name="Model" value={model || (recordedModels[0] ? recordedModels[0].model : '')} disabled={!gate.ok}
                options={recordedModels.map((m, i) => ({ id: m.model, label: `${m.model}${i === 0 ? ' (recorded)' : ''}` }))} onPick={(v) => { setModel(v); setOther('') }} />
              <label className="text-[11px] font-mono text-gray-500">other model id{' '}
                <input value={other} onChange={(e) => setOther(e.target.value)} placeholder="model id" className="bg-white/5 border border-white/10 rounded px-2 py-0.5 text-xs text-gray-200 w-44" aria-label="Other model id" /></label>
            </div>
            <div className="text-[10px] font-mono text-gray-600 mt-1">The list of models you can replay on is not exposed yet; only the models this run used are offered, or type an id.</div>
          </div>
          <div>
            <div className="flex items-baseline gap-2"><span className="text-xs text-gray-200 font-mono w-40">Compression level</span><span className="text-[10px] font-mono text-gray-500">optional</span></div>
            <div className="mt-1"><Choice name="Compression level" value={level} options={LEVEL_CHOICES} onPick={setLevel} disabled={!gate.ok} /></div>
          </div>
          <div>
            <div className="flex items-baseline gap-2"><span className="text-xs text-gray-200 font-mono w-40">Rule set</span><span className="text-[10px] font-mono text-gray-500">optional</span></div>
            <div className="mt-1"><Choice name="Rule set" value={rules} options={RULESET_CHOICES} onPick={setRules} disabled={!gate.ok} /></div>
            <div className="mt-1"><NoData id="replay-ruleset-recorded" compact /> <InfoTip label="Recorded rule set">(the rules revision a run was recorded under)</InfoTip></div>
          </div>
          <div>
            <div className="flex items-baseline gap-2"><span className="text-xs text-gray-200 font-mono w-40">Scope</span>
              <span className="text-[10px] font-mono text-gray-500">{scope === 'turn' ? 'one recorded request' : scope === 'sel' ? 'tick turns on the Turns tab' : 'every recorded request'}</span></div>
            <div className="mt-1 flex flex-wrap items-center gap-2">
              <Choice name="Scope" value={scope} options={SCOPE_CHOICES} onPick={setScope} disabled={!gate.ok} />
              {scope === 'sel' ? <label className="text-[11px] font-mono text-gray-500">turns{' '}
                <input value={selText} onChange={(e) => setSelText(e.target.value)} placeholder="3, 5, 7 or 3-7" className="bg-white/5 border border-white/10 rounded px-2 py-0.5 text-xs text-gray-200 w-36" aria-label="Selected turns" /></label> : null}
            </div>
          </div>
          <div>
            <div className="flex items-baseline gap-2"><span className="text-xs text-gray-200 font-mono w-40">Spend cap</span><span className="text-[10px] font-mono text-gray-500">replay stops at the cap</span></div>
            <div className="mt-1"><Choice name="Spend cap" value={cap} options={CAP_CHOICES.map((c) => ({ id: c, label: `$${c}` }))} onPick={setCap} disabled={!gate.ok} /></div>
          </div>
        </fieldset>

        <div className="mt-4 text-xs text-gray-300 font-mono space-y-1" data-testid="replay-estimate">
          <div>Replay {scopeText(scope, turns, all.length)} on {modelName}{extra}.</div>
          <div className="flex flex-wrap items-center gap-x-2">Estimated cost <NoData id="replay-estimate" compact /> · spend cap ${cap} · cap check <NoData id="replay-estimate" compact /></div>
          <div className="text-gray-500">Recorded cost of this scope (A): {requests ? (a.requests ? fmtMoney(a.costUsd) : 'no priced requests') : 'loading'}. A pricier model can cost more than this.</div>
        </div>

        <div className="mt-3 space-y-2">
          <DisabledAction label="Replay with another model" tone="primary" testid="replay-run" reason={blocked} planned />
          <div className="text-[11px] font-mono text-gray-500" data-testid="replay-confirm-preview">
            Confirm step, once available: &ldquo;{confirmText(null, modelName)}&rdquo; with Confirm and run / Cancel.
          </div>
          <div className="text-[11px] font-mono text-gray-500">{REPLAY_PRIVILEGE} {gate.state === 'stored' ? <InfoTip label="About replay content">Content is read in the proxy from the stored record; the dashboard shows only metadata.</InfoTip> : ''}</div>
          <NoData id="replay-engine" />
        </div>
      </section>

      <section className={CARD} data-testid="replay-result">
        <h2 className={H}>Result: recorded (A) against {modelName} (B)</h2>
        <div className="mt-2 text-xs font-mono flex flex-wrap items-center gap-2" data-testid="replay-verdict">
          <span className="text-gray-500">Verdict:</span> <span className="px-2 py-0.5 rounded border border-white/10 text-gray-300">No replay run yet</span>
          <NoData id="replay-verdict" compact />
        </div>
        <div className="overflow-x-auto mt-3">
          <table className="text-xs font-mono w-full" data-testid="replay-measures">
            <thead><tr className="text-gray-500 text-left"><th className="py-1 pr-4 font-normal">Measure</th><th className="pr-4 font-normal">A: recorded</th><th className="pr-4 font-normal">B: replay</th><th className="font-normal">Difference</th></tr></thead>
            <tbody>
              {measureRows(a).map((r) => (
                <tr key={r.key} className="border-t border-white/5">
                  <td className="py-1 pr-4 text-gray-300">{r.label}</td>
                  <td className="pr-4 text-gray-200">{requests ? (r.a !== null ? r.a : <NoData id={r.aId} compact />) : 'loading'}</td>
                  <td className="pr-4"><NoData id={r.bId} compact /></td>
                  <td><NoData id={r.bId} compact /></td>
                </tr>
              ))}
            </tbody>
          </table>
          {requests && fmtLatency(a.latency) ? <div className="text-[10px] font-mono text-gray-600 mt-1">Latency known for {a.latency.known} of {a.requests} recorded requests.</div> : null}
        </div>

        <h3 className={`${H} mt-4`}>Answer diff{turns[0] ? `, turn ${turns[0]}` : ''}</h3>
        <div className="mt-1" data-testid="replay-diff"><NoData id="replay-answer-diff" /></div>
        <div className="text-[10px] font-mono text-gray-600 mt-1">Diff key <InfoTip label="How to read the diff">Lines starting with &quot;-&quot; are only in A, &quot;+&quot; only in B, &quot;=&quot; are the same. Scores: det = deterministic rules (exact), judge = model judge (estimate).</InfoTip></div>

        <h3 className={`${H} mt-4`}>Per turn</h3>
        <ul className="mt-1 divide-y divide-white/5" data-testid="replay-per-turn">
          {cappedTurns.rows.map((t) => (
            <li key={t.turn} className="py-1 text-xs font-mono flex flex-wrap items-center gap-x-3">
              <span className="text-gray-200">Turn {t.turn}</span>
              <span className="text-gray-400">score <NoData id="replay-scores" compact /> to <NoData id="replay-b-measures" compact /> · cost {fmtMoney(t.costUsd)} to <NoData id="replay-b-measures" compact /></span>
              <span className="text-gray-500">recorded: {t.requests} {t.requests === 1 ? 'request' : 'requests'}{t.latency ? `, P50 ${(t.latency.p50 / 1000).toFixed(1)} s` : ''}</span>
              <span className="px-1.5 rounded border border-white/10 text-gray-400 text-[10px]">Not replayed</span>
            </li>
          ))}
          {!cappedTurns.rows.length ? <li className="py-1 text-xs font-mono text-gray-500">{requests ? 'No turns in this scope.' : 'Loading…'}</li> : null}
        </ul>
        {cappedTurns.hidden > 0 ? <button type="button" onClick={() => setShownTurns(nextShown)} className="mt-1 text-[11px] font-mono text-cyan-300 hover:underline">Show more ({cappedTurns.hidden} more turns)</button> : null}

        <div className="mt-4 flex flex-wrap items-start gap-4">
          <Link to="/quality/results" className="text-xs font-mono text-cyan-300 hover:underline" data-testid="replay-save-experiment">Save as experiment (Evaluation, Experiment mode) →</Link>
          <DisabledAction label="Promote" tone="primary" testid="replay-promote" planned
            reason={!canManage ? `Needs the manage privilege (admin). ${REPLAY_NOT_BUILT_SHORT}` : REPLAY_NOT_BUILT_SHORT} />
        </div>
        <p className="text-[11px] font-mono text-gray-500 mt-2">{PROMOTE_NOTE}</p>
        <Guide answers="Whether another model would have answered the same recorded requests as well, for less or more."
          watch="A verdict from one turn only (it says Not enough data), or a score that rests on the judge estimate alone."
          action={{ label: 'Open Evaluation', to: '/quality/results' }} />
      </section>
      {reqs.error && !requests ? <div className="text-xs text-red-400 font-mono">Recorded requests: {reqs.error}</div> : null}
      </div>
    </PageFrame>
  )
}

const REPLAY_NOT_BUILT_SHORT = 'there is no replay result to promote (the replay engine is not built yet)'
