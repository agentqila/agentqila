// The compression levels in words. The server speaks O0 to O3; a person reads "None", "Light", "Standard", "Aggressive" with the level as
// secondary text: "Standard (O2)". One place, so the Playground, Datasets, Evaluation and the client profile say the same thing.
export const LEVEL_NAMES = { O0: 'None', O1: 'Light', O2: 'Standard', O3: 'Aggressive' }
export const LEVEL_HINTS = {
  O0: 'Sent unchanged, no compression; tool output kept whole',
  O1: 'Removes repeats and extra whitespace; large tool output cut to 6,000 tokens, errors kept',
  O2: 'Light, plus folds of large code, tables and records, and personal data removal',
  O3: 'Standard with half the tool output budget',
}

/** "Standard (O2)" for a known level; an unknown value is shown as the server sent it. */
export const levelLabel = (level) => (Object.prototype.hasOwnProperty.call(LEVEL_NAMES, level) ? `${LEVEL_NAMES[level]} (${level})` : String(level == null ? '' : level))

/** Replace bare O0..O3 in a sentence by their plain names: "a level scores higher than O0" -> "... than None (O0)". */
export const withLevelNames = (text) => String(text).replace(/\bO[0-3]\b/g, (m) => levelLabel(m))
