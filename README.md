# CertiScholar Core (`certischolar-core`)

[![Python 3.12](https://img.shields.io/badge/Python-3.12+-3776ab?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Django 5](https://img.shields.io/badge/Django-5.1+-092e20?style=for-the-badge&logo=django&logoColor=white)](https://www.djangoproject.com/)
[![OpenAPI v1](https://img.shields.io/badge/Contract-OpenAPI_3.1-6ba539?style=for-the-badge)](contracts/openapi/v1/certischolar-api.yaml)
[![Governance](https://img.shields.io/badge/Spec-CS--SRS--002_v3.2-2563eb?style=for-the-badge)](BACKEND_ACCEPTANCE.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-green?style=for-the-badge)](LICENSE)

`certischolar-core` is the transactional backbone and system of record for the **CertiScholar** platform. Built with Django 5, Channels, Celery, and PostgreSQL, it enforces multi-tenant institutional policies, ETag optimistic concurrency (`If-Match`), idempotent mutations (`Idempotency-Key`), encrypted document intake, OCR and cryptographic authenticity orchestration, committee quorum allocation locking, and immutable audit trails.

---

## Table of Contents

- [Why Core Exists](#why-core-exists)
- [Service Architecture](#service-architecture)
- [API Contracts](#api-contracts)
- [Core Institutional Workflows](#core-institutional-workflows)
- [CPU Document OCR and Credential Authenticity](#cpu-document-ocr-and-credential-authenticity)
- [Official Source Checks](#official-source-checks)
- [Technology Stack](#technology-stack)
- [Quick Start and Seeding](#quick-start-and-seeding)
- [Release Configuration](#release-configuration)
- [Backblaze B2 Document Storage](#backblaze-b2-document-storage)
- [Project Structure](#project-structure)
- [Verification and OpenAPI Tests](#verification-and-openapi-tests)
- [Contributing](#contributing)
- [License](#license)

---

## Why Core Exists

Scholarship disbursement fails when business rules live inside frontend forms or spreadsheets. `certischolar-core` keeps every authoritative rule, policy snapshot, staff invitation, verification gate, quorum vote, and outbox message on the server inside ACID database transactions, exposing versioned REST contracts consumed by all 6 portals and internal microservices.

---

## Service Architecture

```mermaid
flowchart TD
    Portals["6 Role Portals & Public Site (/api/v1/*)"] --> Core["Django Core API (:8000)"]
    Auth["certischolar-auth (/internal/v1/*)"] -->|JWT Assertions & Session Events| Core
    Core --> DB[("PostgreSQL 16 (State, Audits, Outbox)")]
    Core --> Storage["Backblaze B2 / S3 Private Storage"]
    Core -->|OCR / Risk / Drafting| AI["certischolar-ai (:7860)"]
    Core -->|Redis Streams| Notify["certischolar-notify (:8081)"]
    OCR["Dockerfile.ocr Background Worker"] -->|Polls & Inspects Originals| DB
    OCR -->|Reads Blobs| Storage
```

---

## API Contracts

- [Core REST API Specification](contracts/openapi/v1/certischolar-api.yaml)
- [Auth Gateway Contract](contracts/openapi/v1/auth-api.yaml)
- [Notify Service Contract](contracts/openapi/v1/notify-api.yaml)
- [Backend Acceptance against CS-SRS-002 v3.2](BACKEND_ACCEPTANCE.md)

Core exposes `/api/v1/` for public and portal REST endpoints. Keep `/internal/v1/`, Notify dispatch callbacks, and metrics routes isolated on private or secret-protected ingress. Portal requests carry `Authorization: Bearer <portal-assertion>`. Responses include `X-Request-ID` for correlation, enforce `limit` and `offset` pagination, respect `Idempotency-Key`, and validate `If-Match` `ETag` headers (returning `HTTP 412` on stale updates).

---

## Core Institutional Workflows

### Application Lifecycle
1. **Onboarding & Verification Gate**: Students, staff, and agencies upload an identity verification document under `/api/v1/account/onboarding/`. Student applications remain blocked (`403 onboarding_verification_required`) until an administrator approves verification, and student re-uploads stay locked (`403 reupload_access_required`) unless an Admin triggers `REQUEST_REUPLOAD` (queuing an email notification).
2. **Draft & Submission**: An eligible student creates a draft, uploads scheme-required documents (`_check_required_documents`), and submits (`SUBMITTED`). Submission freezes the active `policy_snapshot` and invokes the rule evaluation engine.
3. **Assignment & Review**: An administrator assigns a reviewer and at least two committee members (`assignment/`). The reviewer downloads private attachments, records or corrects extracted fields with rationales, runs manual document inspections (`CONSISTENT`, `DISCREPANCY`, `INCONCLUSIVE`), and forwards complete cases to `COMMITTEE_REVIEW`.
4. **Committee Quorum & Passport**: Assigned committee members vote (`APPROVE`, `REJECT`, `DEFER`). Reaching quorum under a database row lock respects scheme seat quotas and issues a verifiable `ScholarPassport` (`CS-PASS-...`).
5. **Inbox & Notifications**: Every transition writes an inbox notification for the applicant and queues asynchronous delivery through `certischolar-notify`.

### Governed Policy, Merit Ranking & Appeals
1. An administrator drafts a policy under `/api/v1/schemes/{code}/policies/` defining eligibility predicates, merit weights, tie-break fields, quota buckets (`GENERAL` or category buckets), committee quorum, and appeal windows.
2. Synthetic fixtures posted to `simulations/` verify policy edge cases before an independent administrator with `evaluations.approve_scheme_policy` approves and publishes the version.
3. After the submission cutoff, `POST .../ranking/` seals cohort allocations provisionally, holding seats on unresolved ties (`HOLD`) or explicit policy exclusions (`EXCLUDE`).
4. Within the appeal window, rejected or deferred applicants can submit one appeal resolved by an independent appeal officer (`committees.resolve_application_appeal`).

### Expanded Governance & Administration
- **Staff Invitations & Resend**: Creating a staff invitation generates an 8-character uppercase hex `invite_code` queued as `PRIORITY_CRITICAL` email (`staff_invited`) pointing to `/accept-invitation?portal=staff&email=...&code=...`. Pending invites support `POST /api/v1/admin/staff-invitations/<invitation_id>/resend/`.
- **Resumable Intake & Pruning**: Chunked uploads compute SHA-256 verification before storage (`prune_upload_staging` clears expired staging batches while preserving active legal holds).
- **Sandbox Modes (Debug Only)**: `provision_institution --sandbox` plus `PARTNER_EXCHANGE_SANDBOX`, `SOURCE_INGESTION_SANDBOX`, and `DOCUMENT_VERIFICATION_SANDBOX` support local testing only in `DJANGO_DEBUG=true` mode.

---

## CPU Document OCR and Credential Authenticity

Deploy the main Core container alongside a background OCR worker built from `Dockerfile.ocr` sharing the same PostgreSQL database and private object storage with `DOCUMENT_OCR_ENABLED=true`:

- **Multi-Stage OCR**: Inspects embedded PDF text (`pypdfium2`), raster pages via Tesseract (`DOCUMENT_OCR_LANGUAGES=eng+hin+pan`), and CPU ONNX models for low-confidence Latin or Devanagari pages. Unreadable, low-confidence, unsigned, or oversized inputs route cleanly to `REVIEW_REQUIRED`.
- **Post-OCR Cryptographic Verification**: Validates entire-PDF signatures via `pyHanko` against local trust anchors (`DOCUMENT_CREDENTIAL_TRUST_CONFIG`), returning `credentialVerification` with checksum, timestamp, status (`SIGNATURE_VALID` or `REVIEW_REQUIRED`), and reason without external network calls inside the worker:

```json
{
  "roots": ["issuer-root.pem"],
  "crls": ["current-root.crl", "current-issuing-ca.crl"],
  "issuers": {
    "<64-char lowercase SHA-256 hex fingerprint>": {
      "issuer": "approved-issuer",
      "tenants": ["tenant-id"],
      "documentTypes": ["MARKSHEET_10TH", "MARKSHEET_12TH"]
    }
  }
}
```

---

## Official Source Checks

`GET /api/v1/documents/{document_id}/source-checks/` lists jurisdiction-filtered verification portals from [official_sources.py](apps/documents/official_sources.py), including **DigiLocker NAD** and regional education boards across 13 Indian states/UTs. Students authorize and revoke source checks via `POST` / `DELETE`, and assigned reviewers record verified outcomes (`PATCH`) using an internal evidence reference (`MATCH_RECORDED`). Confirm partner verification terms and issuer contracts prior to automated API integration.

---

## Technology Stack

| Layer | Technology |
| :--- | :--- |
| Web & Realtime | Python 3.12+, Django 5.1+, Django REST Framework, Channels 4, Daphne |
| Async Jobs & Database | Celery 5.4+, PostgreSQL 16 (`psycopg2-binary`), Redis 7 |
| Security & Auth | PyJWT, HMAC service authentication (`CORE_INTERNAL_SECRET`, `AUTH_JWT_SECRET`), Fernet outbox encryption |
| Document Processing | `pypdfium2`, Tesseract, ONNX models (`Dockerfile.ocr`), `pyHanko`, Backblaze B2 / S3 storage |
| Testing | `pytest`, OpenAPI YAML contract validator (`test_openapi_contract.py`) |

---

## Quick Start and Seeding

### Local Setup
```bash
cp .env.example .env
pip install -r requirements-api.txt
python manage.py migrate --noinput
```

### Seed LPU Pilot Schemes & Optional Synthetic Accounts
```bash
# Seed all 6 LPU pilot schemes (with required documents, stages, and contacts)
# Use --if-empty in automated boot scripts to backfill missing document checklists safely
python manage.py seed_lpu_pilot

# Seed schemes + synthetic pilot role accounts (student, reviewer, committee, admin, agency)
python manage.py seed_lpu_pilot --with-accounts --password "YourStrongPilotPassword123!"
```

Run `python manage.py runserver 0.0.0.0:8000` (local testing fixtures can use `seed_schemes` in unit suites). Root `/` redirects to `/healthz`, and `/readyz` verifies migration readiness (`HTTP 503` if unapplied).

---

## Release Configuration

- Execute `python manage.py migrate --noinput` in a release/pre-deploy command before booting containers; monitor `/readyz` for health checks.
- Enable `PILOT_SEED_ON_BOOT=true` when booting pilot instances so `seed_lpu_pilot --if-empty` ensures default pilot schemes and policies exist.
- Set matching `CORE_INTERNAL_SECRET`, `AUTH_JWT_SECRET`, `AUTH_PORTAL_ISSUER`, `OIDC_REQUIRED_ACR`, and `INTERNAL_ENGINE_SECRET` across Core, Auth, and Notify.
- Configure `DOCUMENT_CLAMD_SOCKET` for malware scanning (10 MiB limit) and set `DJANGO_ADMIN_ENABLED`, `DJANGO_HSTS_INCLUDE_SUBDOMAINS`, and `DJANGO_HSTS_PRELOAD` only behind hardened institutional ingress.

---

## Backblaze B2 Document Storage

For production uploads (`DOCUMENT_STORAGE=b2` or `s3`), configure a **private** bucket with version retention and restricted read/write keys:

```dotenv
DOCUMENT_STORAGE=b2
DOCUMENT_B2_BUCKET=your-private-bucket-name
DOCUMENT_B2_REGION=your-bucket-region
DOCUMENT_B2_KEY_ID=your-application-key-id
DOCUMENT_B2_APPLICATION_KEY=your-application-key
```

Core enforces SSE-B2 encryption, persists the returned version ID and SHA-256 digest in PostgreSQL, and reads legacy objects from their recorded storage backend until migrated.

---

## Project Structure

```text
certischolar-core/
├── apps/
│   ├── committees/         # Quorum voting, appeals, decision context, ScholarPassport
│   ├── documents/          # Applications, private intake, OCR records, source checks
│   ├── evaluations/        # Policy rules engine, simulations, cohort rankings
│   ├── exchange/           # Signed partner referral & event delivery
│   ├── identity/           # Users, portal assertions, onboarding verification, invites
│   ├── institutions/       # Tenant admin, staff invitations, governed scheme changes
│   ├── intelligence/       # Extraction profiles, OCR integration, AI client calls
│   ├── marketplace/        # Verified CSR donor agencies, opportunities, moderation
│   ├── notifications/      # Encrypted outbox, Brevo/Resend webhooks, reminders
│   └── schemes/            # Scholarship schemes, media banners, LPU pilot seeds
├── contracts/openapi/v1/   # Canonical YAML API contracts
├── services/               # AI service client & fallback calibration utilities
├── tests/unit/             # Pytest unit and OpenAPI parity suite
├── Dockerfile              # Main Core API image
└── Dockerfile.ocr          # Background CPU OCR + pyHanko worker image
```

---

## Verification and OpenAPI Tests

```bash
python manage.py makemigrations --check --dry-run
pytest tests -rs -q
```

Set `TEST_DATABASE_URL` to run PostgreSQL row-locking concurrency tests alongside the SQLite unit suite. Any new REST endpoint must be declared in [certischolar-api.yaml](contracts/openapi/v1/certischolar-api.yaml) to pass `test_openapi_contract.py`.

---

## Contributing

1. Add migrations for all schema changes (`makemigrations --check --dry-run` must pass cleanly).
2. Document every mounted `/api/v1/` or `/internal/v1/` operation in [certischolar-api.yaml](contracts/openapi/v1/certischolar-api.yaml), then sync portal schemas via `python scripts/portals/sync.py` in the master workspace.
3. Run `pytest tests -rs -q` and ensure zero new warnings or unverified regressions before pushing.

---

## License

Released under the [MIT License](LICENSE). See the root [CertiScholar Workspace README](https://github.com/SekhSujonHaque2005/workspace-CertiScholar-) for sibling services.
