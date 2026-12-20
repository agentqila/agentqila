// Light-theme remap for the Classic pages inside the modern shell's content canvas.
//
// Classic pages are written with dark-surface Tailwind classes (a near-black card fill, light-grey text, a dark hairline border ...) and a few hard-coded
// colours. The modern shell has a light theme, and its content canvas has to be genuinely light there. We never touch the Classic
// components or the Classic stylesheet: this module reads the Tailwind CSS Classic is built with and derives, for every rule that sets a
// colour, a light counterpart scoped under `.mx[data-theme="light"] .mx-canvas`. Classic (no `.mx` ancestor) is never matched.
//
// Pure functions only (node --test covers them); scripts/gen-modern-light.mjs runs them over the Tailwind output and writes
// src/shell-modern/modernLight.css, which ModernShell loads. A test regenerates and compares, so the file cannot drift from the classes.

// `.mx-lt` marks the few Classic components the modern chrome hosts outside the canvas (the top-bar scope chip, the live-updates button):
// they are written for a dark surface too, so they get the same remap.
export const SCOPE = '.mx[data-theme="light"] :is(.mx-canvas,.mx-lt)'
// Classic's dialogs (Modal, ConfirmDialog, drawers built on DialogLayer) are portalled to a host at the end of <body>, outside .mx. They
// are light too while the modern shell is in its light theme; in Classic no .mx exists, so the selector cannot match.
export const DIALOG_SCOPE = 'body:has(.mx[data-theme="light"]) .cc-dialog-host'

// ---- colour maths -----------------------------------------------------------------------------------------------------------------

const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v))

export function rgbToHsl(r, g, b) {
  r /= 255; g /= 255; b /= 255
  const mx = Math.max(r, g, b), mn = Math.min(r, g, b), l = (mx + mn) / 2
  if (mx === mn) return { h: 0, s: 0, l }
  const d = mx - mn, s = l > 0.5 ? d / (2 - mx - mn) : d / (mx + mn)
  let h
  if (mx === r) h = (g - b) / d + (g < b ? 6 : 0)
  else if (mx === g) h = (b - r) / d + 2
  else h = (r - g) / d + 4
  return { h: h * 60, s, l }
}

export function hslToRgb(h, s, l) {
  h = ((h % 360) + 360) % 360 / 360
  if (s === 0) { const v = Math.round(l * 255); return { r: v, g: v, b: v } }
  const q = l < 0.5 ? l * (1 + s) : l + s - l * s, p = 2 * l - q
  const f = (t) => {
    if (t < 0) t += 1
    if (t > 1) t -= 1
    if (t < 1 / 6) return p + (q - p) * 6 * t
    if (t < 1 / 2) return q
    if (t < 2 / 3) return p + (q - p) * (2 / 3 - t) * 6
    return p
  }
  return { r: Math.round(f(h + 1 / 3) * 255), g: Math.round(f(h) * 255), b: Math.round(f(h - 1 / 3) * 255) }
}

export function luminance({ r, g, b }) {
  const f = (c) => { c /= 255; return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4 }
  return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b)
}

export function contrast(a, b) {
  const la = luminance(a), lb = luminance(b)
  return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05)
}

/** The darkest of the light surfaces text can land on (the page tint, the tinted chip, a zebra row): text must clear 4.5:1 on it. */
export const WORST_LIGHT_SURFACE = { r: 0xac, g: 0xd0, b: 0xdc }

// ---- colour token parsing ---------------------------------------------------------------------------------------------------------

const HEX = /#[0-9a-fA-F]{8}\b|#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{4}\b|#[0-9a-fA-F]{3}\b/
const FUNC = /rgba?\((?:[^()]|\([^()]*\))*\)/
export const COLOUR_RE = new RegExp(`${FUNC.source}|${HEX.source}|(?<![\\w#-])(?:white|black)(?![\\w-])`, 'gi')

