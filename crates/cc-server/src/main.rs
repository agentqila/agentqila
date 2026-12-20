//! AgentQila HTTP Microservice
//!
//! A standalone REST API server exposing compression, cost calculation,
//! model profiles, and analytics. Callable from any language via HTTP.
//!
//! Usage:
//!   cc-server                    # starts on :8750
//!   cc-server --port 9000        # custom port
//!   curl -X POST http://localhost:8750/compress -d '{"text":"The implementation..."}'

use axum::{
    extract::Json,
    response::IntoResponse,
    routing::{get, post},
    Router,
};
use serde::{Deserialize, Serialize};
use std::sync::LazyLock;
use tower_http::cors::CorsLayer;

static DICT: LazyLock<cc_middleend::DictCompressor> = LazyLock::new(cc_middleend::DictCompressor::english);
static SHORTHAND: LazyLock<cc_middleend::DictCompressor> = LazyLock::new(|| {
    cc_middleend::DictCompressor::from_entries(cc_middleend::dict_shorthand::SHORTHAND_ENTRIES)
});

// ── Request/Response types ──────────────────────────────────────────

#[derive(Deserialize)]
struct CompressRequest {
    text: String,
    #[serde(default = "default_true")]
    dict: bool,
    #[serde(default = "default_true")]
    shorthand: bool,
}
fn default_true() -> bool { true }

#[derive(Serialize)]
struct CompressResponse {
    input: String,
    output: String,
    input_tokens: u32,
    output_tokens: u32,
    input_chars: usize,
    output_chars: usize,
    saved_tokens: u32,
    char_savings_pct: f64,
}

#[derive(Deserialize)]
struct DecompressRequest {
    text: String,
}

#[derive(Serialize)]
struct DecompressResponse {
    input: String,
    output: String,
}

#[derive(Deserialize)]
struct CostRequest {
    model: String,
    input_tokens: u32,
    output_tokens: u32,
    #[serde(default)]
    #[allow(dead_code)]
    cached_tokens: u32,
}

#[derive(Serialize)]
struct CostResponse {
    model: String,
    input_price_per_1m: f64,
    saved_tokens: u32,
    savings_pct: f64,
    cost_without_cc: f64,
    cost_with_cc: f64,
    cost_saved: f64,
}

#[derive(Deserialize)]
struct ProfileRequest {
    model: String,
}

#[derive(Serialize)]
struct ProfileResponse {
    model: String,
    tier: String,
    level: String,
    shorthand: String,
    max_compression_ratio: f64,
    min_quality: f64,
    dedup: bool,
    cache_alignment: bool,
}

#[derive(Deserialize)]
struct TokensRequest {
    text: String,
}

#[derive(Serialize)]
struct TokensResponse {
    tokens: u32,
    chars: usize,
    words: usize,
}

#[derive(Serialize)]
struct HealthResponse {
    status: String,
    version: String,
    dict_entries: usize,
    shorthand_entries: usize,
}

// ── Handlers ────────────────────────────────────────────────────────

async fn health() -> impl IntoResponse {
    Json(HealthResponse {
        status: "ok".into(),
        version: env!("CARGO_PKG_VERSION").into(),
        dict_entries: DICT.entry_count(),
        shorthand_entries: SHORTHAND.entry_count(),
    })
}

async fn compress_handler(Json(req): Json<CompressRequest>) -> impl IntoResponse {
    let input_tokens = cc_hir::estimate_tokens(&req.text);
    let mut output = req.text.clone();
    if req.dict {
        output = DICT.compress(&output);
    }
    if req.shorthand {
        output = SHORTHAND.compress(&output);
    }
    let output_tokens = cc_hir::estimate_tokens(&output);
    let saved = if input_tokens > output_tokens { input_tokens - output_tokens } else { 0 };
    let char_savings = if req.text.len() > 0 {
        ((req.text.len() - output.len()) as f64 / req.text.len() as f64 * 100.0 * 10.0).round() / 10.0
    } else { 0.0 };

    Json(CompressResponse {
        input: req.text.clone(),
        input_chars: req.text.len(),
        output_chars: output.len(),
        output,
        input_tokens,
        output_tokens,
        saved_tokens: saved,
        char_savings_pct: char_savings,
    })
}

async fn decompress_handler(Json(req): Json<DecompressRequest>) -> impl IntoResponse {
    let step1 = SHORTHAND.decompress(&req.text);
    let output = DICT.decompress(&step1);
    Json(DecompressResponse {
        input: req.text,
        output,
    })
}

