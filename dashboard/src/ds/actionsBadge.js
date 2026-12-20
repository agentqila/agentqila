// The sidebar badge of the Actions item: the open-action count the server reports for the viewer (never computed here).
// Zero, unknown or not a whole number: no badge. Counts above 99 read "99+".
export const actionsBadgeText = (n) => (Number.isInteger(n) && n > 0 ? (n > 99 ? '99+' : String(n)) : null)

/** The Actions item (key control-tower): local /control-tower, a shared workspace's /monitor. Not the organization's /org/monitor. */
export const isActionsNav = (to) => /(^|\/)control-tower$/.test(String(to || '')) || /^(\/w\/[^/]+)?\/monitor$/.test(String(to || ''))