export function parseColour(tok) {
  const t = tok.trim().toLowerCase()
  if (t === 'white') return { r: 255, g: 255, b: 255, a: 1 }
  if (t === 'black') return { r: 0, g: 0, b: 0, a: 1 }
  if (t[0] === '#') {
    let h = t.slice(1)
    if (h.length === 3 || h.length === 4) h = [...h].map((c) => c + c).join('')
    const n = (i) => parseInt(h.slice(i, i + 2), 16)
    return { r: n(0), g: n(2), b: n(4), a: h.length === 8 ? n(6) / 255 : 1 }
  }
  const m = t.match(/^rgba?\((.*)\)$/)
  if (!m) return null
  // a Tailwind opacity placeholder (var(--tw-bg-opacity, 1)) is read as its default
  const inner = m[1].replace(/var\([^,)]*,\s*([^)]*)\)/g, '$1').replace(/var\([^)]*\)/g, '1')
  const parts = inner.split(/[\s,/]+/).filter(Boolean)
  if (parts.length < 3) return null
  const num = (p) => (p.endsWith('%') ? (parseFloat(p) / 100) : parseFloat(p))
  const r = parseFloat(parts[0]), g = parseFloat(parts[1]), b = parseFloat(parts[2])
  if ([r, g, b].some(Number.isNaN)) return null
  const a = parts.length > 3 ? clamp(num(parts[3]), 0, 1) : 1
  return { r, g, b, a: Number.isNaN(a) ? 1 : a }
}

export function formatColour({ r, g, b, a }) {
  const R = Math.round(clamp(r, 0, 255)), G = Math.round(clamp(g, 0, 255)), B = Math.round(clamp(b, 0, 255))
  const A = Math.round(clamp(a, 0, 1) * 1000) / 1000
  return A >= 1 ? `rgb(${R} ${G} ${B})` : `rgb(${R} ${G} ${B} / ${A})`
}

// ---- the mapping --------------------------------------------------------------------------------------------------------------------

const SLATE = { r: 15, g: 23, b: 42 } // the dark ink the light theme uses (--tx #0f172a)

/** A grey or the blue-grey slate family: not a status or accent hue. */
function isNeutral({ h, s, l }) {
  if (s < 0.15) return true
  return s < 0.5 && h >= 195 && h <= 262 && l < 0.5
}

const interp = (pts, x) => {
  if (x >= pts[0][0]) return pts[0][1]
  for (let i = 1; i < pts.length; i += 1) {
    const [x0, y0] = pts[i - 1], [x1, y1] = pts[i]
    if (x >= x1) return y1 + (y0 - y1) * ((x - x1) / (x0 - x1))
  }
  return pts[pts.length - 1][1]
}

// text lightness on the dark UI -> text lightness on the light UI (descending x)
const TEXT_NEUTRAL = [[1, 0.09], [0.9, 0.1], [0.83, 0.17], [0.65, 0.26], [0.46, 0.29], [0.45, 0.29]]

// a true grey or white has no hue of its own: give it the slate family's, so the light theme's neutrals match its --tx / --s* tokens
const withL = (c, hsl, l, s = hsl.s) => (hsl.s < 0.1
  ? { ...hslToRgb(222, 0.2, clamp(l, 0, 1)), a: c.a }
  : { ...hslToRgb(hsl.h, s, clamp(l, 0, 1)), a: c.a })

/** Darken a hued text colour until it clears 4.5:1 (with margin) on the darkest light surface. */
function readable(c, hsl, start) {
  let l = start
  for (let i = 0; i < 60; i += 1) {
    const rgb = hslToRgb(hsl.h, hsl.s, l)
    if (contrast(rgb, WORST_LIGHT_SURFACE) >= 4.9 || l <= 0.08) return { ...rgb, a: 1 }
    l -= 0.01
  }
  return { ...hslToRgb(hsl.h, hsl.s, 0.1), a: 1 }
}

