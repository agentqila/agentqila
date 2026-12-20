//! Token estimates for attachments, with provenance, and their price as a separate step.
//!
//! The contract: an estimate is either a number that names its method, registry version, model and tier, or
//! `Unavailable` with a reason. Never a zero standing in for "unknown". Prices are applied afterwards, from the
//! price table the host supplies, and only when the table has an entry for the model (no default price).
use serde::Serialize;

use crate::capability::{MethodStatus, Registry, TierLimits};
use cc_rules::cost::Prices;

/// Why no number could be given.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Reason {
    /// The registry has no rule for this provider, block and media type.
    UnknownFormat,
    /// The method is tiered and the model is not in the registry.
    UnknownModel,
    /// The method needs pixel dimensions and none were read (a URL or file reference, or an unreadable header).
    DimensionsUnknown,
    /// The provider documents the method; it is not implemented here.
    MethodNotImplemented,
    /// The provider gives no reliable way to estimate this (for example PDFs: no per-page constant).
    NoReliableEstimate,
    /// The content does not enter the model context directly (a code execution container upload).
    NotInContext,
}

/// Where the dimensions came from.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Basis {
    /// Read from the image header bytes.
    HeaderDims,
    /// Taken from a descriptor recorded earlier (an upload this proxy saw).
    RecordedDims,
}

/// A token estimate.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub enum Estimate {
    /// A number with its provenance.
    Estimated {
        /// Estimated input tokens.
        tokens: u64,
        /// Method key in the registry.
        method: String,
        /// Registry version.
        registry: String,
        /// Normalized model id.
        model: String,
        /// Image tier.
        tier: String,
        /// Dimensions the provider processes, after its downscaling.
        processed: [u32; 2],
        /// Where the input dimensions came from.
        basis: Basis,
    },
    /// No number.
    Unavailable {
        /// Why.
        reason: Reason,
        /// The method that applies, when known.
        method: Option<String>,
        /// Registry version.
        registry: String,
    },
}

impl Estimate {
    /// The tokens, when estimated.
    pub fn tokens(&self) -> Option<u64> {
        match self {
            Estimate::Estimated { tokens, .. } => Some(*tokens),
            Estimate::Unavailable { .. } => None,
        }
    }
}

/// What to estimate.
#[derive(Debug, Clone, Copy)]
pub struct Input<'a> {
    /// Provider id.
    pub provider: &'a str,
    /// Model id as requested.
    pub model: &'a str,
    /// Request block type.
    pub block: &'a str,
    /// Media type, declared or sniffed.
    pub media_type: Option<&'a str>,
    /// Pixel dimensions, when known.
    pub dims: Option<(u32, u32)>,
    /// Where `dims` came from.
    pub basis: Basis,
}

fn patches(px: u32) -> u64 {
    (px as u64).div_ceil(28)
}

/// Visual tokens of a `w` x `h` image at Anthropic: one per 28x28 patch, `ceil(w/28) * ceil(h/28)`.
pub fn anthropic_tokens(w: u32, h: u32) -> u64 {
    patches(w) * patches(h)
}

fn fits(w: u32, h: u32, lim: TierLimits) -> bool {
    patches(w) * 28 <= lim.max_edge_px as u64
        && patches(h) * 28 <= lim.max_edge_px as u64
        && anthropic_tokens(w, h) <= lim.max_visual_tokens as u64
}

fn round_half_even(x: f64) -> u32 {
    let f = x.floor();
    let r = if x - f == 0.5 { if (f as u64).is_multiple_of(2) { f } else { f + 1.0 } } else { x.round() };
    r.max(1.0) as u32
}

/// The size Anthropic downscales a `w` x `h` image to (before padding): unchanged when it fits the tier, else the
/// largest aspect-preserving size that fits, found by binary search on the long edge with the short edge rounded
/// half to even (the documented reference implementation).
pub fn anthropic_resized(w: u32, h: u32, lim: TierLimits) -> (u32, u32) {
    if w == 0 || h == 0 || fits(w, h, lim) {
        return (w, h);
    }
    if h > w {
        let (a, b) = anthropic_resized(h, w, lim);
        return (b, a);
    }
    let aspect = w as f64 / h as f64;
    let short = |long: u32| round_half_even(long as f64 / aspect);
    let (mut lo, mut hi) = (1u32, w);
    while lo + 1 < hi {
        let mid = lo + (hi - lo) / 2; // not (lo + hi) / 2: that overflows for a claimed width near u32::MAX
        if fits(mid, short(mid), lim) {
            lo = mid;
        } else {
            hi = mid;
        }
    }
    (lo, short(lo))
}

