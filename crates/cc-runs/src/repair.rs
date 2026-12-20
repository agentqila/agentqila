//! Repair of turn numbers stored before restart-safe numbering: the arithmetic only (the SQL lives in Python).
//!
//! The proxy used to restart a session's turn counter at 1 after every restart, so rows of different turns
//! share a `turn_seq`. The rows of a run are split into epochs by the proxy boots; epoch k's turns are shifted
//! by the highest shifted turn of the earlier epochs, so each epoch continues after the previous one.

/// One epoch of a run's rows and the shift to apply to it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EpochShift {
    /// Epoch start in unix ms: the boot that began it, or `i64::MIN` for rows before the first boot.
    pub start_ms: i64,
    /// Epoch end in unix ms (exclusive): the next boot, or `i64::MAX` for the last epoch.
    pub end_ms: i64,
    /// Added to every turn of the epoch (turn 0 maps to the offset itself: a continuation of the previous turn).
    pub offset: u32,
    /// Lowest stored turn of the epoch's rows.
    pub min_turn: u32,
    /// Highest stored turn of the epoch's rows.
    pub max_turn: u32,
}

impl EpochShift {
    /// Highest turn of the epoch after the shift.
    pub fn new_max_turn(&self) -> u32 {
        self.offset.saturating_add(self.max_turn)
    }
}

/// Plan the shifts for one run: `boots` are proxy start times (unix ms, any order), `rows` are
/// `(created_at ms, turn_seq)` of the run's rows (any order), `before_ms` limits the repair to epochs that
/// start before it. Only epochs that hold rows are listed, in time order, and only when the rows span more
/// than one epoch (a run inside a single epoch needs nothing). An epoch that already continues the numbering
/// (its lowest turn is at least 2 and at or above the maximum carried so far) gets offset 0. Epochs starting at or after `before_ms` are
/// not listed, but the offsets of the listed ones still account for every earlier epoch.
pub fn plan(boots: &[i64], rows: &[(i64, u32)], before_ms: i64) -> Vec<EpochShift> {
    let mut boots: Vec<i64> = boots.to_vec();
    boots.sort_unstable();
    boots.dedup();
    // epoch index = number of boots at or before the row's time; epoch 0 starts at -infinity.
    let mut spans: Vec<Option<(u32, u32)>> = vec![None; boots.len() + 1];
    for &(at, turn) in rows {
        let e = boots.partition_point(|&b| b <= at);
        spans[e] = Some(match spans[e] {
            Some((lo, hi)) => (lo.min(turn), hi.max(turn)),
            None => (turn, turn),
        });
    }
    if spans.iter().filter(|s| s.is_some()).count() < 2 {
        return Vec::new();
    }
    let mut out = Vec::new();
    let mut carried: u32 = 0;
    for (e, span) in spans.iter().enumerate() {
        let Some((min_turn, max_turn)) = *span else { continue };
        let start_ms = if e == 0 { i64::MIN } else { boots[e - 1] };
        let end_ms = boots.get(e).copied().unwrap_or(i64::MAX);
        // An epoch whose lowest turn (turn 0 counts) is already at or above the carried maximum was numbered by
        // the restart-safe tracker (it continues after the stored maximum): shifting it again would double count.
        // Old numbering only ever started at 0 or 1, hence the `>= 2`.
        let offset = if carried > 0 && min_turn >= carried && min_turn >= 2 { 0 } else { carried };
        let shift = EpochShift { start_ms, end_ms, offset, min_turn, max_turn };
        carried = carried.max(shift.new_max_turn());
        if start_ms < before_ms {
            out.push(shift);
        }
    }
    out
}

