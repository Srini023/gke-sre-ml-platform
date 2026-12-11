# Day 25 – Signed images: GHCR push and cosign keyless signing in CI

**Date:** 11 Dec 2026
**Result:** every push to main now builds the iris image, pushes it to GitHub Container Registry
(`ghcr.io/srini023/iris-api:<git sha>`), signs its **digest** with cosign using keyless signing (GitHub OIDC ->
Fulcio certificate -> Rekor transparency log) and verifies the signature and the signer's identity in the same job.
Pull requests never publish. No keys or secrets were added to the repo. Commit 7e063a1, CI run #31 green (5 jobs).
Verified again from a laptop: the correct identity passes; a wrong branch and an unsigned image are both refused.

## 1. Why sign images

Trivy answers "does this image have known vulnerabilities?". Signing answers a different question: **"is this the
exact image our CI built from main, unchanged?"** Without it, anyone who can push to the registry, or move a tag,
can get an unreviewed image deployed.

| Term | Meaning |
|---|---|
| Digest | `sha256:...` of the image manifest. Immutable; a tag like `:latest` can be moved, a digest cannot |
| Keyless signing | No long-lived private key. The signer proves its identity with an OIDC token instead |
| Fulcio | Sigstore's certificate authority. Swaps the OIDC token for a ~10-minute signing certificate that names the identity |
| Rekor | Sigstore's public, append-only transparency log. Every signing is recorded, so hidden or backdated signatures show up |
| Identity | Who signed: here `https://github.com/Srini023/gke-sre-ml-platform/.github/workflows/ci.yml@refs/heads/main` |
| Issuer | Who vouched for the identity: `https://token.actions.githubusercontent.com` |

```text
push to main -> python, helm, terraform, image jobs pass
  publish job (permissions: packages:write, id-token:write)
    docker/build-push-action  -> ghcr.io/srini023/iris-api:<sha>, output: digest
    cosign sign --yes IMAGE@DIGEST
        GitHub OIDC token -> Fulcio cert (subject = workflow@ref) -> signature stored next to the image in GHCR
                                                                  -> entry written to Rekor
    cosign verify IMAGE@DIGEST --certificate-identity <workflow@main> --certificate-oidc-issuer <github>
```

## 2. The job (added to `.github/workflows/ci.yml`)

```yaml
  publish:
    name: Publish - push to GHCR + cosign keyless sign
    if: github.event_name == 'push' && github.ref == 'refs/heads/main'
    needs: [python, helm, terraform, image]
    runs-on: ubuntu-latest
    permissions:
      contents: read
      packages: write       # push to ghcr.io with GITHUB_TOKEN
      id-token: write       # OIDC token for keyless signing
    env:
      IMAGE: ghcr.io/srini023/iris-api    # must be lowercase
    steps:
      - uses: actions/checkout@v4
      - uses: docker/login-action@v3
        with:
          registry: ghcr.io
          username: ${{ github.actor }}
          password: ${{ secrets.GITHUB_TOKEN }}
      - name: Build and push
        id: push
        uses: docker/build-push-action@v6
        with:
          context: app
          push: true
          tags: ${{ env.IMAGE }}:${{ github.sha }}
      - uses: sigstore/cosign-installer@v3
      - name: Sign the digest (keyless)
        env:
          DIGEST: ${{ steps.push.outputs.digest }}
        run: cosign sign --yes "$IMAGE@$DIGEST"
      - name: Verify signature and signer identity
        env:
          DIGEST: ${{ steps.push.outputs.digest }}
        run: |
          cosign verify "$IMAGE@$DIGEST" \
            --certificate-identity "https://github.com/Srini023/gke-sre-ml-platform/.github/workflows/ci.yml@refs/heads/main" \
            --certificate-oidc-issuer "https://token.actions.githubusercontent.com" \
            | python3 -m json.tool | head -20
```

## 3. Design decisions

- **Only main publishes, only after every check passes.** `if:` blocks pull requests (including from forks);
  `needs:` means a failing test, lint, render or Trivy scan never produces a signed image.
- **Least privilege stays.** The workflow default is still `contents: read`. Only the publish job gets
  `packages: write` and `id-token: write`.
- **No secrets.** `GITHUB_TOKEN` pushes to GHCR and the OIDC token signs. Nothing to store, rotate or leak.
- **Sign the digest, never the tag.** The digest comes from the build step's output, so the signature covers the
  exact bytes that were pushed.
- **Values through `env:`, not `${{ }}` inside `run:`.** Expressions pasted into a script are a script-injection
  risk; environment variables are not interpreted as code.
