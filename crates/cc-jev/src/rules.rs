//! Classification rules using state-machine-like byte pattern analysis.

use cc_types::*;

/// Detect content type from byte patterns using state-machine-like rules.
pub fn detect_content_type(input: &[u8]) -> (ContentType, f32) {
    if input.is_empty() {
        return (ContentType::Mixed, 0.0);
    }

    let text = String::from_utf8_lossy(input);
    let mut scores: Vec<(ContentType, f32)> = Vec::new();

    // Code indicators
    let code_score = score_code(&text);
    scores.push((ContentType::SourceCode, code_score));

    // Documentation indicators
    let doc_score = score_documentation(&text);
    scores.push((ContentType::Documentation, doc_score));

    // Config indicators
    let config_score = score_config(&text);
    scores.push((ContentType::Config, config_score));

    // Conversation indicators
    let conv_score = score_conversation(&text);
    scores.push((ContentType::Conversation, conv_score));

    // Web content indicators
    let web_score = score_web_content(&text);
    scores.push((ContentType::WebContent, web_score));

    // Legal document indicators
    let legal_score = score_legal(&text);
    scores.push((ContentType::LegalDocument, legal_score));

    // Financial data indicators
    let financial_score = score_financial(&text);
    scores.push((ContentType::FinancialData, financial_score));

    // Medical record indicators
    let medical_score = score_medical(&text);
    scores.push((ContentType::MedicalRecord, medical_score));

    // Email indicators
    let email_score = score_email(&text);
    scores.push((ContentType::Email, email_score));

    // API response indicators
    let api_score = score_api_response(&text);
    scores.push((ContentType::ApiResponse, api_score));

    // Tabular data indicators
    let tabular_score = score_tabular(&text);
    scores.push((ContentType::TabularData, tabular_score));

    // Knowledge base indicators
    let kb_score = score_knowledge_base(&text);
    scores.push((ContentType::KnowledgeBase, kb_score));

    // Log indicators
    let log_score = score_logs(&text);
    scores.push((ContentType::Log, log_score));

    // Error trace indicators — route to Log (structured, repetitive)
    let error_score = score_error_trace(&text);
    // Boost log score if error trace is detected
    if error_score > log_score {
        // Replace the log score with the error trace score
        if let Some(entry) = scores.iter_mut().find(|(ct, _)| *ct == ContentType::Log) {
            entry.1 = error_score;
        }
    }

    scores.sort_by(|a, b| b.1.partial_cmp(&a.1).unwrap_or(std::cmp::Ordering::Equal));

    if scores[0].1 < 0.3 {
        (ContentType::Mixed, scores[0].1)
    } else {
        (scores[0].0, scores[0].1)
    }
}

fn score_code(text: &str) -> f32 {
    let mut score: f32 = 0.0;

    // Strong code signals (syntax that doesn't appear in prose)
    let strong = [
        ("def ", 0.35), ("fn ", 0.35), ("func ", 0.3), ("function ", 0.25),
        ("class ", 0.2), ("struct ", 0.25), ("impl ", 0.3),
        ("pub ", 0.2), ("async ", 0.15), ("await ", 0.15),
        ("->", 0.2), ("=>", 0.15), ("::", 0.2),
        ("()", 0.2), ("self.", 0.25),
        ("{\n", 0.15), (";\n", 0.15),
    ];
    for (pattern, weight) in strong {
        if text.contains(pattern) {
            score += weight;
        }
    }

    // Weak signals — common in both code AND prose.
    // Only count these if we already have some strong signals.
    if score > 0.15 {
        let weak = [
            ("import ", 0.1), ("return ", 0.1),
            ("let ", 0.1), ("const ", 0.05), ("var ", 0.05),
        ];
        for (pattern, weight) in weak {
            if text.contains(pattern) {
                score += weight;
            }
        }
    }

    // EXCLUDE these — they trigger on normal prose but aren't code-specific
    // "from ", "if ", "for ", "while ", "use " are English words
    // Only count them as code if they appear with code syntax (indented, with colons/braces)
    let ambiguous_as_code = [("from ", "import"), ("if ", "{"), ("for ", "in "),
                             ("while ", "{"), ("use ", "::")];
    for (word, code_context) in ambiguous_as_code {
        if text.contains(word) && text.contains(code_context) {
            score += 0.1;
        }
    }

    // Negative signal: lots of prose sentences (subject-verb-object with periods)
    let sentence_count = text.matches(". ").count() + text.matches(".\n").count();
    let line_count = text.lines().count().max(1);
    if sentence_count as f32 / line_count as f32 > 0.5 {
        score -= 0.3; // heavy prose penalty
    }

    // Negative signal: lines starting with capital letters (prose, not code)
    let capital_starts = text.lines()
        .filter(|l| l.trim().chars().next().is_some_and(|c| c.is_uppercase()))
        .count();
    if capital_starts as f32 / line_count as f32 > 0.5 {
        score -= 0.2;
    }

    // UPPER_CASE = value patterns boost code score slightly
    let const_assignments = text.matches(" = ").count();
    let upper_consts = text.lines()
        .filter(|l| l.trim().starts_with(|c: char| c.is_uppercase() && c.is_ascii_alphabetic())
                 && l.contains(" = "))
        .count();
    if upper_consts > 0 && const_assignments > 0 {
        score += 0.1; // but only slightly — "TOKEN_EXPIRY = 24" appears in prose too
    }

    score.clamp(0.0, 1.0)
}

