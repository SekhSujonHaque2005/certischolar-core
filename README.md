# CertiScholar Core

Core owns the institutional scholarship workflow. The Auth gateway issues browser sessions and portal assertions. Notify dispatches asynchronous communications. Core retains application state, policy snapshots, audit events, and provider delivery receipts in PostgreSQL.

## API contracts

- [Core REST](contracts/openapi/v1/certischolar-api.yaml)
- [Auth gateway](contracts/openapi/v1/auth-api.yaml)
- [Notify service](contracts/openapi/v1/notify-api.yaml)

Core uses `/api/v1/` for public and portal REST endpoints. Keep `/internal/v1/`, Notify dispatch routes, and metrics on private or policy-protected ingress. Portal requests carry `Authorization: Bearer <portal-assertion>`. The API returns `X-Request-ID` for correlation and structured errors on versioned routes.

Use `limit` and `offset` for list resources. On commands that support `Idempotency-Key`, reuse the key and payload after a retry. Read the current application's `ETag` and supply it as `If-Match` where required. A stale version returns HTTP 412.

## Institutional workflow

1. A student creates, edits, and submits a draft. Submission captures the scheme values used for evaluation. The student can withdraw an eligible case before committee review.
2. An administrator assigns a reviewer and at least two committee members from the institution. The reviewer sees assigned cases. The committee sees its assigned panel cases when they enter committee review.
3. The student uploads private document versions. Assigned reviewers can download an audited attachment, record reviewed values, and correct evidence with a rationale. Intake records uploads as received. Reviewed values inform recommendations and preserve the source of the evidence.
4. The reviewer forwards cases with a complete recommendation. Assigned committee members record individual votes. Approval reaches quorum and respects the scheme quota under a database lock.
5. Application and decision notifications appear in the student's inbox and queue delivery through Notify. Provider acceptance and delivery receipts are separate states.

Pre-existing document records created by the earlier intake implementation may have no recoverable file. Re-upload those records. When reassigning an older case still in review, the administrator records its policy snapshot and the API recalculates the recommendation using available evidence.

### Governed policy, merit, and appeals

1. An institution administrator creates a draft under `/api/v1/schemes/{code}/policies/` with the authoritative source reference, eligibility rules, merit weights, tie-break order, quota buckets, committee quorum, and appeal window. Supply an income normalization ceiling when income contributes to merit. Use reviewed category codes for named buckets and `GENERAL` for the general allocation.
2. Submit synthetic fixtures to the policy's `simulations/` resource. Use boundary cases for the actual proposed policy. A passing simulation enables independent approval. An administrator with `evaluations.approve_scheme_policy` can approve a policy authored by someone else and publish that approved version before the cohort starts. Production requires a published policy for new submissions. Existing applications continue under the policy they originally captured.
3. After the application deadline and reviewer triage, the administrator seals the cohort with `POST` to the published policy's `ranking/` resource. Repeating the request returns the same report. The report shows provisional seats, waitlist entries, incomplete evidence, unresolved ties, and unused seats by bucket. When an unresolved case could affect a bucket, `HOLD` keeps the seats unallocated. `EXCLUDE` must be explicitly selected in the approved policy. A tie crossing a seat boundary holds the affected seats.
4. Assigned committee members can inspect the application decision context and evaluation history. A governed vote requires the current application ETag and a conflict-of-interest declaration. Awards require a provisional seat and policy quorum. Rejecting a provisional seat requires matching independent sign-offs with the same policy basis. The original eligibility and allocation remain available in the audit record.
5. Within the approved window, the applicant can file one appeal on a rejected or deferred decision. An independent administrator with `committees.resolve_application_appeal` can view the queue and uphold the decision or refer the original evidence to a new panel. A reopened case starts a new vote round and preserves prior votes and decisions.

### Manual document inspection

