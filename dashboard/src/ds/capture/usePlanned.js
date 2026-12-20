import { useSyncExternalStore } from 'react'
import { showPlanned, subscribePlanned } from './planned.js'

/** The "Show planned features" switch as a React value (false for a normal user). */
export const usePlannedShown = () => useSyncExternalStore(subscribePlanned, showPlanned, () => false)
