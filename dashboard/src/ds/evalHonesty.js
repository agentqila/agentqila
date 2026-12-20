// What the evaluation scores are and are not. Groundedness and relevancy are word-overlap heuristics; hallucination
// needs provenance (the context the reply was built from) and is left out when there is none.
export const HEURISTIC_NOTE = 'Groundedness and relevancy are word-overlap heuristics: they compare the words of the reply with the words of the prompt and context. They are not a check that the answer is correct.'
export const HALLUCINATION_NOTE = 'Hallucination shows "not measured" when no provenance is available (the proxy has no compiled context to check entities against). It is then left out of the overall score, which is the average of groundedness and relevancy only.'
export const NOT_MEASURED = 'not measured'

// A 0..1 hallucination score as shown to people: a percentage, or "not measured" when there is none (null is never 0).
export function hallucinationText(v) {
  return typeof v === 'number' && Number.isFinite(v) ? `${Math.round(v * 100)} / 100` : NOT_MEASURED
}
