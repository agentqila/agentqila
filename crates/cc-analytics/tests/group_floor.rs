use cc_analytics::group_floor::{apply_floor, apply_floor_with, GroupRow, HIDDEN_KEY};
use std::collections::BTreeMap;

fn g(key: &str, people: u32, cost: f64, parent: Option<&str>) -> GroupRow {
    let mut values = BTreeMap::new();
    values.insert("cost".to_string(), cost);
    values.insert("calls".to_string(), cost * 2.0);
    GroupRow { key: key.into(), people, values, parent: parent.map(String::from) }
}
fn total(rows: &[GroupRow], k: &str) -> f64 {
    rows.iter().map(|r| r.values.get(k).copied().unwrap_or(0.0)).sum()
}
fn keys(rows: &[GroupRow]) -> Vec<&str> {
    rows.iter().map(|r| r.key.as_str()).collect()
}

#[test]
fn group_of_9_hidden_at_10() {
    let rows = [g("a", 40, 100.0, None), g("b", 20, 50.0, None), g("c", 9, 7.0, None), g("d", 3, 1.0, None)];
    let r = apply_floor(&rows, 10);
    assert!(!r.suppressed_all);
    assert_eq!(keys(&r.rows), vec!["a", "b"]);
    // c and d can overlap, so at most 9 people stand behind them: folded into the largest group, no remainder row
    assert_eq!(r.rows[0].values["cost"], 108.0);
    assert_eq!(r.hidden_keys, vec!["c", "d"]);
}

#[test]
fn merged_into_parent_of_25() {
    let rows = [g("team", 25, 100.0, None), g("sub", 4, 6.0, Some("team")), g("other", 30, 10.0, None)];
    let r = apply_floor(&rows, 10);
    assert_eq!(keys(&r.rows), vec!["other", "team"]);
    assert_eq!(r.rows[1].values["cost"], 106.0);
}

#[test]
fn parent_also_below_min_hidden_entirely() {
    let rows = [g("big", 50, 10.0, None), g("big2", 40, 10.0, None), g("p", 8, 5.0, None), g("c", 3, 2.0, Some("p"))];
    let r = apply_floor(&rows, 10);
    assert_eq!(keys(&r.rows), vec!["big", "big2"]);
    // parent and child both hidden (child not merged into a hidden parent); at most 8 people, so folded into "big"
    assert_eq!(r.rows[0].values["cost"], 17.0);
    assert_eq!(r.hidden_keys, vec!["c", "p"]);
}

#[test]
fn totals_add_up_with_hidden_row() {
    let rows = [g("a", 40, 100.5, None), g("b", 20, 50.25, None), g("c", 9, 7.0, None), g("d", 5, 3.0, None), g("e", 2, 1.0, Some("a"))];
    for min in [2, 5, 10, 30] {
        let r = apply_floor(&rows, min);
        if !r.suppressed_all {
            for k in ["cost", "calls"] {
                assert!((total(&r.rows, k) - total(&rows, k)).abs() < 1e-9, "min {min} key {k}");
            }
        }
    }
}

#[test]
fn remainder_below_min_not_exposed() {
    // two small groups of 4 and 3 people: the remainder would cover 7 < 10 people, so no (hidden) row is shown
    let rows = [g("a", 50, 100.0, None), g("b", 30, 50.0, None), g("c", 4, 4.0, None), g("d", 3, 3.0, None)];
    let r = apply_floor(&rows, 10);
    assert!(r.rows.iter().all(|x| x.key != HIDDEN_KEY));
    assert_eq!(keys(&r.rows), vec!["a", "b"]);
    assert_eq!(r.rows[0].values["cost"], 107.0); // folded into the largest visible group
    assert_eq!(total(&r.rows, "cost"), 157.0);
}

#[test]
fn one_hidden_group_is_not_recoverable_by_subtraction() {
    let rows = [g("a", 50, 100.0, None), g("b", 12, 40.0, None), g("c", 9, 7.0, None)];
    let t = total(&rows, "cost"); // an observer knows the grand total T
    let r = apply_floor(&rows, 10);
    let v: f64 = r.rows.iter().filter(|x| x.key != HIDDEN_KEY).map(|x| x.values["cost"]).sum();
    let h = r.rows.iter().find(|x| x.key == HIDDEN_KEY).expect("remainder row");
    // T - V equals the hidden row, and it is not group c's amount alone: it also holds group b
    assert_eq!(t - v, h.values["cost"]);
    assert_ne!(t - v, 7.0);
    assert_eq!(h.values["cost"], 47.0);
    assert!(h.people >= 10, "the remainder covers at least min people");
    assert_eq!(keys(&r.rows), vec!["a", "(hidden)"]);
}

