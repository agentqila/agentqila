# Privacy modes

By default the proxy stores **no** full prompt or reply text. It keeps a redacted run title and a redacted preview of up
to 200 characters. Setting `CC_PROXY_STORE_CONTENT=1` turns content storage on, and then only protected text is stored.

When content storage is on, the **content privacy mode** decides what is kept:

| Mode | What is stored | Restore |
|---|---|---|
| **Standard** | The redacted text (secrets replaced one way; other personal data replaced by vault tokens) | Through the vault, by an admin |
| **Encrypted** | AES-256-GCM ciphertext of the redacted text, under your key (`CC_ENCRYPTION_KEY`). The dashboard shows metadata only | Only by the key holder |
| **Sealed** | No text at all, even encrypted: a length and a keyed hash | Impossible by design |

## Rules

- The organization sets a **floor**. A workspace may choose a stricter mode, never a looser one; the API refuses it
  with `below_floor`.
- Loosening a mode needs the admin privilege and is written to the audit log before it applies.
- A stricter mode applies to content written from then on. Stored content is not re-encrypted or sealed
  retroactively.
- `CC_PRIVACY_MODE` sets the floor for an install with no settings row. Encrypted cannot be chosen until the key is
  set.

## The honest limit

The proxy sees plaintext in memory while it forwards a request. The modes control what is **stored**, not what a
hostile host or a memory inspection could read.

More: [Security model](../security/model.md).
