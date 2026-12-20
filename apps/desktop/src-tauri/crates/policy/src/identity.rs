//! Device identity: an Ed25519 key that never leaves this computer.
//!
//! At pairing the web UI reads [`DeviceIdentity`] (public key only) and
//! registers it with the backend. Every action result is then signed here, in
//! Rust, after the local policy ran, so the backend can tell a genuine result
//! from one forged by script in the webview or by anything else holding the
//! desktop session cookie.
//!
//! Signature: `Ed25519(seed, SIGNING_CONTEXT || payload)` where `payload` is
//! the exact JSON string sent to the backend (no canonicalisation needed: the
//! backend verifies the bytes it received, then parses them).

use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};

use base64::engine::general_purpose::STANDARD as B64;
use base64::Engine as _;
use ed25519_dalek::{Signer, SigningKey};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};

/// Domain separation: a signature over a result can never be replayed as a
/// signature over anything else.
pub const SIGNING_CONTEXT: &[u8] = b"jarvis.desktop.action-result.v1\n";
pub const KEY_FILE_VERSION: u32 = 1;
const MAX_REQUEST_ID_LEN: usize = 64;

#[derive(Debug, thiserror::Error)]
pub enum IdentityError {
    #[error("device key I/O error: {0}")]
    Io(#[from] std::io::Error),
    #[error("device key file is invalid: {0}")]
    Invalid(String),
    #[error("no secure random source: {0}")]
    Random(String),
}

#[derive(Debug, Serialize, Deserialize)]
struct KeyFile {
    version: u32,
    alg: String,
    /// Base64 of the 32-byte Ed25519 seed.
    seed: String,
}

/// The public half, safe to show and to send to the backend.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct DeviceIdentity {
    pub alg: &'static str,
    /// Base64 (standard) of the 32-byte Ed25519 public key.
    pub public_key: String,
    /// First 16 hex chars of SHA-256(public key).
    pub key_id: String,
}

/// What `execute_action` returns to the web UI, which relays it unchanged.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct SignedResult {
    pub payload: String,
    /// Base64 (standard) of the 64-byte signature.
    pub signature: String,
    pub key_id: String,
}

#[derive(Serialize)]
struct Payload<'a> {
    error: Value,
    key_id: &'a str,
    ok: bool,
    request_id: &'a str,
    result: Value,
    signed_at_ms: i64,
    v: u32,
}

#[derive(Debug, PartialEq, Eq)]
pub enum LoadedKey {
    Existing,
    Created,
    /// The file was unreadable; it was moved aside to this path and a new key created.
    Replaced(PathBuf),
}

pub struct DeviceKey {
    signing: SigningKey,
}

impl std::fmt::Debug for DeviceKey {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        // Never print the secret.
        f.debug_struct("DeviceKey").field("key_id", &self.key_id()).finish()
    }
}

impl DeviceKey {
    pub fn from_seed(seed: [u8; 32]) -> Self {
        DeviceKey {
            signing: SigningKey::from_bytes(&seed),
        }
    }

    pub fn generate() -> Result<Self, IdentityError> {
        let mut seed = [0u8; 32];
        getrandom::getrandom(&mut seed).map_err(|e| IdentityError::Random(e.to_string()))?;
        Ok(Self::from_seed(seed))
    }

