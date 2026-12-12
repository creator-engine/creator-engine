"""Ed25519 / DSSE Approval Capability Gate (replaces legacy HMAC-SHA256).

Security boundary:
- Host Controller holds the Ed25519 private key (or fetches via SecretIdentityBackend).
- CI / GitHub Actions holds ONLY the Ed25519 public key and verifies the DSSE envelope.
- Exact-head invalidation: ANY new push (head_sha != attested head_sha) invalidates both
  the DSSE signature and prior owner approval.
- Preserves 3-mode approval wall semantics: `off` | `warn` | `enforce`.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from typing import Any, Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

DSSE_PAYLOAD_TYPE = "application/vnd.ce4.approval.v1+json"
ApprovalWallMode = Literal["off", "warn", "enforce"]


class ApprovalVerificationError(ValueError):
    """Raised when an Ed25519/DSSE approval envelope fails fail-closed verification."""


@dataclass(frozen=True)
class ApprovalStatement:
    repo: str
    pr_number: int
    head_sha: str
    base_sha: str
    lane: str
    plan_sha256: str
    critic_verdict: str
    mutation_status: str
    owner_approval_required: bool
    owner_approved_head_sha: str | None
    issued_at: str
    expires_at: str
    key_id: str

    def to_canonical_bytes(self) -> bytes:
        payload = {
            "repo": self.repo,
            "pr_number": self.pr_number,
            "head_sha": self.head_sha,
            "base_sha": self.base_sha,
            "lane": self.lane,
            "plan_sha256": self.plan_sha256,
            "critic_verdict": self.critic_verdict,
            "mutation_status": self.mutation_status,
            "owner_approval_required": self.owner_approval_required,
            "owner_approved_head_sha": self.owner_approved_head_sha,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "key_id": self.key_id,
        }
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def dsse_pae(payload_type: str, payload: bytes) -> bytes:
    """DSSE Pre-Authentication Encoding (PAE) per in-toto DSSE spec."""
    pt_bytes = payload_type.encode("utf-8")
    return b"DSSEv1 " + str(len(pt_bytes)).encode("ascii") + b" " + pt_bytes + b" " + str(len(payload)).encode("ascii") + b" " + payload


def generate_ed25519_keypair() -> tuple[bytes, bytes]:
    """Generate (private_pem, public_pem) for Host Controller / CI verification."""
    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_pem = priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return priv_pem, pub_pem


def sign_approval_dsse(
    statement: ApprovalStatement,
    *,
    private_key_pem: bytes,
) -> dict[str, Any]:
    """Host-Controller-only signing of an ApprovalStatement into a DSSE envelope."""
    if statement.owner_approval_required and statement.owner_approved_head_sha != statement.head_sha:
        raise ApprovalVerificationError(
            "cannot sign approval DSSE: owner approval is required for exact head_sha"
        )
    if statement.critic_verdict != "PASS":
        raise ApprovalVerificationError(f"cannot sign approval DSSE with critic_verdict={statement.critic_verdict!r}")
    if statement.mutation_status not in {"KILLED", "SKIPPED_LANE0"}:
        raise ApprovalVerificationError(
            f"cannot sign approval DSSE with mutation_status={statement.mutation_status!r}"
        )

    key = serialization.load_pem_private_key(private_key_pem, password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ApprovalVerificationError("private key must be Ed25519")

    payload = statement.to_canonical_bytes()
    pae = dsse_pae(DSSE_PAYLOAD_TYPE, payload)
    sig = key.sign(pae)
    return {
        "payloadType": DSSE_PAYLOAD_TYPE,
        "payload": base64.b64encode(payload).decode("ascii"),
        "signatures": [
            {
                "keyid": statement.key_id,
                "sig": base64.b64encode(sig).decode("ascii"),
            }
        ],
    }


def verify_approval_dsse(
    envelope: dict[str, Any],
    *,
    public_key_pem: bytes,
    expected_repo: str,
    expected_pr_number: int,
    expected_head_sha: str,
    expected_base_sha: str,
    mode: ApprovalWallMode = "enforce",
    now: datetime | None = None,
) -> tuple[bool, str, dict[str, Any] | None]:
    """Verify DSSE approval envelope using ONLY the Ed25519 public key (CI-safe).

    Enforces exact-head binding (invalidates on any new push) and expiry.
    In `off` mode returns `(True, "wall_off", None)`; in `warn` mode returns `(True, reason, payload)`
    on failure; in `enforce` mode raises `ApprovalVerificationError`.
    """
    if mode == "off":
        return True, "wall_off", None

    def _fail(reason: str) -> tuple[bool, str, dict[str, Any] | None]:
        if mode == "warn":
            return True, f"warn:{reason}", None
        raise ApprovalVerificationError(reason)

    try:
        pub = serialization.load_pem_public_key(public_key_pem)
        if not isinstance(pub, Ed25519PublicKey):
            return _fail("public key must be Ed25519")
        if envelope.get("payloadType") != DSSE_PAYLOAD_TYPE:
            return _fail(f"unexpected DSSE payloadType={envelope.get('payloadType')!r}")
        payload = base64.b64decode(envelope["payload"], validate=True)
        sigs = envelope.get("signatures") or []
        if not sigs:
            return _fail("DSSE envelope has no signatures")
        pae = dsse_pae(DSSE_PAYLOAD_TYPE, payload)
        verified = False
        for entry in sigs:
            raw_sig = base64.b64decode(entry["sig"], validate=True)
            try:
                pub.verify(raw_sig, pae)
                verified = True
                break
            except InvalidSignature:
                continue
        if not verified:
            return _fail("Ed25519 signature verification failed")

        stmt = json.loads(payload.decode("utf-8"))
        if stmt.get("repo") != expected_repo:
            return _fail(f"repo mismatch: {stmt.get('repo')!r} != {expected_repo!r}")
        if int(stmt.get("pr_number", -1)) != expected_pr_number:
            return _fail(f"pr_number mismatch: {stmt.get('pr_number')} != {expected_pr_number}")
        if stmt.get("head_sha") != expected_head_sha:
            return _fail(
                f"exact-head invalidation: attested head {stmt.get('head_sha')!r} != current head {expected_head_sha!r}"
            )
        if stmt.get("base_sha") != expected_base_sha:
            return _fail(f"base_sha mismatch: {stmt.get('base_sha')!r} != {expected_base_sha!r}")
        if stmt.get("critic_verdict") != "PASS":
            return _fail(f"critic_verdict is not PASS: {stmt.get('critic_verdict')!r}")
        if stmt.get("owner_approval_required") and stmt.get("owner_approved_head_sha") != expected_head_sha:
            return _fail("owner approval missing or invalidated for current head_sha")

        check_now = now or datetime.now(timezone.utc)
        expires = datetime.fromisoformat(str(stmt["expires_at"]))
        if check_now > expires:
            return _fail(f"approval DSSE expired at {stmt['expires_at']}")
        return True, "verified", stmt
    except ApprovalVerificationError:
        raise
    except Exception as exc:
        return _fail(f"malformed DSSE envelope: {exc}")


def make_statement(
    *,
    repo: str,
    pr_number: int,
    head_sha: str,
    base_sha: str,
    lane: str,
    plan_sha256: str,
    critic_verdict: str,
    mutation_status: str,
    owner_approval_required: bool,
    owner_approved_head_sha: str | None = None,
    key_id: str = "ce4-host-ed25519-1",
    ttl_seconds: int = 3600,
    now: datetime | None = None,
) -> ApprovalStatement:
    issued = now or datetime.now(timezone.utc)
    expires = issued + timedelta(seconds=ttl_seconds)
    return ApprovalStatement(
        repo=repo,
        pr_number=pr_number,
        head_sha=head_sha,
        base_sha=base_sha,
        lane=lane,
        plan_sha256=plan_sha256,
        critic_verdict=critic_verdict,
        mutation_status=mutation_status,
        owner_approval_required=owner_approval_required,
        owner_approved_head_sha=owner_approved_head_sha,
        issued_at=issued.isoformat(),
        expires_at=expires.isoformat(),
        key_id=key_id,
    )
