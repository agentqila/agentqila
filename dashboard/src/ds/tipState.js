// The open / dismissed rules of an InfoTip (WCAG 1.4.13: dismissible, hoverable, persistent), as a pure reducer.
// open = pinned by a click or Enter; hover / focus = the pointer or keyboard focus is on it; dismissed = Escape or a second click hid it,
// and it stays hidden until the pointer AND focus have both left.
export const TIP_START = { open: false, hover: false, focus: false, dismissed: false }

export const tipVisible = (s) => s.open || (!s.dismissed && (s.hover || s.focus))

const settle = (s) => (!s.hover && !s.focus ? { ...s, dismissed: false } : s)

export function tipReduce(s, ev) {
  switch (ev) {
    case 'enter': return { ...s, hover: true }
    case 'leave': return settle({ ...s, hover: false })
    case 'focus': return { ...s, focus: true }
    case 'blur': return settle({ ...s, focus: false })
    case 'click': return s.open ? { ...s, open: false, dismissed: true } : { ...s, open: true, dismissed: false }
    case 'escape': return tipVisible(s) ? { ...s, open: false, dismissed: true } : s
    case 'outside': return s.open ? { ...s, open: false } : s
    default: return s
  }
}
