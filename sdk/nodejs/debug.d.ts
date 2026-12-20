export interface DebugConfig { enabled?: boolean; timeout_s?: number; on_timeout?: 'reject' | 'release'; max_paused?: number }
export interface Authz { allowed: boolean; reason: string }
export interface AuthDecision { allowed: boolean; reason: string; needs: string | null; chainFailed: number | null }
export type Admission =
  | { decision: 'pass' }
  | { decision: 'hold'; id: string; reason: { breakpoint_id: string; kind: string; detail: string } }
  | { decision: 'reject'; code: string; message: string }
export class Debugger {
  constructor(native?: object, clock?: () => number)
  configure(cfg: DebugConfig, actor?: string, reason?: string): { ok: boolean }
  planBreakpoints(breakpoints: object[], clearStop?: string[]): { ok: boolean; targets?: object[]; errors?: string[] }
  setBreakpoints(breakpoints: object[], actor: string, reason: string, clearStop?: string[]): { ok: boolean; count?: number }
  breakpoints(): object[]
  admit(facts: object, ctx?: object): Admission
  poll(id: string): { ok: boolean; state: 'waiting' | 'released' | 'gone'; action?: 'forward' | 'reject'; code?: string; message?: string; remaining_s?: number }
  targetOf(id: string): { ok: boolean; target?: object }
  list(includeContent?: boolean, onlyIds?: string[]): object[]
  resolve(id: string, action: 'continue' | 'step' | 'edit_continue' | 'reject' | 'stop', actor: string, authz: Authz): { ok: boolean; error?: string; reason?: string }
  session(key: string): { ok: boolean; session?: object }
  takeCheckpoint(id: string): { ok: boolean; error?: string; draft?: object; session?: string; run_id?: string }
  recordCheckpoint(heldId: string, session: string, runId: string, actor: string, packageId: string, code?: string): void
  drainEvents(): Array<{ kind: string; actor: string; reason: string; session: string; held_id: string; detail: object }>
}
export function authorize(snapshot: object, req: object, native?: object): AuthDecision