#[test]
fn min_two_edge() {
    let rows = [g("a", 2, 1.0, None), g("b", 1, 1.0, None), g("c", 3, 1.0, None)];
    let r = apply_floor(&rows, 2);
    // b (1 person) is the single hidden group, so the smallest visible (a) goes with it
    assert_eq!(keys(&r.rows), vec!["c", "(hidden)"]);
}

#[test]
fn min_below_two_is_two() {
    let rows = [g("a", 30, 1.0, None), g("b", 20, 1.0, None), g("one", 1, 1.0, None), g("one2", 1, 1.0, None)];
    for min in [0, 1] {
        let r = apply_floor(&rows, min);
        assert!(!keys(&r.rows).contains(&"one"));
        assert_eq!(r, apply_floor(&rows, 2));
    }
}

#[test]
fn empty_input() {
    let r = apply_floor(&[], 10);
    assert!(r.rows.is_empty() && !r.suppressed_all);
}

#[test]
fn single_group_below_min() {
    let r = apply_floor(&[g("a", 4, 1.0, None)], 10);
    assert!(r.rows.is_empty() && r.suppressed_all);
}

#[test]
fn deterministic_order() {
    let a = [g("z", 20, 1.0, None), g("m", 20, 1.0, None), g("a", 20, 1.0, None), g("x", 3, 1.0, None), g("y", 3, 1.0, None)];
    let mut b = a.to_vec();
    b.reverse();
    let (ra, rb) = (apply_floor(&a, 10), apply_floor(&b, 10));
    assert_eq!(ra, rb);
    assert_eq!(keys(&ra.rows), vec!["a", "m", "z"]);
}

#[test]
fn overlapping_hidden_groups_are_not_summed() {
    // X=4, Y=3, Z=3 may be the same 4 people: 10 by sum, only 4 by max
    let rows = [g("a", 50, 100.0, None), g("b", 30, 50.0, None), g("x", 4, 1.0, None), g("y", 3, 1.0, None), g("z", 3, 1.0, None)];
    let r = apply_floor(&rows, 10);
    assert!(r.rows.iter().all(|x| x.key != HIDDEN_KEY));
    assert_eq!(r.rows[0].values["cost"], 103.0);
    // the caller counted 10 distinct people for x,y,z: now the remainder may be shown
    let r = apply_floor_with(&rows, 10, Some(10));
    let h = r.rows.iter().find(|x| x.key == HIDDEN_KEY).expect("remainder shown");
    assert_eq!((h.people, h.values["cost"]), (10, 3.0));
    assert_eq!(r.hidden_keys, vec!["x", "y", "z"]);
}

#[test]
fn remainder_people_is_bounded_by_max_and_sum() {
    let rows = [g("a", 50, 100.0, None), g("b", 30, 50.0, None), g("x", 6, 1.0, None), g("y", 6, 1.0, None), g("z", 6, 1.0, None)];
    // below the max (6): ignored -> max 6 < 10, folded
    assert!(apply_floor_with(&rows, 10, Some(2)).rows.iter().all(|x| x.key != HIDDEN_KEY));
    // above the sum (18): ignored (never raised above the sum), max 6 < 10, folded
    assert!(apply_floor_with(&rows, 10, Some(500)).rows.iter().all(|x| x.key != HIDDEN_KEY));
    // within [max, sum]: used
    let r = apply_floor_with(&rows, 10, Some(12));
    assert_eq!(r.rows.iter().find(|x| x.key == HIDDEN_KEY).unwrap().people, 12);
}

#[test]
fn duplicate_key_rows_use_max_not_sum() {
    let rows = [g("a", 6, 1.0, None), g("a", 6, 2.0, None), g("b", 30, 5.0, None)];
    let r = apply_floor(&rows, 10); // two rows of 6 are not 12 people
    assert_eq!(keys(&r.rows), vec!["b"]);
    let rows = [g("a", 12, 1.0, None), g("a", 11, 2.0, None), g("b", 30, 5.0, None)];
    let r = apply_floor(&rows, 10);
    let a = r.rows.iter().find(|x| x.key == "a").unwrap();
    assert_eq!((a.people, a.values["cost"]), (12, 3.0));
}

