import { useState } from 'react'
import Alert from '../../../components/ds/Alert'
import { BTN, Choice, Field, INPUT, PRIMARY, Verdict } from './fields'
import { send } from './modelsApi'
import { blankForm, connectionBody, discoveryWords, doorProviders, errorLines, formFields, modelOptions, testWords } from '../../../ds/modelConnections'

/** The three doors, as radio-like buttons (from the schema). */
export function Doors({ schema, door, onPick }) {
  return (
    <div role="radiogroup" aria-label="How do you want to reach a model?" className="grid gap-2 md:grid-cols-3" data-testid="setup-doors">
      {(schema.doors || []).map(d => (
        <button key={d.id} type="button" role="radio" aria-checked={door === d.id} onClick={() => onPick(d.id)} data-testid={`setup-door-${d.id}`}
          className={`text-left rounded-lg border p-3 space-y-1 ${door === d.id ? 'border-cyan-400/60 bg-cyan-500/10' : 'border-white/10 bg-white/[0.03] hover:bg-white/[0.06]'}`}>
          <span className="block text-sm font-semibold text-white">{d.label}</span>
          <span className="block text-xs text-gray-400">{d.note}</span>
        </button>
      ))}
    </div>
  )
}

const spell = (c) => String(c).replace(/_/g, ' ')

/** The form of one connection, from plain props (the tests render each state). */
export function SetupForm({ schema, provider, form, setForm, discovery, errors, saved, testResult, busy, canWrite, onDiscoverLocal, onSave, onTest, onDiscoverSaved }) {
  const f = formFields(provider)
  const set = (k) => (v) => setForm({ ...form, [k]: v })
  const dc = schema.data_class_help || {}
  const classOptions = (schema.data_classes || []).filter(c => f.classes.includes(c)).map(c => ({ value: c, label: dc[c] ? `${spell(c)}: ${dc[c]}` : spell(c) }))
  const ch = schema.content_allowed_help || {}
  const contentOptions = (schema.content_allowed || []).map(c => ({ value: c, label: ch[c] ? `${c}: ${ch[c]}` : c }))
  const models = modelOptions(discovery)
  const dis = busy || !canWrite
  const local = form.data_class === 'local'
  return (
    <form className="space-y-3" onSubmit={e => { e.preventDefault(); onSave() }} data-testid="setup-form" aria-busy={busy ? 'true' : undefined}>
      {provider.note ? <p className="text-xs text-gray-400">{provider.note}</p> : null}
      <div className="grid gap-3 md:grid-cols-2">
        <Field id="setup-name" label="Name"><input id="setup-name" className={INPUT} value={form.name} disabled={dis} onChange={e => set('name')(e.target.value)} data-testid="setup-name" /></Field>
        <Field id="setup-endpoint" label="Endpoint" hint="Filled from the provider; change it for your own address."><input id="setup-endpoint" className={INPUT} value={form.endpoint} disabled={dis} onChange={e => set('endpoint')(e.target.value)} data-testid="setup-endpoint" /></Field>
        {f.credential !== 'none' ? (
          <Field id="setup-credential" label={`Credential reference${f.credential === 'optional' ? ' (optional)' : ''}`} hint="A reference to where the key lives: env:NAME or file:/path. Never the key itself; a pasted key is refused.">
            <input id="setup-credential" className={`${INPUT} font-mono`} value={form.credential} disabled={dis} placeholder={f.example} autoComplete="off" spellCheck="false" aria-describedby="setup-credential-hint"
              onChange={e => set('credential')(e.target.value)} data-testid="setup-credential" />
          </Field>
        ) : null}
        {f.extra.map(k => (
          <Field key={k} id={`setup-extra-${k}`} label={spell(k)}>
            <input id={`setup-extra-${k}`} className={INPUT} value={form.extra[k] || ''} disabled={dis} onChange={e => setForm({ ...form, extra: { ...form.extra, [k]: e.target.value } })} data-testid={`setup-extra-${k}`} />
          </Field>
        ))}
        <Choice id="setup-data-class" label="Data class" hint={f.hosted ? 'A hosted service is always third party.' : 'Where the model runs.'} value={form.data_class} options={classOptions} disabled={dis} onChange={set('data_class')} />
        <Choice id="setup-content-allowed" label="Content allowed" hint="How much content an admin lets this connection receive. A third-party connection gets none unless you say so here." value={form.content_allowed} options={contentOptions} disabled={dis} onChange={set('content_allowed')} />
        {models.length ? (
          <Choice id="setup-model" label="Model" hint={discoveryWords(discovery)} value={form.models[0] || ''} options={models} blank="Choose a model" disabled={dis} onChange={v => setForm({ ...form, models: v ? [v] : [] })} />
        ) : (
          <Field id="setup-model" label="Model" hint={discovery ? discoveryWords(discovery) : 'The model name, as the provider calls it.'}>
            <input id="setup-model" className={INPUT} value={form.models[0] || ''} disabled={dis} onChange={e => setForm({ ...form, models: e.target.value.trim() ? [e.target.value.trim()] : [] })} data-testid="setup-model" />
          </Field>
        )}
        {local ? null : (
          <>
            <Field id="setup-price-in" label="Price in (USD per million tokens)" hint="Leave blank if unknown; it is then shown as unknown, never as zero."><input id="setup-price-in" inputMode="decimal" className={INPUT} value={form.price_in} disabled={dis} onChange={e => set('price_in')(e.target.value)} data-testid="setup-price-in" /></Field>
            <Field id="setup-price-out" label="Price out (USD per million tokens)"><input id="setup-price-out" inputMode="decimal" className={INPUT} value={form.price_out} disabled={dis} onChange={e => set('price_out')(e.target.value)} data-testid="setup-price-out" /></Field>
          </>
        )}
      </div>
      {errors.length ? (
        <Alert tone="error" title="Not saved" testid="setup-errors"><ul className="list-disc pl-4">{errors.map((l, i) => <li key={i}>{l}</li>)}</ul></Alert>
      ) : null}
      <div className="flex items-center gap-2 flex-wrap">
        {provider.door === 'local_slm' ? <button type="button" className={BTN} disabled={dis} onClick={onDiscoverLocal} data-testid="setup-discover-local">Look for local models</button> : null}
        <button type="submit" className={PRIMARY} disabled={dis} data-testid="setup-save">{busy ? 'Working...' : 'Save connection'}</button>
        {!canWrite ? <span className="text-xs text-gray-500">Only an administrator can save.</span> : null}
      </div>
      {saved ? (
        <div className="space-y-2 rounded border border-white/10 p-3" data-testid="setup-saved">
          <p className="text-xs text-emerald-200">Saved as {saved.name}. A saved connection is recorded here; a role uses it only once you bind one below.</p>
          <div className="flex items-center gap-2 flex-wrap">
            <button type="button" className={PRIMARY} disabled={busy} onClick={onTest} data-testid="setup-test">Test</button>
            {f.discovery !== 'none' ? <button type="button" className={BTN} disabled={busy} onClick={onDiscoverSaved} data-testid="setup-discover">Find its models</button> : null}
            <span className="cc-text-label text-gray-500">The test sends one synthetic word. No content and no key is shown.</span>
          </div>
          {testResult ? <Verdict tone={testWords(testResult).tone} testid="setup-test-result">{testWords(testResult).text}</Verdict> : null}
        </div>
      ) : null}
    </form>
  )
}

