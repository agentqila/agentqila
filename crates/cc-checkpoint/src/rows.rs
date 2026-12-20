//! Rows for a database store (shared mode, Postgres): the column values of a conversation and its pins, and the
//! checks a host's read goes through before anything reaches the book. No I/O: the host runs the SQL and passes the
//! column values in.
//!
//! Columns are what a [`Pin`] holds, one per field: `item` (16 bytes), `level` (0..=3), `mask` (`NULL`, or the
//! pin encoding's mask section: canonical LEB128 count, first position, then deltas), `out` (16 bytes) and `at`
//! (Unix seconds). A conversation row holds the workspace id, the scope id, the compat fingerprint and two times.
//! Nothing is content (plan CR2).
//!
//! [`decode_conversation`] is the read path's verification: the row must be the conversation the host asked for
//! (scope id and workspace, so a row moved to another conversation or workspace is refused as a whole), every
//! value must be in range, and every pin must decode as strictly as [`Pin::decode`] does (a bad pin is skipped and
//! counted). What survives is still only a set of parameters: the compiler verifies each against its keyed output
//! digest before use (CR3).

use crate::compat::{validate_workspace, Compat, ScopeHeader};
use crate::digest::Digest;
use crate::pin::{Pin, FIXED_LEN, FLAG_MASK, PIN_VERSION};
use crate::Error;

/// One pin as column values.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PinRow {
    /// The item digest (16 bytes).
    pub item: Vec<u8>,
    /// The level, 0..=3.
    pub level: i64,
    /// The mask section of the pin encoding, or `None` when the pin recorded no selection.
    pub mask: Option<Vec<u8>>,
    /// The out digest (16 bytes).
    pub out: Vec<u8>,
    /// When the pin was made, Unix seconds.
    pub at: i64,
}

/// One conversation row as column values.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConversationRow {
    /// The workspace id.
    pub workspace: String,
    /// The scope id (16 bytes).
    pub scope_id: Vec<u8>,
    /// The compat fingerprint (16 bytes).
    pub compat: Vec<u8>,
    /// The conversation's last request, Unix seconds.
    pub last_used: i64,
    /// When its pins expire, Unix seconds.
    pub expires: i64,
}

/// A verified conversation: its header, its valid pins, and how many pin rows were skipped as invalid.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Decoded {
    /// The header to load under.
    pub header: ScopeHeader,
    /// The pins that decoded.
    pub pins: Vec<Pin>,
    /// Pin rows refused (bad digest length, level, mask or time).
    pub invalid: usize,
}

/// The column values of `pin` (refuses a pin that fails [`Pin::validate`]).
pub fn pin_to_row(pin: &Pin) -> Result<PinRow, Error> {
    let enc = pin.encode()?;
    Ok(PinRow {
        item: pin.item.to_vec(),
        level: i64::from(pin.level),
        mask: pin.mask.as_ref().map(|_| enc[FIXED_LEN..].to_vec()),
        out: pin.out.to_vec(),
        at: i64::from(pin.at),
    })
}

fn digest(b: &[u8]) -> Result<Digest, Error> {
    b.try_into().map_err(|_| Error::BadDigest)
}

fn secs(v: i64) -> Result<u32, Error> {
    u32::try_from(v).map_err(|_| Error::BadRow)
}

/// A pin from its column values, refusing exactly what [`Pin::decode`] refuses (and a digest that is not 16 bytes, a
/// level or time out of range).
pub fn pin_from_row(row: &PinRow) -> Result<Pin, Error> {
    let level = u8::try_from(row.level).map_err(|_| Error::BadLevel)?;
    let mut buf = Vec::with_capacity(FIXED_LEN + row.mask.as_ref().map_or(0, Vec::len));
    buf.push(PIN_VERSION);
    buf.push(if row.mask.is_some() { FLAG_MASK } else { 0 });
    buf.push(level);
    buf.extend_from_slice(&digest(&row.item)?);
    buf.extend_from_slice(&digest(&row.out)?);
    buf.extend_from_slice(&secs(row.at)?.to_le_bytes());
    if let Some(m) = &row.mask {
        buf.extend_from_slice(m);
    }
    Pin::decode(&buf)
}

