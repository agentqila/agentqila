"""A SAML 2.0 identity provider for tests: a freshly generated RSA key and certificate, IdP metadata, and signed Responses
built with lxml. The canonical form the signatures cover comes from lxml's exclusive c14n (`method="c14n",
exclusive=True`), not from the Rust core, so a canonicalisation mistake in Rust fails these tests. Nothing leaves the
machine and no real IdP is involved."""
from __future__ import annotations

import base64
import datetime
import hashlib
import time
import zlib
from typing import Optional
from urllib.parse import parse_qs, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID
from lxml import etree

NS_P = "urn:oasis:names:tc:SAML:2.0:protocol"
NS_A = "urn:oasis:names:tc:SAML:2.0:assertion"
NS_DS = "http://www.w3.org/2000/09/xmldsig#"
NS_MD = "urn:oasis:names:tc:SAML:2.0:metadata"
C14N = "http://www.w3.org/2001/10/xml-exc-c14n#"
ENVELOPED = "http://www.w3.org/2000/09/xmldsig#enveloped-signature"
MFA_CTX = "http://schemas.microsoft.com/claims/multipleauthn"
PWD_CTX = "urn:oasis:names:tc:SAML:2.0:ac:classes:PasswordProtectedTransport"
EMAIL = "mal.lory" + chr(64) + "example.test"


def iso(t: float) -> str:
    return datetime.datetime.fromtimestamp(int(t), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def cert_b64(key) -> str:
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "mock-idp")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=30)).sign(key, hashes.SHA256()))
    return base64.b64encode(cert.public_bytes(serialization.Encoding.DER)).decode()


def request_id(redirect_location: str) -> str:
    """The AuthnRequest ID inside the redirect the service provider sent."""
    q = parse_qs(urlsplit(redirect_location).query)
    xml = zlib.decompress(base64.b64decode(q["SAMLRequest"][0]), -15)
    return etree.fromstring(xml).get("ID")


def relay_state(redirect_location: str) -> str:
    return parse_qs(urlsplit(redirect_location).query)["RelayState"][0]


