//! The per-item record (CR1): which parameters an item was first compiled with, and the digest of what was sent.
//!
//! A pin holds two keyed digests, a level, sentence positions and a time: no content. Encoding, version 1:
//!
//! ```text
//! u8 version (1) | u8 flags (bit 0: mask present; other bits 0) | u8 level (0..=3)
//! | item (16 bytes) | out (16 bytes) | at (u32 little-endian)
//! | if mask: varint count, varint first position, varint (position - previous) for each further position
//! ```
//!
//! Varints are LEB128 `u32`s in canonical (shortest) form. Decoding refuses unknown versions and flags, levels above
//! 3, masks that are not strictly increasing or overflow, masks longer than [`MAX_MASK_LEN`], non-canonical varints,
//! truncation and trailing bytes; it never panics and never allocates more than the input can describe.

use crate::digest::Digest;
use crate::Error;

/// The encoding version written by [`Pin::encode`].
pub const PIN_VERSION: u8 = 1;
/// The most sentence positions a pin's mask may hold.
pub const MAX_MASK_LEN: usize = 65_536;
/// The highest level (O3).
pub const MAX_LEVEL: u8 = 3;

pub(crate) const FLAG_MASK: u8 = 1;
pub(crate) const FIXED_LEN: usize = 3 + 16 + 16 + 4;

/// One item's checkpointed decision.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct Pin {
    /// The item digest ([`crate::item_digest`]).
    pub item: Digest,
    /// The level the item was first compiled at: 0..=3 for O0..O3.
    pub level: u8,
    /// The kept sentence positions when BM25 selection fired (strictly increasing), else `None`.
    pub mask: Option<Vec<u32>>,
    /// The digest of the bytes sent ([`crate::out_digest`]).
    pub out: Digest,
    /// When the pin was made, in seconds (the host's clock, Unix time).
    pub at: u32,
}

impl Pin {
    /// Check the invariants: level ≤ 3, mask strictly increasing and at most [`MAX_MASK_LEN`] long.
    pub fn validate(&self) -> Result<(), Error> {
        if self.level > MAX_LEVEL {
            return Err(Error::BadLevel);
        }
        if let Some(m) = &self.mask {
            if m.len() > MAX_MASK_LEN {
                return Err(Error::MaskTooLong);
            }
            if m.windows(2).any(|w| w[0] >= w[1]) {
                return Err(Error::BadMask);
            }
        }
        Ok(())
    }

    /// The compact binary encoding (module docs). Refuses a pin that fails [`Pin::validate`].
    pub fn encode(&self) -> Result<Vec<u8>, Error> {
        self.validate()?;
        let mask_len = self.mask.as_ref().map_or(0, |m| m.len());
        let mut out = Vec::with_capacity(FIXED_LEN + 5 + mask_len * 2);
        out.push(PIN_VERSION);
        out.push(if self.mask.is_some() { FLAG_MASK } else { 0 });
        out.push(self.level);
        out.extend_from_slice(&self.item);
        out.extend_from_slice(&self.out);
        out.extend_from_slice(&self.at.to_le_bytes());
        if let Some(m) = &self.mask {
            put_varint(&mut out, m.len() as u32);
            let mut prev = 0u32;
            for (i, &p) in m.iter().enumerate() {
                put_varint(&mut out, if i == 0 { p } else { p - prev });
                prev = p;
            }
        }
        Ok(out)
    }

    /// Decode one pin that fills `bytes` exactly (module docs for every refusal).
    pub fn decode(bytes: &[u8]) -> Result<Pin, Error> {
        let mut r = Reader { b: bytes, at: 0 };
        let version = r.byte()?;
        if version != PIN_VERSION {
            return Err(Error::BadVersion);
        }
        let flags = r.byte()?;
        if flags & !FLAG_MASK != 0 {
            return Err(Error::BadFlags);
        }
        let level = r.byte()?;
        if level > MAX_LEVEL {
            return Err(Error::BadLevel);
        }
        let item = r.digest()?;
        let out = r.digest()?;
        let at = u32::from_le_bytes(r.take(4)?.try_into().map_err(|_| Error::Truncated)?);
        let mask = if flags & FLAG_MASK != 0 {
            let n = r.varint()? as usize;
            if n > MAX_MASK_LEN {
                return Err(Error::MaskTooLong);
            }
            if n > r.remaining() {
                return Err(Error::Truncated);
            }
            let mut m = Vec::with_capacity(n);
            let mut prev = 0u32;
            for i in 0..n {
                let v = r.varint()?;
                let p = if i == 0 {
                    v
                } else {
                    if v == 0 {
                        return Err(Error::BadMask);
                    }
                    prev.checked_add(v).ok_or(Error::BadMask)?
                };
                m.push(p);
                prev = p;
            }
            Some(m)
        } else {
            None
        };
        if r.remaining() != 0 {
            return Err(Error::TrailingBytes);
        }
        Ok(Pin {
            item,
            level,
            mask,
            out,
            at,
        })
    }
}

fn put_varint(out: &mut Vec<u8>, mut v: u32) {
    while v >= 0x80 {
        out.push((v as u8) | 0x80);
        v >>= 7;
    }
    out.push(v as u8);
}

struct Reader<'a> {
    b: &'a [u8],
    at: usize,
}

impl<'a> Reader<'a> {
    fn remaining(&self) -> usize {
        self.b.len().saturating_sub(self.at)
    }

