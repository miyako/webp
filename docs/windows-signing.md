# Windows Authenticode signing (`webp-convert.exe`)

The Windows CLI is Authenticode-signed through the shared central service
in [`miyako/4d-windows-signing`](https://github.com/miyako/4d-windows-signing)
— the same service that signs `miyako/shadow`'s CLI (see ADR-017). This
repository never holds a signing certificate or any signing secret: the
service authenticates via GitHub OIDC, signs with the fixed
`fourD-japan/fourD-public` Azure Artifact Signing profile, and returns the
signed executable together with evidence.

## What lives here

| Piece | Purpose |
| --- | --- |
| `.github/workflows/windows-signing.yml` | Nonpublishing canary: build unsigned → central signing → inline verification. Manual dispatch on `main` only. |
| `scripts/verify_signed_windows_artifact.py` | Release-time, fail-closed verification of a downloaded signed artifact (exact publisher subject, profile EKU, pinned signer/timestamp roots). Not yet wired to a release workflow. |
| `4d/tests/test_windows_signing.py` | Offline tests for the verifier plus identity pins shared with the canary workflow. |

## Caller contract (imposed by the central service)

- The build job runs **without** `id-token: write`, uploads exactly the
  unsigned PE with `actions/upload-artifact` v4, and passes that upload's
  artifact ID and SHA-256 digest to the reusable workflow, which must be
  called by **full 40-character commit SHA**
  (`64b109de5473650452815bffe045dc2006abfaf4`).
- The central policy authorizes, per repository: immutable repo/owner IDs,
  the exact caller workflow ref, `refs/heads/main`, the `workflow_dispatch`
  event, and the exact file paths inside the artifact. A single-file
  upload is stored under its basename, so the path is `webp-convert.exe`.
- The sign job returns an artifact `windows-signed-<run-id>-<attempt>`
  containing `evidence.json`, `original/webp-convert.exe` and
  `signed/webp-convert.exe`. It publishes nothing.
- The pinned publisher identity: subject
  `CN=株式会社フォーディー・ジャパン, O=株式会社フォーディー・ジャパン, L=渋谷区, S=Tokyo-to, C=JP`,
  profile EKU `1.3.6.1.4.1.311.97.463203905.194164305.189419576.777365369`,
  signer and timestamp chains pinned to the Microsoft Identity Verification
  Root 2020 (`5367f20c…e1270`). The short-lived signer leaf is deliberately
  not pinned.

## Enrollment (one-time, before the first dispatch)

The run fails closed until `miyako/webp` is explicitly allowlisted in the
central repository's `policy/signing-policy.json` (branch-protected
`main`; changes go through a reviewed PR there — never edit the policy from
here).

1. **Observe the OIDC subject.** Run any workflow job with
   `permissions: { id-token: write }` in this repository and decode the
   `sub` claim of the `api://AzureADTokenExchange` token. Candidate forms:
   - immutable: `repo:miyako@1725068/webp@1466013670:ref:refs/heads/main`
   - legacy: `repo:miyako/webp:ref:refs/heads/main`
   Use exactly the observed value; do not guess.
2. **Open the policy PR** in `miyako/4d-windows-signing` adding:

   ```json
   {
     "repository": "miyako/webp",
     "repository_id": "1466013670",
     "owner_id": "1725068",
     "caller_workflow_ref": "miyako/webp/.github/workflows/windows-signing.yml@refs/heads/main",
     "oidc_subject": "<observed subject from step 1>",
     "ref": "refs/heads/main",
     "event": "workflow_dispatch",
     "files": ["webp-convert.exe"]
   }
   ```

3. After the policy PR is merged to protected `main`, dispatch
   **Windows signing canary** from the Actions tab (main only). The first
   run is the acceptance gate: download the `windows-signed-…` artifact,
   confirm the evidence binds this run, and — on a Windows machine or in a
   scratch job — that `Get-AuthenticodeSignature` reports `Valid` for the
   exact publisher subject before trusting anything further.

## Release integration (follow-up, not implemented)

Only after a green canary:

1. Enroll the actual release workflow ref as
   `additional_caller_workflow_refs` in the same central policy entry (the
   canary ref stays as the nonpublishing probe).
2. In that release workflow, gate any publication on
   `scripts/verify_signed_windows_artifact.py` (same pattern as
   `miyako/shadow/.github/workflows/build.yml`).
3. Decide how the signed executable feeds the 4D component asset lock
   (ADR-013): only a verifier-approved `webp-convert.exe` may be staged.

Revocation: removing this repository from the central policy (or changing
the allowlisted file list) stops all subsequent runs immediately; cancel
in-flight runs for an immediate stop.
