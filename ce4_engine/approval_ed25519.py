"""Ed25519 / DSSE Approval Capability Gate (replaces legacy HMAC-SHA256).

Hardened:
- Strict PAE Ed25519 signing/verification (CI verifies with public key ONLY).
- Rejects `SKIPPED_LANE0` on any non-`lane_0_fast_path` statement (both sign & verify).
- Binds `diff_sha256` and `proof_sha256` digests, enforces `MAX_TTL_SECONDS = 7200`,
  and validates `lane`, `mutation_status`, `key_id`, `issued_at`, and `expires_at`.
- In `warn` mode returns `(False, "warn:<reason>", None)` on failure (never reports ok=True on bad sig!).
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from typing import Any, Final, Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

DSSE_PAYLOAD_TYPE: Final[str] = "application/vnd.ce4.approval.v1+json"
MAX_TTL_SECONDS: Final[int] = 7200
VALID_LANES: Final[frozenset[str]] = frozenset({"lane_0_fast_path", "lane_1_unguarded", "lane_2_guarded"})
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
    diff_sha256: str = ""
    proof_sha256: str = ""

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
            "diff_sha256": self.diff_sha256,
            "proof_sha256": self.proof_sha256,
        }
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def dsse_pae(payload_type: str, payload: bytes) -> bytes:
    """DSSE Pre-Authentication Encoding (PAE) per in-toto DSSE spec."""
    pt_bytes = payload_type.encode("utf-8")
    return (
        b"DSSEv1 "
        + str(len(pt_bytes)).encode("ascii")
        + b" "
        + pt_bytes
        + b" "
        + str(len(payload)).encode("ascii")
        + b" "
        + payload
    )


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


def _validate_statement_semantics(stmt: dict[str, Any]) -> str | None:
    lane = stmt.get("lane")
    if lane not in VALID_LANES:
        return f"invalid lane={lane!r}"
    if stmt.get("critic_verdict") != "PASS":
        return f"critic_verdict is not PASS: {stmt.get('critic_verdict')!r}"
    mut = stmt.get("mutation_status")
    if lane == "lane_0_fast_path":
        if mut not in {"KILLED", "SKIPPED_LANE0"}:
            return f"invalid mutation_status={mut!r} for lane_0_fast_path"
    else:
        if mut != "KILLED":
            return f"non-lane-0 statement requires mutation_status='KILLED', got {mut!r}"
    if not str(stmt.get("key_id") or "").strip():
        return "missing key_id"
    issued = datetime.fromisoformat(str(stmt["issued_at"]))
    expires = datetime.fromisoformat(str(stmt["expires_at"]))
    ttl = (expires - issued).total_seconds()
    if ttl <= 0 or ttl > MAX_TTL_SECONDS:
        return f"TTL {ttl}s out of bounds (1..{MAX_TTL_SECONDS}s)"
    return None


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
    payload = statement.to_canonical_bytes()
    err = _validate_statement_semantics(json.loads(payload.decode("utf-8")))
    if err is not None:
        raise ApprovalVerificationError(f"cannot sign approval DSSE: {err}")

    key = serialization.load_pem_private_key(private_key_pem, password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ApprovalVerificationError("private key must be Ed25519")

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
    expected_lane: str | None = None,
    expected_diff_sha256: str | None = None,
    mode: ApprovalWallMode = "enforce",
    now: datetime | None = None,
) -> tuple[bool, str, dict[str, Any] | None]:
    """Verify DSSE approval envelope using ONLY the Ed25519 public key (CI-safe)."""
    if mode == "off":
        return True, "wall_off", None

    def _fail(reason: str) -> tuple[bool, str, dict[str, Any] | None]:
        if mode == "warn":
            return False, f"warn:{reason}", None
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
        verified_keyid: str | None = None
        for entry in sigs:
            raw_sig = base64.b64decode(entry["sig"], validate=True)
            try:
                pub.verify(raw_sig, pae)
                verified_keyid = str(entry.get("keyid") or "")
                break
            except InvalidSignature:
                continue
        if verified_keyid is None:
            return _fail("Ed25519 signature verification failed")

        stmt = json.loads(payload.decode("utf-8"))
        sem_err = _validate_statement_semantics(stmt)
        if sem_err is not None:
            return _fail(sem_err)
        if stmt.get("key_id") != verified_keyid:
            return _fail("envelope signature keyid does not match statement key_id")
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
        if expected_lane is not None and stmt.get("lane") != expected_lane:
            return _fail(f"lane mismatch: {stmt.get('lane')!r} != {expected_lane!r}")
        if expected_diff_sha256 is not None and stmt.get("diff_sha256") != expected_diff_sha256:
            return _fail("diff_sha256 binding mismatch")
        if stmt.get("owner_approval_required") and stmt.get("owner_approved_head_sha") != expected_head_sha:
            return _fail("owner approval missing or invalidated for current head_sha")

        check_now = now or datetime.now(timezone.utc)
        issued = datetime.fromisoformat(str(stmt["issued_at"]))
        expires = datetime.fromisoformat(str(stmt["expires_at"]))
        if check_now < issued - timedelta(seconds=30):
            return _fail(f"approval DSSE not yet valid (issued_at={stmt['issued_at']})")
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
    diff_sha256: str = "",
    proof_sha256: str = "",
    key_id: str = "ce4-host-ed25519-1",
    ttl_seconds: int = 3600,
    now: datetime | None = None,
) -> ApprovalStatement:
    if not (1 <= ttl_seconds <= MAX_TTL_SECONDS):
        raise ApprovalVerificationError(f"ttl_seconds must be in 1..{MAX_TTL_SECONDS}, got {ttl_seconds}")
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
        diff_sha256=diff_sha256,
        proof_sha256=proof_sha256,
    )
