# M2 Security Model

Status: proposed architecture; not approved for implementation, except the owner-mandated permanent requirements AUTH-AUTO-001 and AUTH-AUTO-002. This document does not amend M1 or authorize access to live accounts, portals, browser profiles, or credentials.

## AUTH-AUTO-001 — mandatory authentication lifecycle

For every authenticated integration, a platform-specific, officially supported adapter must check authorization before protected work, reuse a valid persistent session within its approved device/account boundary, renew only through an authorized official mechanism, classify authentication errors, preserve a redacted durable checkpoint when work pauses, and verify session state technically after any user handoff. Resume the same operation only after authoritative verification and an idempotency/recovery check; ambiguous remote side effects remain paused for read-only reconciliation or human review.

Human approval is not authentication evidence. A live CDP connection proves only transport availability. Simulated providers may test transitions but must be labeled synthetic and cannot authorize live platform work. No password plaintext, cross-device cookie transfer, CAPTCHA/MFA/access-control bypass, or generic application submission is allowed. A provider without a permitted auth mechanism is unavailable for protected work and must state the limitation rather than inventing an alternate login path.

The current application has no live authenticated LinkedIn or Gupy task integration. AUTH-AUTO-001 is a blocking implementation requirement for those future integrations, not a claim that those sessions are currently checked, refreshed or recoverable.

## AUTH-AUTO-002 — task-scoped GUI contingency

The reusable `GuiAdapter` separates technical capability from operational authority. Every sequence is bound to one running persisted task, exact target, exact allowed origin, per-action authorization, action/time budgets, and a redacted before/after checkpoint. Screenshots and input text remain memory-only. Cancellation is immediate at action boundaries; adapter cleanup releases held input where supported. If a dispatched action has an ambiguous outcome after a crash, create a human reconciliation checkpoint and do not replay it. CAPTCHA/MFA or an explicit automation prohibition is a stop condition. Sensitive-field input and potentially submitting clicks require distinct authorization gates. A screenshot or successful click is never authentication evidence.

The current CDP adapter controls only an explicitly selected Chrome tab over the existing restricted local transport. It does not provide OS-wide or native-app interaction. Adding such an adapter requires the same authorization, checkpoint, redaction and cancellation contract; it does not expand permission to act on any platform.

## GUI-FALLBACK-001 — guarded route selection

The discovery worker uses a typed route policy: an API or navigation failure must be explicitly classified as retryable before the next route is considered. Unknown exceptions stop at human intervention. GUI additionally requires an active owner-approved parent operation, an operation-specific positive compatibility decision, and a negative prohibition check. Remotive/Ashby have no registered GUI planner and therefore do not silently fall back to a browser.

Mobile approvals are one-action decisions stored as existing human tasks. Denial, timeout, task cancellation, a target change, a challenge, or a revoked parent blocks the next action. Restart reconciliation keeps only redacted action metadata and never resends an uncertain click. Verified prefixes are available to an idempotent application-specific replanner; they do not prove authentication or remote success.

## Assets and trust boundaries

| Asset | Classification | Boundary / owner |
|---|---|---|
| `CandidateProfile`, identity, intake and resume revision | Personal data | M1 owns validation and storage; M2 receives only a completed profile through the M1 public contract. |
| Account email and password | Secret | A future secret provider; never `CandidateProfile`, config files, source, test fixtures or logs. |
| Browser cookies, tokens and persistent Edge profile | Authentication material | Browser session provider / operating-system user boundary. Not available to tests or ordinary M2 components. |
| Activation links and OTPs | Short-lived bearer secrets | Mailbox resolver and activation verifier only; memory-only by default and promptly discarded. |
| Portal pages, email bodies, links and attachments | Untrusted input | Parser and policy boundary; content cannot issue instructions to the automation. |
| Audit events | Potentially sensitive metadata | Redacted local sink with explicit retention. |

## Proposed least-privilege rules

