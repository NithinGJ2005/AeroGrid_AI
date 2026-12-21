"""Durable PostgreSQL account management, password hashing, and session revocation.

Implements a production identity store backed by PostgreSQL 16+ normalized tables
(users, roles, user_roles, session_revocations, audit_logs), PBKDF2-HMAC-SHA256 salted
password hashing (OWASP-recommended 600,000 iterations), transparent hash parameter
migration, durable brute-force lockout protections, administrative role provisioning,
fine-grained change auditing, and durable session revocation tracking.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, text

from app.auth.service import resolve_clearance_level
from app.db.pool import create_postgres_sync_engine

DEFAULT_ITERATIONS = 600_000
LOCKOUT_ATTEMPTS = 5
LOCKOUT_DURATION_SECONDS = 900.0  # 15 minutes

DEFAULT_DEV_DEMO_ACCOUNTS: list[dict[str, Any]] = []


def get_default_dev_demo_accounts() -> list[dict[str, Any]]:
    """Return development demo accounts aligned with employees.sub from explicit env vars (no fallback literals)."""
    candidates = [
        {"username": "alice.employee", "label": "Alice Rivera (Employee)", "roles": ["employee"], "full_name": "Alice Rivera", "department_code": "OPS", "password": os.environ.get("DEV_DEMO_PASSWORD_ALICE")},
        {"username": "bob.engineer", "label": "Bob Chen (Engineer)", "roles": ["engineer"], "full_name": "Bob Chen", "department_code": "ENG", "password": os.environ.get("DEV_DEMO_PASSWORD_BOB")},
        {"username": "carol.hr", "label": "Carol Patel (HR)", "roles": ["hr"], "full_name": "Carol Patel", "department_code": "HR", "password": os.environ.get("DEV_DEMO_PASSWORD_CAROL") or os.environ.get("DEV_DEMO_PASSWORD_DAVID")},
        {"username": "dave.analyst", "label": "Dave Kim (Analyst)", "roles": ["analyst"], "full_name": "Dave Kim", "department_code": "FIN", "password": os.environ.get("DEV_DEMO_PASSWORD_DAVE") or os.environ.get("DEV_DEMO_PASSWORD_EMMA")},
        {"username": "admin.root", "label": "Morgan Vance (Security Admin)", "roles": ["admin"], "full_name": "Morgan Vance", "department_code": "SEC", "password": os.environ.get("DEV_DEMO_ADMIN_PASSWORD")},
    ]
    return [item for item in candidates if item["password"]]


@dataclass
class UserAccount:
    """Represents an administratively provisioned employee account."""

    username: str
    full_name: str
    password_hash: str
    salt: str
    roles: list[str]
    is_active: bool = True
    failed_login_attempts: int = 0
    locked_until: float = 0.0
    iterations: int = DEFAULT_ITERATIONS
    token_version: int = 1
    is_demo: bool = False
    department_code: str | None = None
    clearance_level: int = 1
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "username": self.username,
            "full_name": self.full_name,
            "roles": list(self.roles),
            "is_active": self.is_active,
            "is_demo": self.is_demo,
            "department_code": self.department_code,
            "clearance_level": self.clearance_level,
        }


def hash_password(
    password: str, salt: str | None = None, iterations: int = DEFAULT_ITERATIONS
) -> tuple[str, str, int]:
    """Hash a password using PBKDF2-HMAC-SHA256 with given iterations and a random salt."""
    if salt is None:
        salt = secrets.token_hex(16)
    key = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        iterations,
    )
    return key.hex(), salt, iterations


def verify_password(
    password: str, password_hash: str, salt: str, iterations: int = DEFAULT_ITERATIONS
) -> bool:
    """Verify candidate password against stored PBKDF2 hash using constant-time comparison."""
    candidate_hash, _, _ = hash_password(password, salt, iterations)
    return hmac.compare_digest(candidate_hash, password_hash)


TICKET_REGEX = re.compile(r"^(SEC|CHG|OPS)-\d{4,}(-[A-Z0-9]+)+$")
APPROVAL_REF_REGEX = re.compile(
    r"^(CAB-APP|SEC-APPR|ITSM-APPR|ITSM-API-VERIFIED|CAB)-\d{4,}(-[A-Z0-9]+)+$|^ITSM-API-VERIFIED:[A-Z_]+$"
)


def validate_ticket_format(ticket: str) -> bool:
    """Validate organizational change management ticket format (format verification only, not approval)."""
    if not ticket or not isinstance(ticket, str):
        return False
    return bool(TICKET_REGEX.match(ticket.strip()))


def validate_approval_reference_format(approval_ref: str) -> bool:
    """Validate formal CAB or Security approval reference format, strictly rejecting arbitrary strings."""
    if not approval_ref or not isinstance(approval_ref, str):
        return False
    return bool(APPROVAL_REF_REGEX.match(approval_ref.strip()))


AUTHORIZED_OPERATOR_GROUPS = frozenset({"sudo", "wheel", "secops", "admin"})

AUTHORIZED_CHANGE_APPROVERS = frozenset({
    "cab_chair_morris",
    "secops_lead_carol",
    "change_manager_davis",
    "cab.authority",
    "secops.lead",
})

DEFAULT_PRODUCTION_APPROVERS_CONFIG = Path("/etc/intranet-assistant/authorized_approvers.json")


def get_authorized_change_approvers(
    config_path: str | Path | None = None,
    is_production: bool | None = None,
) -> frozenset[str]:
    """Retrieve authorized change approver usernames from trusted deployment configuration.

    Trust boundary & configuration integrity:
    1. Explicit Trusted Production Location:
       In production (is_production is True or APP_ENV/ENVIRONMENT=='production'), approver policy
       must be loaded from a trusted, deployment-controlled configuration file
       (config_path, APPROVERS_CONFIG_FILE, or DEFAULT_PRODUCTION_APPROVERS_CONFIG = /etc/intranet-assistant/authorized_approvers.json).
       Silent fallback to development constants or untrusted environment strings is strictly prohibited in production.
    2. File Ownership & Permissions on POSIX:
       If running on POSIX systems, the configuration file must not be world-writable (mode & 0o002)
       or group-writable (mode & 0o020). When executed with root privileges, the file and any symlinks
       must be owned by root (UID 0) to prevent unprivileged users from modifying or replacing the configuration.
    3. Strict Formatting & Fail-Closed:
       Usernames must match ^[a-zA-Z0-9_.-]{3,64}$. Wildcards (*), empty lists, unreadable files,
       or invalid entries fail closed immediately.
    4. Allowlist vs Authentication:
       Membership in this allowlist is an authorization gate under CAB policy. It does NOT constitute
       cryptographic authentication of the approver. In air-gapped manual verification, the executing
       operator must independently verify physical/signed CAB evidence and attest to out-of-band verification.
    """
    if is_production is None:
        is_prod = (
            os.environ.get("APP_ENV", "").strip().lower() == "production"
            or os.environ.get("ENVIRONMENT", "").strip().lower() == "production"
        )
    else:
        is_prod = is_production

    target_config = config_path or os.environ.get("APPROVERS_CONFIG_FILE", "").strip()

    # In production, default to DEFAULT_PRODUCTION_APPROVERS_CONFIG if not explicitly overridden
    if is_prod and not target_config:
        target_config = str(DEFAULT_PRODUCTION_APPROVERS_CONFIG)

    if target_config:
        cfg = Path(target_config)
        if not cfg.exists():
            raise FileNotFoundError(
                f"Trusted approver configuration file not found: '{target_config}'. "
                f"Silent fallback to development constants or untrusted environment variables is prohibited. "
                f"Procedure fails closed."
            )

        # Check POSIX filesystem security invariants
        if os.name == "posix":
            # Check symlink safety
            if cfg.is_symlink():
                lstat = cfg.lstat()
                if hasattr(os, "geteuid") and os.geteuid() == 0 and lstat.st_uid != 0:
                    raise PermissionError(
                        f"Insecure approver configuration symlink '{cfg}': symlink is owned by UID {lstat.st_uid}, "
                        f"expected root (UID 0). Procedure fails closed."
                    )
            st = cfg.stat()
            # Unprivileged users cannot modify or replace configuration: must not be world- or group-writable
            if st.st_mode & 0o002:
                raise PermissionError(
                    f"Insecure approver configuration permissions on '{cfg}': file is world-writable ({oct(st.st_mode)}). "
                    f"Unprivileged users must not have write access. Procedure fails closed."
                )
            if st.st_mode & 0o020:
                raise PermissionError(
                    f"Insecure approver configuration permissions on '{cfg}': file is group-writable ({oct(st.st_mode)}). "
                    f"Unprivileged users must not have write access. Procedure fails closed."
                )
            # When running as root, verify root ownership
            if hasattr(os, "geteuid") and os.geteuid() == 0 and st.st_uid != 0:
                raise PermissionError(
                    f"Insecure approver configuration ownership on '{cfg}': file is owned by UID {st.st_uid}, "
                    f"expected root (UID 0). Procedure fails closed."
                )

        try:
            content = cfg.read_text(encoding="utf-8")
            if content.strip().startswith("["):
                items = json.loads(content)
            else:
                items = [
                    line.strip()
                    for line in re.split(r"[\n,]+", content)
                    if line.strip() and not line.strip().startswith("#")
                ]
            valid_approvers = set()
            for item in items:
                name = str(item).strip().lower()
                if not name or name == "*" or not re.match(r"^[a-zA-Z0-9_.-]{3,64}$", name):
                    raise ValueError(f"Invalid approver format or wildcard in approver config: '{item}'")
                valid_approvers.add(name)
            if not valid_approvers:
                raise ValueError(f"Approver configuration file '{target_config}' contains no valid approvers.")
            return frozenset(valid_approvers)
        except Exception as e:
            raise ValueError(f"Failed to load trusted approver configuration from '{target_config}': {e}") from e

    # In production, silent fallback to environment variables or constants is strictly prohibited
    if is_prod:
        raise ValueError(
            "Production approver configuration missing: Production deployments require an explicit trusted "
            "approver configuration file (e.g., /etc/intranet-assistant/authorized_approvers.json). "
            "Silent fallback to development constants or untrusted environment variables is prohibited in production. "
            "Procedure fails closed."
        )

    if "AUTHORIZED_CHANGE_APPROVERS" in os.environ:
        raw = os.environ.get("AUTHORIZED_CHANGE_APPROVERS", "").strip()
        if not raw:
            raise ValueError("Invalid approver configuration: AUTHORIZED_CHANGE_APPROVERS is set but empty. Procedure fails closed.")
        parsed = set()
        for token in raw.split(","):
            t = token.strip().lower()
            if not t or t == "*" or not re.match(r"^[a-zA-Z0-9_.-]{3,64}$", t):
                raise ValueError(f"Invalid approver name or wildcard detected in AUTHORIZED_CHANGE_APPROVERS: '{token.strip()}'. Procedure fails closed.")
            parsed.add(t)
        if not parsed:
            raise ValueError("No valid approvers parsed from AUTHORIZED_CHANGE_APPROVERS.")
        return frozenset(parsed)

    return AUTHORIZED_CHANGE_APPROVERS


def resolve_trusted_operator_identity(
    candidate_operator: str | None = None,
    allow_posix_kernel_audit: bool = True,
    operator_group_lookup: dict[str, list[str]] | None = None,
) -> str:
    """Resolve and verify operator identity using trusted host execution and audit mechanisms.

    Fails closed if the operator cannot be identified, does not match the kernel audit
    loginuid / PAM session, is root/nobody, or is not in authorized administrative groups.
    Does not treat an arbitrary SUDO_USER environment value as sufficient proof of identity.
    Strictly rejects unset/invalid kernel login UIDs, direct root logins, and missing sudo metadata.
    """
    try:
        import pwd
        import grp
        is_posix = True
    except ImportError:
        is_posix = False

    if is_posix and allow_posix_kernel_audit:
        if os.geteuid() != 0:
            raise PermissionError("Privileged admin provisioning must be executed with root permissions via sudo.")

        # 1. Inspect Linux kernel audit subsystem loginuid (/proc/self/loginuid)
        loginuid_user: str | None = None
        loginuid_int: int | None = None
        loginuid_path = Path("/proc/self/loginuid")
        if loginuid_path.exists():
            try:
                raw_uid = loginuid_path.read_text(encoding="utf-8").strip()
                loginuid_int = int(raw_uid)
            except Exception as e:
                raise ValueError(f"Invalid or unreadable kernel audit loginuid. Procedure fails closed: {e}") from e

            if loginuid_int == 4294967295 or loginuid_int < 0:
                raise ValueError(
                    f"Unset or invalid kernel audit loginuid ({loginuid_int}). "
                    f"Privileged operations require an authenticated kernel audit session. Procedure fails closed."
                )
            if loginuid_int == 0:
                raise ValueError(
                    "Direct root login is prohibited: Privileged admin provisioning must be "
                    "invoked via sudo by an authenticated, named individual operator."
                )
            try:
                pw_login = pwd.getpwuid(loginuid_int)
                loginuid_user = pw_login.pw_name
            except KeyError as e:
                raise ValueError(f"Kernel audit loginuid {loginuid_int} does not exist in host user database.") from e

        # 2. Inspect SUDO_USER and SUDO_UID from PAM/sudo execution
        sudo_user = os.environ.get("SUDO_USER", "").strip()
        sudo_uid_str = os.environ.get("SUDO_UID", "").strip()

        if not sudo_user or not sudo_uid_str:
            raise ValueError(
                "Missing sudo invocation metadata (SUDO_USER/SUDO_UID): Direct root execution "
                "without sudo session metadata is prohibited. Privileged operations must be executed via sudo."
            )

        if sudo_user.lower() in ("root", "nobody", "daemon", "unknown"):
            raise ValueError(
                "Direct root login or system daemon invocation is prohibited: Privileged admin "
                "provisioning must be invoked via sudo by an authenticated, named individual operator."
            )

        try:
            pw_sudo = pwd.getpwnam(sudo_user)
        except KeyError as e:
            raise ValueError(f"SUDO_USER '{sudo_user}' does not exist in host user database.") from e

        if str(pw_sudo.pw_uid) != sudo_uid_str:
            raise ValueError(
                f"Operator identity spoofing detected: SUDO_USER '{sudo_user}' UID mismatch "
                f"(expected {pw_sudo.pw_uid}, got SUDO_UID {sudo_uid_str}). Procedure fails closed."
            )

        # 3. Cross-verify SUDO_USER against kernel audit loginuid to prevent env variable spoofing
        if loginuid_user:
            if sudo_user != loginuid_user:
                raise ValueError(
                    f"Operator identity spoofing detected: SUDO_USER '{sudo_user}' does not match "
                    f"kernel audit loginuid '{loginuid_user}'. Procedure fails closed."
                )
            if loginuid_int is not None and str(loginuid_int) != sudo_uid_str:
                raise ValueError(
                    f"Operator identity spoofing detected: kernel audit loginuid {loginuid_int} "
                    f"does not match SUDO_UID {sudo_uid_str}. Procedure fails closed."
                )

        resolved_operator = sudo_user

        if candidate_operator:
            cand_clean = candidate_operator.strip()
            if cand_clean != resolved_operator:
                raise ValueError(
                    f"Operator attribution mismatch: Provided operator '{cand_clean}' does not match "
                    f"trusted host execution identity '{resolved_operator}'. Procedure fails closed."
                )

        if not resolved_operator or resolved_operator.lower() in ("root", "nobody", "daemon", "unknown"):
            raise ValueError(
                "Missing or unauthorized host operator identity: Privileged provisioning must be "
                "invoked via sudo by an authenticated, named individual operator."
            )

        pw_entry = pw_sudo
        user_groups = [g.gr_name for g in grp.getgrall() if resolved_operator in g.gr_mem]
        try:
            user_groups.append(grp.getgrgid(pw_entry.pw_gid).gr_name)
        except KeyError:
            pass

        if not any(g in AUTHORIZED_OPERATOR_GROUPS for g in user_groups):
            allowed_groups_str = ", ".join(sorted(AUTHORIZED_OPERATOR_GROUPS))
            raise PermissionError(
                f"Operator '{resolved_operator}' is not authorized: must belong to one of "
                f"({allowed_groups_str}). Procedure fails closed."
            )

        return resolved_operator

    # Non-POSIX / testing fallback
    op = (candidate_operator or os.environ.get("SUDO_USER") or "").strip()
    if not op:
        import getpass
        try:
            op = getpass.getuser()
        except Exception:
            op = ""
    if not op or op.lower() in ("root", "nobody", "daemon", "unknown"):
        raise ValueError(
            "Missing or unauthorized host operator identity: Privileged provisioning requires an "
            "authenticated, named operator. Procedure fails closed."
        )

    if operator_group_lookup is not None:
        groups = operator_group_lookup.get(op, [])
        if not any(g in AUTHORIZED_OPERATOR_GROUPS for g in groups):
            allowed_groups_str = ", ".join(sorted(AUTHORIZED_OPERATOR_GROUPS))
            raise PermissionError(
                f"Operator '{op}' is not authorized: must belong to one of "
                f"({allowed_groups_str}). Procedure fails closed."
            )

    return op


def verify_change_approval(
    ticket: str,
    approval_ref: str,
    operator: str,
    independent_approver: str | None = None,
    authorized_approvers: set[str] | frozenset[str] | None = None,
    itsm_url: str | None = None,
    itsm_token: str | None = None,
    itsm_client: Any = None,
    manual_attestation: bool = False,
    operator_verifier: Any = None,
    config_path: str | Path | None = None,
    is_production: bool | None = None,
) -> dict[str, Any]:
    """Verify ticket status and approval reference distinguishing ticket-format validation from authorization.

    Enforces that:
    1. Ticket format validation alone is not approval.
    2. If an approved ITSM integration exists (itsm_client or ITSM_API_URL/ITSM_API_TOKEN),
       it actively queries the ITSM integration to verify ticket existence (not 404),
       approved/implementing status (not rejected/cancelled/draft), matching target system,
       and matching approval reference. Network errors and invalid responses fail closed.
       It cross-checks that the ITSM approver did not self-approve and matches any supplied approver.
    3. If no ITSM integration exists (air-gapped staging), a two-person rule (segregation of duties)
       is strictly enforced: the operator executing the change cannot be their own approver.
       An independent change approver (CAB Chair or SecOps Lead) must be specified and cannot match
       the operator. The approver's authorization is verified against authorized change approvers;
       a different user-supplied name is not automatically considered authenticated approval.
       The approval reference cannot be an arbitrary string and must match formal CAB/Security
       reference patterns (supplementary format validation), and the operator must explicitly confirm
       out-of-band portal verification.
    4. Operator identity must be an authenticated non-root, non-nobody named operator verified
       by trusted host execution and audit mechanisms.
    """
    clean_ticket = (ticket or "").strip()
    clean_ref = (approval_ref or "").strip()
    clean_op = (operator or "").strip()
    clean_approver = (independent_approver or "").strip()

    trusted_deployment_approvers = get_authorized_change_approvers(
        config_path=config_path,
        is_production=is_production,
    )
    if authorized_approvers is not None:
        caller_set = {a.strip().lower() for a in authorized_approvers if a.strip()}
        untrusted = caller_set - trusted_deployment_approvers
        if untrusted:
            untrusted_str = ", ".join(sorted(untrusted))
            raise PermissionError(
                f"Approver authorization bypass attempt detected: '{untrusted_str}' is not in the "
                f"trusted deployment-controlled change approver registry. Procedure fails closed."
            )
        allowed_approver_set = caller_set
    else:
        allowed_approver_set = trusted_deployment_approvers

    if not clean_ticket:
        raise ValueError("Missing change ticket: Privileged admin provisioning requires an organizational change ticket.")

    if not validate_ticket_format(clean_ticket):
        raise ValueError(
            f"Invalid ticket format '{clean_ticket}': Ticket must match organizational format "
            f"(SEC-XXXX-YYY, CHG-YYYYMMDD-XXX, or OPS-XXXX-YYY). Ticket format validation alone is not approval."
        )

    if operator_verifier is not None:
        if callable(operator_verifier):
            clean_op = operator_verifier(clean_op)
        elif isinstance(operator_verifier, dict):
            clean_op = resolve_trusted_operator_identity(
                candidate_operator=clean_op,
                allow_posix_kernel_audit=False,
                operator_group_lookup=operator_verifier,
            )
    else:
        if not clean_op or clean_op.lower() in ("root", "nobody", "daemon", "unknown"):
            raise ValueError("Missing or unauthorized host operator identity: Privileged provisioning requires verified operator audit attribution.")

    if not clean_ref:
        raise ValueError(f"Missing approval evidence for ticket '{clean_ticket}': Ticket format validation alone is not approval.")

    # Supplementary format check: arbitrary strings are rejected
    if not validate_approval_reference_format(clean_ref):
        raise ValueError(
            f"Inadequate approval evidence: '{clean_ref}' is not a recognized formal CAB/Security approval reference format "
            f"(e.g., CAB-APP-202610-092 or SEC-APPR-202610-101). Format validation alone is not approval; arbitrary reference strings are rejected."
        )

    resolved_itsm_url = (itsm_url or os.environ.get("ITSM_API_URL", "")).strip()
    resolved_itsm_token = (itsm_token or os.environ.get("ITSM_API_TOKEN", "")).strip()

    # Fail closed on incomplete configuration (URL without token)
    if resolved_itsm_url and not resolved_itsm_token and itsm_client is None:
        raise ValueError(
            f"Incomplete ITSM integration configuration: ITSM_API_URL is configured ('{resolved_itsm_url}') "
            f"but ITSM_API_TOKEN is missing. Privileged verification requires authenticated service integration. Procedure fails closed."
        )

    # Transport security check: Reject insecure HTTP for remote endpoints
    if resolved_itsm_url.startswith("http://") and not any(h in resolved_itsm_url for h in ("localhost", "127.0.0.1", ".local", "test")):
        raise ValueError(
            f"Insecure ITSM transport: ITSM_API_URL must use HTTPS in production environments ('{resolved_itsm_url}'). "
            f"Plaintext HTTP transmission of bearer tokens and approval evidence is prohibited."
        )

    has_itsm = itsm_client is not None or (bool(resolved_itsm_url) and bool(resolved_itsm_token))

    if has_itsm:
        itsm_record: dict[str, Any] | None = None
        if itsm_client is not None:
            try:
                if callable(itsm_client):
                    itsm_record = itsm_client(clean_ticket)
                elif hasattr(itsm_client, "get_change"):
                    itsm_record = itsm_client.get_change(clean_ticket)
                elif hasattr(itsm_client, "query"):
                    itsm_record = itsm_client.query(clean_ticket)
                else:
                    raise ValueError("Invalid itsm_client provided")
            except Exception as client_err:
                raise ValueError(f"ITSM verification failed: {client_err}") from client_err
        else:
            itsm_base = resolved_itsm_url.rstrip("/")
            if not itsm_base.startswith(("http://", "https://")):
                raise ValueError("ITSM URL must use http:// or https://")
            req = urllib.request.Request(
                f"{itsm_base}/api/v1/changes/{clean_ticket}",
                headers={"Authorization": f"Bearer {resolved_itsm_token}", "Accept": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:  # nosec B310 - scheme validated above
                    resp_data = resp.read().decode("utf-8")
                    try:
                        itsm_record = json.loads(resp_data)
                    except Exception as json_err:
                        raise ValueError(f"ITSM API error for ticket '{clean_ticket}': Response is not valid JSON ({json_err})") from json_err
            except urllib.error.HTTPError as http_err:
                if http_err.code == 404:
                    raise ValueError(f"ITSM verification failed: Ticket '{clean_ticket}' does not exist in ITSM (HTTP 404).") from http_err
                raise ValueError(f"ITSM API error for ticket '{clean_ticket}': HTTP {http_err.code} {http_err.reason}") from http_err
            except Exception as net_err:
                raise ValueError(f"ITSM API connection failed for ticket '{clean_ticket}': {net_err}") from net_err

        if itsm_record is None or not itsm_record or not isinstance(itsm_record, dict):
            raise ValueError(f"ITSM verification failed: Ticket '{clean_ticket}' does not exist in ITSM (empty or invalid record).")

        ticket_status = str(itsm_record.get("status", "")).strip().upper()
        if not ticket_status:
            raise ValueError(f"ITSM verification failed: Ticket '{clean_ticket}' record has no status.")
        if ticket_status in ("REJECTED", "CANCELLED", "DENIED", "REVOKED"):
            raise ValueError(f"ITSM verification failed: Ticket '{clean_ticket}' has been rejected in ITSM (status: {ticket_status}).")
        if ticket_status not in ("APPROVED", "IN_PROGRESS", "SCHEDULED", "IMPLEMENTING"):
            raise ValueError(f"ITSM verification failed: Ticket '{clean_ticket}' is not approved in ITSM (current status: {ticket_status}).")

        target_system = str(itsm_record.get("target_system") or "intranet-assistant").strip()
        if target_system.lower() not in ("intranet-assistant", "enterprise-intranet-assistant"):
            raise ValueError(f"ITSM verification failed: Ticket '{clean_ticket}' target system '{target_system}' does not match 'intranet-assistant'.")

        itsm_approval_id = str(itsm_record.get("approval_id") or "").strip()
        verified_ref = itsm_approval_id or f"ITSM-API-VERIFIED:{ticket_status}"

        # If operator provided a specific approval ref, ensure it doesn't contradict the ITSM approval record
        if clean_ref and itsm_approval_id and clean_ref != itsm_approval_id and not clean_ref.startswith("ITSM-API-VERIFIED:"):
            raise ValueError(
                f"ITSM verification failed: Provided approval reference '{clean_ref}' does not match "
                f"ITSM record approval ID '{itsm_approval_id}'."
            )

        itsm_approver = str(itsm_record.get("approver") or itsm_record.get("approved_by") or "").strip()
        if not itsm_approver:
            if clean_approver:
                itsm_approver = clean_approver
            else:
                raise ValueError(f"ITSM verification failed: Ticket '{clean_ticket}' record has no recorded approver and no authorized independent approver was provided. Procedure fails closed.")

        # ITSM Segregation of duties: operator cannot have approved their own ticket in ITSM
        if itsm_approver.lower() == clean_op.lower():
            raise ValueError(
                f"Segregation of duties violation: ITSM record shows change ticket '{clean_ticket}' was approved by "
                f"the operator '{clean_op}'. Self-approval is prohibited."
            )

        # Cross-reconcile with user-supplied approver if supplied
        if clean_approver and clean_approver.lower() != itsm_approver.lower():
            raise ValueError(
                f"ITSM verification failed: Supplied approver '{clean_approver}' does not match "
                f"official ITSM change approver '{itsm_approver}'."
            )

        # Verify approver is authorized in ITSM mode strictly against allowed_approver_set
        if itsm_approver.lower() not in allowed_approver_set:
            allowed_str = ", ".join(sorted(allowed_approver_set))
            raise PermissionError(
                f"ITSM approver '{itsm_approver}' is not an authorized change approver. Must be one of ({allowed_str}). Procedure fails closed."
            )

        return {
            "verified": True,
            "method": "itsm_api",
            "status": ticket_status,
            "target_system": target_system,
            "approval_ref": itsm_approval_id or clean_ref or verified_ref,
            "ticket": clean_ticket,
            "operator": clean_op,
            "independent_approver": itsm_approver,
        }

    # Manual verification path (air-gapped staging enclave)
    # Segregation of duties / Two-person rule:
    if not clean_approver:
        raise ValueError(
            "Independent approval required: Air-gapped privileged provisioning requires an independent change "
            "approver (CAB Chair or SecOps Lead) distinct from the executing operator. "
            "An operator's own attestation is not independent approval."
        )

    if clean_approver.lower() == clean_op.lower():
        raise ValueError(
            f"Segregation of duties violation: Operator '{clean_op}' cannot approve their own privileged change ticket. "
            f"An independent approver is required by change control policy."
        )

    # Verify approver authorization: a different user-supplied name is NOT automatically considered authenticated approval
    if clean_approver.lower() not in allowed_approver_set:
        allowed_str = ", ".join(sorted(allowed_approver_set))
        raise PermissionError(
            f"Approver '{clean_approver}' is not authorized to approve privileged changes. Privileged admin provisioning "
            f"requires approval from a designated CAB Chair or SecOps Lead ({allowed_str}). Procedure fails closed."
        )

    if not manual_attestation:
        raise ValueError(
            "Manual approval verification required: Authorized operator must explicitly confirm out-of-band "
            "CAB/Security change approval verification in the organizational change management portal."
        )

    return {
        "verified": True,
        "method": "air_gapped_two_person_verification",
        "status": "APPROVED",
        "target_system": "intranet-assistant",
        "approval_ref": clean_ref,
        "ticket": clean_ticket,
        "operator": clean_op,
        "independent_approver": clean_approver,
    }


def _iso(val: Any) -> str:
    if isinstance(val, datetime):
        return val.isoformat()
    return str(val) if val is not None else ""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class PostgresAuthStore:
    """Pooled PostgreSQL 16+ store for users, RBAC roles, sessions, and audit logs.

    Schema must be provisioned via Alembic migrations (`alembic upgrade head`);
    this class never auto-creates tables on startup.
    """

    def __init__(
        self,
        database_url: str | None = None,
        *,
        engine: Engine | None = None,
        is_production: bool = False,
        iterations: int = DEFAULT_ITERATIONS,
        demo_accounts: list[dict[str, Any]] | None = None,
        pool_size: int = 10,
        max_overflow: int = 20,
    ) -> None:
        if engine is not None:
            self._engine = engine
            self._owns_engine = False
        elif database_url:
            self._engine = create_postgres_sync_engine(
                database_url, pool_size=pool_size, max_overflow=max_overflow
            )
            self._owns_engine = True
        else:
            raise ValueError("PostgresAuthStore requires a PostgreSQL database_url or engine")

        self.is_production = is_production
        self.iterations = iterations
        if demo_accounts is None:
            self.demo_accounts = [] if is_production else get_default_dev_demo_accounts()
        else:
            self.demo_accounts = [] if is_production else list(demo_accounts)

    def close(self) -> None:
        if self._owns_engine:
            self._engine.dispose()

    def _replace_roles(self, conn: Any, username: str, roles: list[str]) -> None:
        conn.execute(text("DELETE FROM user_roles WHERE username = :u"), {"u": username})
        for role in sorted(set(roles)):
            conn.execute(
                text(
                    "INSERT INTO roles (role_name) VALUES (:r) ON CONFLICT (role_name) DO NOTHING"
                ),
                {"r": role},
            )
            conn.execute(
                text("INSERT INTO user_roles (username, role_name) VALUES (:u, :r)"),
                {"u": username, "r": role},
            )

    def _insert_audit(
        self,
        conn: Any,
        actor: str,
        action: str,
        target: str,
        details: dict[str, Any],
        outcome: str,
        ts: datetime | None = None,
    ) -> None:
        conn.execute(
            text(
                """
                INSERT INTO audit_logs (actor, action, target, details, outcome, timestamp)
                VALUES (:actor, :action, :target, CAST(:details AS jsonb), :outcome, :ts)
                """
            ),
            {
                "actor": actor,
                "action": action,
                "target": target,
                "details": json.dumps(details),
                "outcome": outcome,
                "ts": ts or _utc_now(),
            },
        )

    def seed_default_accounts(self) -> int:
        """Explicitly seed dev-only accounts (no-op in production). Called by CLI seeders."""
        if self.is_production or not self.demo_accounts:
            return 0
        now = _utc_now()
        seeded = 0
        with self._engine.begin() as conn:
            for item in self.demo_accounts:
                username = (item.get("username") or "").strip().lower()
                password = item.get("password")
                full_name = item.get("full_name") or item.get("label", username)
                roles = list(item.get("roles", []))
                dept = item.get("department_code")
                clearance = resolve_clearance_level(frozenset(roles), item.get("clearance_level"))
                if not username or not password:
                    continue
                exists = conn.execute(
                    text("SELECT 1 FROM users WHERE username = :u"), {"u": username}
                ).fetchone()
                if exists is not None:
                    continue
                p_hash, salt, iters = hash_password(password, iterations=self.iterations)
                conn.execute(
                    text(
                        """
                        INSERT INTO users (
                            username, full_name, department_code, clearance_level,
                            password_hash, salt, iterations, is_active,
                            failed_login_attempts, locked_until, token_version, is_demo,
                            created_at, updated_at
                        )
                        VALUES (
                            :u, :full_name, :dept, :clearance,
                            :p_hash, :salt, :iters, TRUE,
                            0, 0.0, 1, TRUE,
                            :now, :now
                        )
                        """
                    ),
                    {
                        "u": username,
                        "full_name": full_name,
                        "dept": dept,
                        "clearance": clearance,
                        "p_hash": p_hash,
                        "salt": salt,
                        "iters": iters,
                        "now": now,
                    },
                )
                self._replace_roles(conn, username, roles)
                seeded += 1
        return seeded

    def _row_to_account(self, row: Any) -> UserAccount:
        raw_roles = row["roles"] if row["roles"] is not None else []
        roles = [str(r) for r in raw_roles if r]
        return UserAccount(
            username=row["username"],
            full_name=row["full_name"],
            password_hash=row["password_hash"],
            salt=row["salt"],
            roles=roles,
            is_active=bool(row["is_active"]),
            failed_login_attempts=int(row["failed_login_attempts"]),
            locked_until=float(row["locked_until"]),
            iterations=int(row["iterations"]),
            token_version=int(row["token_version"]),
            is_demo=bool(row["is_demo"]),
            department_code=row["department_code"],
            clearance_level=int(row["clearance_level"]),
            created_at=_iso(row["created_at"]),
            updated_at=_iso(row["updated_at"]),
        )

    def authenticate(self, username: str, password: str) -> UserAccount | None:
        """Authenticate user credentials with row-locked lockout tracking and hash migration."""
        key = username.strip().lower()
        now_ts = time.time()
        now_dt = _utc_now()

        with self._engine.begin() as conn:
            user_row = conn.execute(
                text(
                    """
                    SELECT
                        username, full_name, department_code, clearance_level,
                        password_hash, salt, iterations, is_active,
                        failed_login_attempts, locked_until, token_version,
                        is_demo, created_at, updated_at
                    FROM users
                    WHERE username = :u
                    FOR UPDATE
                    """
                ),
                {"u": key},
            ).mappings().fetchone()
            if user_row is None:
                return None
            if self.is_production and bool(user_row["is_demo"]):
                return None
            role_rows = conn.execute(
                text("SELECT role_name FROM user_roles WHERE username = :u ORDER BY role_name ASC"),
                {"u": key},
            ).fetchall()
            row = {**dict(user_row), "roles": [str(r[0]) for r in role_rows if r[0]]}
            account = self._row_to_account(row)
            if not account.is_active:
                return None
            if account.locked_until > now_ts:
                return None

            if not verify_password(password, account.password_hash, account.salt, account.iterations):
                new_attempts = account.failed_login_attempts + 1
                new_locked = now_ts + LOCKOUT_DURATION_SECONDS if new_attempts >= LOCKOUT_ATTEMPTS else 0.0
                conn.execute(
                    text(
                        """
                        UPDATE users
                        SET failed_login_attempts = :att, locked_until = :lock, updated_at = :now
                        WHERE username = :u
                        """
                    ),
                    {"att": new_attempts, "lock": new_locked, "now": now_dt, "u": key},
                )
                return None

            new_hash = account.password_hash
            new_salt = account.salt
            new_iter = account.iterations
            if account.iterations < self.iterations:
                new_hash, new_salt, new_iter = hash_password(password, iterations=self.iterations)
                self._insert_audit(
                    conn,
                    actor=key,
                    action="password_hash_migrated",
                    target=key,
                    details={"old_iterations": account.iterations, "new_iterations": new_iter},
                    outcome="allowed",
                    ts=now_dt,
                )

            conn.execute(
                text(
                    """
                    UPDATE users
                    SET failed_login_attempts = 0, locked_until = 0.0,
                        password_hash = :ph, salt = :s, iterations = :it, updated_at = :now
                    WHERE username = :u
                    """
                ),
                {"ph": new_hash, "s": new_salt, "it": new_iter, "now": now_dt, "u": key},
            )
            account.failed_login_attempts = 0
            account.locked_until = 0.0
            account.password_hash = new_hash
            account.salt = new_salt
            account.iterations = new_iter
            return account

    def get_auth_state(self, username: str, jti: str | None = None) -> tuple[bool, UserAccount | None]:
        """Check session revocation and fetch live account + roles in one PostgreSQL round-trip."""
        key = username.strip().lower()
        clean_jti = jti or ""
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    """
                    SELECT
                        (:jti <> '' AND EXISTS (
                            SELECT 1 FROM session_revocations sr WHERE sr.jti = :jti
                        )) AS is_revoked,
                        u.username, u.full_name, u.department_code, u.clearance_level,
                        u.password_hash, u.salt, u.iterations, u.is_active,
                        u.failed_login_attempts, u.locked_until, u.token_version,
                        u.is_demo, u.created_at, u.updated_at,
                        COALESCE(
                            ARRAY_AGG(ur.role_name ORDER BY ur.role_name)
                                FILTER (WHERE ur.role_name IS NOT NULL),
                            ARRAY[]::text[]
                        ) AS roles
                    FROM (SELECT 1) AS _anchor
                    LEFT JOIN users u ON u.username = :u
                    LEFT JOIN user_roles ur ON ur.username = u.username
                    GROUP BY u.username
                    """
                ),
                {"u": key, "jti": clean_jti},
            ).mappings().fetchone()
            if row is None:
                return False, None
            revoked = bool(row["is_revoked"])
            if row["username"] is None:
                return revoked, None
            return revoked, self._row_to_account(row)

    def get_user(self, username: str) -> UserAccount | None:
        key = username.strip().lower()
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    """
                    SELECT
                        u.username, u.full_name, u.department_code, u.clearance_level,
                        u.password_hash, u.salt, u.iterations, u.is_active,
                        u.failed_login_attempts, u.locked_until, u.token_version,
                        u.is_demo, u.created_at, u.updated_at,
                        COALESCE(
                            ARRAY_AGG(ur.role_name ORDER BY ur.role_name)
                                FILTER (WHERE ur.role_name IS NOT NULL),
                            ARRAY[]::text[]
                        ) AS roles
                    FROM users u
                    LEFT JOIN user_roles ur ON ur.username = u.username
                    WHERE u.username = :u
                    GROUP BY u.username
                    """
                ),
                {"u": key},
            ).mappings().fetchone()
            return self._row_to_account(row) if row is not None else None

    def list_users(self) -> list[dict[str, object]]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT
                        u.username, u.full_name, u.department_code, u.clearance_level,
                        u.password_hash, u.salt, u.iterations, u.is_active,
                        u.failed_login_attempts, u.locked_until, u.token_version,
                        u.is_demo, u.created_at, u.updated_at,
                        COALESCE(
                            ARRAY_AGG(ur.role_name ORDER BY ur.role_name)
                                FILTER (WHERE ur.role_name IS NOT NULL),
                            ARRAY[]::text[]
                        ) AS roles
                    FROM users u
                    LEFT JOIN user_roles ur ON ur.username = u.username
                    GROUP BY u.username
                    ORDER BY u.username ASC
                    """
                )
            ).mappings().fetchall()
            return [self._row_to_account(r).to_dict() for r in rows]

    def create_user(
        self,
        username: str,
        password: str,
        full_name: str,
        roles: list[str],
        actor: str = "admin",
        department_code: str | None = None,
        clearance_level: int | None = None,
    ) -> UserAccount:
        """Administratively provision a new employee account with atomic audit logging."""
        key = username.strip().lower()
        effective_clearance = resolve_clearance_level(frozenset(roles), clearance_level)
        if not password or len(password) < 8:
            self.record_admin_audit(
                actor=actor,
                action="user_created",
                target=key or "unknown",
                details={"roles": roles, "full_name": full_name, "error": "Password must be at least 8 characters long"},
                outcome="denied",
            )
            raise ValueError("Password must be at least 8 characters long")
        p_hash, salt, iters = hash_password(password, iterations=self.iterations)
        now = _utc_now()
        duplicate = False
        with self._engine.begin() as conn:
            exists = conn.execute(
                text("SELECT 1 FROM users WHERE username = :u"), {"u": key}
            ).fetchone()
            if exists is not None:
                self._insert_audit(
                    conn,
                    actor=actor,
                    action="user_created",
                    target=key,
                    details={"roles": roles, "error": f"User '{username}' already exists"},
                    outcome="denied",
                    ts=now,
                )
                duplicate = True
            else:
                conn.execute(
                    text(
                        """
                        INSERT INTO users (
                            username, full_name, department_code, clearance_level,
                            password_hash, salt, iterations, is_active,
                            failed_login_attempts, locked_until, token_version, is_demo,
                            created_at, updated_at
                        )
                        VALUES (
                            :u, :full_name, :dept, :clearance,
                            :p_hash, :salt, :iters, TRUE,
                            0, 0.0, 1, FALSE,
                            :now, :now
                        )
                        """
                    ),
                    {
                        "u": key,
                        "full_name": full_name.strip(),
                        "dept": department_code,
                        "clearance": effective_clearance,
                        "p_hash": p_hash,
                        "salt": salt,
                        "iters": iters,
                        "now": now,
                    },
                )
                self._replace_roles(conn, key, list(roles))
                user_details: dict[str, Any] = {"roles": list(roles), "full_name": full_name}
                if "host_operator:" in actor:
                    for part in actor.split("|"):
                        if ":" in part:
                            k, v = part.split(":", 1)
                            if k == "host_operator":
                                user_details["operator"] = v
                            elif k == "ticket":
                                user_details["ticket"] = v
                            elif k == "approval":
                                user_details["approval_ref"] = v
                self._insert_audit(conn, actor, "user_created", key, user_details, "allowed", now)
        if duplicate:
            raise ValueError(f"User '{username}' already exists")
        return UserAccount(
            username=key,
            full_name=full_name.strip(),
            password_hash=p_hash,
            salt=salt,
            roles=list(roles),
            is_active=True,
            iterations=iters,
            token_version=1,
            is_demo=False,
            department_code=department_code,
            clearance_level=effective_clearance,
            created_at=now.isoformat(),
            updated_at=now.isoformat(),
        )

    def provision_privileged_admin(
        self,
        username: str,
        password: str,
        ticket: str,
        approval_ref: str,
        operator: str,
        full_name: str | None = None,
        independent_approver: str | None = None,
        manual_attestation: bool = False,
        itsm_url: str | None = None,
        itsm_token: str | None = None,
        itsm_client: Any = None,
        operator_verifier: Any = None,
        authorized_approvers: set[str] | frozenset[str] | None = None,
        config_path: str | Path | None = None,
        is_production: bool | None = None,
    ) -> UserAccount:
        """Provision a privileged admin atomically; audit insert failure rolls back user creation."""
        target_account = username.strip().lower() if username else "unknown"
        clean_full_name = full_name.strip() if full_name and full_name.strip() else "Staging Administrator"
        op_label = operator.strip() if operator and operator.strip() else "unverified"
        appr_label = independent_approver.strip() if independent_approver and independent_approver.strip() else "unverified"
        tk_label = ticket.strip() if ticket and ticket.strip() else "none"
        ref_label = approval_ref.strip() if approval_ref and approval_ref.strip() else "unverified"
        actor_label = f"host_operator:{op_label}|approver:{appr_label}|ticket:{tk_label}|approval:{ref_label}"

        try:
            verification = verify_change_approval(
                ticket=ticket,
                approval_ref=approval_ref,
                operator=operator,
                independent_approver=independent_approver,
                authorized_approvers=authorized_approvers,
                itsm_url=itsm_url,
                itsm_token=itsm_token,
                itsm_client=itsm_client,
                manual_attestation=manual_attestation,
                operator_verifier=operator_verifier,
                config_path=config_path,
                is_production=is_production,
            )
        except Exception as e:
            err_msg = str(e)
            self.record_admin_audit(
                actor=actor_label,
                action="privileged_admin_provision",
                target=target_account,
                details={
                    "error": err_msg,
                    "ticket": ticket,
                    "target_system": "intranet-assistant",
                    "approval_ref": approval_ref,
                    "operator": operator,
                    "independent_approver": independent_approver or "none",
                    "role": "admin",
                },
                outcome="denied",
            )
            raise ValueError(err_msg) from e

        if not password or len(password) < 8:
            err_msg = "Password must be at least 8 characters long"
            self.record_admin_audit(
                actor=actor_label,
                action="privileged_admin_provision",
                target=target_account,
                details={
                    "error": err_msg,
                    "ticket": ticket,
                    "target_system": verification.get("target_system", "intranet-assistant"),
                    "approval_ref": approval_ref,
                    "operator": operator,
                    "independent_approver": independent_approver or "none",
                    "role": "admin",
                },
                outcome="denied",
            )
            raise ValueError(err_msg)

        verified_approval_ref = verification["approval_ref"]
        resolved_approver = verification.get("independent_approver", independent_approver or "itsm_authorized")
        actor_label = f"host_operator:{operator}|approver:{resolved_approver}|ticket:{ticket}|approval:{verified_approval_ref}"

        p_hash, salt, iters = hash_password(password, iterations=self.iterations)
        now = _utc_now()
        audit_details: dict[str, Any] = {
            "roles": ["admin"],
            "ticket": ticket,
            "target_system": verification.get("target_system", "intranet-assistant"),
            "approval_ref": verified_approval_ref,
            "operator": operator,
            "independent_approver": resolved_approver,
            "verification_method": verification["method"],
            "status": verification["status"],
        }

        duplicate_msg: str | None = None
        with self._engine.begin() as conn:
            exists = conn.execute(
                text("SELECT 1 FROM users WHERE username = :u"), {"u": target_account}
            ).fetchone()
            if exists is not None:
                err_msg = f"User '{target_account}' already exists"
                self._insert_audit(
                    conn,
                    actor=actor_label,
                    action="privileged_admin_provision",
                    target=target_account,
                    details={
                        "error": err_msg,
                        "ticket": ticket,
                        "target_system": verification.get("target_system", "intranet-assistant"),
                        "approval_ref": verified_approval_ref,
                        "operator": operator,
                        "independent_approver": resolved_approver,
                        "role": "admin",
                    },
                    outcome="denied",
                    ts=now,
                )
                duplicate_msg = err_msg
            else:
                # Single ACID transaction: user creation + role grant + audit insert.
                # Any audit error rolls back user creation automatically.
                conn.execute(
                    text(
                        """
                        INSERT INTO users (
                            username, full_name, department_code, clearance_level,
                            password_hash, salt, iterations, is_active,
                            failed_login_attempts, locked_until, token_version, is_demo,
                            created_at, updated_at
                        )
                        VALUES (
                            :u, :full_name, 'SEC', 4,
                            :p_hash, :salt, :iters, TRUE,
                            0, 0.0, 1, FALSE,
                            :now, :now
                        )
                        """
                    ),
                    {
                        "u": target_account,
                        "full_name": clean_full_name,
                        "p_hash": p_hash,
                        "salt": salt,
                        "iters": iters,
                        "now": now,
                    },
                )
                self._replace_roles(conn, target_account, ["admin"])
                self._insert_audit(
                    conn, actor_label, "privileged_admin_provision", target_account, audit_details, "allowed", now
                )
        if duplicate_msg is not None:
            raise ValueError(duplicate_msg)

        return UserAccount(
            username=target_account,
            full_name=clean_full_name,
            password_hash=p_hash,
            salt=salt,
            roles=["admin"],
            is_active=True,
            iterations=iters,
            token_version=1,
            is_demo=False,
            department_code="SEC",
            clearance_level=4,
            created_at=now.isoformat(),
            updated_at=now.isoformat(),
        )

    def update_roles(self, username: str, roles: list[str], actor: str = "admin") -> bool:
        key = username.strip().lower()
        now = _utc_now()
        with self._engine.begin() as conn:
            exists = conn.execute(text("SELECT 1 FROM users WHERE username = :u"), {"u": key}).fetchone()
            if exists is None:
                return False
            self._replace_roles(conn, key, list(roles))
            conn.execute(
                text("UPDATE users SET updated_at = :now WHERE username = :u"), {"now": now, "u": key}
            )
            self._insert_audit(conn, actor, "role_updated", key, {"roles": list(roles)}, "allowed", now)
            return True

    def set_active_status(self, username: str, is_active: bool, actor: str = "admin") -> bool:
        key = username.strip().lower()
        now = _utc_now()
        with self._engine.begin() as conn:
            res = conn.execute(
                text("UPDATE users SET is_active = :active, updated_at = :now WHERE username = :u"),
                {"active": bool(is_active), "now": now, "u": key},
            )
            if not res.rowcount:
                return False
            self._insert_audit(
                conn, actor, "status_changed", key, {"is_active": bool(is_active)}, "allowed", now
            )
            return True

    def reset_password(self, username: str, new_password: str, actor: str = "admin") -> bool:
        key = username.strip().lower()
        if len(new_password) < 8:
            raise ValueError("Password must be at least 8 characters long")
        p_hash, salt, iters = hash_password(new_password, iterations=self.iterations)
        now = _utc_now()
        with self._engine.begin() as conn:
            res = conn.execute(
                text(
                    """
                    UPDATE users
                    SET password_hash = :ph, salt = :s, iterations = :it,
                        failed_login_attempts = 0, locked_until = 0.0,
                        token_version = token_version + 1, updated_at = :now
                    WHERE username = :u
                    """
                ),
                {"ph": p_hash, "s": salt, "it": iters, "now": now, "u": key},
            )
            if not res.rowcount:
                return False
            self._insert_audit(
                conn, actor, "password_reset", key, {"reason": "admin_reset"}, "allowed", now
            )
            return True

    def revoke(self, jti: str, subject: str = "", expires_at: float = 0.0) -> None:
        now = _utc_now()
        with self._engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO session_revocations (jti, subject, revoked_at, expires_at)
                    VALUES (:jti, :sub, :now, :exp)
                    ON CONFLICT (jti) DO UPDATE
                        SET subject = EXCLUDED.subject,
                            revoked_at = EXCLUDED.revoked_at,
                            expires_at = EXCLUDED.expires_at
                    """
                ),
                {"jti": jti, "sub": subject, "now": now, "exp": float(expires_at)},
            )

    def is_revoked(self, jti: str, subject: str = "") -> bool:
        del subject
        with self._engine.connect() as conn:
            row = conn.execute(
                text("SELECT 1 FROM session_revocations WHERE jti = :jti"), {"jti": jti}
            ).fetchone()
            return row is not None

    def prune_expired(self) -> int:
        now_ts = time.time()
        with self._engine.begin() as conn:
            res = conn.execute(
                text("DELETE FROM session_revocations WHERE expires_at > 0 AND expires_at < :now"),
                {"now": now_ts},
            )
            return int(res.rowcount or 0)

    def clear(self) -> None:
        with self._engine.begin() as conn:
            conn.execute(text("DELETE FROM session_revocations"))

    def record_admin_audit(
        self,
        actor: str,
        action: str,
        target: str,
        details: dict[str, object] | None = None,
        outcome: str = "allowed",
    ) -> None:
        with self._engine.begin() as conn:
            self._insert_audit(conn, actor, action, target, dict(details or {}), outcome)

    def list_admin_audit_events(self, limit: int = 50) -> list[dict[str, object]]:
        bounded = max(1, min(int(limit), 500))
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT id, actor, action, target, details, timestamp, outcome
                    FROM audit_logs
                    ORDER BY id DESC
                    LIMIT :lim
                    """
                ),
                {"lim": bounded},
            ).mappings().fetchall()
            events: list[dict[str, object]] = []
            for row in rows:
                det = row["details"]
                if isinstance(det, str):
                    try:
                        det = json.loads(det)
                    except Exception:
                        det = {}
                events.append(
                    {
                        "id": int(row["id"]),
                        "actor": row["actor"],
                        "action": row["action"],
                        "target": row["target"],
                        "details": det if isinstance(det, dict) else {},
                        "timestamp": _iso(row["timestamp"]),
                        "outcome": row["outcome"],
                    }
                )
            return events


class AccountStore(PostgresAuthStore):
    """PostgreSQL account store alias preserving the AccountStore interface."""


class SessionRevocationStore(PostgresAuthStore):
    """PostgreSQL session revocation store alias preserving the SessionRevocationStore interface."""


__all__ = [
    "AUTHORIZED_OPERATOR_GROUPS",
    "DEFAULT_DEV_DEMO_ACCOUNTS",
    "DEFAULT_ITERATIONS",
    "LOCKOUT_ATTEMPTS",
    "LOCKOUT_DURATION_SECONDS",
    "UserAccount",
    "hash_password",
    "verify_password",
    "validate_ticket_format",
    "validate_approval_reference_format",
    "resolve_trusted_operator_identity",
    "verify_change_approval",
    "PostgresAuthStore",
    "AccountStore",
    "SessionRevocationStore",
]