#[test]
fn boundaries_min_minus_one_and_min() {
    for min in [10u32, 30] {
        let rows = [g("big", 100, 1.0, None), g("big2", 90, 1.0, None), g("edge", min, 1.0, None), g("below", min - 1, 1.0, None)];
        let r = apply_floor(&rows, min);
        assert!(!keys(&r.rows).contains(&"below"), "min {min}");
        // one hidden group, so the smallest visible (edge) goes with it; remainder = max(min, min-1) = min, shown
        assert_eq!(r.hidden_keys, vec!["below", "edge"], "min {min}");
        assert_eq!(r.rows.last().unwrap().people, min);
        let rows = [g("big", 100, 1.0, None), g("big2", 90, 1.0, None), g("edge", min, 1.0, None), g("e2", min, 1.0, None)];
        assert_eq!(keys(&apply_floor(&rows, min).rows), vec!["big", "big2", "e2", "edge"], "min {min}");
    }
}

#[test]
fn parent_merge_does_not_double_count_and_takes_max_people() {
    let rows = [g("team", 25, 100.0, None), g("sub", 4, 6.0, Some("team")), g("sub2", 9, 3.0, Some("team")), g("o", 30, 1.0, None)];
    let r = apply_floor(&rows, 10);
    let t = r.rows.iter().find(|x| x.key == "team").unwrap();
    assert_eq!(t.values["cost"], 109.0);
    assert_eq!(t.people, 25); // max(25, 4, 9)
    assert_eq!(total(&r.rows, "cost"), total(&rows, "cost"));
}

#[test]
fn parent_cycles_self_and_missing_parent_do_not_panic() {
    let rows = [
        g("big", 50, 1.0, None),
        g("big2", 40, 1.0, None),
        g("a", 3, 1.0, Some("b")),
        g("b", 3, 1.0, Some("a")),
        g("s", 3, 1.0, Some("s")),
        g("m", 3, 1.0, Some("ghost")),
    ];
    let r = apply_floor(&rows, 10);
    assert!(!r.suppressed_all);
    assert_eq!(total(&r.rows, "cost"), total(&rows, "cost"));
    assert_eq!(r.hidden_keys, vec!["a", "b", "m", "s"]);
}

#[test]
fn people_overflow_and_nonfinite_sums_fail_closed() {
    let rows = [g("a", u32::MAX, 1.0, None), g("a", u32::MAX, 1.0, None), g("b", u32::MAX, 1.0, None), g("c", u32::MAX - 1, 1.0, None), g("d", 1, 1.0, None)];
    let r = apply_floor(&rows, 10); // no u32 overflow panic
    assert!(!r.suppressed_all);
    let big = [g("a", 50, f64::MAX, None), g("a", 50, f64::MAX, None), g("b", 50, 1.0, None)];
    let r = apply_floor(&big, 10);
    assert!(r.suppressed_all && r.rows.is_empty());
}

#[test]
fn folded_into_names_where_each_hidden_group_went() {
    // remainder row shown: every hidden group maps to "(hidden)"
    let r = apply_floor_with(&[g("a", 12, 10.0, None), g("b", 12, 5.0, None), g("x", 6, 1.0, None), g("y", 6, 2.0, None)], 10, Some(11));
    assert_eq!(r.folded_into.get("x").map(String::as_str), Some(HIDDEN_KEY));
    assert_eq!(r.folded_into.len(), 2);
    // remainder below the floor folded into the largest visible group
    let r = apply_floor(&[g("a", 20, 10.0, None), g("b", 12, 5.0, None), g("x", 1, 1.0, None), g("y", 1, 2.0, None)], 10);
    assert!(!r.rows.iter().any(|x| x.key == HIDDEN_KEY));
    assert_eq!(r.folded_into.get("x").map(String::as_str), Some("a"));
    // child merged into a visible parent
    let r = apply_floor(&[g("p", 25, 10.0, None), g("c", 3, 1.0, Some("p"))], 10);
    assert_eq!(r.folded_into.get("c").map(String::as_str), Some("p"));
    assert!(!r.folded_into.contains_key("p"));
}
