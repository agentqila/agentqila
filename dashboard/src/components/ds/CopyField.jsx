import { useState } from 'react'

// "ccwt_3f9a1c2d4e5b6a70_•••…": everything up to the last underscore stays readable (a token's public prefix).
export function maskSecret(value) {
  const v = String(value ?? '')
  const cut = v.lastIndexOf('_')
  const head = cut > 0 ? v.slice(0, cut + 1) : ''
  return head + '•'.repeat(Math.min(43, Math.max(8, v.length - head.length)))
}

export async function copyText(text) {
  try {
    if (navigator.clipboard && window.isSecureContext !== false) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch { /* fall back to selecting the text */ }
  const ta = document.createElement('textarea')
  ta.value = text
  ta.setAttribute('readonly', '')
  ta.style.position = 'fixed'
  ta.style.opacity = '0'
  document.body.appendChild(ta)
  ta.select()
  let ok = false
  try { ok = document.execCommand('copy') } catch { ok = false }
  document.body.removeChild(ta)
  return ok
}

// A value to copy (spec 8): masked until "Show" when `secret`; Copy uses the clipboard API and falls back to
// selecting the text. `display` is what is shown (when it differs from what is copied), `multiline` for snippets.
export default function CopyField({ value, secret = false, label, hideLabel = false, display, multiline = false, testid = 'copy-field' }) {
  const [shown, setShown] = useState(!secret)
  const [copied, setCopied] = useState('')
  const text = display !== undefined ? display : (shown ? value : maskSecret(value))
  const copy = async () => {
    const ok = await copyText(String(value ?? ''))
    setCopied(ok ? 'Copied' : 'Select and copy')
    setTimeout(() => setCopied(''), 2000)
  }
  return (
    <div className="space-y-1" data-testid={testid}>
      {label && <div className={hideLabel ? 'sr-only' : 'text-[11px] text-gray-500'}>{label}</div>}
      <div className="flex items-start gap-2">
        {multiline
          ? <pre className="flex-1 min-w-0 whitespace-pre-wrap break-all rounded border border-white/10 bg-black/30 px-3 py-2 text-[11px] font-mono text-gray-200" data-testid="copy-value">{text}</pre>
          : <input readOnly value={text} aria-label={label || 'Value'} data-testid="copy-value"
              onFocus={e => { if (shown) e.target.select() }}
              className="flex-1 min-w-0 rounded border border-white/10 bg-black/30 px-3 py-1.5 text-[12px] font-mono text-gray-200" />}
        {secret && display === undefined && (
          <button type="button" onClick={() => setShown(s => !s)} className="px-2 py-1.5 rounded bg-white/5 border border-white/10 text-xs text-gray-300">
            {shown ? 'Hide' : 'Show'}
          </button>
        )}
        <button type="button" onClick={copy} className="px-2 py-1.5 rounded bg-cyan-500/15 border border-cyan-500/30 text-xs text-cyan-200">
          {copied || 'Copy'}
        </button>
      </div>
    </div>
  )
}
