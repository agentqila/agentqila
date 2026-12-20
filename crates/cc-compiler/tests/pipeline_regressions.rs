use cc_compiler::ContextCompiler;
use cc_types::{CompilerConfig, OptLevel};

fn compiler(level: OptLevel) -> ContextCompiler {
    ContextCompiler::new(
        CompilerConfig {
            level,
            safety: false,
            ..Default::default()
        },
        100_000,
    )
}

#[test]
fn code_source_order_literals_and_multiplicity_survive() {
    let input = "import os\nX = 1\ndef first():\n    return 'not yet'\nX = 2\ndef second():\n    return 5\nprint(X)\n";
    for level in [OptLevel::O0, OptLevel::O1] {
        let result = compiler(level).compile(input).unwrap();
        assert_eq!(result.output.chunks.len(), 1);
        assert_eq!(result.output.chunks[0].content, input);
        assert_eq!(result.stats.compression_ratio, 1.0);
    }
}

#[test]
fn normal_manifest_and_auto_share_the_schedule() {
    let cc = compiler(OptLevel::O2);
    let input = "Alice must not deploy unless Bob approves. The limit is 5 mg, not 50 mg.";
    let normal = cc.compile(input).unwrap();
    let (recorded, _) = cc.compile_with_manifest(input).unwrap();
    let automatic = cc.compile_auto(input, None, 0.0).unwrap();
    assert_eq!(normal.output, recorded.output);
    assert_eq!(normal.output, automatic.output);
    // The same schedule: a pass the gain gate skipped under the default floor (1.0) is listed as gated, and runs
    // (with no effect on the output) under compile_auto's floor of 0.0.
    let scheduled = |s: &cc_compiler::CompileStats| {
        let mut all: Vec<String> = s.passes_run.iter().chain(&s.passes_gated).cloned().collect();
        all.sort();
        all
    };
    assert_eq!(scheduled(&normal.stats), scheduled(&automatic.stats));
    assert_eq!(normal.stats.quality_score, recorded.stats.quality_score);
    assert!(scheduled(&normal.stats).contains(&"semantic".to_owned()));
    assert!(normal
        .stats
        .passes_run
        .contains(&"url_shortener".to_owned()));
}

#[test]
fn invalid_quality_and_unsatisfiable_protection_are_errors() {
    for q in [f32::NAN, f32::INFINITY, -0.1, 1.1] {
        assert!(compiler(OptLevel::O2)
            .compile_auto("Keep this.", None, q)
            .is_err());
    }
    let mut config = CompilerConfig {
        safety: false,
        ..Default::default()
    };
    config
        .constraints
        .protected_patterns
        .push("must not".into());
    let cc = ContextCompiler::new(config, 1);
    assert!(cc.compile("You must not delete the backup.").is_err());
    assert!(cc
        .compile_with_manifest("You must not delete the backup.")
        .is_err());
}

#[test]
fn manifest_records_packer_omissions() {
    let cc = ContextCompiler::new(
        CompilerConfig {
            safety: false,
            ..Default::default()
        },
        1,
    );
    let (result, manifest) = cc
        .compile_with_manifest("Important words cannot fit this budget.")
        .unwrap();
    assert_eq!(result.stats.quality_score, 0.0);
    assert!(manifest
        .changes()
        .iter()
        .any(|entry| entry.pass_name == "budget_pack"));
}

#[test]
fn force_enabled_o2_pass_is_available_at_o0() {
    let cc = ContextCompiler::new(
        CompilerConfig {
            enabled_passes: vec!["semantic".into()],
            safety: false,
            ..Default::default()
        },
        1000,
    );
    assert_eq!(
        cc.compile("Do not change this condition.")
            .unwrap()
            .stats
            .passes_run,
        vec!["semantic"]
    );
}

#[test]
fn budget_selects_by_priority_but_emits_in_source_order() {
    use cc_lir::{ChunkFormat, StreamChunk};
    let chunks = [("first", 0.6), ("discard", 0.1), ("last", 0.9)]
        .into_iter()
        .map(|(content, priority)| StreamChunk {
            content: content.into(),
            tokens: 10,
            priority,
            format: ChunkFormat::PlainText,
            role: "user".into(),
            section: None,
        })
        .collect();
    let output = cc_backend::packer::pack(chunks, 20, &[]).unwrap();
    assert_eq!(
        output
            .chunks
            .iter()
            .map(|c| c.content.as_str())
            .collect::<Vec<_>>(),
        vec!["first", "last"]
    );
}

#[test]
fn changed_facts_and_order_reduce_quality_even_when_ids_survive() {
    use cc_mir::{GraphNode, GraphNodeId, TokenGraph};
    let mut before = TokenGraph::new();
    let id = before.add_node(GraphNode {
        id: GraphNodeId(0),
        content: "Alice must not pay Bob 50 dollars".into(),
        token_count: 10,
        priority: 1.0,
        classification: Default::default(),
        section: None,
        sources: vec![],
    });
    for changed in [
        "Alice must pay Bob 50 dollars",
        "Bob must not pay Alice 50 dollars",
        "Alice must not pay Bob 5 dollars",
    ] {
        let mut after = before.clone();
        after.get_node_mut(id).unwrap().content = changed.into();
        assert!(cc_middleend::estimate_quality(&before, &after) < 1.0);
    }
}