fn score_documentation(text: &str) -> f32 {
    let mut score: f32 = 0.0;

    // Markdown indicators
    let md_indicators = [
        ("# ", 0.3), ("## ", 0.3), ("### ", 0.2),
        ("- ", 0.1), ("* ", 0.1), ("1. ", 0.1),
        ("```", 0.15),
        ("http://", 0.1), ("https://", 0.1),
    ];
    for (pattern, weight) in md_indicators {
        if text.contains(pattern) {
            score += weight;
        }
    }

    // Prose indicators (full sentences, natural language)
    let sentence_count = text.matches(". ").count() + text.matches(".\n").count();
    if sentence_count >= 2 {
        score += 0.2;
    }
    if sentence_count >= 5 {
        score += 0.15;
    }

    // Lines starting with capital letters = prose paragraphs
    let line_count = text.lines().count().max(1);
    let capital_starts = text.lines()
        .filter(|l| {
            let t = l.trim();
            t.len() > 10 && t.chars().next().is_some_and(|c| c.is_uppercase())
        })
        .count();
    if capital_starts as f32 / line_count as f32 > 0.4 {
        score += 0.2;
    }

    // Long prose lines boost doc score
    let avg_line_len = text.lines().map(|l| l.len()).sum::<usize>() as f32
        / line_count as f32;
    if avg_line_len > 60.0 {
        score += 0.15;
    }
    if avg_line_len > 40.0 && avg_line_len <= 60.0 {
        score += 0.1;
    }

    // Decision/constraint language = prose/documentation
    let prose_markers = ["decided", "must", "should", "because", "however",
                         "therefore", "for example", "historically"];
    let prose_hits = prose_markers.iter().filter(|m| text.to_lowercase().contains(*m)).count();
    if prose_hits >= 2 {
        score += 0.2;
    }

    score.clamp(0.0, 1.0)
}

fn score_config(text: &str) -> f32 {
    let mut score: f32 = 0.0;
    let trimmed = text.trim();
    if trimmed.starts_with('{') && trimmed.ends_with('}') {
        score += 0.4;
    }
    if trimmed.starts_with('[') && trimmed.ends_with(']') {
        score += 0.3;
    }
    let indicators = [
        ("\":", 0.2), ("port", 0.15), ("host", 0.15),
        ("= ", 0.1), ("[section", 0.2), ("true", 0.05), ("false", 0.05),
    ];
    for (pattern, weight) in indicators {
        if text.contains(pattern) {
            score += weight;
        }
    }
    score.min(1.0)
}

fn score_conversation(text: &str) -> f32 {
    let mut score: f32 = 0.0;
    let indicators = [
        ("user:", 0.35), ("assistant:", 0.35), ("system:", 0.25),
        ("User:", 0.3), ("Assistant:", 0.3),
        ("Human:", 0.3), ("AI:", 0.3), ("Bot:", 0.25),
        ("human:", 0.3), ("ai:", 0.25), ("bot:", 0.25),
        ("role\":", 0.3), ("\"content\":", 0.2),
        ("Q:", 0.2), ("A:", 0.2),
        ("User (", 0.25), ("Assistant (", 0.25),
    ];
    for (pattern, weight) in indicators {
        if text.contains(pattern) {
            score += weight;
        }
    }
    score.min(1.0)
}