/// Verify a conversation read for (`scope_id`, `workspace`) and decode its pins. Refuses the whole conversation
/// ([`Error::RowMismatch`]) when the row names another scope id or workspace, and ([`Error::BadRow`],
/// [`Error::BadDigest`], [`Error::BadWorkspace`]) when a header value is malformed. Invalid pins are skipped and
/// counted. Compat and expiry are the book's checks ([`crate::PinBook::load`]).
pub fn decode_conversation(
    scope_id: &Digest,
    workspace: &str,
    row: &ConversationRow,
    pins: &[PinRow],
) -> Result<Decoded, Error> {
    validate_workspace(&row.workspace)?;
    if row.scope_id.as_slice() != scope_id.as_slice() || row.workspace != workspace {
        return Err(Error::RowMismatch);
    }
    let header = ScopeHeader {
        scope_id: *scope_id,
        workspace: row.workspace.clone(),
        compat: Compat(digest(&row.compat)?),
        last_used: secs(row.last_used)?,
        expires: secs(row.expires)?,
    };
    let mut out = Vec::with_capacity(pins.len());
    let mut invalid = 0;
    for p in pins {
        match pin_from_row(p) {
            Ok(pin) => out.push(pin),
            Err(_) => invalid += 1,
        }
    }
    Ok(Decoded {
        header,
        pins: out,
        invalid,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pin(mask: Option<Vec<u32>>) -> Pin {
        Pin {
            item: [0xaa; 16],
            level: 2,
            mask,
            out: [0xbb; 16],
            at: 1_790_000_000,
        }
    }

    fn conv() -> ConversationRow {
        ConversationRow {
            workspace: "ws_a".into(),
            scope_id: vec![7; 16],
            compat: vec![9; 16],
            last_used: 1_790_000_000,
            expires: 1_790_007_200,
        }
    }

    #[test]
    fn pins_round_trip_through_columns() {
        for m in [
            None,
            Some(vec![]),
            Some(vec![0]),
            Some(vec![3, 9, 200, 70_000, u32::MAX]),
        ] {
            let p = pin(m);
            let r = pin_to_row(&p).unwrap();
            assert_eq!(r.item, vec![0xaa; 16]);
            assert_eq!(r.out, vec![0xbb; 16]);
            assert_eq!(r.level, 2);
            assert_eq!(r.mask.is_some(), p.mask.is_some());
            assert_eq!(pin_from_row(&r).unwrap(), p);
        }
        // the mask column is the compact delta encoding
        let r = pin_to_row(&pin(Some(vec![1, 2, 3]))).unwrap();
        assert_eq!(r.mask, Some(vec![3, 1, 1, 1]));
    }

    #[test]
    fn invalid_columns_are_refused() {
        let good = pin_to_row(&pin(Some(vec![1, 5]))).unwrap();
        let cases: Vec<(PinRow, Error)> = vec![
            (
                PinRow {
                    item: vec![1; 15],
                    ..good.clone()
                },
                Error::BadDigest,
            ),
            (
                PinRow {
                    out: vec![1; 17],
                    ..good.clone()
                },
                Error::BadDigest,
            ),
            (
                PinRow {
                    level: 4,
                    ..good.clone()
                },
                Error::BadLevel,
            ),
            (
                PinRow {
                    level: -1,
                    ..good.clone()
                },
                Error::BadLevel,
            ),
            (
                PinRow {
                    level: 259,
                    ..good.clone()
                },
                Error::BadLevel,
            ),
            (
                PinRow {
                    at: -1,
                    ..good.clone()
                },
                Error::BadRow,
            ),
            (
                PinRow {
                    at: 1 << 33,
                    ..good.clone()
                },
                Error::BadRow,
            ),
            (
                PinRow {
                    mask: Some(vec![2, 5, 0]),
                    ..good.clone()
                },
                Error::BadMask,
            ),
            (
                PinRow {
                    mask: Some(vec![2, 5]),
                    ..good.clone()
                },
                Error::Truncated,
            ),
            (
                PinRow {
                    mask: Some(vec![1, 5, 0]),
                    ..good.clone()
                },
                Error::TrailingBytes,
            ),
            (
                PinRow {
                    mask: Some(vec![1, 0x85, 0x00]),
                    ..good.clone()
                },
                Error::BadVarint,
            ),
            (
                PinRow {
                    mask: Some(vec![]),
                    ..good.clone()
                },
                Error::Truncated,
            ),
        ];
        for (row, err) in cases {
            assert_eq!(pin_from_row(&row), Err(err), "{row:?}");
        }
    }

    #[test]
    fn a_conversation_is_verified_against_what_was_asked_for() {
        let rows = vec![
            pin_to_row(&pin(None)).unwrap(),
            PinRow {
                level: 9,
                ..pin_to_row(&pin(None)).unwrap()
            },
        ];
        let d = decode_conversation(&[7; 16], "ws_a", &conv(), &rows).unwrap();
        assert_eq!(d.pins, vec![pin(None)]);
        assert_eq!(d.invalid, 1);
        assert_eq!(d.header.compat, Compat([9; 16]));
        assert_eq!(
            (d.header.last_used, d.header.expires),
            (1_790_000_000, 1_790_007_200)
        );
        // another conversation's or workspace's row is refused whole
        assert_eq!(
            decode_conversation(&[8; 16], "ws_a", &conv(), &rows),
            Err(Error::RowMismatch)
        );
        assert_eq!(
            decode_conversation(&[7; 16], "ws_b", &conv(), &rows),
            Err(Error::RowMismatch)
        );
        let bad =
            |c: ConversationRow| decode_conversation(&[7; 16], &c.workspace.clone(), &c, &rows);
        assert_eq!(
            bad(ConversationRow {
                compat: vec![1; 3],
                ..conv()
            }),
            Err(Error::BadDigest)
        );
        assert_eq!(
            bad(ConversationRow {
                last_used: -5,
                ..conv()
            }),
            Err(Error::BadRow)
        );
        assert_eq!(
            bad(ConversationRow {
                expires: i64::MAX,
                ..conv()
            }),
            Err(Error::BadRow)
        );
        assert_eq!(
            bad(ConversationRow {
                workspace: "a\u{1}".into(),
                ..conv()
            }),
            Err(Error::BadWorkspace)
        );
    }
}
