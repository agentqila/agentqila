// A result belongs to one exact input revision. Invalidating also cancels a pending debounce.
export function revisionGate() {
  let revision = 0
  return {
    next: () => ++revision,
    current: id => id === revision,
    invalidate: () => { revision++ },
  }
}