// ── New content type scoring functions ────────────────────────────

fn score_web_content(text: &str) -> f32 {
    let mut score: f32 = 0.0;

    // Raw HTML detection — strong signal
    let html_indicators = [
        ("<!DOCTYPE", 0.5), ("<!doctype", 0.5),
        ("<html", 0.5), ("<head", 0.4), ("<body", 0.4),
        ("<meta", 0.3), ("<link rel", 0.3),
        ("<script", 0.2), ("<style", 0.2),
        ("<div", 0.15), ("<span", 0.1),
        ("<nav", 0.15), ("<footer", 0.15),
        ("<article", 0.2), ("<section", 0.15),
    ];
    for (pattern, weight) in html_indicators {
        if text.contains(pattern) {
            score += weight;
            if score > 0.6 { return 1.0; } // definitely HTML
        }
    }

    // Extracted web content indicators
    let indicators = [
        ("https://", 0.15), ("http://", 0.15),
        ("URL:", 0.2), ("Source:", 0.15),
        ("Published", 0.15), ("Updated", 0.1),
        ("Read more", 0.15), ("Share", 0.1),
        ("Subscribe", 0.1), ("Breaking", 0.15),
        ("News", 0.1), ("Article", 0.1),
    ];
    for (pattern, weight) in indicators {
        if text.contains(pattern) {
            score += weight;
        }
    }
    // Many short lines with varied content = web page
    let line_count = text.lines().count();
    let short_lines = text.lines().filter(|l| l.len() < 80).count();
    if line_count > 10 && short_lines as f32 / line_count as f32 > 0.6 {
        score += 0.15;
    }
    // URLs appearing multiple times
    let url_count = text.matches("http").count();
    if url_count > 3 {
        score += 0.2;
    }
    score.min(1.0)
}

fn score_legal(text: &str) -> f32 {
    let mut score: f32 = 0.0;
    let indicators = [
        ("hereby", 0.3), ("whereas", 0.3), ("notwithstanding", 0.25),
        ("pursuant to", 0.25), ("shall ", 0.2), ("herein", 0.2),
        ("agreement", 0.15), ("contract", 0.15), ("clause", 0.15),
        ("party", 0.1), ("parties", 0.1), ("terms and conditions", 0.3),
        ("liability", 0.15), ("indemnif", 0.2), ("governing law", 0.25),
        ("jurisdiction", 0.2), ("warranty", 0.15), ("termination", 0.15),
        ("Section ", 0.1), ("Article ", 0.1),
    ];
    for (pattern, weight) in indicators {
        if text.to_lowercase().contains(&pattern.to_lowercase()) {
            score += weight;
        }
    }
    score.min(1.0)
}

fn score_financial(text: &str) -> f32 {
    let mut score: f32 = 0.0;
    let indicators = [
        ("$", 0.15), ("USD", 0.15), ("EUR", 0.15), ("INR", 0.15),
        ("revenue", 0.2), ("profit", 0.2), ("loss", 0.15),
        ("balance sheet", 0.3), ("income statement", 0.3),
        ("cash flow", 0.25), ("assets", 0.15), ("liabilities", 0.15),
        ("quarterly", 0.15), ("fiscal", 0.2), ("FY", 0.15),
        ("EBITDA", 0.25), ("margin", 0.1), ("growth", 0.1),
        ("dividend", 0.15), ("stock", 0.1), ("shares", 0.1),
    ];
    for (pattern, weight) in indicators {
        if text.contains(pattern) {
            score += weight;
        }
    }
    // High density of numbers = financial
    let digit_chars = text.chars().filter(|c| c.is_ascii_digit() || *c == '.' || *c == ',').count();
    let digit_ratio = digit_chars as f32 / text.len().max(1) as f32;
    if digit_ratio > 0.15 {
        score += 0.2;
    }
    score.min(1.0)
}