const surfaceL = (l) => clamp(1 - Math.abs(l - 0.11) * 0.7, 0.55, 1)

/** Map a dark-UI colour to its light-UI counterpart for a role: 'bg' | 'text' | 'border' | 'paint'. Returns null when unchanged. */
export function mapColour(c, role) {
  if (c.a === 0) return null
  const hsl = rgbToHsl(c.r, c.g, c.b)
  const neutral = isNeutral(hsl)
  const out = (() => {
    if (role === 'bg') {
      if (neutral) {
        if (hsl.l > 0.6) {
          // a pale overlay on the dark UI (a faint white wash) becomes a dark overlay; a solid pale fill stays (knobs, tracks)
          return c.a < 1 ? { ...SLATE, a: c.a * 0.8 } : null
        }
        if (hsl.l < 0.03 && c.a >= 0.5) return null // a scrim or a modal backdrop keeps its darkness
        if (hsl.l < 0.03) return { ...SLATE, a: c.a * 0.2 } // a darkening band or an input well
        return withL(c, hsl, surfaceL(hsl.l), Math.min(hsl.s, 0.25))
      }
      if (hsl.l < 0.35) {
        // a dark hued fill (a deep red at low alpha, a deep cyan): a pale tint of the hue
        if (c.a < 1) return { ...hslToRgb(hsl.h, Math.min(hsl.s, 0.9), 0.5), a: Math.min(c.a * 0.45, 0.25) }
        return withL(c, hsl, 0.98 - 0.35 * hsl.l, hsl.s * 0.8)
      }
      return null // a saturated mid-tone (a cyan or green button, a chart bar) reads on both
    }
    if (role === 'text') {
      if (neutral || hsl.s < 0.15) {
        if (hsl.l < 0.45) return null // already dark ink (near-black text on a bright button, dim grey)
        const out = withL(c, hsl, interp(TEXT_NEUTRAL, hsl.l), Math.min(hsl.s, 0.25))
        return { ...out, a: 1 }   // solid ink: a dimmed (alpha) grey would fall under 7:1
      }
      if (hsl.l >= 0.4 || contrast(c, WORST_LIGHT_SURFACE) < 4.9) return readable(c, hsl, hsl.l >= 0.4 ? 0.4 : hsl.l)
      return null
    }
    if (role === 'border') {
      if (neutral) {
        if (hsl.l > 0.6) return c.a < 1 ? { ...SLATE, a: c.a } : withL(c, hsl, 0.55, Math.min(hsl.s, 0.25))
        if (hsl.l < 0.03) return { ...SLATE, a: c.a * 0.5 }
        return withL(c, hsl, surfaceL(hsl.l) - 0.07, Math.min(hsl.s, 0.25))
      }
      if (hsl.l < 0.35) return withL(c, hsl, 0.98 - 0.35 * hsl.l - 0.14, hsl.s * 0.8)
      if (hsl.l > 0.6) return withL(c, hsl, hsl.l - 0.14)
      return null
    }
    // paint: SVG fill / stroke (chart ink, gridlines, axis)
    if (neutral) {
      if (hsl.l >= 0.6) return { ...withL(c, hsl, interp(TEXT_NEUTRAL, hsl.l), Math.min(hsl.s, 0.25)), a: Math.max(c.a, 0.8) }
      if (hsl.l < 0.03) return { ...SLATE, a: c.a * 0.5 }
      return withL(c, hsl, surfaceL(hsl.l) - 0.07, Math.min(hsl.s, 0.25))
    }
    if (hsl.l > 0.6) return withL(c, hsl, hsl.l - 0.14)
    return null
  })()
  if (!out) return null
  const same = Math.round(out.r) === c.r && Math.round(out.g) === c.g && Math.round(out.b) === c.b && Math.abs(out.a - c.a) < 0.001
  return same ? null : out
}

// ---- declarations -> role -----------------------------------------------------------------------------------------------------------