class MockSAML:
    entity_id = "https://sts.windows.net/tenant-1/"
    sso_url = "https://login.example.com/tenant-1/saml2"

    def __init__(self):
        self.key = new_key()
        self.cert = cert_b64(self.key)

    def metadata(self, *, wants_signed: bool = False) -> str:
        return (f'<md:EntityDescriptor xmlns:md="{NS_MD}" xmlns:ds="{NS_DS}" entityID="{self.entity_id}">'
                f'<md:IDPSSODescriptor WantAuthnRequestsSigned="{str(wants_signed).lower()}" '
                f'protocolSupportEnumeration="{NS_P}"><md:KeyDescriptor use="signing"><ds:KeyInfo><ds:X509Data>'
                f'<ds:X509Certificate>{self.cert}</ds:X509Certificate></ds:X509Data></ds:KeyInfo></md:KeyDescriptor>'
                f'<md:SingleSignOnService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect" '
                f'Location="{self.sso_url}"/></md:IDPSSODescriptor></md:EntityDescriptor>')

    def _sign(self, target, key, alg="rsa-sha256") -> None:
        tid = target.get("ID")
        canon = etree.tostring(target, method="c14n", exclusive=True, with_comments=False)
        digest = base64.b64encode(hashlib.sha256(canon).digest()).decode()
        sig = etree.fromstring(
            f'<ds:Signature xmlns:ds="{NS_DS}"><ds:SignedInfo><ds:CanonicalizationMethod Algorithm="{C14N}"/>'
            f'<ds:SignatureMethod Algorithm="http://www.w3.org/2001/04/xmldsig-more#{alg}"/>'
            f'<ds:Reference URI="#{tid}"><ds:Transforms><ds:Transform Algorithm="{ENVELOPED}"/>'
            f'<ds:Transform Algorithm="{C14N}"/></ds:Transforms>'
            f'<ds:DigestMethod Algorithm="http://www.w3.org/2001/04/xmlenc#sha256"/>'
            f'<ds:DigestValue>{digest}</ds:DigestValue></ds:Reference></ds:SignedInfo>'
            f'<ds:SignatureValue></ds:SignatureValue></ds:Signature>')
        issuer = target.find(f"{{{NS_A}}}Issuer")
        issuer.addnext(sig)
        si = sig.find(f"{{{NS_DS}}}SignedInfo")
        canon_si = etree.tostring(si, method="c14n", exclusive=True, with_comments=False)
        value = key.sign(canon_si, padding.PKCS1v15(), hashes.SHA256())
        sig.find(f"{{{NS_DS}}}SignatureValue").text = base64.b64encode(value).decode()

    def response(self, in_response_to: str, sp_entity: str, acs: str, *, name_id: str = "user-1", sign: str = "assertion",
                 audience: Optional[str] = None, destination: Optional[str] = None, recipient: Optional[str] = None,
                 lifetime: int = 300, issued: Optional[float] = None, ctx: str = PWD_CTX, issuer: Optional[str] = None,
                 attrs: Optional[dict] = None, key=None, name_id_format: str = "urn:oasis:names:tc:SAML:2.0:nameid-format:persistent",
                 status: str = "urn:oasis:names:tc:SAML:2.0:status:Success", assertion_id: str = "_a1") -> str:
        """The Response XML text. `sign`: assertion | response | both | none."""
        now = issued if issued is not None else time.time()
        attrs = attrs if attrs is not None else {
            "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress": [EMAIL],
            "http://schemas.microsoft.com/identity/claims/displayname": ["Mal Lory"],
            "http://schemas.microsoft.com/identity/claims/objectidentifier": ["oid-0001"]}
        attr_xml = "".join(
            f'<saml:Attribute Name="{n}">' + "".join(f"<saml:AttributeValue>{v}</saml:AttributeValue>" for v in vs)
            + "</saml:Attribute>" for n, vs in attrs.items())
        iss = issuer or self.entity_id
        xml = (f'<samlp:Response xmlns:samlp="{NS_P}" xmlns:saml="{NS_A}" ID="_r1" Version="2.0" '
               f'IssueInstant="{iso(now)}" Destination="{destination or acs}" InResponseTo="{in_response_to}">'
               f'<saml:Issuer>{iss}</saml:Issuer><samlp:Status><samlp:StatusCode Value="{status}"/></samlp:Status>'
               f'<saml:Assertion ID="{assertion_id}" Version="2.0" IssueInstant="{iso(now)}"><saml:Issuer>{iss}</saml:Issuer>'
               f'<saml:Subject><saml:NameID Format="{name_id_format}">{name_id}</saml:NameID>'
               f'<saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">'
               f'<saml:SubjectConfirmationData Recipient="{recipient or acs}" InResponseTo="{in_response_to}" '
               f'NotOnOrAfter="{iso(now + lifetime)}"/></saml:SubjectConfirmation></saml:Subject>'
               f'<saml:Conditions NotBefore="{iso(now - 5)}" NotOnOrAfter="{iso(now + lifetime)}">'
               f'<saml:AudienceRestriction><saml:Audience>{audience or sp_entity}</saml:Audience></saml:AudienceRestriction>'
               f'</saml:Conditions><saml:AuthnStatement AuthnInstant="{iso(now - 10)}" SessionIndex="_s1">'
               f'<saml:AuthnContext><saml:AuthnContextClassRef>{ctx}</saml:AuthnContextClassRef></saml:AuthnContext>'
               f'</saml:AuthnStatement><saml:AttributeStatement>{attr_xml}</saml:AttributeStatement></saml:Assertion>'
               f'</samlp:Response>')
        root = etree.fromstring(xml.encode())
        k = key or self.key
        assertion = root.find(f"{{{NS_A}}}Assertion")
        if sign in ("assertion", "both"):
            self._sign(assertion, k)
        if sign in ("response", "both"):
            self._sign(root, k)
        return etree.tostring(root).decode()

    @staticmethod
    def post_value(xml: str) -> str:
        return base64.b64encode(xml.encode()).decode()
