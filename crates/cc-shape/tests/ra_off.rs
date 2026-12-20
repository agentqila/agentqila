//! The test-only honesty switch of the Responses track (C3 R4 Task 14, RM10). Its own test binary: it sets an
//! environment variable.
//!
//! - Without the `ra-off` feature the switch is a constant `false`, whatever the environment says (a production
//!   build cannot turn it on) and a Responses body has its slots.
//! - With the feature (`cargo test -p cc-shape --features ra-off`) and `CC_RA_OFF=1` a Responses body has no slots,
//!   so nothing is scanned, moderated or compressed (the pre-track proxy), and only `CC_RA_OFF=1` turns it on.
use cc_shape::{moderation_pieces, slots, try_slots, vault_slots, Family};
use serde_json::json;

#[test]
fn the_switch_only_works_in_a_build_with_the_feature() {
    let body = json!({"model": "gpt-4o", "instructions": "be brief", "input": "hello"});
    std::env::set_var("CC_RA_OFF", "1");
    if !cfg!(feature = "ra-off") {
        assert!(!cc_shape::ra_off(), "a build without the feature ignores the environment");
        assert_eq!(slots(Family::OpenaiResponses, &body).len(), 2);
        return;
    }
    assert!(cc_shape::ra_off());
    assert!(slots(Family::OpenaiResponses, &body).is_empty());
    assert!(try_slots(Family::OpenaiResponses, &body).unwrap().is_empty());
    assert!(moderation_pieces(Family::OpenaiResponses, &body).is_empty());
    assert!(vault_slots(Family::OpenaiResponses, &body).is_empty());
    assert_eq!(slots(Family::OpenaiChat, &json!({"messages": [{"role": "user", "content": "hi"}]})).len(), 1, "chat is untouched");
    std::env::set_var("CC_RA_OFF", "0");
    assert!(!cc_shape::ra_off(), "only CC_RA_OFF=1 turns it on");
    assert_eq!(slots(Family::OpenaiResponses, &body).len(), 2);
}
