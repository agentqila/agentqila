//! A small, strict XML reader and exclusive canonicalisation (xml-exc-c14n, no comments) for SAML and STS documents.
//!
//! Strict on purpose: a document type declaration, an entity other than the five predefined ones and numeric
//! character references, a processing instruction other than the leading XML declaration, an unbound prefix, a
//! duplicate attribute, more than [`MAX_DEPTH`] levels, [`MAX_ELEMENTS`] elements or [`MAX_ATTRS`] attributes on one
//! element are all refused. Comments are dropped (as canonicalisation without comments drops them), so a comment
//! inside a text never splits it: the text read here is the text that was signed.
use std::collections::BTreeMap;

/// Deepest nesting accepted.
pub const MAX_DEPTH: usize = 32;
/// Most elements accepted.
pub const MAX_ELEMENTS: usize = 4000;
/// Most attributes on one element.
pub const MAX_ATTRS: usize = 64;
/// Largest document accepted, in bytes.
pub const MAX_BYTES: usize = 512 * 1024;
/// The namespace of the `xml` prefix.
pub const XML_NS: &str = "http://www.w3.org/XML/1998/namespace";

/// Why a document was refused.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum XmlError {
    /// Too large, too deep or too many elements.
    Limits,
    /// A DOCTYPE, entity declaration or other construct this reader never accepts.
    Forbidden,
    /// Not well formed.
    Malformed,
}

/// One attribute, namespace resolved (`ns` is empty for an unprefixed attribute).
#[derive(Debug, Clone)]
pub struct Attr {
    /// Namespace URI.
    pub ns: String,
    /// Prefix as written.
    pub prefix: String,
    /// Local name.
    pub local: String,
    /// Value, normalised.
    pub value: String,
}

/// A child of an element.
#[derive(Debug, Clone)]
pub enum Child {
    /// An element, by index into [`Doc::elems`].
    Elem(usize),
    /// Character data (comments already removed; adjacent pieces already joined).
    Text(String),
}

/// One element.
#[derive(Debug, Clone)]
pub struct Elem {
    /// Namespace URI.
    pub ns: String,
    /// Prefix as written.
    pub prefix: String,
    /// Local name.
    pub local: String,
    /// Non-namespace attributes.
    pub attrs: Vec<Attr>,
    /// Namespaces declared on this element (`prefix -> uri`, `""` for the default).
    pub decls: Vec<(String, String)>,
    /// Every namespace in scope here (`prefix -> uri`; an undeclared default is absent).
    pub scope: BTreeMap<String, String>,
    /// Content.
    pub children: Vec<Child>,
    /// Index of the parent element.
    pub parent: Option<usize>,
}

/// A parsed document; element 0 is the root.
#[derive(Debug, Clone)]
pub struct Doc {
    /// All elements in document order.
    pub elems: Vec<Elem>,
}

impl Doc {
    /// Parse `text`.
    pub fn parse(text: &str) -> Result<Doc, XmlError> {
        if text.len() > MAX_BYTES {
            return Err(XmlError::Limits);
        }
        if text.contains('\r') {
            let norm = text.replace("\r\n", "\n").replace('\r', "\n");
            return Parser::new(&norm).run();
        }
        Parser::new(text).run()
    }

    /// The root.
    pub fn root(&self) -> usize {
        0
    }

    /// Whether element `i` is `{ns}local`.
    pub fn is(&self, i: usize, ns: &str, local: &str) -> bool {
        self.elems[i].ns == ns && self.elems[i].local == local
    }