/// The estimate for one attachment occurrence.
pub fn estimate(reg: &Registry, input: &Input) -> Estimate {
    let registry = reg.version.clone();
    let unavailable = |reason, method: Option<&str>| Estimate::Unavailable {
        reason,
        method: method.map(str::to_string),
        registry: reg.version.clone(),
    };
    let Some(rule) = reg.format(input.provider, input.block, input.media_type) else {
        return unavailable(Reason::UnknownFormat, None);
    };
    let Some(method) = reg.method(&rule.method) else {
        return unavailable(Reason::UnknownFormat, None);
    };
    match method.status {
        MethodStatus::Documented => return unavailable(Reason::MethodNotImplemented, Some(&rule.method)),
        MethodStatus::Unavailable => return unavailable(Reason::NoReliableEstimate, Some(&rule.method)),
        MethodStatus::NotApplicable => return unavailable(Reason::NotInContext, Some(&rule.method)),
        MethodStatus::Implemented => {}
    }
    if rule.method != "anthropic.image.patch28" {
        return unavailable(Reason::MethodNotImplemented, Some(&rule.method));
    }
    let Some(tier) = reg.image_tier(input.provider, input.model) else {
        return unavailable(Reason::UnknownModel, Some(&rule.method));
    };
    let Some(lim) = method.tiers.get(&tier.tier).copied() else {
        return unavailable(Reason::UnknownModel, Some(&rule.method));
    };
    let Some((w, h)) = input.dims.filter(|(w, h)| *w > 0 && *h > 0) else {
        return unavailable(Reason::DimensionsUnknown, Some(&rule.method));
    };
    let (pw, ph) = anthropic_resized(w, h, lim);
    Estimate::Estimated {
        tokens: anthropic_tokens(pw, ph),
        method: rule.method.clone(),
        registry,
        model: crate::capability::normalize_model(input.model),
        tier: tier.tier.clone(),
        processed: [pw, ph],
        basis: input.basis,
    }
}

/// The price of an estimate.
#[derive(Debug, Clone, PartialEq, Serialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub enum Cost {
    /// USD at the model's input price.
    Priced {
        /// USD.
        usd: f64,
        /// USD per million input tokens used.
        input_per_mtok: f64,
        /// `exact` or `fuzzy` (the price table's family match).
        price_match: &'static str,
        /// Digest of the price table, as the host passed it.
        prices: String,
    },
    /// No price: the estimate is unavailable or the table has no entry for the model.
    Unavailable {
        /// `no_estimate` or `no_price`.
        reason: &'static str,
    },
}