#[test]
fn similar_but_contradictory_facts_are_not_merged() {
    use cc_middleend::pass::Pass;
    use cc_mir::{GraphNode, GraphNodeId, TokenGraph};
    let mut graph = TokenGraph::new();
    for content in [
        "The service must accept requests within 50 ms.",
        "The service must not accept requests within 50 ms.",
        "The service must accept requests within 500 ms.",
    ] {
        graph.add_node(GraphNode {
            id: GraphNodeId(0),
            content: content.into(),
            token_count: 12,
            priority: 0.5,
            classification: Default::default(),
            section: None,
            sources: vec![],
        });
    }
    cc_middleend::NearDedupPass::new(0.1).run(&mut graph);
    assert_eq!(graph.node_count(), 3);
}

#[test]
fn markdown_fences_heading_depth_and_source_labels_survive_lowering() {
    let input =
        "# Title\n```python\n# not a heading\nprint(5)\n```\n### Limits\nNever exceed 5 mg.";
    let mut tree = cc_hir::SemanticTree::new();
    tree.add_child(cc_frontend::doc_parser::parse_document(
        input,
        Some("source-a"),
        cc_types::Classification {
            content_type: cc_types::ContentType::Documentation,
            ..Default::default()
        },
    ));
    let graph = cc_mir::lowering::lower(&tree);
    let output = cc_backend::BackEnd::new(1000, vec![]).emit(&graph).unwrap();
    assert_eq!(output.chunks.len(), 2);
    assert!(output.chunks[0]
        .content
        .contains("```python\n# not a heading\nprint(5)\n```"));
    assert!(output.chunks[1].content.starts_with("### Limits"));
    assert!(output
        .chunks
        .iter()
        .all(|c| c.section.as_deref() == Some("source-a")));
}

#[test]
fn repeated_conversation_turns_keep_chronology_and_recent_priority() {
    let mut tree = cc_hir::SemanticTree::new();
    tree.add_child(cc_frontend::conversation_parser::parse_conversation(
        "user: Go\nassistant: Wait\nuser: Go",
        Default::default(),
    ));
    let mut graph = cc_mir::lowering::lower(&tree);
    cc_middleend::MiddleEnd::default_o2(None).optimize(
        &mut graph,
        &CompilerConfig {
            level: OptLevel::O2,
            ..Default::default()
        },
    );
    let output = cc_backend::BackEnd::new(1000, vec![]).emit(&graph).unwrap();
    assert_eq!(
        output
            .chunks
            .iter()
            .map(|c| c.content.as_str())
            .collect::<Vec<_>>(),
        vec!["user: Go", "assistant: Wait", "user: Go"]
    );
    assert!(output.chunks[2].priority > output.chunks[0].priority);
}

#[test]
fn input_limit_is_checked_before_parsing_in_every_mode() {
    let cc = compiler(OptLevel::O2).with_max_input_bytes(4);
    assert!(cc.compile("too long").is_err());
    assert!(cc.compile_auto("too long", None, 1.0).is_err());
    assert!(cc.compile_with_manifest("too long").is_err());
}

#[test]
fn factual_qualifiers_survive_default_optimization() {
    let cases = [
        "The pump must not restart unless pressure falls below 5 kPa.",
        "Alice said the shipment arrived. Bob denied that it arrived.",
        "The rate was 5% in 2024 and 15% in 2025; it did not decrease.",
        "First close the valve. Then disconnect power. Finally open the cover.",
        "All users except administrators must renew before 2026-10-01.",
        "The result may be positive; it is not necessarily positive.",
        "Use 0.05 mg, not 0.5 mg. Repeat only if the operator approves.",
        "A owns B. B does not own A. Their names must not be swapped.",
        "Privacy policies on Android must preserve consent and cookie settings.",
    ];
    for input in cases {
        let result = compiler(OptLevel::O2).compile(input).unwrap();
        assert!(
            result.output.to_text().contains(input),
            "Lost source facts: {input}"
        );
        assert_eq!(result.stats.quality_score, 1.0);
    }
}

#[test]
fn explicit_quality_floor_applies_after_budget_packing() {
    let mut config = CompilerConfig {
        safety: false,
        ..Default::default()
    };
    config.constraints.min_quality = Some(1.0);
    config.constraints.token_ceiling = Some(1);
    let cc = ContextCompiler::new(config, 10_000);
    assert!(cc.compile("The backup must never be removed.").is_err());
}

#[test]
fn code_fence_in_source_cannot_close_the_output_wrapper() {
    let mut stream = cc_lir::TokenStream::from_text("example = '''\n```\nnot markdown\n'''\n");
    stream.chunks[0].format = cc_lir::ChunkFormat::CodeFence("python".into());
    let text = stream.to_text();
    assert!(text.starts_with("````python\n"));
    assert!(text.ends_with("\n````\n\n"));
    assert!(text.contains("\n```\nnot markdown\n"));
}
