// The four tabs the judges_rules flag adds to the Quality hub (Classic) and to Evaluate > Quality (Modern). Ids are the URL tails
// (/quality/judges ...). Every tab uses the evaluation capability, like the rest of the Quality hub.
export const JUDGE_TABS = [
  { id: 'judges', label: 'Judges' },
  { id: 'rules', label: 'Rules' },
  { id: 'collections', label: 'Collections' },
  { id: 'judge-log', label: 'Judge log' },
].map((t) => ({ ...t, capability: ['ui:evaluation'], orgWide: false, group: 'Judging' }))