async fn cost_handler(Json(req): Json<CostRequest>) -> impl IntoResponse {
    let (input_price, _output_price, _cached_price) = get_pricing(&req.model);
    let saved = if req.input_tokens > req.output_tokens { req.input_tokens - req.output_tokens } else { 0 };
    let cost_without = req.input_tokens as f64 / 1_000_000.0 * input_price;
    let cost_with = req.output_tokens as f64 / 1_000_000.0 * input_price;
    let savings_pct = if req.input_tokens > 0 {
        (saved as f64 / req.input_tokens as f64 * 100.0 * 10.0).round() / 10.0
    } else { 0.0 };

    Json(CostResponse {
        model: req.model,
        input_price_per_1m: input_price,
        saved_tokens: saved,
        savings_pct,
        cost_without_cc: (cost_without * 1_000_000.0).round() / 1_000_000.0,
        cost_with_cc: (cost_with * 1_000_000.0).round() / 1_000_000.0,
        cost_saved: ((cost_without - cost_with) * 1_000_000.0).round() / 1_000_000.0,
    })
}

async fn profile_handler(Json(req): Json<ProfileRequest>) -> impl IntoResponse {
    let model = &req.model;
    let tier = if model.contains("opus") || model == "gpt-4o" || model == "gpt-4.1"
        || model == "o3" || model.contains("sonnet")
        || (model.contains("gemini") && model.contains("pro")) {
        "frontier"
    } else if model.contains("mini") || model.contains("haiku") || model.contains("flash") {
        "mid"
    } else if model.contains("ollama") || model.contains("local") || model.contains("phi")
        || model.contains("gemma") || model.contains("llama") {
        "small"
    } else { "mid" };

    let (level, shorthand, max_ratio, min_quality) = match tier {
        "frontier" => ("O2", "aggressive", 0.3, 0.85),
        "mid" => ("O1", "moderate", 0.5, 0.92),
        "small" => ("O1", "light", 0.7, 0.96),
        _ => ("O1", "moderate", 0.5, 0.92),
    };

    Json(ProfileResponse {
        model: req.model,
        tier: tier.into(),
        level: level.into(),
        shorthand: shorthand.into(),
        max_compression_ratio: max_ratio,
        min_quality,
        dedup: tier != "none",
        cache_alignment: tier == "frontier" || tier == "mid",
    })
}

async fn tokens_handler(Json(req): Json<TokensRequest>) -> impl IntoResponse {
    Json(TokensResponse {
        tokens: cc_hir::estimate_tokens(&req.text),
        chars: req.text.len(),
        words: req.text.split_whitespace().count(),
    })
}

fn get_pricing(model: &str) -> (f64, f64, f64) {
    match model.as_ref() {
        "gpt-4o" => (2.50, 10.00, 1.25),
        "gpt-4o-mini" => (0.15, 0.60, 0.075),
        "gpt-4.1" => (2.00, 8.00, 0.50),
        "gpt-4.1-mini" => (0.40, 1.60, 0.10),
        "o3" => (2.00, 8.00, 0.50),
        "o3-mini" | "o4-mini" => (0.40, 1.60, 0.10),
        m if m.contains("opus") => (15.00, 75.00, 1.50),
        m if m.contains("sonnet") => (3.00, 15.00, 0.30),
        m if m.contains("haiku") => (0.80, 4.00, 0.08),
        m if m.contains("gemini") && m.contains("pro") => (1.25, 10.00, 0.315),
        m if m.contains("gemini") && m.contains("flash") => (0.15, 0.60, 0.0375),
        _ => (3.00, 15.00, 0.30),
    }
}

// ── Main ────────────────────────────────────────────────────────────

#[tokio::main]
async fn main() {
    let port: u16 = std::env::args()
        .skip_while(|a| a != "--port")
        .nth(1)
        .and_then(|p| p.parse().ok())
        .unwrap_or(8750);

    let app = Router::new()
        .route("/health", get(health))
        .route("/compress", post(compress_handler))
        .route("/decompress", post(decompress_handler))
        .route("/cost", post(cost_handler))
        .route("/profile", post(profile_handler))
        .route("/tokens", post(tokens_handler))
        .layer(CorsLayer::permissive());

    println!("AgentQila HTTP Server v{}", env!("CARGO_PKG_VERSION"));
    println!("Listening on http://0.0.0.0:{}", port);
    println!("Endpoints:");
    println!("  GET  /health          - Health check + entry counts");
    println!("  POST /compress        - Compress text (dict + shorthand)");
    println!("  POST /decompress      - Decompress text");
    println!("  POST /cost            - Calculate $ savings");
    println!("  POST /profile         - Get model compression profile");
    println!("  POST /tokens          - Estimate token count");

    let listener = tokio::net::TcpListener::bind(format!("0.0.0.0:{}", port))
        .await
        .expect("Failed to bind port");

    axum::serve(listener, app).await.expect("Server failed");
}