fn score_medical(text: &str) -> f32 {
    let mut score: f32 = 0.0;
    let indicators = [
        ("patient", 0.2), ("diagnosis", 0.25), ("treatment", 0.2),
        ("prescription", 0.25), ("dosage", 0.2), ("symptom", 0.2),
        ("medical history", 0.3), ("blood pressure", 0.25),
        ("ICD-", 0.3), ("CPT", 0.25), ("HIPAA", 0.3),
        ("clinical", 0.15), ("physician", 0.15), ("hospital", 0.1),
        ("mg", 0.1), ("ml", 0.1), ("lab result", 0.2),
    ];
    for (pattern, weight) in indicators {
        if text.to_lowercase().contains(&pattern.to_lowercase()) {
            score += weight;
        }
    }
    score.min(1.0)
}

fn score_email(text: &str) -> f32 {
    let mut score: f32 = 0.0;
    let indicators = [
        ("From:", 0.3), ("To:", 0.2), ("Subject:", 0.3),
        ("Cc:", 0.2), ("Bcc:", 0.2), ("Date:", 0.1),
        ("Dear ", 0.15), ("Regards", 0.15), ("Sincerely", 0.15),
        ("Best regards", 0.2), ("Kind regards", 0.2),
        ("FYI", 0.1), ("ASAP", 0.1), ("Re:", 0.2), ("Fw:", 0.15),
        ("Sent from", 0.2), ("Disclaimer", 0.15),
    ];
    for (pattern, weight) in indicators {
        if text.contains(pattern) {
            score += weight;
        }
    }
    score.min(1.0)
}

fn score_api_response(text: &str) -> f32 {
    let mut score: f32 = 0.0;
    let trimmed = text.trim();
    // Strong JSON indicators
    if (trimmed.starts_with('{') && trimmed.ends_with('}'))
        || (trimmed.starts_with('[') && trimmed.ends_with(']'))
    {
        // This is JSON — check for API response patterns
        if trimmed.contains("\"status\"") || trimmed.contains("\"data\"")
            || trimmed.contains("\"error\"") || trimmed.contains("\"message\"")
            || trimmed.contains("\"id\"") || trimmed.contains("\"results\"")
        {
            return 0.85; // Strong API response signal
        }
        // Only claim generic JSON for larger objects — small ones may be config
        if trimmed.len() > 50 {
            return 0.7; // JSON but not clearly API
        }
        score += 0.3;
    }
    let indicators = [
        ("\"id\":", 0.2), ("\"data\":", 0.2), ("\"status\":", 0.2),
        ("\"error\":", 0.15), ("\"message\":", 0.15), ("\"result\":", 0.2),
        ("\"items\":", 0.15), ("\"total\":", 0.1), ("\"page\":", 0.1),
        ("\"created_at\":", 0.15), ("\"updated_at\":", 0.15),
        ("200", 0.05), ("404", 0.1), ("500", 0.1),
        ("<xml", 0.3), ("</", 0.1),
    ];
    for (pattern, weight) in indicators {
        if text.contains(pattern) {
            score += weight;
        }
    }
    // High ratio of quotes and colons = structured data
    let struct_chars = text.chars().filter(|c| *c == '"' || *c == ':' || *c == ',').count();
    let struct_ratio = struct_chars as f32 / text.len().max(1) as f32;
    if struct_ratio > 0.1 {
        score += 0.15;
    }
    score.min(1.0)
}

fn score_tabular(text: &str) -> f32 {
    let mut score: f32 = 0.0;
    // CSV: commas in most lines
    let lines: Vec<&str> = text.lines().collect();
    if lines.len() > 2 {
        let comma_lines = lines.iter().filter(|l| l.contains(',')).count();
        if comma_lines as f32 / lines.len() as f32 > 0.7 {
            score += 0.4;
        }
        // TSV: tabs in most lines
        let tab_lines = lines.iter().filter(|l| l.contains('\t')).count();
        if tab_lines as f32 / lines.len() as f32 > 0.7 {
            score += 0.4;
        }
        // Pipe-separated
        let pipe_lines = lines.iter().filter(|l| l.contains('|')).count();
        if pipe_lines as f32 / lines.len() as f32 > 0.5 {
            score += 0.35;
        }
        // Consistent column count across lines (CSV heuristic)
        if !lines.is_empty() {
            let first_cols = lines[0].split(',').count();
            let consistent = lines.iter().filter(|l| l.split(',').count() == first_cols).count();
            if first_cols > 2 && consistent as f32 / lines.len() as f32 > 0.8 {
                score += 0.3;
            }
        }
    }
    score.min(1.0)
}

