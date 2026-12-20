//! The family table in `cc-policy` and the families the core reads must not drift apart: every implemented family
//! parses in `cc-shape` and in the tool gate, no reserved family does, and the names round-trip. A new family needs
//! its row, its `cc-shape` variant and its gate shape in the same change, or this fails.
use cc_catalog::tool_gate::Shape;
use cc_policy::providers::FAMILIES;
use cc_shape::Family;

#[test]
fn the_family_table_matches_the_families_the_core_reads() {
    for f in FAMILIES {
        let shape = Family::parse(f.name);
        let gate = Shape::parse(f.gate_shape);
        if f.implemented {
            let fam = shape.unwrap_or_else(|| panic!("{} is implemented but cc-shape does not parse it", f.name));
            assert_eq!(fam.as_str(), f.name);
            assert!(gate.is_some(), "{} has no tool-gate shape", f.name);
        } else {
            assert!(shape.is_none(), "{} is reserved but cc-shape already reads it: mark it implemented", f.name);
            assert!(f.gate_shape.is_empty(), "{}", f.name);
        }
    }
    // and the other way: every family cc-shape reads has a row
    for fam in [Family::Anthropic, Family::OpenaiChat, Family::OpenaiResponses, Family::BedrockConverse, Family::Gemini] {
        let row = cc_policy::providers::family_info(fam.as_str()).expect("row");
        assert!(row.implemented);
    }
}