    fn take(&mut self, n: usize) -> Result<&'a [u8], Error> {
        let end = self.at.checked_add(n).ok_or(Error::Truncated)?;
        let s = self.b.get(self.at..end).ok_or(Error::Truncated)?;
        self.at = end;
        Ok(s)
    }

    fn byte(&mut self) -> Result<u8, Error> {
        Ok(self.take(1)?[0])
    }

    fn digest(&mut self) -> Result<Digest, Error> {
        let mut d = [0u8; 16];
        d.copy_from_slice(self.take(16)?);
        Ok(d)
    }

    /// A canonical LEB128 `u32`: at most 5 bytes, no bits above 32, no trailing zero continuation byte.
    fn varint(&mut self) -> Result<u32, Error> {
        let mut v: u64 = 0;
        for i in 0..5 {
            let b = self.byte()?;
            v |= u64::from(b & 0x7f) << (7 * i);
            if b & 0x80 == 0 {
                if i > 0 && b == 0 {
                    return Err(Error::BadVarint);
                }
                return u32::try_from(v).map_err(|_| Error::BadVarint);
            }
        }
        Err(Error::BadVarint)
    }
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

    #[test]
    fn round_trips() {
        for m in [
            None,
            Some(vec![]),
            Some(vec![0]),
            Some(vec![0, 1, 2, 200, 70_000, u32::MAX]),
        ] {
            let p = pin(m);
            let e = p.encode().unwrap();
            assert_eq!(Pin::decode(&e).unwrap(), p);
        }
    }

    #[test]
    fn mask_is_delta_varint_compact() {
        let p = pin(Some((0..1000).map(|i| i * 3).collect()));
        assert_eq!(p.encode().unwrap().len(), FIXED_LEN + 2 + 1000);
    }

    #[test]
    fn encode_refuses_invalid_pins() {
        let mut p = pin(None);
        p.level = 4;
        assert_eq!(p.encode(), Err(Error::BadLevel));
        assert_eq!(pin(Some(vec![3, 3])).encode(), Err(Error::BadMask));
        assert_eq!(pin(Some(vec![3, 2])).encode(), Err(Error::BadMask));
        assert_eq!(
            pin(Some(vec![0; MAX_MASK_LEN + 1])).encode(),
            Err(Error::MaskTooLong)
        );
    }

    #[test]
    fn decode_refuses_every_malformation() {
        let good = pin(Some(vec![1, 5])).encode().unwrap();
        let with = |i: usize, v: u8| {
            let mut b = good.clone();
            b[i] = v;
            b
        };
        assert_eq!(Pin::decode(&[]), Err(Error::Truncated));
        assert_eq!(Pin::decode(&with(0, 2)), Err(Error::BadVersion));
        assert_eq!(Pin::decode(&with(1, 3)), Err(Error::BadFlags));
        assert_eq!(Pin::decode(&with(2, 4)), Err(Error::BadLevel));
        assert_eq!(Pin::decode(&good[..good.len() - 1]), Err(Error::Truncated));
        assert_eq!(Pin::decode(&good[..20]), Err(Error::Truncated));
        let mut t = good.clone();
        t.push(0);
        assert_eq!(Pin::decode(&t), Err(Error::TrailingBytes));
        // Zero delta: positions [1, 1].
        let mut z = good.clone();
        let n = z.len();
        z[n - 1] = 0;
        assert_eq!(Pin::decode(&z), Err(Error::BadMask));
        // No mask flag but mask bytes follow.
        assert_eq!(Pin::decode(&with(1, 0)), Err(Error::TrailingBytes));
    }

    #[test]
    fn decode_refuses_bad_varints_overflow_and_huge_counts() {
        let head = pin(None).encode().unwrap();
        let mk = |tail: &[u8]| {
            let mut b = head.clone();
            b[1] = FLAG_MASK;
            b.extend_from_slice(tail);
            b
        };
        assert_eq!(Pin::decode(&mk(&[0x81, 0x00, 0x01])), Err(Error::BadVarint)); // overlong count
        assert_eq!(
            Pin::decode(&mk(&[0x01, 0xff, 0xff, 0xff, 0xff, 0x1f])),
            Err(Error::BadVarint)
        ); // > u32
        assert_eq!(
            Pin::decode(&mk(&[0x01, 0xff, 0xff, 0xff, 0xff, 0x80, 0x01])),
            Err(Error::BadVarint)
        ); // 6 bytes
        assert_eq!(
            Pin::decode(&mk(&[0x02, 0xff, 0xff, 0xff, 0xff, 0x0f, 0x01])),
            Err(Error::BadMask)
        ); // overflow
        assert_eq!(
            Pin::decode(&mk(&[0x81, 0x80, 0x04])),
            Err(Error::MaskTooLong)
        ); // count 65,537
        assert_eq!(Pin::decode(&mk(&[0xff, 0xff, 0x03])), Err(Error::Truncated)); // count beyond the input
        assert_eq!(Pin::decode(&mk(&[0x01])), Err(Error::Truncated));
    }

    #[test]
    fn decode_never_panics_on_arbitrary_bytes() {
        // A small deterministic fuzz: every prefix and single-byte mutation of a few encodings.
        let samples = [
            pin(None),
            pin(Some(vec![])),
            pin(Some(vec![0, 7, 300, 100_000])),
        ];
        let mut x: u32 = 2_463_534_242;
        for p in samples {
            let e = p.encode().unwrap();
            for cut in 0..=e.len() {
                let _ = Pin::decode(&e[..cut]);
            }
            for _ in 0..5_000 {
                x ^= x << 13;
                x ^= x >> 17;
                x ^= x << 5;
                let mut m = e.clone();
                let i = (x as usize) % m.len();
                m[i] = (x >> 8) as u8;
                if let Ok(d) = Pin::decode(&m) {
                    assert!(d.validate().is_ok());
                    assert_eq!(
                        d.encode().unwrap(),
                        m,
                        "decode accepted a non-canonical encoding"
                    );
                }
            }
        }
    }
}
