// Reduced-motion helper for the animations that run from JavaScript (chart animation flags, smooth scrolling). CSS animations and
// transitions are switched off by the prefers-reduced-motion block in styles/globals.css.
export const REDUCED_QUERY = '(prefers-reduced-motion: reduce)'

export function prefersReducedMotion(win = typeof window !== 'undefined' ? window : undefined) {
  try {
    return !!(win && typeof win.matchMedia === 'function' && win.matchMedia(REDUCED_QUERY).matches)
  } catch { return false }
}

// For recharts: <Area isAnimationActive={chartAnimation()} />
export const chartAnimation = (win) => !prefersReducedMotion(win)

// For scrollIntoView / scrollTo: { behavior: scrollBehavior() }
export const scrollBehavior = (win) => (prefersReducedMotion(win) ? 'auto' : 'smooth')
