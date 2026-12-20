//! The RSA public key of an X.509 certificate (DER), read without a certificate library.
//!
//! The IdP certificate is a pin, not a chain: only the subject public key is taken. Validity dates are not checked
//! (identity providers routinely keep signing with an expired self-signed certificate; the admin chose this one).
//! Anything but an `rsaEncryption` key of 2048 to 8192 bits is refused.

/// An RSA public key, big-endian without leading zero bytes.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RsaKey {
    /// Modulus.
    pub n: Vec<u8>,
    /// Public exponent.
    pub e: Vec<u8>,
}

struct Der<'a>(&'a [u8]);

impl<'a> Der<'a> {
    /// `(tag, content)` of the next element, advancing past it.
    fn next(&mut self) -> Option<(u8, &'a [u8])> {
        let b = self.0;
        let tag = *b.first()?;
        let l0 = *b.get(1)? as usize;
        let (len, hdr) = if l0 < 0x80 {
            (l0, 2)
        } else {
            let n = l0 & 0x7f;
            if n == 0 || n > 3 {
                return None;
            }
            let mut len = 0usize;
            for i in 0..n {
                len = (len << 8) | *b.get(2 + i)? as usize;
            }
            (len, 2 + n)
        };
        let content = b.get(hdr..hdr.checked_add(len)?)?;
        self.0 = &b[hdr + len..];
        Some((tag, content))
    }

    fn expect(&mut self, tag: u8) -> Option<&'a [u8]> {
        let (t, c) = self.next()?;
        (t == tag).then_some(c)
    }
}

/// OID 1.2.840.113549.1.1.1 (rsaEncryption).
const RSA_OID: [u8; 9] = [0x2a, 0x86, 0x48, 0x86, 0xf7, 0x0d, 0x01, 0x01, 0x01];

fn strip(v: &[u8]) -> Vec<u8> {
    let start = v.iter().position(|b| *b != 0).unwrap_or(v.len());
    v[start..].to_vec()
}

/// The RSA key of the DER certificate `cert`.
pub fn rsa_key(cert: &[u8]) -> Option<RsaKey> {
    let mut top = Der(cert);
    let mut c = Der(top.expect(0x30)?);
    let mut tbs = Der(c.expect(0x30)?);
    let (t, _) = {
        let mut peek = Der(tbs.0);
        peek.next()?
    };
    if t == 0xa0 {
        tbs.next()?; // version
    }
    tbs.expect(0x02)?; // serial
    tbs.expect(0x30)?; // signature algorithm
    tbs.expect(0x30)?; // issuer
    tbs.expect(0x30)?; // validity
    tbs.expect(0x30)?; // subject
    let mut spki = Der(tbs.expect(0x30)?);
    let mut alg = Der(spki.expect(0x30)?);
    if alg.expect(0x06)? != RSA_OID {
        return None;
    }
    let bits = spki.expect(0x03)?;
    if bits.first() != Some(&0) {
        return None;
    }
    let mut seq = Der(Der(&bits[1..]).expect(0x30)?);
    let n = strip(seq.expect(0x02)?);
    let e = strip(seq.expect(0x02)?);
    let nbits = n.len() * 8 - n.first().map_or(0, |b| b.leading_zeros() as usize);
    if !(2048..=8192).contains(&nbits) || e.is_empty() || e.len() > 8 {
        return None;
    }
    Some(RsaKey { n, e })
}

#[cfg(test)]
mod tests {
    use super::*;
    use base64::Engine;

    pub(crate) fn pem_der(pem: &str) -> Vec<u8> {
        let b: String = pem.lines().filter(|l| !l.starts_with("-----")).collect();
        base64::engine::general_purpose::STANDARD.decode(b).unwrap()
    }

    #[test]
    fn reads_the_test_certificate_key() {
        let der = pem_der(include_str!("../tests/fixtures/idp_cert.pem"));
        let k = rsa_key(&der).unwrap();
        assert_eq!(k.n.len(), 256);
        assert_eq!(k.e, vec![1, 0, 1]);
    }

    #[test]
    fn refuses_garbage_and_truncation() {
        assert!(rsa_key(b"").is_none());
        assert!(rsa_key(&[0x30, 0x03, 1, 2, 3]).is_none());
        let der = pem_der(include_str!("../tests/fixtures/idp_cert.pem"));
        assert!(rsa_key(&der[..der.len() / 2]).is_none());
    }
}