    /// Load the key at `path`, creating it (mode 0600 on Unix) if missing. A
    /// corrupt file is moved aside, never silently overwritten.
    pub fn load_or_create(path: &Path) -> Result<(Self, LoadedKey), IdentityError> {
        match fs::read_to_string(path) {
            Ok(text) => match Self::parse(&text) {
                Ok(key) => {
                    restrict_permissions(path)?;
                    Ok((key, LoadedKey::Existing))
                }
                Err(_) => {
                    let aside =
                        path.with_extension(format!("corrupt-{}", time::OffsetDateTime::now_utc().unix_timestamp()));
                    fs::rename(path, &aside)?;
                    let key = Self::generate()?;
                    key.save(path)?;
                    Ok((key, LoadedKey::Replaced(aside)))
                }
            },
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                let key = Self::generate()?;
                key.save(path)?;
                Ok((key, LoadedKey::Created))
            }
            Err(e) => Err(e.into()),
        }
    }

    fn parse(text: &str) -> Result<Self, IdentityError> {
        let file: KeyFile = serde_json::from_str(text).map_err(|e| IdentityError::Invalid(e.to_string()))?;
        if file.version != KEY_FILE_VERSION || file.alg != "ed25519" {
            return Err(IdentityError::Invalid("unsupported key version or algorithm".into()));
        }
        let bytes = B64
            .decode(file.seed.as_bytes())
            .map_err(|e| IdentityError::Invalid(e.to_string()))?;
        let seed: [u8; 32] = bytes
            .try_into()
            .map_err(|_| IdentityError::Invalid("seed must be 32 bytes".into()))?;
        Ok(Self::from_seed(seed))
    }

    fn save(&self, path: &Path) -> Result<(), IdentityError> {
        let dir = path
            .parent()
            .ok_or_else(|| IdentityError::Invalid("key path has no parent".into()))?;
        fs::create_dir_all(dir)?;
        let body = serde_json::to_string_pretty(&KeyFile {
            version: KEY_FILE_VERSION,
            alg: "ed25519".into(),
            seed: B64.encode(self.signing.to_bytes()),
        })
        .map_err(|e| IdentityError::Invalid(e.to_string()))?;
        // Write to a private temp file in the same directory, then rename.
        let mut tmp = tempfile::NamedTempFile::new_in(dir)?;
        restrict_permissions(tmp.path())?;
        tmp.write_all(body.as_bytes())?;
        tmp.as_file().sync_all()?;
        tmp.persist(path).map_err(|e| IdentityError::Io(e.error))?;
        restrict_permissions(path)?;
        Ok(())
    }

    pub fn public_key_bytes(&self) -> [u8; 32] {
        self.signing.verifying_key().to_bytes()
    }

    pub fn key_id(&self) -> String {
        let digest = Sha256::digest(self.public_key_bytes());
        digest[..8].iter().map(|b| format!("{b:02x}")).collect()
    }

    pub fn identity(&self) -> DeviceIdentity {
        DeviceIdentity {
            alg: "ed25519",
            public_key: B64.encode(self.public_key_bytes()),
            key_id: self.key_id(),
        }
    }

    /// Sign the outcome of the action requested as `request_id`.
    pub fn sign_result(
        &self,
        request_id: &str,
        outcome: Result<Value, String>,
        signed_at_ms: i64,
    ) -> Result<SignedResult, IdentityError> {
        if !valid_request_id(request_id) {
            return Err(IdentityError::Invalid("malformed request id".into()));
        }
        let (ok, result, error) = match outcome {
            Ok(v) => (true, v, Value::Null),
            Err(e) => (false, Value::Null, Value::String(e.chars().take(1900).collect())),
        };
        let key_id = self.key_id();
        // A struct fixes the field order regardless of serde_json features.
        let payload = serde_json::to_string(&Payload {
            error,
            key_id: &key_id,
            ok,
            request_id,
            result,
            signed_at_ms,
            v: 1,
        })
        .map_err(|e| IdentityError::Invalid(e.to_string()))?;
        let mut message = Vec::with_capacity(SIGNING_CONTEXT.len() + payload.len());
        message.extend_from_slice(SIGNING_CONTEXT);
        message.extend_from_slice(payload.as_bytes());
        let signature = B64.encode(self.signing.sign(&message).to_bytes());
        Ok(SignedResult {
            payload,
            signature,
            key_id,
        })
    }
}

pub fn valid_request_id(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= MAX_REQUEST_ID_LEN
        && id.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
}

pub fn now_ms() -> i64 {
    (time::OffsetDateTime::now_utc().unix_timestamp_nanos() / 1_000_000) as i64
}

#[cfg(unix)]
fn restrict_permissions(path: &Path) -> std::io::Result<()> {
    use std::os::unix::fs::PermissionsExt;
    let mut perms = fs::metadata(path)?.permissions();
    if perms.mode() & 0o777 != 0o600 {
        perms.set_mode(0o600);
        fs::set_permissions(path, perms)?;
    }
    Ok(())
}