export function roleOf(prop) {
  if (/^(background|background-color|background-image)$/.test(prop)) return 'bg'
  if (/^--tw-(gradient-(from|to|via|stops)|ring-offset-color)$/.test(prop)) return 'bg'
  if (/^(color|caret-color|text-decoration-color|-webkit-text-fill-color)$/.test(prop)) return 'text'
  if (/^(border|border-(top|right|bottom|left)(-color)?|border-color|outline|outline-color|column-rule-color)$/.test(prop)) return 'border'
  if (/^--tw-(ring-color|shadow-color)$/.test(prop)) return 'border'
  if (/^(fill|stroke)$/.test(prop)) return 'paint'
  return null
}

/** Rewrite the colour tokens in one declaration value; null when nothing changes. */
export function mapValue(prop, value) {
  const role = roleOf(prop)
  if (!role || /var\(--(?!tw-)/.test(value)) return null
  let changed = false
  const next = value.replace(COLOUR_RE, (tok) => {
    const c = parseColour(tok)
    if (!c) return tok
    const m = mapColour(c, role)
    if (!m) return tok
    changed = true
    return formatColour(m)
  })
  return changed ? next : null
}

// ---- stylesheet -> override rules --------------------------------------------------------------------------------------------------

const SKIP_SELECTOR = /^(html|body|:root|\*|::|\.dark\b|\[data-theme|\.mx\b)/

/** A solid saturated fill (a blue button) is kept in the light theme, so the white text on it must stay white although text-white turns dark. */
function keepWhiteOnSolid(rule, wrap, blocks) {
  const m = new RegExp('^\\.(' + 'bg' + '-[a-z]+-\\d{3})$').exec(rule.selector.trim())
  if (!m) return
  const bg = rule.nodes.find((n) => n.type === 'decl' && n.prop === 'background-color')
  const c = bg && parseColour(bg.value.match(COLOUR_RE)?.[0] || '')
  if (!c || c.a < 1) return
  const hsl = rgbToHsl(c.r, c.g, c.b)
  if (isNeutral(hsl) || hsl.l < 0.35 || mapColour(c, 'bg')) return
  const text = `${SCOPE} .${m[1]}.text-white,${DIALOG_SCOPE} .${m[1]}.text-white{color:#fff}`
  blocks.push(wrap ? `${wrap}{${text}}` : text)
}

/** Light overrides for the rules of a parsed PostCSS root. Returns CSS text and the list of rewritten/skipped selectors. */
export function remapRoot(root) {
  const blocks = []
  const touched = []
  const visit = (rule, wrap) => {
    keepWhiteOnSolid(rule, wrap, blocks)
    const decls = []
    rule.each((n) => {
      if (n.type !== 'decl') return
      const v = mapValue(n.prop, n.value)
      if (v !== null) decls.push(`${n.prop}:${v}`)
    })
    if (!decls.length) return
    const sels = rule.selectors.filter((s) => !SKIP_SELECTOR.test(s.trim()))
    if (!sels.length) return
    const text = `${sels.flatMap((s) => [`${SCOPE} ${s.trim()}`, `${DIALOG_SCOPE} ${s.trim()}`]).join(',')}{${decls.join(';')}}`
    touched.push(...sels)
    blocks.push(wrap ? `${wrap}{${text}}` : text)
    // a fill utility on SVG text is ink: it takes the text mapping instead of the gridline one
    const fillDecl = rule.nodes.find((n) => n.type === 'decl' && n.prop === 'fill')
    const fc = fillDecl && parseColour((fillDecl.value.match(COLOUR_RE) || [''])[0])
    if (fc && /^\.fill-/.test(sels[0].trim())) {
      const ink = formatColour(mapColour(fc, 'text') || fc)
      const t2 = sels.flatMap((s) => ['text', 'tspan'].flatMap((el) => [`${SCOPE} ${el}${s.trim()}`, `${DIALOG_SCOPE} ${el}${s.trim()}`])).join(',')
      blocks.push(wrap ? `${wrap}{${t2}{fill:${ink}}}` : `${t2}{fill:${ink}}`)
    }
  }
  root.each((n) => {
    if (n.type === 'rule') visit(n, null)
    else if (n.type === 'atrule' && /^(media|supports)$/.test(n.name)) n.each((r) => { if (r.type === 'rule') visit(r, `@${n.name} ${n.params}`) })
  })
  return { css: blocks.join('\n'), selectors: touched }
}

// ---- hard-coded colours (inline styles and SVG attributes) -----------------------------------------------------------------------------

/** The string a browser gives back for a colour in a style attribute: rgb(r, g, b) or rgba(r, g, b, a). */
export function styleForm({ r, g, b, a }) {
  const A = Math.round(a * 100) / 100
  return A >= 1 ? `rgb(${Math.round(r)}, ${Math.round(g)}, ${Math.round(b)})` : `rgba(${Math.round(r)}, ${Math.round(g)}, ${Math.round(b)}, ${A})`
}

const imp = (c) => `${formatColour(c)} !important`

/**
 * Light overrides for colours written in the sources as literals: a React inline style (`style={{ color: '#9ca3af' }}`, which no class can beat)
 * and an SVG attribute (`fill="#6b7280"`). Matched on the value the browser serialises into the style attribute, so a dark popover
 * (a chart tooltip is `rgba(0,0,0,0.9)`) becomes a white one and its inherited dark text reads.
 */
export function inlineRules(literals) {
  const out = []
  for (const raw of [...new Set(literals)].sort()) {
    const c = parseColour(raw)
    if (!c) continue
    const S = styleForm(c)
    const t = mapColour(c, 'text')
    let b = mapColour(c, 'bg')
    if (!b && c.a >= 0.5 && rgbToHsl(c.r, c.g, c.b).l < 0.03) b = { r: 255, g: 255, b: 255, a: 0.97 } // an inline dark popover has no dark text on it
    const bd = mapColour(c, 'border')
    const p = mapColour(c, 'paint')
    if (t) out.push(`${SCOPE} [style^="color: ${S}"],${SCOPE} [style*=" color: ${S}"]{color:${imp(t)}}`)
    if (b) out.push(`${SCOPE} [style*="background: ${S}"],${SCOPE} [style*="background-color: ${S}"]{background-color:${imp(b)}}`)
    if (bd) out.push(`${SCOPE} [style*="solid ${S}"],${SCOPE} [style*="border-color: ${S}"]{border-color:${imp(bd)}}`)
    if (p) {
      const q = raw.replace(/"/g, '')
      out.push(`${SCOPE} [fill="${q}" i]{fill:${formatColour(p)}}`, `${SCOPE} [stroke="${q}" i]{stroke:${formatColour(p)}}`)
      // SVG text is ink, not a graphic: it takes the text mapping (a grey label must get darker, a gridline lighter)
      out.push(`${SCOPE} text[fill="${q}" i],${SCOPE} tspan[fill="${q}" i]{fill:${formatColour(t || c)}}`)
      out.push(`${SCOPE} [style*="fill: ${S}"]{fill:${imp(p)}}`, `${SCOPE} [style*="stroke: ${S}"]{stroke:${imp(p)}}`)
    }
  }
  return out.join('\n')
}

/** Colour literals written in a source file: quoted hex values and rgb()/rgba() calls. */
export function colourLiterals(src) {
  const found = []
  for (const m of src.matchAll(/(['"`])(#[0-9a-fA-F]{3}|#[0-9a-fA-F]{6})\1/g)) found.push(m[2])
  for (const m of src.matchAll(/rgba?\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}\s*(?:,\s*[\d.]+\s*)?\)/g)) found.push(m[0].replace(/\s+/g, ''))
  return found
}