fn score_knowledge_base(text: &str) -> f32 {
    let mut score: f32 = 0.0;
    let indicators = [
        ("FAQ", 0.3), ("Q:", 0.2), ("A:", 0.2),
        ("How to", 0.15), ("Step ", 0.1), ("Guide", 0.15),
        ("Tutorial", 0.15), ("Reference", 0.15),
        ("Note:", 0.1), ("Tip:", 0.1), ("Warning:", 0.1),
        ("See also", 0.15), ("Related", 0.1),
        ("Prerequisites", 0.15), ("Requirements", 0.1),
    ];
    for (pattern, weight) in indicators {
        if text.contains(pattern) {
            score += weight;
        }
    }
    // Well-structured with headers and paragraphs
    let header_count = text.lines().filter(|l| l.starts_with('#')).count();
    if header_count > 2 {
        score += 0.15;
    }
    score.min(1.0)
}

fn score_logs(text: &str) -> f32 {
    let lines: Vec<&str> = text.lines().collect();
    if lines.len() < 3 {
        return 0.0;
    }

    let mut log_lines = 0;

    for line in &lines {
        let l = line.trim();
        if l.is_empty() {
            continue;
        }

        // Check for timestamp patterns: YYYY-MM-DD or HH:MM:SS
        let has_timestamp = l.len() > 10
            && ((l.as_bytes().get(4) == Some(&b'-') && l.as_bytes().get(7) == Some(&b'-'))
                || (l.as_bytes().get(2) == Some(&b':') && l.as_bytes().get(5) == Some(&b':')));

        // Check for log level keywords
        let has_level = l.contains("INFO")
            || l.contains("WARN")
            || l.contains("ERROR")
            || l.contains("DEBUG")
            || l.contains("TRACE")
            || l.contains("FATAL")
            || l.contains("[info]")
            || l.contains("[warn]")
            || l.contains("[error]")
            || l.contains("[debug]");

        if has_timestamp || has_level {
            log_lines += 1;
        }
    }

    let ratio = log_lines as f32 / lines.len().max(1) as f32;
    if ratio > 0.5 {
        0.85
    } else if ratio > 0.3 {
        0.6
    } else {
        ratio * 0.5
    }
}

fn score_error_trace(text: &str) -> f32 {
    let has_traceback = text.contains("Traceback (most recent call last)")
        || (text.contains("at ") && text.contains(".java:"))
        || (text.contains("at ") && text.contains(".ts:"))
        || (text.contains("  File \"") && text.contains(", line "));

    let has_exception = text.contains("Error:")
        || text.contains("Exception:")
        || text.contains("panic:")
        || text.contains("SIGSEGV");

    if has_traceback && has_exception {
        0.9
    } else if has_traceback {
        0.7
    } else if has_exception && text.lines().count() > 5 {
        0.5
    } else {
        0.0
    }
}

/// Detect structural role from content patterns.
///
/// The structural role determines what gets pruned first. For code,
/// comments are low priority. For web content, the article body is
/// high priority and navigation is boilerplate.
pub fn detect_structural_role(text: &str, content_type: ContentType) -> StructuralRole {
    match content_type {
        ContentType::SourceCode => detect_code_role(text),
        ContentType::Config | ContentType::DataSchema => StructuralRole::Boilerplate,
        ContentType::Documentation => StructuralRole::Comment,

        // Web content: article body = Implementation (high priority),
        // nav/ads = Boilerplate (prunable)
        ContentType::WebContent => detect_web_role(text),

        // Legal/Medical: everything is a Definition (never prune)
        ContentType::LegalDocument | ContentType::MedicalRecord => StructuralRole::Definition,

        // Financial: numbers are Definitions, prose is Implementation
        ContentType::FinancialData => {
            let digit_ratio = text.chars().filter(|c| c.is_ascii_digit()).count() as f32
                / text.len().max(1) as f32;
            if digit_ratio > 0.1 { StructuralRole::Definition } else { StructuralRole::Implementation }
        },

        // Email: body = Implementation, signature = Boilerplate
        ContentType::Email => detect_email_role(text),

        // API response: values = Implementation, structure = Boilerplate
        ContentType::ApiResponse => StructuralRole::Implementation,

        // Tabular: everything is a Definition (preserve structure)
        ContentType::TabularData => StructuralRole::Definition,

        // Knowledge base: high-value content
        ContentType::KnowledgeBase => StructuralRole::Implementation,

        // Log output: structured, repetitive
        ContentType::Log => StructuralRole::Implementation,

        // Retrieved doc: treat as important content
        ContentType::RetrievedDoc => StructuralRole::Implementation,

        _ => StructuralRole::Implementation,
    }
}