/// Plan the shifts still to apply for one run whose earlier repairs are recorded: `applied` lists
/// `(epoch start ms, offset)` of the epochs already shifted (`i64::MIN` for the epoch before the first boot).
/// The stored turns of those epochs are mapped back to the numbers as first stored (turn - offset, at least 0)
/// so later epochs are planned from the originals, then [`plan`] runs and the applied epochs are left out.
/// With no applied epochs this is [`plan`].
pub fn plan_unapplied(boots: &[i64], rows: &[(i64, u32)], before_ms: i64, applied: &[(i64, u32)]) -> Vec<EpochShift> {
    if applied.is_empty() {
        return plan(boots, rows, before_ms);
    }
    let mut sorted: Vec<i64> = boots.to_vec();
    sorted.sort_unstable();
    sorted.dedup();
    let offset_of = |start: i64| applied.iter().find(|(s, _)| *s == start).map_or(0, |(_, o)| *o);
    let originals: Vec<(i64, u32)> = rows
        .iter()
        .map(|&(at, turn)| {
            let e = sorted.partition_point(|&b| b <= at);
            let start = if e == 0 { i64::MIN } else { sorted[e - 1] };
            (at, turn.saturating_sub(offset_of(start)))
        })
        .collect();
    plan(&sorted, &originals, before_ms)
        .into_iter()
        .filter(|s| !applied.iter().any(|(start, _)| *start == s.start_ms))
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn rows(spans: &[(i64, u32)]) -> Vec<(i64, u32)> {
        // (epoch start ms, highest turn): one row per turn 0..=max at start + turn
        spans.iter().flat_map(|&(s, m)| (0..=m).map(move |t| (s + i64::from(t), t))).collect()
    }

    #[test]
    fn single_epoch_has_no_shifts() {
        assert!(plan(&[1000], &rows(&[(1000, 5)]), i64::MAX).is_empty());
        assert!(plan(&[], &rows(&[(0, 5)]), i64::MAX).is_empty());
    }

    #[test]
    fn empty_rows_have_no_shifts() {
        assert!(plan(&[1000, 2000], &[], i64::MAX).is_empty());
    }

    #[test]
    fn three_epochs_continue_after_each_other() {
        let r = rows(&[(1000, 4), (2000, 7), (3000, 2)]);
        let p = plan(&[1000, 2000, 3000], &r, i64::MAX);
        assert_eq!(p.iter().map(|s| s.offset).collect::<Vec<_>>(), vec![0, 4, 11]);
        assert_eq!(p[1].start_ms, 2000);
        assert_eq!(p[1].end_ms, 3000);
        assert_eq!((p[1].min_turn, p[1].max_turn, p[1].new_max_turn()), (0, 7, 11));
        assert_eq!((p[2].end_ms, p[2].new_max_turn()), (i64::MAX, 13));
    }

    #[test]
    fn rows_before_the_first_boot_form_the_first_epoch() {
        let mut r = rows(&[(10, 3)]);
        r.extend(rows(&[(1000, 2)]));
        let p = plan(&[1000], &r, i64::MAX);
        assert_eq!(p.len(), 2);
        assert_eq!((p[0].start_ms, p[0].end_ms, p[0].offset), (i64::MIN, 1000, 0));
        assert_eq!((p[1].start_ms, p[1].offset), (1000, 3));
    }

    #[test]
    fn unsorted_input_gives_the_same_plan() {
        let mut r = rows(&[(1000, 4), (2000, 7), (3000, 2)]);
        let sorted = plan(&[1000, 2000, 3000], &r, i64::MAX);
        r.reverse();
        assert_eq!(plan(&[3000, 1000, 2000, 2000], &r, i64::MAX), sorted);
    }

    #[test]
    fn epochs_at_or_after_before_are_untouched_but_counted() {
        let r = rows(&[(1000, 4), (2000, 7), (3000, 2)]);
        let p = plan(&[1000, 2000, 3000], &r, 3000);
        assert_eq!(p.iter().map(|s| s.offset).collect::<Vec<_>>(), vec![0, 4]);
        let p = plan(&[1000, 2000, 3000], &r, 2000);
        assert_eq!(p.iter().map(|s| s.offset).collect::<Vec<_>>(), vec![0]);
        assert!(plan(&[1000, 2000, 3000], &r, 1000).is_empty());
    }

    #[test]
    fn an_epoch_that_already_continues_the_numbering_keeps_offset_zero() {
        // repaired family (max 13), then a restart-safe boot that wrote turns 14-15
        let mut r = rows(&[(1000, 4), (2000, 7), (3000, 2)]);
        r.extend([(4000, 14), (4001, 15)]);
        let p = plan(&[1000, 2000, 3000, 4000], &r, i64::MAX);
        assert_eq!(p.iter().map(|s| s.offset).collect::<Vec<_>>(), vec![0, 4, 11, 0]);
        assert_eq!(p[3].new_max_turn(), 15);
        // exactly the carried maximum also counts as continuing; one below it is old numbering
        let p = plan(&[1000, 2000], &[(1000, 3), (2000, 3)], i64::MAX);
        assert_eq!(p[1].offset, 0);
        let p = plan(&[1000, 2000], &[(1000, 3), (2000, 2)], i64::MAX);
        assert_eq!(p[1].offset, 3);
    }

    #[test]
    fn old_numbering_starting_at_one_is_shifted_even_when_the_carried_maximum_is_one() {
        let p = plan(&[1000, 2000], &[(1000, 1), (2000, 1), (2001, 2)], i64::MAX);
        assert_eq!(p.iter().map(|s| s.offset).collect::<Vec<_>>(), vec![0, 1]);
    }

    #[test]
    fn old_numbering_starting_at_zero_or_one_is_still_shifted() {
        let p = plan(&[1000, 2000, 3000], &[(1000, 5), (2000, 0), (2001, 3), (3000, 1), (3001, 2)], i64::MAX);
        assert_eq!(p.iter().map(|s| s.offset).collect::<Vec<_>>(), vec![0, 5, 8]);
    }

    #[test]
    fn epoch_with_only_turn_zero_carries_the_offset() {
        let r = vec![(1000, 0), (1001, 3), (2000, 0), (3000, 0), (3001, 2)];
        let p = plan(&[1000, 2000, 3000], &r, i64::MAX);
        assert_eq!(p.iter().map(|s| s.offset).collect::<Vec<_>>(), vec![0, 3, 3]);
        assert_eq!(p[1].new_max_turn(), 3);
    }

    #[test]
    fn unapplied_plans_later_epochs_from_the_original_numbers() {
        let r = rows(&[(1000, 4), (2000, 7), (3000, 2), (4000, 1)]);
        let full = plan(&[1000, 2000, 3000, 4000], &r, i64::MAX);
        // The first three epochs were shifted by 0, 4, 11 and recorded; the stored rows now carry the new numbers.
        let applied = [(1000, 0), (2000, 4), (3000, 11)];
        let stored: Vec<(i64, u32)> = r
            .iter()
            .map(|&(at, t)| {
                // the fourth epoch (from 4000) is not repaired yet: its rows keep the old numbers
                let off = applied.iter().chain(&[(4000, 0)]).rev().find(|(s, _)| *s <= at).map_or(0, |(_, o)| *o);
                (at, t + off)
            })
            .collect();
        let p = plan_unapplied(&[4000, 1000, 2000, 3000], &stored, i64::MAX, &applied);
        assert_eq!(p, vec![full[3].clone()]);
        assert_eq!((p[0].start_ms, p[0].offset), (4000, 13));
        assert!(plan_unapplied(&[1000, 2000, 3000, 4000], &stored, 4000, &applied).is_empty());
    }

    #[test]
    fn unapplied_with_nothing_applied_is_plan_and_handles_the_pre_boot_epoch() {
        let r = rows(&[(1000, 4), (2000, 7)]);
        assert_eq!(plan_unapplied(&[1000, 2000], &r, i64::MAX, &[]), plan(&[1000, 2000], &r, i64::MAX));
        // Rows before the first boot (epoch start i64::MIN) recorded with offset 0, the next epoch shifted by 3.
        let stored = vec![(10, 3), (1000, 3), (1001, 5)];
        let p = plan_unapplied(&[1000, 2000], &[stored, vec![(2000, 1)]].concat(), i64::MAX, &[(i64::MIN, 0), (1000, 3)]);
        assert_eq!(p.iter().map(|s| (s.start_ms, s.offset)).collect::<Vec<_>>(), vec![(2000, 5)]);
        // A recorded offset larger than a stored turn maps that turn to 0, never below.
        let p = plan_unapplied(&[1000, 2000], &[(10, 2), (1000, 1), (2000, 0)], i64::MAX, &[(1000, 5)]);
        assert_eq!(p.iter().map(|s| (s.start_ms, s.min_turn)).collect::<Vec<_>>(), vec![(i64::MIN, 2), (2000, 0)]);
    }
}