    /// Child elements of `i`.
    pub fn kids(&self, i: usize) -> impl Iterator<Item = usize> + '_ {
        self.elems[i].children.iter().filter_map(|c| match c {
            Child::Elem(e) => Some(*e),
            Child::Text(_) => None,
        })
    }

    /// Child elements of `i` that are `{ns}local`.
    pub fn kids_named<'a>(&'a self, i: usize, ns: &'a str, local: &'a str) -> impl Iterator<Item = usize> + 'a {
        self.kids(i).filter(move |&k| self.is(k, ns, local))
    }

    /// The first child element `{ns}local`.
    pub fn kid(&self, i: usize, ns: &str, local: &str) -> Option<usize> {
        self.kids_named(i, ns, local).next()
    }

    /// Every descendant (not `i` itself) in document order.
    pub fn descendants(&self, i: usize) -> Vec<usize> {
        let mut out = Vec::new();
        let mut stack: Vec<usize> = self.kids(i).collect();
        stack.reverse();
        while let Some(e) = stack.pop() {
            out.push(e);
            let mut k: Vec<usize> = self.kids(e).collect();
            k.reverse();
            stack.extend(k);
        }
        out
    }

    /// The concatenated text directly inside `i` (not its children's).
    pub fn text(&self, i: usize) -> String {
        self.elems[i]
            .children
            .iter()
            .filter_map(|c| match c {
                Child::Text(t) => Some(t.as_str()),
                Child::Elem(_) => None,
            })
            .collect()
    }

    /// The value of the no-namespace attribute `name` on `i`.
    pub fn attr(&self, i: usize, name: &str) -> Option<&str> {
        self.elems[i]
            .attrs
            .iter()
            .find(|a| a.ns.is_empty() && a.local == name)
            .map(|a| a.value.as_str())
    }

    /// Whether `a` is `b` or inside `b`.
    pub fn within(&self, a: usize, b: usize) -> bool {
        let mut cur = Some(a);
        while let Some(c) = cur {
            if c == b {
                return true;
            }
            cur = self.elems[c].parent;
        }
        false
    }

    /// Exclusive canonical form (no comments) of the subtree at `root`. `skip` is left out (the enveloped-signature
    /// transform); `inclusive` are the `InclusiveNamespaces` prefixes (`#default` is spelled `""`).
    pub fn exc_c14n(&self, root: usize, skip: Option<usize>, inclusive: &[String]) -> String {
        let mut out = String::new();
        self.c14n_elem(root, skip, inclusive, &BTreeMap::new(), &mut out);
        out
    }

    fn c14n_elem(
        &self,
        i: usize,
        skip: Option<usize>,
        inclusive: &[String],
        rendered: &BTreeMap<String, String>,
        out: &mut String,
    ) {
        let e = &self.elems[i];
        // The prefixes this element visibly uses, plus the inclusive list.
        let mut used: Vec<String> = vec![e.prefix.clone()];
        for a in &e.attrs {
            if !a.prefix.is_empty() {
                used.push(a.prefix.clone());
            }
        }
        for p in inclusive {
            used.push(p.clone());
        }
        used.sort();
        used.dedup();
        let mut now = rendered.clone();
        let mut decls: Vec<(String, String)> = Vec::new();
        for p in used {
            if p == "xml" {
                continue;
            }
            match e.scope.get(&p) {
                Some(uri) => {
                    if rendered.get(&p) != Some(uri) {
                        decls.push((p.clone(), uri.clone()));
                        now.insert(p, uri.clone());
                    }
                }
                None => {
                    // An undeclared default namespace under an output ancestor that has one: xmlns="".
                    if p.is_empty() && rendered.get("").is_some_and(|u| !u.is_empty()) {
                        decls.push((String::new(), String::new()));
                        now.insert(String::new(), String::new());
                    }
                }
            }
        }
        decls.sort();
        out.push('<');
        push_qname(out, &e.prefix, &e.local);
        for (p, u) in &decls {
            if p.is_empty() {
                out.push_str(" xmlns=\"");
            } else {
                out.push_str(" xmlns:");
                out.push_str(p);
                out.push_str("=\"");
            }
            esc_attr(out, u);
            out.push('"');
        }
        let mut attrs: Vec<&Attr> = e.attrs.iter().collect();
        attrs.sort_by(|a, b| (a.ns.as_str(), a.local.as_str()).cmp(&(b.ns.as_str(), b.local.as_str())));
        for a in attrs {
            out.push(' ');
            push_qname(out, &a.prefix, &a.local);
            out.push_str("=\"");
            esc_attr(out, &a.value);
            out.push('"');
        }
        out.push('>');
        for c in &e.children {
            match c {
                Child::Text(t) => esc_text(out, t),
                Child::Elem(k) => {
                    if Some(*k) != skip {
                        self.c14n_elem(*k, skip, inclusive, &now, out);
                    }
                }
            }
        }
        out.push_str("</");
        push_qname(out, &e.prefix, &e.local);
        out.push('>');
    }
}

fn push_qname(out: &mut String, prefix: &str, local: &str) {
    if !prefix.is_empty() {
        out.push_str(prefix);
        out.push(':');
    }
    out.push_str(local);
}

fn esc_attr(out: &mut String, s: &str) {
    for c in s.chars() {
        match c {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '"' => out.push_str("&quot;"),
            '\t' => out.push_str("&#x9;"),
            '\n' => out.push_str("&#xA;"),
            '\r' => out.push_str("&#xD;"),
            c => out.push(c),
        }
    }
}