#[cfg(not(unix))]
fn restrict_permissions(_path: &Path) -> std::io::Result<()> {
    // Windows: the per-user app data directory is already private to the user.
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use ed25519_dalek::{Signature, Verifier, VerifyingKey};
    use serde_json::json;

    /// Cross-language vector, also asserted by the backend
    /// (apps/api/tests/test_device_signing.py).
    const VECTOR_SEED: [u8; 32] = [7u8; 32];

    fn verify(identity: &DeviceIdentity, signed: &SignedResult) -> bool {
        let pk: [u8; 32] = B64.decode(&identity.public_key).unwrap().try_into().unwrap();
        let key = VerifyingKey::from_bytes(&pk).unwrap();
        let sig: [u8; 64] = B64.decode(&signed.signature).unwrap().try_into().unwrap();
        let mut msg = SIGNING_CONTEXT.to_vec();
        msg.extend_from_slice(signed.payload.as_bytes());
        key.verify(&msg, &Signature::from_bytes(&sig)).is_ok()
    }

    #[test]
    fn signs_and_verifies_results() {
        let key = DeviceKey::generate().unwrap();
        let signed = key
            .sign_result("abc123", Ok(json!({"entries": [1, 2]})), 1_700_000_000_000)
            .unwrap();
        assert!(verify(&key.identity(), &signed));
        let payload: Value = serde_json::from_str(&signed.payload).unwrap();
        assert_eq!(payload["request_id"], "abc123");
        assert_eq!(payload["ok"], true);
        assert_eq!(payload["result"], json!({"entries": [1, 2]}));
        assert_eq!(payload["key_id"], key.key_id());
        assert_eq!(payload["signed_at_ms"], 1_700_000_000_000i64);
    }

    #[test]
    fn errors_are_signed_too_and_tampering_is_detected() {
        let key = DeviceKey::generate().unwrap();
        let signed = key.sign_result("r1", Err("denied by local policy".into()), 1).unwrap();
        assert!(verify(&key.identity(), &signed));
        let mut forged = signed.clone();
        forged.payload = forged.payload.replace("\"ok\":false", "\"ok\":true");
        assert_ne!(forged.payload, signed.payload);
        assert!(!verify(&key.identity(), &forged));
        // Another device's key does not verify it either.
        assert!(!verify(&DeviceKey::generate().unwrap().identity(), &signed));
    }

    #[test]
    fn rejects_malformed_request_ids() {
        let key = DeviceKey::generate().unwrap();
        for bad in ["", "a b", "../x", "x\"y", &"a".repeat(65)] {
            assert!(key.sign_result(bad, Ok(Value::Null), 0).is_err(), "{bad:?}");
        }
    }

    #[test]
    fn key_is_created_once_private_and_stable() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("nested").join("device-key.json");
        let (a, created) = DeviceKey::load_or_create(&path).unwrap();
        assert_eq!(created, LoadedKey::Created);
        let (b, again) = DeviceKey::load_or_create(&path).unwrap();
        assert_eq!(again, LoadedKey::Existing);
        assert_eq!(a.identity(), b.identity());
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            assert_eq!(fs::metadata(&path).unwrap().permissions().mode() & 0o777, 0o600);
        }
        assert!(!format!("{a:?}").contains(&B64.encode(a.signing.to_bytes())));
    }

    #[cfg(unix)]
    #[test]
    fn loose_permissions_are_tightened() {
        use std::os::unix::fs::PermissionsExt;
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("device-key.json");
        DeviceKey::load_or_create(&path).unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o644)).unwrap();
        DeviceKey::load_or_create(&path).unwrap();
        assert_eq!(fs::metadata(&path).unwrap().permissions().mode() & 0o777, 0o600);
    }

    #[test]
    fn corrupt_key_is_moved_aside_not_overwritten() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("device-key.json");
        fs::write(&path, "not json").unwrap();
        let (_key, outcome) = DeviceKey::load_or_create(&path).unwrap();
        let LoadedKey::Replaced(aside) = outcome else {
            panic!("expected Replaced")
        };
        assert_eq!(fs::read_to_string(aside).unwrap(), "not json");
        assert_eq!(DeviceKey::load_or_create(&path).unwrap().1, LoadedKey::Existing);
    }

    #[test]
    fn cross_language_vector() {
        let key = DeviceKey::from_seed(VECTOR_SEED);
        let signed = key
            .sign_result(
                "req-vector-1",
                Ok(json!({"path": "notes/ü.txt", "bytes": 12})),
                1_766_000_000_000,
            )
            .unwrap();
        assert_eq!(
            signed.payload,
            r#"{"error":null,"key_id":"KEYID","ok":true,"request_id":"req-vector-1","result":{"bytes":12,"path":"notes/ü.txt"},"signed_at_ms":1766000000000,"v":1}"#
                .replace("KEYID", &key.key_id())
        );
        assert_eq!(key.identity().public_key, PUBLIC_KEY_VECTOR);
        assert_eq!(key.key_id(), KEY_ID_VECTOR);
        assert_eq!(signed.signature, SIGNATURE_VECTOR);
    }

    // Computed independently with Python `cryptography` (see the backend test).
    const PUBLIC_KEY_VECTOR: &str = "6kpsY+KcUgq+9VB7Ey7F+ZVHdq6+vnuSQh7qaRRG0iw=";
    const KEY_ID_VECTOR: &str = "fe812c12f3ab4ce6";
    const SIGNATURE_VECTOR: &str =
        "0tMcVtjx0fbe4CHCTdbbYxgbfrUPG4h2DezvUYHaah6/v78qJWRZtYvnykDkgxklA11+0Gq17rm2lak++fitDA==";
}