`GET /api/v1/documents/{document_id}/verification/` returns the latest manual inspection for that file version and whether it is the current version of its document type. An assigned reviewer can append a result on the same URL during application review using `POST`, the current application `If-Match`, and an optional `Idempotency-Key` for retries. The result is `CONSISTENT`, `DISCREPANCY`, or `INCONCLUSIVE`, with a rationale. Core stores the inspected file's checksum and records the action in application audit history. The student's view shows the result and timestamp. Authorized staff can also see the rationale and reviewer reference.

Manual inspection describes what the reviewer observed in the file. Issuer authenticity, eligibility recommendations, and committee outcomes each have their own evidence and decision rules.

### CPU document OCR

Run the normal Core API image and a separate Render background worker built from `Dockerfile.ocr`. Apply the database migrations, then enable `DOCUMENT_OCR_ENABLED=true` on both services. Give the worker access to the same PostgreSQL database and private document storage used by Core. The worker polls PostgreSQL and reads stored, scanned originals by checksum. Core's production malware-scan requirement also applies to uploads destined for OCR.

The worker uses embedded PDF text where appropriate, Tesseract for raster pages, and a CPU-only ONNX fallback for low-confidence Latin or Devanagari pages. The image installs English, Hindi, and Punjabi language packs and bundles the two ONNX model families during the build. `DOCUMENT_OCR_LANGUAGES=eng+hin+pan` is the initial language configuration. Extend the image with the corresponding Tesseract language pack before selecting another language. The worker runs one document at a time and retries interrupted or transient failures. Render's 1 CPU and 2 GB worker is a starting point for performance testing.

`GET /api/v1/documents/{document_id}/` exposes job status. Assigned staff can read the page results, including model route and raster line bounds. OCR can suggest income and marksheet values for supported English labels. A reviewer confirms or corrects suggestions through the existing field-correction endpoint before they become eligibility evidence. Low-confidence output, fallback OCR, unreadable input, and oversized PDFs yield `REVIEW_REQUIRED`. Language, handwriting, blur, and throughput acceptance require approved representative documents.

### Post-OCR credential authenticity

The worker checks the signature on the stored original after OCR. The same document API returns `credentialVerification` with the file checksum, time, status, and reason. `SIGNATURE_VALID` means an approved certificate signed the entire PDF and the signature passed integrity, trust-chain, and revocation validation. This records authenticity of the file at the time of the check. A reviewer still checks that the credential belongs to the student and confirms its relevant fields before they are used for eligibility. Unsigned documents, images, unknown signers, damaged documents, and expired or unavailable evidence route to `REVIEW_REQUIRED`.

On the OCR worker, set `DOCUMENT_CREDENTIAL_TRUST_CONFIG` to a read-only JSON file provisioned by operations. Obtain the trust anchors, approved issuer signing certificate fingerprints, and current certificate revocation lists from authorised sources. Relative paths resolve beside the configuration file. For example, the configuration structure is:

```json
{
  "roots": ["issuer-root.pem"],
  "crls": ["current-root.crl", "current-issuing-ca.crl"],
  "issuers": {
    "<64 lowercase hex characters from the issuer signing certificate SHA-256>": {
      "issuer": "approved-issuer",
      "tenants": ["tenant-id"],
      "documentTypes": ["MARKSHEET_10TH", "MARKSHEET_12TH"]
    }
  }
}
```

Use the issuer's end-entity signing certificate fingerprint. Maintain current CRLs for every non-root certificate in the chain. The worker uses locally configured material and makes no network requests on behalf of a PDF. Expired evidence appears as `REVIEW_REQUIRED` until a new check establishes current evidence. The public trust anchors and issuer pins require verification before use with real documents.

### Official source checks

