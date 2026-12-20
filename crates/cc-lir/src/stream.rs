use serde::{Deserialize, Serialize};

/// How a chunk should be formatted in the output.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum ChunkFormat {
    /// Wrapped in code fences with language tag.
    CodeFence(String),
    /// Rendered as markdown.
    Markdown,
    /// Plain text, no formatting.
    PlainText,
    /// A generated summary (marked so downstream can distinguish).
    Summary,
}

/// A chunk in the Token Stream (Low-Level IR).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct StreamChunk {
    /// The textual content of this chunk.
    pub content: String,
    /// Token count for this chunk.
    pub tokens: u32,
    /// Priority score in [0.0, 1.0].
    pub priority: f32,
    /// How this chunk should be formatted.
    pub format: ChunkFormat,
    /// The role this chunk plays (e.g. "user", "system").
    pub role: String,
    /// Budget section this chunk belongs to.
    pub section: Option<String>,
}

/// The Low-Level IR: an ordered sequence of formatted content chunks.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TokenStream {
    /// The ordered chunks in this stream.
    pub chunks: Vec<StreamChunk>,
}

impl TokenStream {
    /// Create an empty token stream.
    pub fn new() -> Self {
        Self { chunks: Vec::new() }
    }

    /// Total tokens across all chunks.
    pub fn total_tokens(&self) -> u32 {
        self.chunks.iter().map(|c| c.tokens).sum()
    }

    /// Render the stream to a single string.
    pub fn to_text(&self) -> String {
        let mut out = String::new();
        for chunk in &self.chunks {
            match &chunk.format {
                ChunkFormat::CodeFence(lang) => {
                    let mut longest = 0usize;
                    let mut run = 0usize;
                    for ch in chunk.content.chars() {
                        run = if ch == '`' { run + 1 } else { 0 };
                        longest = longest.max(run);
                    }
                    let fence = "`".repeat((longest + 1).max(3));
                    let language: String = lang
                        .chars()
                        .filter(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '_' | '-' | '+'))
                        .collect();
                    out.push_str(&format!(
                        "{fence}{language}\n{}\n{fence}\n\n",
                        chunk.content
                    ));
                }
                ChunkFormat::Markdown | ChunkFormat::Summary => {
                    out.push_str(&chunk.content);
                    out.push_str("\n\n");
                }
                ChunkFormat::PlainText => {
                    out.push_str(&chunk.content);
                    out.push('\n');
                }
            }
        }
        out
    }

    /// Create a TokenStream from plain text (single chunk).
    pub fn from_text(text: &str) -> Self {
        if text.is_empty() {
            return Self::new();
        }
        // Inline token estimate (word_count * 1.33) to avoid circular dep on cc-hir
        let tokens = (text.split_whitespace().count() as f32 * 1.33).ceil() as u32;
        Self {
            chunks: vec![StreamChunk {
                content: text.to_string(),
                tokens,
                priority: 0.5,
                format: ChunkFormat::PlainText,
                role: String::new(),
                section: None,
            }],
        }
    }
}

impl std::fmt::Display for TokenStream {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}", self.to_text())
    }
}

impl Default for TokenStream {
    fn default() -> Self {
        Self::new()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn empty_stream() {
        let s = TokenStream::new();
        assert_eq!(s.total_tokens(), 0);
        assert_eq!(s.to_text(), "");
    }

    #[test]
    fn total_tokens_sums() {
        let s = TokenStream {
            chunks: vec![
                StreamChunk {
                    content: "a".to_string(),
                    tokens: 10,
                    priority: 0.5,
                    format: ChunkFormat::PlainText,
                    role: "user".to_string(),
                    section: None,
                },
                StreamChunk {
                    content: "b".to_string(),
                    tokens: 20,
                    priority: 0.5,
                    format: ChunkFormat::PlainText,
                    role: "user".to_string(),
                    section: None,
                },
            ],
        };
        assert_eq!(s.total_tokens(), 30);
    }

    #[test]
    fn code_fence_formatting() {
        let s = TokenStream {
            chunks: vec![StreamChunk {
                content: "fn main() {}".to_string(),
                tokens: 5,
                priority: 0.5,
                format: ChunkFormat::CodeFence("rust".to_string()),
                role: "system".to_string(),
                section: None,
            }],
        };
        let text = s.to_text();
        assert!(text.contains("```rust"));
        assert!(text.contains("fn main() {}"));
        assert!(text.contains("```"));
    }

    #[test]
    fn token_stream_is_send_sync() {
        fn assert_send_sync<T: Send + Sync>() {}
        assert_send_sync::<TokenStream>();
    }
}
