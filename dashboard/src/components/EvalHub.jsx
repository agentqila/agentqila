import EvalCalibration from './EvalCalibration'
import EvalCompare from './EvalCompare'
import EvalDatasets from './EvalDatasets'
import EvalProduction from './EvalProduction'

// All four outcome-evaluation sections in one body, for hosts that want them as one new tab (for example an `eval` tab of
// the Quality hub). The sections are independent: a host can also mount each one inside an existing tab.
// See docs/eval.md "Dashboard mount points" for the exact places. No new top-level route or nav entry.
export default function EvalHub() {
  return (
    <div className="space-y-4" data-testid="eval-hub">
      <EvalDatasets />
      <EvalCompare />
      <EvalProduction />
      <EvalCalibration />
    </div>
  )
}

export { EvalCalibration, EvalCompare, EvalDatasets, EvalProduction }