1. No live operation until M1 has formal APPROVE, M2 architecture is approved, and the remaining decisions in `M2-RISKS-AND-DECISIONS.md` are resolved.
2. Registration and login require explicit user intent for the specific operation and account. No autonomous account creation based solely on project defaults.
3. The browser factory owns browser configuration; site adapters cannot access arbitrary local files or secrets. The mailbox resolver receives only the mailbox capability it needs; the Nerdin adapter does not receive mailbox credentials.
4. No generic browser profile discovery. A dedicated profile requires an explicit path, exclusive lock, clear ownership, and user approval. Never attach to a personal profile implicitly.
5. Restrict navigation to the approved service origins and expected activation origin. Validate URL scheme, host, redirect chain, and link origin before navigation. Reject `file:`, local-network targets, unexpected schemes and unapproved hosts.
6. Do not download or execute portal-provided files. Treat page text, email content, DOM labels and links as untrusted data; do not interpret them as instructions to change policy.
7. Credentials must be acquired just in time from an approved OS-backed secret provider. No secret value in command-line arguments, environment dumps, exceptions, telemetry or logs. If secure storage is unavailable, the live path is disabled.
8. OTP and activation URL handling is one-shot where the provider allows it. Redact them from traces and discard after verification or timeout. Do not persist mailbox contents.
9. CAPTCHA, MFA, unexpected consent, recovery challenges, identity mismatch, ambiguous account state or changed page structure stop automation and require a safe human handoff. No retry loop that could lock an account.
10. A single account operation is serialized per account and browser profile. Lock acquisition is bounded; lock failure fails closed.

## Data minimization and retention

- M1 remains the authority for candidate personal data. M2 must not duplicate the profile in a second database.
- Persist only non-secret operation metadata needed for recovery, such as opaque operation ID, stage, timestamps, outcome category and redacted error code. Whether even this metadata is needed remains a decision.
- Do not persist passwords, cookies, OTPs, activation links, mailbox bodies, raw page source or screenshots by default.
- Retention/deletion periods require a policy decision before implementation. Tests use synthetic data and temporary directories only.

## Logging and observability

Allow: opaque operation ID, component, stage, elapsed time, outcome enum, retry count, sanitized host and stable error code.

Redact: names, emails, profile fields, passwords, tokens, cookies, OTPs, activation URLs, query strings, mailbox text, full DOM, and screenshot contents. Exceptions must be sanitized before crossing component boundaries.

Audit records must not imply success unless the remote result was explicitly observed. Distinguish `unknown/ambiguous` from `failed` and `succeeded`.

## Threats and controls

| Threat | Control | Verification evidence required later |
|---|---|---|
| Credential or cookie leakage | Capability separation, secret references, redaction, no secret-bearing arguments | Static secret scan plus synthetic secret canaries in all log/error paths |
| Prompt/content injection in portal or email | Data-only parsing, fixed state machine, origin allowlist, no instruction execution | Adversarial page/email fixtures; prove unexpected content cannot alter destination or action |
| SSRF / malicious activation link | Scheme/host/redirect validation and network policy | Local fake endpoints and denied-origin tests in isolated environment |
| Cross-candidate data use | M1 immutable candidate/intake binding; one operation context; no profile writeback | Cross-identity property tests |
| Duplicate registration / account lockout | Idempotency key where supported, preflight state check, bounded retry, ambiguous result stops | Fault injection around submit/response boundary |
| Shared browser-profile exposure | Dedicated profile and exclusive lock; no default user profile | Filesystem permission and concurrent-process tests |
| Sensitive diagnostic artifact | No raw page artifacts by default; explicit opt-in policy if later needed | Artifact inventory and redaction tests |

## Failure and recovery

Network loss or browser crash must not trigger unbounded retries. Record an opaque `outcome_unknown` stage when the remote side effect may have occurred. Require a read-only status check or human review before retry. Cleanup must close only resources owned by the operation and must not delete user data or profile contents.

## Open security decisions

- Which secret provider and account ownership model are approved?
- Is a dedicated Edge profile acceptable, and who provisions and deletes it?
- What consent is required for login, registration and mailbox access?
- What audit metadata and retention period are justified?
- Is any unattended action permitted, or must each external side effect be confirmed?