`GET /api/v1/documents/{document_id}/source-checks/` lists applicable sources. Use `?jurisdiction=bihar`, for example, to filter source choices by the jurisdiction printed on the certificate. The student can authorize a check for that version with `POST` and revoke consent using `DELETE` on the check URL. An assigned reviewer can use `PATCH` with the current application ETag to record a match, mismatch, or unavailable source while authorization is active. Use an internal evidence reference and keep government identifiers in the authorized source workflow. A reviewer-recorded match is exposed as `MATCH_RECORDED`.

The [official source catalog](apps/documents/official_sources.py) includes DigiLocker NAD and regional portals for Assam, Bihar, Delhi, Goa, Himachal Pradesh, Kerala, Maharashtra, Punjab, Tamil Nadu, Telangana, Uttarakhand, and West Bengal. Each entry is limited to supported document types and records issued through the relevant portal. DiGi Punjab uses an Application ID or Document Serial Number. Some portals also ask for a registered mobile number or CAPTCHA. Keep those values in the official portal. If a lookup is unavailable, record that result and continue with manual review or direct issuer confirmation.

The [DigiLocker NAD FAQ](https://nad.digilocker.gov.in/faq) describes use of NAD as free. Confirm the terms for any automated or bulk verifier access during partner onboarding. Verification fees, certificate issuance fees, and any charges at service centers depend on the source and service. The Core route records reviewer-operated checks. Connecting directly to an issuer requires the applicable partner approval, provider contract, and credentials.

## Run and verify

```sh
pip install -r requirements-api.txt
python manage.py migrate --noinput
pytest -q
```

Use `seed_schemes` in a local debug environment to generate demonstration records. Setting `TEST_DATABASE_URL` enables the PostgreSQL test suite and the concurrent quorum assertion. Use a disposable database account with permission to create the pytest database.

After pulling backend changes, run `python manage.py migrate --noinput` against your development database before starting `python manage.py runserver`. The development server stops at startup when migrations are pending. The root URL redirects to `/healthz`, and `/readyz` reports whether the required migrations are applied.

### Expanded backend workflows

The Core contract includes institutional administration, resumable intake, agency moderation, disclosed award claims, source fixtures, policy content, and student support. Use the institution and workflow resources under `/api/v1/admin/` for governed changes. The Django **Scholarships** workspace at `/admin/schemes/scholarshipscheme/` supports academic cycle setup, scholarship proposals, and effective-dated publication. A different administrator with approval permission reviews the proposal and can publish it on or after the effective date. Platform superusers can recover inactive outbox jobs through the audited action.

[Backend acceptance against CS-SRS-002](BACKEND_ACCEPTANCE.md) maps the implemented workflows, local evidence, and outstanding acceptance work.

- For resumable intake, create an application upload session with its complete SHA-256 checksum and use the returned `nextOffset` and `chunkSize`. Finalization verifies the reconstructed bytes before scanning and storage. Schedule `python manage.py prune_upload_staging` on the API runtime to remove expired staging batches. Active student legal holds exclude staged uploads from pruning.
- An assigned reviewer can open an escalation before committee referral. An independently authorized officer records the resolution. Schedule `python manage.py queue_deadline_reminders` for students who explicitly opt in. It queues one reminder per resource and deadline in the three-day window.
- For institutional profiles, draft extraction aliases or a grading basis, submit synthetic fixtures, and publish with a different authorized actor. New OCR jobs capture the selected profile version. Ruleset versions capture grading profiles when drafted. Archived OCR output is available to scoped staff.
- For agency moderation, upload private authority files, reference the evidence IDs on the agency or listing, and submit for approval. Public catalogue responses omit authority evidence. An expired authority record hides the agency's public listings. A high-risk listing requires a separate publishing moderator.
- For local partner tests, provision a synthetic institution on a disposable development database with `python manage.py provision_institution --code synthetic-local --name "Synthetic local institution" --sandbox`. Create synthetic accounts in that institution or use the integration fixtures. Enable `PARTNER_EXCHANGE_SANDBOX` for referral and signed event delivery tests, `SOURCE_INGESTION_SANDBOX` for fixture snapshots, and `DOCUMENT_VERIFICATION_SANDBOX` for the local DigiLocker-class authorization flow. Each setting defaults to false and is rejected at startup outside Django debug mode. The simulated issuer result never changes the manual source-check result or counts as award evidence.

The synthetic source importer accepts canonical fixture rows. Live collection requires approved access and a provider connector. The partner sandbox serves signed delivery attempts on its conformance endpoints. Live outbound partner delivery requires an approved recipient and contract. Privacy casework and legal holds are available, while final erasure requires the institution's approved purge workflow for stored files, databases, and backups.

## Release configuration

- Run `python manage.py migrate --noinput` as a release job before starting the Core container. Use Render's pre-deploy command on supported plans and set the Core HTTP health check to `/readyz`. Deploy the OCR image as a background worker after the Core migration has applied. The Core and Notify containers run as non-root users.
- `/readyz` returns HTTP 503 while the release's required migrations are pending. Back up or clone the target database and rehearse the institutional ownership backfill before a live rollout. The backfill preserves captured decisions and assigns legacy schemes with a single identifiable institution.
- Roll out the Auth gateway that forwards enrollment confirmation before switching registration to the new Core. Provision the policy approver and appeal officer permissions through the institution's administration process. Start new governed policies before accepting applications for their cohort and review demo records before opening access. Confirm staging sign-in, delivery receipts, and a scanned upload and download through the configured B2 bucket.
- Set the PostgreSQL URL, gateway assertion issuer, trusted OIDC issuer and assurance, host and CORS allowlists, and distinct runtime credentials for the Core gateway and Notify. Set `REGISTRATION_NOTICE_VERSION` to the deployed, approved enrollment notice. The API records acceptance with that version.
- Configure private document storage with the Backblaze B2 settings below or set `DOCUMENT_STORAGE=s3` with the approved private S3 bucket, region, and encryption configuration. Add a local `DOCUMENT_CLAMD_SOCKET` for scans. The containers need narrowly scoped access to the socket. Configure the scanner's size limit for the 10 MiB upload ceiling. Keep original files off public media routes.
- Enable `DJANGO_ADMIN_ENABLED` on an operations ingress protected by the institution's access policy. The Core API enforces tenant and case scope independently.
- Enable `DJANGO_HSTS_INCLUDE_SUBDOMAINS` and `DJANGO_HSTS_PRELOAD` only after confirming the HTTPS coverage and preload policy for the deployment hostname.

The release evidence in CS-SRS-002 v3.2 includes live institutional identity, authorised verification and OCR evidence, provider delivery, capacity, restoration, and independent security review. Approved partner/source contracts and signed policy governance are prerequisites for activating the corresponding integrations. The REST contracts describe the mounted API.

### Backblaze B2 document storage

Create a **private** bucket in the approved region and a read/write [application key restricted to that bucket](https://www.backblaze.com/docs/cloud-storage-s3-compatible-app-keys). The key can also be restricted to the `documents/` prefix. Core uses the key to inspect, upload, and retrieve objects. Keep the key in Core's runtime secrets.

```dotenv
DOCUMENT_STORAGE=b2
DOCUMENT_B2_BUCKET=your-private-bucket-name
DOCUMENT_B2_REGION=your-bucket-region
DOCUMENT_B2_KEY_ID=your-application-key-id
DOCUMENT_B2_APPLICATION_KEY=your-application-key
```

Use the region from the bucket's Backblaze S3 endpoint. Core requests SSE-B2 encryption, stores the returned B2 version ID, and checks the SHA-256 of downloaded content. Select bucket lifecycle rules that retain the versions referenced by Core. PostgreSQL continues to store document metadata, verification findings, and audit events.

Apply the Django migration before writing B2 documents. The setting changes where new blobs are stored. Core reads each document from its recorded backend, so keep the S3 settings and access for existing S3 files until they are migrated.