fn esc_text(out: &mut String, s: &str) {
    for c in s.chars() {
        match c {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '\r' => out.push_str("&#xD;"),
            c => out.push(c),
        }
    }
}

struct Parser<'a> {
    s: &'a str,
    pos: usize,
    elems: Vec<Elem>,
}

fn is_name_start(c: char) -> bool {
    c.is_alphabetic() || c == '_'
}
fn is_name_char(c: char) -> bool {
    c.is_alphanumeric() || matches!(c, '_' | '-' | '.')
}

impl<'a> Parser<'a> {
    fn new(s: &'a str) -> Self {
        Parser { s, pos: 0, elems: Vec::new() }
    }

    fn rest(&self) -> &'a str {
        &self.s[self.pos..]
    }

    fn starts(&self, p: &str) -> bool {
        self.rest().starts_with(p)
    }

    fn skip_ws(&mut self) {
        let t = self.rest().trim_start_matches([' ', '\t', '\r', '\n']);
        self.pos = self.s.len() - t.len();
    }

    fn name(&mut self) -> Result<&'a str, XmlError> {
        let r = self.rest();
        let mut end = 0;
        for (i, c) in r.char_indices() {
            let ok = if i == 0 { is_name_start(c) } else { is_name_char(c) || c == ':' };
            if !ok {
                break;
            }
            end = i + c.len_utf8();
        }
        if end == 0 {
            return Err(XmlError::Malformed);
        }
        self.pos += end;
        Ok(&r[..end])
    }

    fn run(self) -> Result<Doc, XmlError> {
        self.run_norm()
    }

    fn run_norm(mut self) -> Result<Doc, XmlError> {
        if self.starts("\u{feff}") {
            self.pos += 3;
        }
        if self.starts("<?xml") {
            let end = self.rest().find("?>").ok_or(XmlError::Malformed)?;
            self.pos += end + 2;
        }
        self.misc()?;
        if !self.starts("<") {
            return Err(XmlError::Malformed);
        }
        self.element(None, 0, &BTreeMap::new())?;
        self.misc()?;
        if self.pos != self.s.len() {
            return Err(XmlError::Malformed);
        }
        if self.elems.is_empty() {
            return Err(XmlError::Malformed);
        }
        Ok(Doc { elems: self.elems })
    }

    /// Whitespace and comments between top-level items.
    fn misc(&mut self) -> Result<(), XmlError> {
        loop {
            self.skip_ws();
            if self.starts("<!--") {
                self.comment()?;
            } else if self.starts("<!") {
                return Err(XmlError::Forbidden);
            } else if self.starts("<?") {
                return Err(XmlError::Forbidden);
            } else {
                return Ok(());
            }
        }
    }

    fn comment(&mut self) -> Result<(), XmlError> {
        let body = &self.rest()[4..];
        let end = body.find("-->").ok_or(XmlError::Malformed)?;
        if body[..end].contains("--") {
            return Err(XmlError::Malformed);
        }
        self.pos += 4 + end + 3;
        Ok(())
    }

    fn reference(&mut self) -> Result<char, XmlError> {
        // positioned at '&'
        let r = &self.rest()[1..];
        let end = r.find(';').ok_or(XmlError::Forbidden)?;
        if end > 10 {
            return Err(XmlError::Forbidden);
        }
        let body = &r[..end];
        let c = match body {
            "lt" => '<',
            "gt" => '>',
            "amp" => '&',
            "quot" => '"',
            "apos" => '\'',
            _ => {
                let num = body.strip_prefix('#').ok_or(XmlError::Forbidden)?;
                let code = if let Some(h) = num.strip_prefix('x') {
                    u32::from_str_radix(h, 16)
                } else {
                    num.parse::<u32>()
                }
                .map_err(|_| XmlError::Forbidden)?;
                let c = char::from_u32(code).ok_or(XmlError::Forbidden)?;
                if code == 0 || (code < 0x20 && !matches!(code, 9 | 10 | 13)) {
                    return Err(XmlError::Malformed);
                }
                c
            }
        };
        self.pos += 1 + end + 1;
        Ok(c)
    }

    fn element(
        &mut self,
        parent: Option<usize>,
        depth: usize,
        parent_scope: &BTreeMap<String, String>,
    ) -> Result<usize, XmlError> {
        if depth >= MAX_DEPTH || self.elems.len() >= MAX_ELEMENTS {
            return Err(XmlError::Limits);
        }
        self.pos += 1; // '<'
        let qname = self.name()?;
        let mut raw_attrs: Vec<(&str, String)> = Vec::new();
        let self_close;
        loop {
            let before = self.pos;
            self.skip_ws();
            if self.starts("/>") {
                self.pos += 2;
                self_close = true;
                break;
            }
            if self.starts(">") {
                self.pos += 1;
                self_close = false;
                break;
            }
            if self.pos == before {
                return Err(XmlError::Malformed);
            }
            let an = self.name()?;
            self.skip_ws();
            if !self.starts("=") {
                return Err(XmlError::Malformed);
            }
            self.pos += 1;
            self.skip_ws();
            let quote = self.rest().chars().next().ok_or(XmlError::Malformed)?;
            if quote != '"' && quote != '\'' {
                return Err(XmlError::Malformed);
            }
            self.pos += 1;
            let mut val = String::new();
            loop {
                let c = self.rest().chars().next().ok_or(XmlError::Malformed)?;
                if c == quote {
                    self.pos += 1;
                    break;
                }
                match c {
                    '<' => return Err(XmlError::Malformed),
                    '&' => val.push(self.reference()?),
                    '\t' | '\n' => {
                        val.push(' ');
                        self.pos += 1;
                    }
                    c => {
                        val.push(c);
                        self.pos += c.len_utf8();
                    }
                }
            }
            if raw_attrs.len() >= MAX_ATTRS || raw_attrs.iter().any(|(n, _)| *n == an) {
                return Err(XmlError::Malformed);
            }
            raw_attrs.push((an, val));
        }
        // namespaces
        let mut scope = parent_scope.clone();
        let mut decls = Vec::new();
        for (n, v) in &raw_attrs {
            if *n == "xmlns" {
                decls.push((String::new(), v.clone()));
            } else if let Some(p) = n.strip_prefix("xmlns:") {
                if p.is_empty() || p == "xmlns" || p == "xml" || v.is_empty() {
                    return Err(XmlError::Malformed);
                }
                decls.push((p.to_string(), v.clone()));
            }
        }
        for (p, u) in &decls {
            if u.is_empty() {
                scope.remove(p);
            } else {
                scope.insert(p.clone(), u.clone());
            }
        }
        let (prefix, local) = split_qname(qname)?;
        let ns = if prefix.is_empty() {
            scope.get("").cloned().unwrap_or_default()
        } else if prefix == "xml" {
            XML_NS.to_string()
        } else {
            scope.get(prefix).cloned().ok_or(XmlError::Malformed)?
        };
        let mut attrs = Vec::new();
        for (n, v) in &raw_attrs {
            if *n == "xmlns" || n.starts_with("xmlns:") {
                continue;
            }
            let (ap, al) = split_qname(n)?;
            let ans = if ap.is_empty() {
                String::new()
            } else if ap == "xml" {
                XML_NS.to_string()
            } else {
                scope.get(ap).cloned().ok_or(XmlError::Malformed)?
            };
            // Two attributes with the same expanded name are not well formed.
            if attrs.iter().any(|a: &Attr| a.ns == ans && a.local == al) {
                return Err(XmlError::Malformed);
            }
            attrs.push(Attr { ns: ans, prefix: ap.to_string(), local: al.to_string(), value: v.clone() });
        }
        let idx = self.elems.len();
        self.elems.push(Elem {
            ns,
            prefix: prefix.to_string(),
            local: local.to_string(),
            attrs,
            decls,
            scope: scope.clone(),
            children: Vec::new(),
            parent,
        });
        if self_close {
            return Ok(idx);
        }
        let mut children: Vec<Child> = Vec::new();
        let mut text = String::new();
        loop {
            let r = self.rest();
            let c = r.chars().next().ok_or(XmlError::Malformed)?;
            if c == '<' {
                if r.starts_with("</") {
                    self.pos += 2;
                    let close = self.name()?;
                    self.skip_ws();
                    if !self.starts(">") || close != qname {
                        return Err(XmlError::Malformed);
                    }
                    self.pos += 1;
                    break;
                } else if r.starts_with("<!--") {
                    self.comment()?;
                } else if r.starts_with("<![CDATA[") {
                    let body = &r[9..];
                    let end = body.find("]]>").ok_or(XmlError::Malformed)?;
                    text.push_str(&body[..end]);
                    self.pos += 9 + end + 3;
                } else if r.starts_with("<!") || r.starts_with("<?") {
                    return Err(XmlError::Forbidden);
                } else {
                    if !text.is_empty() {
                        children.push(Child::Text(std::mem::take(&mut text)));
                    }
                    let k = self.element(Some(idx), depth + 1, &scope)?;
                    children.push(Child::Elem(k));
                }
            } else if c == '&' {
                text.push(self.reference()?);
            } else {
                text.push(c);
                self.pos += c.len_utf8();
            }
        }
        if !text.is_empty() {
            children.push(Child::Text(text));
        }
        self.elems[idx].children = children;
        Ok(idx)
    }
}

