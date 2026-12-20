//! Formatter: detect and apply chunk formatting.

use cc_lir::ChunkFormat;

/// Detect the appropriate format for a chunk based on its content.
pub fn detect_format(content: &str, is_code: bool) -> ChunkFormat {
    if is_code {
        // Try to detect language from content
        if content.contains("fn ") || content.contains("pub ") {
            ChunkFormat::CodeFence("rust".to_string())
        } else if content.contains("def ") {
            ChunkFormat::CodeFence("python".to_string())
        } else {
            ChunkFormat::CodeFence("".to_string())
        }
    } else if content.starts_with('#') || content.contains("**") {
        ChunkFormat::Markdown
    } else {
        ChunkFormat::PlainText
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn detects_rust_code() {
        let fmt = detect_format("pub fn main() {}", true);
        assert_eq!(fmt, ChunkFormat::CodeFence("rust".to_string()));
    }

    #[test]
    fn detects_python_code() {
        let fmt = detect_format("def hello():", true);
        assert_eq!(fmt, ChunkFormat::CodeFence("python".to_string()));
    }

    #[test]
    fn detects_markdown() {
        let fmt = detect_format("# Title\nSome text", false);
        assert_eq!(fmt, ChunkFormat::Markdown);
    }

    #[test]
    fn detects_plain_text() {
        let fmt = detect_format("just some text", false);
        assert_eq!(fmt, ChunkFormat::PlainText);
    }

    #[test]
    fn detects_markdown_bold() {
        let fmt = detect_format("This is **bold** text", false);
        assert_eq!(fmt, ChunkFormat::Markdown);
    }

    #[test]
    fn unknown_code_uses_empty_fence() {
        let fmt = detect_format("SELECT * FROM table", true);
        assert_eq!(fmt, ChunkFormat::CodeFence("".to_string()));
    }
}
