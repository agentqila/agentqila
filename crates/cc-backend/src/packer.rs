//! Packer: fits chunks into a TokenStream respecting budget constraints.

use cc_budget::{BudgetExceeded, OverflowPolicy, SectionBudget};
use cc_lir::{StreamChunk, TokenStream};
use std::collections::HashMap;

/// Pack chunks into a TokenStream respecting total and per-section budgets.
/// Select by priority, then emit selected chunks in their original source order.
pub fn pack(
    chunks: Vec<StreamChunk>,
    total_budget: u32,
    section_budgets: &[SectionBudget],
) -> Result<TokenStream, BudgetExceeded> {
    let mut stream = TokenStream::new();
    let mut used_total: u32 = 0;
    let mut used_per_section: HashMap<String, u32> = HashMap::new();

    // Build section budget lookup
    let section_limits: HashMap<String, &SectionBudget> = section_budgets
        .iter()
        .map(|sb| (sb.name.clone(), sb))
        .collect();

    let mut ranked: Vec<_> = chunks.into_iter().enumerate().collect();
    ranked.sort_by(|a, b| b.1.priority.total_cmp(&a.1.priority));
    let mut selected = Vec::new();
    for (index, chunk) in ranked {
        // Skip empty chunks
        if chunk.content.trim().is_empty() || chunk.tokens == 0 {
            continue;
        }

        // Check total budget
        if chunk.tokens > total_budget.saturating_sub(used_total) {
            continue; // skip this chunk
        }

        // Check section budget
        if let Some(section_name) = &chunk.section {
            if let Some(sb) = section_limits.get(section_name) {
                let section_used = used_per_section.get(section_name).copied().unwrap_or(0);
                if chunk.tokens > sb.resolved_tokens.saturating_sub(section_used) {
                    match sb.overflow {
                        OverflowPolicy::Error => {
                            return Err(BudgetExceeded {
                                section: section_name.clone(),
                                budget: sb.resolved_tokens,
                                actual: section_used.saturating_add(chunk.tokens),
                            });
                        }
                        OverflowPolicy::Truncate => {
                            continue; // drop the chunk
                        }
                        OverflowPolicy::CompressThenTruncate => {
                            // At this level, compression already happened — truncate
                            continue;
                        }
                        OverflowPolicy::Steal => {
                            // Allow if total budget permits (section limit is soft)
                        }
                    }
                }
            }
        }

        // Add chunk
        if let Some(section_name) = &chunk.section {
            *used_per_section.entry(section_name.clone()).or_insert(0) += chunk.tokens;
        }
        used_total += chunk.tokens;
        selected.push((index, chunk));
    }

    selected.sort_by_key(|(index, _)| *index);
    stream.chunks = selected.into_iter().map(|(_, chunk)| chunk).collect();
    Ok(stream)
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_lir::{ChunkFormat, StreamChunk};

    fn chunk(content: &str, tokens: u32, priority: f32) -> StreamChunk {
        StreamChunk {
            content: content.to_string(),
            tokens,
            priority,
            format: ChunkFormat::PlainText,
            role: "user".to_string(),
            section: None,
        }
    }

    #[test]
    fn pack_within_budget() {
        let chunks = vec![chunk("a", 10, 0.9), chunk("b", 20, 0.5)];
        let result = pack(chunks, 50, &[]).unwrap();
        assert_eq!(result.chunks.len(), 2);
        assert_eq!(result.total_tokens(), 30);
    }

    #[test]
    fn pack_drops_lowest_priority_when_over_budget() {
        let chunks = vec![chunk("high", 60, 0.9), chunk("low", 60, 0.2)];
        let result = pack(chunks, 80, &[]).unwrap();
        assert_eq!(result.chunks.len(), 1);
        assert_eq!(result.chunks[0].content, "high");
    }

    #[test]
    fn pack_zero_budget() {
        let chunks = vec![chunk("a", 10, 0.5)];
        let result = pack(chunks, 0, &[]).unwrap();
        assert_eq!(result.chunks.len(), 0);
        assert_eq!(result.total_tokens(), 0);
    }

    #[test]
    fn pack_empty_input() {
        let result = pack(vec![], 1000, &[]).unwrap();
        assert_eq!(result.total_tokens(), 0);
    }

    #[test]
    fn pack_respects_section_budgets() {
        let chunks = vec![
            StreamChunk {
                content: "code1".to_string(),
                tokens: 50,
                priority: 0.9,
                format: ChunkFormat::PlainText,
                role: "user".to_string(),
                section: Some("code".to_string()),
            },
            StreamChunk {
                content: "code2".to_string(),
                tokens: 50,
                priority: 0.8,
                format: ChunkFormat::PlainText,
                role: "user".to_string(),
                section: Some("code".to_string()),
            },
        ];
        let section_budgets = vec![cc_budget::SectionBudget {
            name: "code".to_string(),
            allocation: cc_budget::Allocation::Fixed(60),
            overflow: cc_budget::OverflowPolicy::Truncate,
            resolved_tokens: 60,
        }];
        let result = pack(chunks, 1000, &section_budgets).unwrap();
        // Only first code chunk fits in the 60-token section budget
        let code_tokens: u32 = result
            .chunks
            .iter()
            .filter(|c| c.section.as_deref() == Some("code"))
            .map(|c| c.tokens)
            .sum();
        assert!(code_tokens <= 60);
    }

    #[test]
    fn pack_error_overflow_policy() {
        let chunks = vec![StreamChunk {
            content: "big".to_string(),
            tokens: 100,
            priority: 0.9,
            format: ChunkFormat::PlainText,
            role: "user".to_string(),
            section: Some("limited".to_string()),
        }];
        let section_budgets = vec![cc_budget::SectionBudget {
            name: "limited".to_string(),
            allocation: cc_budget::Allocation::Fixed(10),
            overflow: cc_budget::OverflowPolicy::Error,
            resolved_tokens: 10,
        }];
        let result = pack(chunks, 1000, &section_budgets);
        assert!(result.is_err());
    }

    #[test]
    fn pack_steal_policy_allows_overflow() {
        let chunks = vec![StreamChunk {
            content: "overflow".to_string(),
            tokens: 50,
            priority: 0.9,
            format: ChunkFormat::PlainText,
            role: "user".to_string(),
            section: Some("flex".to_string()),
        }];
        let section_budgets = vec![cc_budget::SectionBudget {
            name: "flex".to_string(),
            allocation: cc_budget::Allocation::Fixed(10),
            overflow: cc_budget::OverflowPolicy::Steal,
            resolved_tokens: 10,
        }];
        // Steal policy: section overflow is allowed if total budget permits
        let result = pack(chunks, 1000, &section_budgets).unwrap();
        assert_eq!(result.chunks.len(), 1);
    }
}
