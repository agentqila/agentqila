//! Epoch keys: a per-workspace pseudonym key derived from the installation secret with HKDF-SHA256, rotated at UTC
//! calendar boundaries so pseudonyms stop being linkable across epochs. Pure; no I/O.
use crate::hmac::{hkdf_sha256, hmac_sha256, PSEUDONYM_HEX};
use crate::rules::Epoch;

const SALT: &[u8] = b"cc-telemetry/pseudonym/v1";

/// (year, month 1-12, day 1-31) of a count of days since 1970-01-01 (proleptic Gregorian).
fn civil_from_days(z: i64) -> (i64, u32, u32) {
    let z = z + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    let y = yoe + era * 400 + i64::from(m <= 2);
    (y, m, d)
}

fn is_leap(y: i64) -> bool {
    (y % 4 == 0 && y % 100 != 0) || y % 400 == 0
}

/// Whether ISO year `y` has 53 weeks.
fn has_53_weeks(y: i64) -> bool {
    let p = |y: i64| (y + y.div_euclid(4) - y.div_euclid(100) + y.div_euclid(400)).rem_euclid(7);
    p(y) == 4 || p(y - 1) == 3
}

/// (ISO year, ISO week 1-53) of a count of days since 1970-01-01.
fn iso_week(days: i64) -> (i64, i64) {
    let (y, m, d) = civil_from_days(days);
    const CUM: [i64; 12] = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334];
    let doy = CUM[(m - 1) as usize] + i64::from(d) + i64::from(m > 2 && is_leap(y));
    let wd = (days + 3).rem_euclid(7) + 1; // Monday = 1 (1970-01-01 was a Thursday)
    let w = (doy - wd + 10) / 7;
    if w < 1 {
        (y - 1, if has_53_weeks(y - 1) { 53 } else { 52 })
    } else if w == 53 && !has_53_weeks(y) {
        (y + 1, 1)
    } else {
        (y, w)
    }
}

/// The label of the epoch containing `at_ms` (UTC): day `d:YYYYMMDD`, ISO week `w:YYYYWww`, month `m:YYYYMM`, quarter
/// `q:YYYYQn`; `Epoch::None` gives `""`.
pub fn epoch_label(at_ms: u64, e: Epoch) -> String {
    let days = (at_ms / 86_400_000) as i64;
    match e {
        Epoch::None => String::new(),
        Epoch::Daily => {
            let (y, m, d) = civil_from_days(days);
            format!("d:{y:04}{m:02}{d:02}")
        }
        Epoch::Weekly => {
            let (y, w) = iso_week(days);
            format!("w:{y:04}W{w:02}")
        }
        Epoch::Monthly => {
            let (y, m, _) = civil_from_days(days);
            format!("m:{y:04}{m:02}")
        }
        Epoch::Quarterly => {
            let (y, m, _) = civil_from_days(days);
            format!("q:{y:04}Q{}", (m - 1) / 3 + 1)
        }
    }
}

/// The pseudonym key of one workspace in one epoch: HKDF-SHA256(install secret, info = u32 big-endian workspace length, workspace, label).
pub fn derive_key(install: &[u8; 32], workspace: &str, epoch_label: &str) -> [u8; 32] {
    let mut info = Vec::with_capacity(workspace.len() + epoch_label.len() + 4);
    info.extend_from_slice(&(workspace.len() as u32).to_be_bytes());
    info.extend_from_slice(workspace.as_bytes());
    info.extend_from_slice(epoch_label.as_bytes());
    let okm = hkdf_sha256(SALT, install, &info, 32);
    let mut key = [0u8; 32];
    key.copy_from_slice(&okm);
    key
}