/** Guided setup: door, provider, form, save, test. `initial` seeds the state (the tests render each one). */
export default function ModelSetup({ schema, canWrite, onSaved, initial = {} }) {
  const [door, setDoor] = useState(initial.door || '')
  const [providerId, setProviderId] = useState(initial.providerId || '')
  const [form, setForm] = useState(initial.form || null)
  const [discovery, setDiscovery] = useState(initial.discovery || null)
  const [errors, setErrors] = useState(initial.errors || [])
  const [saved, setSaved] = useState(initial.saved || null)
  const [testResult, setTestResult] = useState(initial.testResult || null)
  const [busy, setBusy] = useState(false)
  const providers = doorProviders(schema, door)
  const provider = providers.find(p => p.id === providerId) || null

  const reset = (id, p) => { setProviderId(id); setForm(p ? blankForm(p) : null); setDiscovery(null); setErrors([]); setSaved(null); setTestResult(null) }
  const pickDoor = (id) => { setDoor(id); const first = doorProviders(schema, id)[0]; reset(first ? first.id : '', first) }
  const pickProvider = (id) => reset(id, providers.find(x => x.id === id))

  const discoverLocal = async () => { setBusy(true); const r = await send('POST', '/api/models/discover-local', {}); setBusy(false); if (r.ok) setDiscovery(r.data); else setErrors(errorLines(r.data)) }
  const save = async () => {
    setBusy(true); setErrors([]); setTestResult(null)
    const r = await send('POST', '/api/models/connections', connectionBody(form)); setBusy(false)
    if (r.ok) { setSaved(r.data.connection); if (onSaved) onSaved() } else setErrors(errorLines(r.data))
  }
  const test = async () => {
    setBusy(true)
    const r = await send('POST', `/api/models/connections/${encodeURIComponent(saved.connection_id)}/test`, { model: (form.models || [])[0] || '' })
    setBusy(false)
    setTestResult(r.ok ? r.data.result : { ok: false, message: errorLines(r.data)[0] })
  }
  const discoverSaved = async () => { setBusy(true); const r = await send('POST', `/api/models/connections/${encodeURIComponent(saved.connection_id)}/discover`, {}); setBusy(false); if (r.ok) setDiscovery(r.data); else setErrors(errorLines(r.data)) }

  return (
    <section className="space-y-3" aria-label="Add a model connection" data-testid="model-setup">
      <h2 className="text-xs font-bold uppercase tracking-wide text-gray-400">Add a model connection</h2>
      <Doors schema={schema} door={door} onPick={pickDoor} />
      {!door ? <p className="text-xs text-gray-500" data-testid="setup-pick">Pick one of the three ways above to begin.</p> : null}
      {door && providers.length > 1 ? (
        <div className="max-w-sm"><Choice id="setup-provider" label="Provider" value={providerId} options={providers.map(p => ({ value: p.id, label: p.label }))} onChange={pickProvider} /></div>
      ) : null}
      {provider && form ? <SetupForm schema={schema} provider={provider} form={form} setForm={setForm} discovery={discovery} errors={errors} saved={saved} testResult={testResult} busy={busy}
        canWrite={canWrite} onDiscoverLocal={discoverLocal} onSave={save} onTest={test} onDiscoverSaved={discoverSaved} /> : null}
    </section>
  )
}