- **Verify in CI with a pinned identity.** Proves the whole chain works on every push and documents the policy a
  cluster should enforce.
- **GHCR, not Artifact Registry.** No GCP credentials in CI. The package inherited public visibility from the
  public repo.

## 4. Verification from a laptop

```bash
# cosign install (WSL)
curl -sSLO https://github.com/sigstore/cosign/releases/latest/download/cosign-linux-amd64
sudo install -m 0755 cosign-linux-amd64 /usr/local/bin/cosign && rm cosign-linux-amd64

IMG=ghcr.io/srini023/iris-api:$(git rev-parse HEAD)
TRUSTED="https://github.com/Srini023/gke-sre-ml-platform/.github/workflows/ci.yml@refs/heads/main"
ISSUER="https://token.actions.githubusercontent.com"
```

| Test | Command | Result |
|---|---|---|
| Correct identity | `cosign verify "$IMG" --certificate-identity "$TRUSTED" --certificate-oidc-issuer "$ISSUER"` | **PASS** |
| Wrong branch | same, identity ends `@refs/heads/release` | `no matching signatures: none of the expected identities matched` |
| Unsigned image | `cosign verify python:3.12-slim` with `.*` regexps | `no signatures found` |

PASS output (trimmed):

```text
The following checks were performed on each of these signatures:
  - The cosign claims were validated
  - Existence of the claims in the transparency log was verified offline
  - The code-signing certificate was verified using trusted certificate authority certificates
Certificate subject: https://github.com/Srini023/gke-sre-ml-platform/.github/workflows/ci.yml@refs/heads/main
Certificate issuer URL: https://token.actions.githubusercontent.com
GitHub Workflow Trigger: push
GitHub Workflow SHA: 7e063a13bbb96d57dd7106e24c2fc194f50dc32b
GitHub Workflow Ref: refs/heads/main
"docker-manifest-digest":"sha256:a2103fec5e1b945c83832d83aae52d8976a76300e507b270e254dcaafae7a4f0"
```

How to read it: the claims check ties the signature to that digest; the transparency-log check proves the signing
was recorded publicly; the CA check proves Fulcio issued the certificate; the subject and Workflow Ref say **who**
signed.

## 5. What is not done yet: enforcement

Signing in CI does not stop anyone from deploying an unsigned image. The cluster must refuse it at admission:

| Option | How |
|---|---|
| GKE Binary Authorization | Google-managed admission policy; requires attestations before pods start |
| Sigstore policy-controller | `ClusterImagePolicy` with the same identity and issuer as the verify step |
| Kyverno | `verifyImages` rule with keyless attestors |

Rules for any of them: pin the identity (repo, workflow, branch) and issuer, never `.*`; deploy by digest; start in
warn/audit mode, then enforce; exempt system namespaces deliberately, not by accident. Planned as a design topic.

## 6. Interview questions

**Keyless signing gives anyone a valid signature. So what does verification actually prove?**
Nothing, unless the identity is pinned. The check that matters is "signed by *this* workflow, on *this* branch,
vouched for by *this* issuer". In the wrong-branch test the signature was valid and verification still failed,
which is the point. A policy with `--certificate-identity-regexp ".*"` accepts a fork or an attacker's workflow.

**Why sign the digest and not the tag?**
Tags are mutable pointers; anyone with push rights can move `:v1.2` to another image. The digest is a hash of the
content, so a signature over it covers exactly those bytes.

**Where is the private key?**
There is no long-lived key. cosign makes an ephemeral key pair, Fulcio certifies it for about 10 minutes against
the GitHub OIDC identity, and the signing is recorded in Rekor. Verification relies on the certificate and the log
entry, so the key expiring afterwards does not matter.

**What stops a pull request from a fork publishing a signed image?**
The publish job only runs on push to main, fork PRs get no `id-token: write` or package-write token, and even if
something were signed elsewhere, its identity would not match the pinned `ci.yml@refs/heads/main`.

**Your image is signed. Is the supply chain secure now?**
No. Signing proves origin and integrity, not that the content is safe. You still need vulnerability scanning
(Trivy here), an SBOM and provenance attestations (SLSA), pinned dependencies and base images, protected branches
with required reviews, and admission enforcement so unsigned images cannot run.

**How would you roll out signature enforcement on an existing cluster without an outage?**
Sign everything first, audit what is running, enable the policy in warn mode, fix the images it reports, exempt
system namespaces explicitly, then switch to enforce one namespace at a time, with a documented break-glass path.