fn split_qname(q: &str) -> Result<(&str, &str), XmlError> {
    match q.split_once(':') {
        None => Ok(("", q)),
        Some((p, l)) if !p.is_empty() && !l.is_empty() && !l.contains(':') => Ok((p, l)),
        _ => Err(XmlError::Malformed),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_namespaces_text_and_attributes() {
        let d = Doc::parse(
            "<?xml version=\"1.0\"?><a:r xmlns:a=\"urn:a\" xmlns=\"urn:d\" ID=\"x\"><b>he<!-- c -->llo &amp; &#65;</b><a:c/></a:r>",
        )
        .unwrap();
        assert!(d.is(0, "urn:a", "r"));
        let b = d.kid(0, "urn:d", "b").unwrap();
        assert_eq!(d.text(b), "hello & A");
        assert_eq!(d.attr(0, "ID"), Some("x"));
        assert!(d.kid(0, "urn:a", "c").is_some());
    }

    #[test]
    fn refuses_doctype_entities_pis_and_malformed() {
        for bad in [
            "<!DOCTYPE a [<!ENTITY x \"y\">]><a>&x;</a>",
            "<!DOCTYPE a><a/>",
            "<a>&x;</a>",
            "<a><?pi x?></a>",
            "<a><!ENTITY x 'y'></a>",
            "<a xmlns:p=\"u\"><p:b></a>",
            "<a><b></a>",
            "<a b='1' b='2'/>",
            "<p:a/>",
            "<a/><b/>",
            "<a b=\"<\"/>",
            "",
        ] {
            assert!(Doc::parse(bad).is_err(), "{bad}");
        }
        assert_eq!(Doc::parse("<!DOCTYPE a><a/>").unwrap_err(), XmlError::Forbidden);
    }

    #[test]
    fn limits() {
        let deep = "<a>".repeat(40) + &"</a>".repeat(40);
        assert_eq!(Doc::parse(&deep).unwrap_err(), XmlError::Limits);
        let wide = format!("<a>{}</a>", "<b/>".repeat(5000));
        assert_eq!(Doc::parse(&wide).unwrap_err(), XmlError::Limits);
        let big = format!("<a>{}</a>", "x".repeat(MAX_BYTES));
        assert_eq!(Doc::parse(&big).unwrap_err(), XmlError::Limits);
    }

    #[test]
    fn c14n_orders_attributes_and_namespaces_and_drops_unused() {
        let d = Doc::parse(
            "<r xmlns:z=\"urn:z\" xmlns:a=\"urn:a\" xmlns:u=\"urn:unused\"><a:e z:b=\"2\" a:a='1' c=\"t&#9;\n\"> x &lt; y </a:e></r>",
        )
        .unwrap();
        let e = d.kid(0, "urn:a", "e").unwrap();
        // the apex renders only the namespaces it visibly uses; attributes sort by (namespace uri, local)
        assert_eq!(
            d.exc_c14n(e, None, &[]),
            "<a:e xmlns:a=\"urn:a\" xmlns:z=\"urn:z\" c=\"t&#x9; \" a:a=\"1\" z:b=\"2\"> x &lt; y </a:e>"
        );
    }

    #[test]
    fn c14n_skips_the_enveloped_element_and_handles_default_namespace() {
        let d = Doc::parse("<a xmlns=\"urn:d\"><b/><s>sig</s><c xmlns=\"\"><d/></c></a>").unwrap();
        let s = d.kid(0, "urn:d", "s").unwrap();
        assert_eq!(
            d.exc_c14n(0, Some(s), &[]),
            "<a xmlns=\"urn:d\"><b></b><c xmlns=\"\"><d></d></c></a>"
        );
    }

    #[test]
    fn c14n_inclusive_prefixes() {
        let d = Doc::parse("<r xmlns:q=\"urn:q\"><e/></r>").unwrap();
        let e = d.kid(0, "", "e").unwrap();
        assert_eq!(d.exc_c14n(e, None, &[]), "<e></e>");
        assert_eq!(d.exc_c14n(e, None, &["q".to_string()]), "<e xmlns:q=\"urn:q\"></e>");
    }
}
