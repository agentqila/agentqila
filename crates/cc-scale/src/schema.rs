//! The schema version decision at start-up: what a process must do given the version the database records and the
//! version this build knows.
//!
//! The database records one integer per applied step in `cc_schema_version`; version 1 is the baseline (everything
//! the create-if-not-exists start-up path builds). The host reads the highest recorded version under the schema
//! advisory lock and asks here, so k replicas starting together reach the same answer one after another:
//! - the database is **newer** than the code: [`Action::RefuseNewer`], always (rollback protection: an older build
//!   never writes to a schema it does not know; there are no down-migrations);
//! - equal: [`Action::Ok`], unless the recorded baseline was built from other DDL sources than this build's
//!   (`baseline_current` false): then [`Action::Baseline`] with nothing pending (re-apply the idempotent baseline and
//!   record its checksum) when the process may run DDL, else [`Action::RefuseStale`];
//! - no version recorded: [`Action::Baseline`] when the process may run DDL (`auto_migrate`), else
//!   [`Action::RefuseMissing`];
//! - older: [`Action::Migrate`] when the process may run DDL, else [`Action::RefuseStale`].
//!
//! `pending` lists the versions to record, in order (the baseline is 1). Pure and total; a version below 1 or above
//! [`MAX_VERSION`] is [`Error::BadInput`] (the host refuses to start).
use crate::Error;
use serde::{Deserialize, Serialize};

/// The baseline version: the schema the create-if-not-exists start-up path builds.
pub const BASELINE: i64 = 1;
/// The highest version accepted (bounds the pending list).
pub const MAX_VERSION: i64 = 100_000;

/// The facts the host read.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Inputs {
    /// The highest version recorded in the database; `None` (null): the version table is absent or empty.
    pub db_version: Option<i64>,
    /// The highest version this build knows (the baseline plus its registered migrations).
    pub code_version: i64,
    /// This process may run DDL now (auto-migrate at start-up, or the explicit `migrate --apply`).
    pub auto_migrate: bool,
    /// The recorded baseline checksum equals this build's (default true; ignored when no version is recorded).
    #[serde(default = "yes")]
    pub baseline_current: bool,
}

fn yes() -> bool {
    true
}

/// What the host must do.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Action {
    /// The database is at this build's version: start.
    Ok,
    /// No version is recorded: build the baseline, record it, then apply the rest of `pending`.
    Baseline,
    /// Apply and record `pending`, in order.
    Migrate,
    /// The database is newer than this build: do not start.
    RefuseNewer,
    /// No version is recorded and this process may not run DDL: do not start (run the migrate command).
    RefuseMissing,
    /// The database is older and this process may not run DDL: do not start (run the migrate command).
    RefuseStale,
}

/// The decision.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Plan {
    /// What to do.
    pub action: Action,
    /// The version the database records (null: none).
    pub from: Option<i64>,
    /// The version this build knows.
    pub to: i64,
    /// The versions to record, in order; empty unless the action is `baseline` or `migrate` (for a refusal that a
    /// migrate run would fix, the versions that run would record).
    pub pending: Vec<i64>,
}

fn valid(v: i64) -> bool {
    (BASELINE..=MAX_VERSION).contains(&v)
}

/// The decision (see the module docs).
pub fn plan(i: &Inputs) -> Result<Plan, Error> {
    if !valid(i.code_version) || i.db_version.is_some_and(|v| !valid(v)) {
        return Err(Error::BadInput);
    }
    let to = i.code_version;
    let (action, pending): (Action, Vec<i64>) = match i.db_version {
        Some(db) if db > to => (Action::RefuseNewer, Vec::new()),
        Some(db) if db == to && i.baseline_current => (Action::Ok, Vec::new()),
        Some(db) if db == to => (if i.auto_migrate { Action::Baseline } else { Action::RefuseStale }, Vec::new()),
        Some(db) => (if i.auto_migrate { Action::Migrate } else { Action::RefuseStale }, (db + 1..=to).collect()),
        None => (if i.auto_migrate { Action::Baseline } else { Action::RefuseMissing }, (BASELINE..=to).collect()),
    };
    Ok(Plan { action, from: i.db_version, to, pending })
}