fn detect_code_role(text: &str) -> StructuralRole {
    if text.contains("def ") || text.contains("fn ") || text.contains("class ")
        || text.contains("struct ") || text.contains("trait ")
    {
        return StructuralRole::Definition;
    }
    if text.contains("import ") || text.contains("use ") || text.contains("from ") {
        return StructuralRole::ImportHeader;
    }
    if text.contains("test") || text.contains("#[test]") || text.contains("assert") {
        return StructuralRole::Test;
    }
    if text.trim().starts_with("//") || text.trim().starts_with('#') || text.trim().starts_with("/*") {
        return StructuralRole::Comment;
    }
    StructuralRole::Implementation
}

fn detect_web_role(text: &str) -> StructuralRole {
    let lower = text.to_lowercase();
    // Navigation / boilerplate signals
    let nav_keywords = ["sign in", "subscribe", "cookie", "privacy policy",
                        "terms of use", "advertisement", "follow us", "share this",
                        "copyright", "all rights reserved"];
    let nav_count = nav_keywords.iter().filter(|kw| lower.contains(*kw)).count();
    if nav_count >= 2 {
        return StructuralRole::Boilerplate;
    }
    // Short lines with no substance = navigation
    if text.len() < 30 && !text.contains('.') {
        return StructuralRole::Boilerplate;
    }
    // Everything else is content
    StructuralRole::Implementation
}

fn detect_email_role(text: &str) -> StructuralRole {
    let lower = text.to_lowercase();
    // Signature / disclaimer detection
    if lower.contains("sent from") || lower.contains("disclaimer")
        || lower.contains("confidential") || lower.contains("unsubscribe")
        || lower.contains("this email and any") {
        return StructuralRole::Boilerplate;
    }
    // Headers
    if text.starts_with("From:") || text.starts_with("To:") || text.starts_with("Subject:")
        || text.starts_with("Date:") || text.starts_with("Cc:") {
        return StructuralRole::ImportHeader;
    }
    StructuralRole::Implementation
}

/// Detect density based on information content.
pub fn detect_density(text: &str) -> Density {
    let lines: Vec<&str> = text.lines().collect();
    if lines.is_empty() {
        return Density::Noise;
    }

    let non_empty = lines.iter().filter(|l| !l.trim().is_empty()).count();
    let ratio = non_empty as f32 / lines.len() as f32;

    // Unique identifiers per line as a density signal
    let unique_tokens: std::collections::HashSet<&str> = text.split_whitespace().collect();
    let token_density = unique_tokens.len() as f32 / text.split_whitespace().count().max(1) as f32;

    if ratio < 0.3 || token_density < 0.2 {
        Density::Noise
    } else if ratio < 0.5 || token_density < 0.4 {
        Density::Low
    } else if ratio < 0.8 || token_density < 0.7 {
        Density::Medium
    } else {
        Density::High
    }
}

/// Detect complexity based on structural signals.
pub fn detect_complexity(text: &str) -> Complexity {
    let mut score: u32 = 0;

    // Nesting depth
    let max_indent = text.lines()
        .map(|l| l.len() - l.trim_start().len())
        .max()
        .unwrap_or(0);
    if max_indent > 16 { score += 3; }
    else if max_indent > 8 { score += 2; }
    else if max_indent > 4 { score += 1; }

    // Branching
    let branch_keywords = ["if ", "else", "match ", "case ", "elif ", "switch "];
    let branch_count: usize = branch_keywords.iter()
        .map(|kw| text.matches(kw).count())
        .sum();
    if branch_count > 8 { score += 3; }
    else if branch_count > 4 { score += 2; }
    else if branch_count > 1 { score += 1; }

    // Line count
    let line_count = text.lines().count();
    if line_count > 100 { score += 2; }
    else if line_count > 30 { score += 1; }

    if score >= 5 {
        Complexity::High
    } else if score >= 2 {
        Complexity::Medium
    } else {
        Complexity::Low
    }
}
