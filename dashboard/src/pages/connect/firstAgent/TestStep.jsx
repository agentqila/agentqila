import React from 'react'
import Alert from '../../../components/ds/Alert'
import ConfirmDialog from '../../../components/ds/ConfirmDialog'
import { receivedMeaning } from '../../../ds/connect'
import { STEP_TITLES, servedBy, testOutcome } from '../../../ds/firstAgent'
import { BTN, BTN2, CARD } from './ui'

const when = ts => (ts ? new Date(Number(ts) * 1000).toLocaleTimeString() : '')

/** Step 4, controlled: wait for the agent's request (free; when it arrives, shows time and model), or send one test request
 * after a confirmation (success shows the time only); a failure names the step to go back to. waitState: idle | waiting | received | unreachable (ds/connect checkState). */
export default function TestStep({ waitState, answer, onWait, testing, testResult, onTest, onGo, testNeedsToken = false, confirming = false, onConfirmTest, onCancelTest, blocked = null, proxies = [] }) {
  const got = answer && (answer.first_after || answer.latest)
  const ok = got && Number(got.status) >= 200 && Number(got.status) < 300
  const out = testOutcome(testResult)
  const via = got ? servedBy(got, proxies) : null
  return (
    <section className={CARD} data-testid="first-agent-test">
      <div className="space-y-1">
        <h2 className="text-base font-semibold text-white">Test it</h2>
        <p className="text-sm text-gray-400">Run your agent once and wait for its request here. This costs nothing. Or let this page send one tiny test request for you.</p>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <button type="button" className={BTN} disabled={waitState === 'waiting'} onClick={onWait} data-testid="first-agent-wait">
          {waitState === 'waiting' ? 'Waiting for your agent…' : waitState === 'received' ? 'Wait for another request' : 'Wait for my agent'}
        </button>
        <button type="button" className={BTN2} disabled={testing || !!blocked} title={blocked || undefined} onClick={onTest} data-testid="first-agent-send-test">{testing ? 'Sending…' : 'Send a test request'}</button>
      </div>
      {testNeedsToken ? <p className="cc-text-meta text-gray-500">The test request uses the token you just made. It can cost a fraction of a cent.</p> : <p className="cc-text-meta text-gray-500">The test request reaches the provider, so it can cost a fraction of a cent.</p>}

      {waitState === 'waiting' ? <p className="text-sm text-cyan-300 animate-pulse" role="status" data-testid="first-agent-waiting">Waiting for a request from your agent… (checks every 2 seconds)</p> : null}
      {waitState === 'unreachable' ? <Alert tone="warn" testid="first-agent-wait-unreachable">This page cannot read the proxy's recent requests just now, so it cannot tell whether yours arrived. That does not mean nothing arrived.</Alert> : null}
      {waitState === 'received' && got ? (
        ok ? (
          <Alert tone="ok" title="It works: your agent is connected" testid="first-agent-success">
            <p>A request arrived at {when(got.ts)}{got.model ? ` using model ${got.model}` : ''}{got.client ? ` from ${got.client}` : ''}, and the provider answered.</p>
            {via ? <p data-testid="first-agent-served-by">{via}</p> : null}
          </Alert>
        ) : (
          <Alert tone="warn" title="A request arrived, but it did not get an answer" testid="first-agent-received-failed">
            <p>{receivedMeaning(got)}</p>
          </Alert>
        )
      ) : null}

      {out && out.kind === 'ok' ? (
        <Alert tone="ok" title="The test request worked" testid="first-agent-test-ok"><p>{out.text}{testResult.at ? ` Sent at ${when(testResult.at)}.` : ''}</p></Alert>
      ) : null}
      {out && out.kind !== 'ok' ? (
        <Alert tone="warn" title={out.text} testid="first-agent-test-failed"
          action={out.step && onGo ? <button type="button" className={BTN2} onClick={() => onGo(out.step)}>Go to {STEP_TITLES[out.step]}</button> : null}>
          <p>{out.next}</p>
        </Alert>
      ) : null}
      {blocked ? <p className="cc-text-meta text-gray-400" data-testid="first-agent-test-why">{blocked}</p> : null}
      {confirming ? (
        <ConfirmDialog title="Send one test request" confirmLabel="Send one request"
          body={<p>This sends one request of one output token through the proxy, which calls the provider with the saved key. It can cost a fraction of a cent. Nothing is stored from this request.</p>}
          onConfirm={onConfirmTest} onClose={onCancelTest} />
      ) : null}
    </section>
  )
}
