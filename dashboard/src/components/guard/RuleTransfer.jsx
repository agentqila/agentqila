import React, { useState } from 'react'
import { askConfirm } from '../ds/askConfirm'
import { exportRules, runImport, importConfirm } from '../../ruleBuilder'

const btn = 'px-2 py-0.5 rounded border border-white/10 hover:text-white disabled:opacity-40'

export default function RuleTransfer({ engine, rules, readOnly, onDone }) {
  const [msg, setMsg] = useState({ text: '', error: false })
  const download = () => {
    const url = URL.createObjectURL(new Blob([exportRules(rules)], { type: 'application/json' }))
    const a = document.createElement('a')
    a.href = url
    a.download = 'cc-guard-rules.json'
    a.click()
    URL.revokeObjectURL(url)
  }
  const upload = async (file) => {
    if (!file) return
    let res
    try {
      const text = await file.text()
      const cat = await engine.catalogue().catch(() => null)
      res = await runImport(engine, text, rules, undefined, (plan) => {
        const ask = importConfirm(cat, plan.rules, rules)
        return ask ? askConfirm({ title: 'Import these rules?', body: ask, confirmLabel: 'Import' }) : true
      })
    } catch (e) {
      res = { ok: false, saved: [], error: `import failed: ${e && e.message ? e.message : e}`, errors: [] }
    }
    const detail = (res.errors || []).map((e) => `${e.rule_id} ${e.field}: ${e.message}`).join('; ')
    if (res.ok) {
      setMsg({ text: `Imported ${res.saved.length} rule${res.saved.length === 1 ? '' : 's'}.`, error: false })
      onDone(`Imported ${res.saved.join(', ')}.`, false)
    } else if (res.failed) {
      const rest = (res.notSaved || []).length ? ` Not saved: ${res.notSaved.join(', ')}.` : ''
      setMsg({ text: `Saved ${res.saved.join(', ') || 'none'}; ${res.failed} was refused: ${res.error}${detail ? ` (${detail})` : ''}.${rest}`, error: true })
      onDone('', false)
    } else {
      setMsg({ text: `${res.error}${detail ? `: ${detail}` : ''}`, error: true })
    }
  }
  return (
    <span className="flex flex-wrap gap-2 items-center">
      <button type="button" data-testid="export-rules" className={btn} onClick={download}>Export JSON</button>
      {readOnly || !engine ? null : (
        <label className={btn}>Import JSON<input data-testid="import-rules" type="file" accept="application/json,.json" className="hidden" onChange={(e) => { upload(e.target.files && e.target.files[0]); e.target.value = '' }} /></label>
      )}
      {msg.text ? <span data-testid="import-message" className={msg.error ? 'text-red-400' : 'text-cyan-300'}>{msg.text}</span> : null}
    </span>
  )
}
