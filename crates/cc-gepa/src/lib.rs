#![deny(missing_docs)]
//! GEPA (Genetic-Pareto) reflective prompt optimization.
//!
//! GEPA evolves a prompt by reading *why* it failed, not just how often.
//! Each iteration:
//!
//! 1. Picks a parent from the Pareto front: candidates that are best on at
//!    least one eval example.
//! 2. Runs the parent on a random minibatch and collects textual feedback.
//! 3. Asks a [`Reflector`] to rewrite the parent's prompt using that feedback.
//! 4. Keeps the child only if it beats the parent on the minibatch, then
//!    scores it on the full eval set and adds it to the pool.
//!
//! The crate has no network or model code. Plug in an LLM through
//! [`Reflector`] and your eval data through [`Evaluator`].

/// Scores a prompt on eval examples and explains the score.
pub trait Evaluator {
    /// Number of eval examples.
    fn num_examples(&self) -> usize;

    /// Score `prompt` on example `idx` (higher is better) with feedback text.
    fn evaluate(&self, prompt: &str, idx: usize) -> Evaluation;
}

/// Result of evaluating a prompt on one example.
#[derive(Debug, Clone, PartialEq)]
pub struct Evaluation {
    /// Score in `[0.0, 1.0]`, higher is better.
    pub score: f64,
    /// Why the prompt scored this way; fed to the reflector.
    pub feedback: String,
}

/// Rewrites a prompt given feedback from failed examples.
pub trait Reflector {
    /// Propose an improved prompt, or `None` if there is nothing to change.
    fn propose(&self, current: &str, feedback: &[ExampleFeedback]) -> Option<String>;
}

/// One example's score and feedback, passed to the reflector.
#[derive(Debug, Clone, PartialEq)]
pub struct ExampleFeedback {
    /// Index of the eval example.
    pub idx: usize,
    /// Score the prompt got on this example.
    pub score: f64,
    /// Evaluator's explanation for that score.
    pub feedback: String,
}

/// A prompt and its score on every eval example.
#[derive(Debug, Clone, PartialEq)]
pub struct Candidate {
    /// The prompt text.
    pub prompt: String,
    /// Score per eval example, indexed like the evaluator.
    pub scores: Vec<f64>,
}

impl Candidate {
    /// Mean score across all examples.
    pub fn mean(&self) -> f64 {
        if self.scores.is_empty() {
            return 0.0;
        }
        self.scores.iter().sum::<f64>() / self.scores.len() as f64
    }
}

/// GEPA run settings.
#[derive(Debug, Clone, PartialEq)]
pub struct GepaConfig {
    /// Number of reflection iterations.
    pub max_iterations: usize,
    /// Eval examples per reflection minibatch.
    pub minibatch_size: usize,
    /// RNG seed; the same seed gives the same run.
    pub seed: u64,
}

impl Default for GepaConfig {
    fn default() -> Self {
        Self { max_iterations: 20, minibatch_size: 3, seed: 42 }
    }
}

/// Outcome of a GEPA run.
#[derive(Debug, Clone, PartialEq)]
pub struct GepaResult {
    /// Candidate with the highest mean score.
    pub best: Candidate,
    /// Every candidate kept in the pool, seed first.
    pub pool: Vec<Candidate>,
    /// Best mean score after each iteration.
    pub history: Vec<f64>,
}

/// Small deterministic RNG (SplitMix64), so runs need no dependencies.
struct Rng(u64);

impl Rng {
    fn next_u64(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^ (z >> 31)
    }

    fn below(&mut self, n: usize) -> usize {
        (self.next_u64() % n as u64) as usize
    }
}

/// Run GEPA from `seed_prompt`.
///
/// Returns `None` when the evaluator has no examples.
pub fn optimize(
    seed_prompt: &str,
    evaluator: &dyn Evaluator,
    reflector: &dyn Reflector,
    config: &GepaConfig,
) -> Option<GepaResult> {
    let n = evaluator.num_examples();
    if n == 0 {
        return None;
    }

    let mut rng = Rng(config.seed);
    let mut pool = vec![full_eval(seed_prompt, evaluator)];
    let mut history = Vec::with_capacity(config.max_iterations);
    let batch = config.minibatch_size.clamp(1, n);

    for _ in 0..config.max_iterations {
        let parent_idx = pick_from_pareto_front(&pool, n, &mut rng);
        let parent = pool[parent_idx].clone();
        let minibatch = sample_indices(n, batch, &mut rng);

        let feedback: Vec<ExampleFeedback> = minibatch
            .iter()
            .map(|&idx| {
                let ev = evaluator.evaluate(&parent.prompt, idx);
                ExampleFeedback { idx, score: ev.score, feedback: ev.feedback }
            })
            .collect();

        let Some(child_prompt) = reflector.propose(&parent.prompt, &feedback) else {
            history.push(best_mean(&pool));
            continue;
        };
        if child_prompt == parent.prompt || pool.iter().any(|c| c.prompt == child_prompt) {
            history.push(best_mean(&pool));
            continue;
        }

        // Cheap gate: the child must beat the parent on this minibatch.
        let parent_sum: f64 = feedback.iter().map(|f| f.score).sum();
        let child_sum: f64 = minibatch
            .iter()
            .map(|&idx| evaluator.evaluate(&child_prompt, idx).score)
            .sum();
        if child_sum > parent_sum {
            pool.push(full_eval(&child_prompt, evaluator));
        }
        history.push(best_mean(&pool));
    }

    let best = pool
        .iter()
        .max_by(|a, b| a.mean().partial_cmp(&b.mean()).unwrap_or(std::cmp::Ordering::Equal))?
        .clone();
    Some(GepaResult { best, pool, history })
}