/// A migrations registry is usable when its versions are exactly `2, 3, ..., n` in order (no gap, no repeat, none at
/// or below the baseline). An empty registry is valid.
pub fn registry_ok(versions: &[i64]) -> bool {
    versions.len() < MAX_VERSION as usize
        && versions.iter().enumerate().all(|(n, v)| *v == BASELINE + 1 + n as i64)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn p(db: Option<i64>, code: i64, auto: bool) -> Plan {
        plan(&Inputs { db_version: db, code_version: code, auto_migrate: auto, baseline_current: true }).unwrap()
    }

    #[test]
    fn equal_versions_start() {
        for auto in [true, false] {
            let out = p(Some(3), 3, auto);
            assert_eq!((out.action, out.pending.len()), (Action::Ok, 0));
        }
    }

    #[test]
    fn a_newer_database_is_refused_even_when_ddl_is_allowed() {
        for auto in [true, false] {
            let out = p(Some(4), 3, auto);
            assert_eq!(out.action, Action::RefuseNewer);
            assert!(out.pending.is_empty());
            assert_eq!((out.from, out.to), (Some(4), 3));
        }
    }

    #[test]
    fn no_recorded_version_is_the_baseline_or_a_refusal() {
        let out = p(None, 1, true);
        assert_eq!((out.action, out.pending.clone()), (Action::Baseline, vec![1]));
        let out = p(None, 3, true);
        assert_eq!((out.action, out.pending.clone()), (Action::Baseline, vec![1, 2, 3]));
        let out = p(None, 3, false);
        assert_eq!((out.action, out.pending), (Action::RefuseMissing, vec![1, 2, 3]));
    }

    #[test]
    fn an_older_database_migrates_or_is_refused() {
        let out = p(Some(1), 3, true);
        assert_eq!((out.action, out.pending), (Action::Migrate, vec![2, 3]));
        let out = p(Some(2), 3, false);
        assert_eq!((out.action, out.pending), (Action::RefuseStale, vec![3]));
    }

    #[test]
    fn versions_out_of_range_are_bad_input() {
        for (db, code) in [(None, 0), (Some(0), 1), (Some(-1), 1), (None, MAX_VERSION + 1), (Some(MAX_VERSION + 1), 1)] {
            let i = Inputs { db_version: db, code_version: code, auto_migrate: true, baseline_current: true };
            assert_eq!(plan(&i), Err(Error::BadInput));
        }
    }

    #[test]
    fn a_baseline_built_from_other_sources_is_reapplied_or_refused() {
        let i = |auto, db| Inputs { db_version: Some(db), code_version: 2, auto_migrate: auto, baseline_current: false };
        let out = plan(&i(true, 2)).unwrap();
        assert_eq!((out.action, out.pending.len()), (Action::Baseline, 0));
        assert_eq!(plan(&i(false, 2)).unwrap().action, Action::RefuseStale);
        // a version difference decides first
        assert_eq!(plan(&i(true, 1)).unwrap().action, Action::Migrate);
        assert_eq!(plan(&i(true, 3)).unwrap().action, Action::RefuseNewer);
    }

    #[test]
    fn the_registry_is_contiguous_from_two() {
        assert!(registry_ok(&[]));
        assert!(registry_ok(&[2]));
        assert!(registry_ok(&[2, 3, 4]));
        for bad in [&[1][..], &[3], &[2, 4], &[2, 2], &[3, 2]] {
            assert!(!registry_ok(bad));
        }
    }

    #[test]
    fn the_plan_prints_snake_case_actions() {
        let text = serde_json::to_string(&p(None, 1, false)).unwrap();
        assert_eq!(text, r#"{"action":"refuse_missing","from":null,"to":1,"pending":[1]}"#);
    }
}