/// The input-token price of `est` from `prices` (digest `prices_digest`); never the table's default price.
pub fn price(est: &Estimate, prices: &Prices, prices_digest: &str) -> Cost {
    let (Some(tokens), Estimate::Estimated { model, .. }) = (est.tokens(), est) else {
        return Cost::Unavailable { reason: "no_estimate" };
    };
    match prices.lookup(model) {
        None => Cost::Unavailable { reason: "no_price" },
        Some((p, exact)) => Cost::Priced {
            usd: tokens as f64 * p.input / 1e6,
            input_per_mtok: p.input,
            price_match: if exact { "exact" } else { "fuzzy" },
            prices: prices_digest.to_string(),
        },
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const STD: TierLimits = TierLimits { max_edge_px: 1568, max_visual_tokens: 1568 };
    const HIGH: TierLimits = TierLimits { max_edge_px: 2576, max_visual_tokens: 4784 };

    #[test]
    fn the_documented_resize_examples_hold() {
        // vision-coordinates: A4 at 130 DPI, standard tier -> 924x1307; unchanged on the high tier.
        assert_eq!(anthropic_resized(1075, 1520, STD), (924, 1307));
        assert_eq!(anthropic_resized(1075, 1520, HIGH), (1075, 1520));
        assert_eq!(anthropic_tokens(1075, 1520), 39 * 55);
        // 1920x1080 -> 1456x819 on the standard tier (not 1568x882).
        assert_eq!(anthropic_resized(1920, 1080, STD), (1456, 819));
        assert_eq!(anthropic_resized(1920, 1080, HIGH), (1920, 1080));
        // 3840x2160: 1456x819 = 1560 tokens standard; 2576x1449 = 4784 tokens high.
        assert_eq!(anthropic_resized(3840, 2160, STD), (1456, 819));
        assert_eq!(anthropic_tokens(1456, 819), 1560);
        assert_eq!(anthropic_resized(3840, 2160, HIGH), (2576, 1449));
        assert_eq!(anthropic_tokens(2576, 1449), 4784);
        // 1000x1000: 36 x 36 = 1296 tokens (vision: about $1.30 per thousand images at $1/MTok).
        assert_eq!(anthropic_tokens(1000, 1000), 1296);
    }

    #[test]
    fn every_resized_image_fits_its_tier() {
        for (w, h) in [(1, 9000), (9000, 1), (8000, 8000), (2577, 2), (1569, 1569), (4000, 3000), (29, 29)] {
            for lim in [STD, HIGH] {
                let (a, b) = anthropic_resized(w, h, lim);
                assert!(fits(a, b, lim), "{w}x{h} -> {a}x{b}");
                assert!(a >= 1 && b >= 1 && a <= w.max(1) && b <= h.max(1));
            }
        }
    }

    fn input<'a>(model: &'a str, block: &'a str, mt: &'a str, dims: Option<(u32, u32)>) -> Input<'a> {
        Input { provider: "anthropic", model, block, media_type: Some(mt), dims, basis: Basis::HeaderDims }
    }

    #[test]
    fn an_image_on_a_known_model_is_estimated_with_provenance() {
        let r = Registry::bundled();
        let e = estimate(&r, &input("claude-opus-4-6", "image", "image/png", Some((1920, 1080))));
        assert_eq!(e, Estimate::Estimated { tokens: 1560, method: "anthropic.image.patch28".into(),
            registry: "2026-10-17.1".into(), model: "claude-opus-4-6".into(), tier: "standard".into(),
            processed: [1456, 819], basis: Basis::HeaderDims });
        let j = serde_json::to_value(&e).unwrap();
        assert_eq!(j["status"], "estimated");
    }

    #[test]
    fn unknowns_are_unavailable_with_a_reason_never_zero() {
        let r = Registry::bundled();
        let reason = |e: Estimate| match e {
            Estimate::Unavailable { reason, .. } => reason,
            other => panic!("expected unavailable, got {other:?}"),
        };
        assert_eq!(reason(estimate(&r, &input("claude-opus-9", "image", "image/png", Some((10, 10))))), Reason::UnknownModel);
        assert_eq!(reason(estimate(&r, &input("claude-opus-5-5", "image", "image/png", None))), Reason::DimensionsUnknown);
        assert_eq!(reason(estimate(&r, &input("claude-opus-5-5", "image", "image/png", Some((0, 5))))), Reason::DimensionsUnknown);
        assert_eq!(reason(estimate(&r, &input("claude-opus-5-5", "document", "application/pdf", None))), Reason::NoReliableEstimate);
        assert_eq!(reason(estimate(&r, &input("claude-opus-5-5", "image", "image/tiff", Some((10, 10))))), Reason::UnknownFormat);
        let oa = Input { provider: "openai", model: "gpt-4o", block: "image_url", media_type: Some("image/png"),
                         dims: Some((512, 512)), basis: Basis::HeaderDims };
        assert_eq!(reason(estimate(&r, &oa)), Reason::MethodNotImplemented);
        let cu = Input { provider: "anthropic", model: "claude-opus-5-5", block: "container_upload", media_type: None,
                         dims: None, basis: Basis::HeaderDims };
        assert_eq!(reason(estimate(&r, &cu)), Reason::NotInContext);
    }

    #[test]
    fn prices_apply_only_with_a_table_entry() {
        let r = Registry::bundled();
        let prices = Prices::from_json(cc_rules::cost::BUNDLED_PRICES).unwrap();
        let e = estimate(&r, &input("claude-opus-4-6", "image", "image/png", Some((1000, 1000))));
        match price(&e, &prices, "p1") {
            Cost::Priced { usd, price_match, prices, .. } => {
                assert!(usd > 0.0 && price_match == "exact" && prices == "p1");
            }
            other => panic!("{other:?}"),
        }
        let none = Prices::from_json(r#"{"models": [["gpt-4o", {"input": 2.5, "output": 10.0, "cached_input": 1.25}]]}"#).unwrap();
        assert_eq!(price(&e, &none, "p2"), Cost::Unavailable { reason: "no_price" });
        let un = estimate(&r, &input("claude-opus-5-5", "image", "image/png", None));
        assert_eq!(price(&un, &prices, "p1"), Cost::Unavailable { reason: "no_estimate" });
    }
}