fn full_eval(prompt: &str, evaluator: &dyn Evaluator) -> Candidate {
    let scores = (0..evaluator.num_examples())
        .map(|idx| evaluator.evaluate(prompt, idx).score)
        .collect();
    Candidate { prompt: prompt.to_string(), scores }
}

fn best_mean(pool: &[Candidate]) -> f64 {
    pool.iter().map(Candidate::mean).fold(f64::NEG_INFINITY, f64::max)
}

/// Pick a pool index. Each example credits the candidates that tie for its
/// best score, and a candidate is sampled in proportion to its credits.
fn pick_from_pareto_front(pool: &[Candidate], n: usize, rng: &mut Rng) -> usize {
    let mut wins = vec![0usize; pool.len()];
    for idx in 0..n {
        let best = pool.iter().map(|c| c.scores[idx]).fold(f64::NEG_INFINITY, f64::max);
        for (i, c) in pool.iter().enumerate() {
            if c.scores[idx] == best {
                wins[i] += 1;
            }
        }
    }
    let total: usize = wins.iter().sum();
    let mut ticket = rng.below(total.max(1));
    for (i, w) in wins.iter().enumerate() {
        if ticket < *w {
            return i;
        }
        ticket -= w;
    }
    0
}

/// Sample `k` distinct indices from `0..n` (partial Fisher–Yates).
fn sample_indices(n: usize, k: usize, rng: &mut Rng) -> Vec<usize> {
    let mut idx: Vec<usize> = (0..n).collect();
    for i in 0..k {
        let j = i + rng.below(n - i);
        idx.swap(i, j);
    }
    idx.truncate(k);
    idx
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Scores 1.0 when the prompt contains every keyword for that example.
    struct KeywordEval {
        cases: Vec<&'static str>,
    }

    impl Evaluator for KeywordEval {
        fn num_examples(&self) -> usize {
            self.cases.len()
        }
        fn evaluate(&self, prompt: &str, idx: usize) -> Evaluation {
            let kw = self.cases[idx];
            if prompt.contains(kw) {
                Evaluation { score: 1.0, feedback: String::new() }
            } else {
                Evaluation { score: 0.0, feedback: format!("missing '{kw}'") }
            }
        }
    }

    /// Appends the first missing keyword mentioned in feedback.
    struct AppendReflector {
        cases: Vec<&'static str>,
    }

    impl Reflector for AppendReflector {
        fn propose(&self, current: &str, feedback: &[ExampleFeedback]) -> Option<String> {
            let missing = feedback.iter().find(|f| f.score == 0.0)?;
            let kw = self.cases[missing.idx];
            Some(format!("{current} {kw}"))
        }
    }

    #[test]
    fn reaches_full_score_on_keyword_task() {
        let cases = vec!["cite", "json", "brief"];
        let eval = KeywordEval { cases: cases.clone() };
        let reflector = AppendReflector { cases };
        let config = GepaConfig { max_iterations: 30, minibatch_size: 3, seed: 7 };

        let result = optimize("Answer the question.", &eval, &reflector, &config).unwrap();

        assert_eq!(result.best.mean(), 1.0);
        assert!(result.best.prompt.contains("cite"));
        assert!(result.best.prompt.contains("json"));
        assert!(result.best.prompt.contains("brief"));
    }

    #[test]
    fn history_never_decreases() {
        let cases = vec!["a", "b"];
        let eval = KeywordEval { cases: cases.clone() };
        let reflector = AppendReflector { cases };
        let config = GepaConfig::default();

        let result = optimize("x", &eval, &reflector, &config).unwrap();

        assert_eq!(result.history.len(), config.max_iterations);
        assert!(result.history.windows(2).all(|w| w[1] >= w[0]));
    }

    #[test]
    fn same_seed_gives_same_result() {
        let cases = vec!["a", "b", "c"];
        let eval = KeywordEval { cases: cases.clone() };
        let reflector = AppendReflector { cases };
        let config = GepaConfig { max_iterations: 10, minibatch_size: 2, seed: 99 };

        let r1 = optimize("p", &eval, &reflector, &config).unwrap();
        let r2 = optimize("p", &eval, &reflector, &config).unwrap();

        assert_eq!(r1, r2);
    }

    #[test]
    fn no_examples_returns_none() {
        let eval = KeywordEval { cases: vec![] };
        let reflector = AppendReflector { cases: vec![] };
        assert!(optimize("p", &eval, &reflector, &GepaConfig::default()).is_none());
    }

    #[test]
    fn reflector_that_declines_keeps_seed() {
        struct Never;
        impl Reflector for Never {
            fn propose(&self, _: &str, _: &[ExampleFeedback]) -> Option<String> {
                None
            }
        }
        let eval = KeywordEval { cases: vec!["zzz"] };
        let result = optimize("seed", &eval, &Never, &GepaConfig::default()).unwrap();
        assert_eq!(result.pool.len(), 1);
        assert_eq!(result.best.prompt, "seed");
    }
}