/// The pseudonym of `value` for a workspace at time `at_ms`: 16 lowercase hex characters of
/// HMAC-SHA256(epoch key, value). Stable within an epoch, unlinkable across epochs and workspaces.
pub fn pseudonymize(install: &[u8; 32], workspace: &str, e: Epoch, at_ms: u64, value: &str) -> String {
    let key = derive_key(install, workspace, &epoch_label(at_ms, e));
    let mac = hmac_sha256(&key, value.as_bytes());
    mac.iter().map(|b| format!("{b:02x}")).collect::<String>()[..PSEUDONYM_HEX].to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    const INSTALL: [u8; 32] = [9u8; 32];
    const DAY: u64 = 86_400_000;

    /// Unix ms of a UTC date at 12:00.
    fn ms(y: i64, m: i64, d: i64) -> u64 {
        let (yy, mm) = if m <= 2 { (y - 1, m + 9) } else { (y, m - 3) };
        let era = yy.div_euclid(400);
        let yoe = yy - era * 400;
        let doy = (153 * mm + 2) / 5 + d - 1;
        let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
        ((era * 146_097 + doe - 719_468) as u64) * DAY + DAY / 2
    }

    #[test]
    fn same_value_same_epoch_same_pseudonym() {
        let a = pseudonymize(&INSTALL, "ws", Epoch::Daily, ms(2026, 11, 14), "alice");
        let b = pseudonymize(&INSTALL, "ws", Epoch::Daily, ms(2026, 11, 14) + 1000, "alice");
        assert_eq!(a, b);
        assert_eq!(a.len(), 16);
        assert!(a.bytes().all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase()));
        assert_ne!(a, pseudonymize(&INSTALL, "ws", Epoch::Daily, ms(2026, 11, 14), "bob"));
    }

    #[test]
    fn different_epoch_different_pseudonym() {
        let a = pseudonymize(&INSTALL, "ws", Epoch::Daily, ms(2026, 11, 14), "alice");
        let b = pseudonymize(&INSTALL, "ws", Epoch::Daily, ms(2026, 11, 15), "alice");
        assert_ne!(a, b);
    }

    #[test]
    fn different_workspace_different_pseudonym() {
        let a = pseudonymize(&INSTALL, "ws-a", Epoch::None, 0, "alice");
        let b = pseudonymize(&INSTALL, "ws-b", Epoch::None, 0, "alice");
        assert_ne!(a, b);
    }

    #[test]
    fn epoch_none_is_stable_forever() {
        let a = pseudonymize(&INSTALL, "ws", Epoch::None, ms(2026, 1, 1), "alice");
        let b = pseudonymize(&INSTALL, "ws", Epoch::None, ms(2031, 7, 9), "alice");
        assert_eq!(a, b);
        assert_eq!(epoch_label(ms(2026, 1, 1), Epoch::None), "");
    }

    #[test]
    fn labels_use_utc_calendar_boundaries() {
        let t = ms(2026, 11, 14);
        assert_eq!(epoch_label(t, Epoch::Daily), "d:20261114");
        assert_eq!(epoch_label(t, Epoch::Monthly), "m:202611");
        assert_eq!(epoch_label(t, Epoch::Quarterly), "q:2026Q4");
        assert_eq!(epoch_label(ms(2026, 3, 31), Epoch::Quarterly), "q:2026Q1");
        assert_eq!(epoch_label(ms(2026, 4, 1), Epoch::Quarterly), "q:2026Q2");
        assert_eq!(epoch_label(ms(2024, 2, 29), Epoch::Daily), "d:20240229");
        assert_eq!(epoch_label(DAY - 1, Epoch::Daily), "d:19700101");
        assert_eq!(epoch_label(DAY, Epoch::Daily), "d:19700102");
        assert_eq!(epoch_label(t, Epoch::Weekly), "w:2026W46");
    }

    #[test]
    fn iso_week_year_boundary() {
        // 2026 starts on a Thursday, so it has 53 ISO weeks and Fri 2027-01-01 still belongs to 2026W53.
        assert_eq!(epoch_label(ms(2026, 12, 31), Epoch::Weekly), "w:2026W53");
        assert_eq!(epoch_label(ms(2027, 1, 1), Epoch::Weekly), "w:2026W53");
        assert_eq!(epoch_label(ms(2027, 1, 3), Epoch::Weekly), "w:2026W53");
        assert_eq!(epoch_label(ms(2027, 1, 4), Epoch::Weekly), "w:2027W01");
        // 2024-12-30 (Monday) is already 2025W01; 2021-01-01 (Friday) is 2020W53.
        assert_eq!(epoch_label(ms(2024, 12, 30), Epoch::Weekly), "w:2025W01");
        assert_eq!(epoch_label(ms(2021, 1, 1), Epoch::Weekly), "w:2020W53");
        assert_eq!(epoch_label(ms(2026, 1, 1), Epoch::Weekly), "w:2026W01");
    }

    #[test]
    fn derived_differs_from_legacy_pseudonym() {
        let legacy = crate::hmac::pseudonym(&INSTALL, "alice");
        let derived = pseudonymize(&INSTALL, "ws", Epoch::None, 0, "alice");
        assert_ne!(legacy, derived);
        assert_ne!(derive_key(&INSTALL, "ws", ""), INSTALL);
    }

    #[test]
    fn workspace_and_label_boundary_is_unambiguous() {
        assert_ne!(derive_key(&INSTALL, "ws1", "d:2026"), derive_key(&INSTALL, "ws1d", ":2026"));
        assert_ne!(derive_key(&INSTALL, "ws1", "2026"), derive_key(&INSTALL, "ws12", "026"));
    }

    #[test]
    fn kinds_never_share_a_label() {
        let t = ms(2026, 11, 14);
        let labels: Vec<String> =
            [Epoch::Daily, Epoch::Weekly, Epoch::Monthly, Epoch::Quarterly].iter().map(|e| epoch_label(t, *e)).collect();
        for (i, a) in labels.iter().enumerate() {
            for b in &labels[i + 1..] {
                assert_ne!(a, b);
            }
        }
    }
}
