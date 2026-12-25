"""Only publish source releases after exact-head CI on the tagged commit."""

from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RELEASE = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
CI = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")


class SourceReleaseCIGateTests(unittest.TestCase):
    """Bind source publication and OCI signing to one commit."""

    def test_source_release_requires_reusable_matrix(self) -> None:
        """A tagged source release waits for the complete Python matrix."""
        self.assertIn("  ci:\n    uses: ./.github/workflows/ci.yml", RELEASE)
        self.assertIn("  release:\n    needs: ci", RELEASE)
        self.assertIn('python-version: ["3.11", "3.12", "3.13"]', CI)

    def test_source_release_tests_the_selected_tag(self) -> None:
        """Manual publication cannot verify main and publish another tag."""
        self.assertIn(
            "test_ref: ${{ github.event_name == "
            "'workflow_dispatch' && inputs.tag || github.ref }}",
            RELEASE,
        )
        self.assertIn("ref: ${{ steps.tag.outputs.tag }}", RELEASE)

    def test_source_sha_must_match_ci_sha(self) -> None:
        """A moved tag between matrix and source build must fail closed."""
        self.assertIn(
            "TESTED_SHA: ${{ needs.ci.outputs.tested_commit }}",
            RELEASE,
        )
        self.assertIn('sha="$(git rev-parse HEAD)"', RELEASE)
        self.assertIn('"$sha" == "$TESTED_SHA"', RELEASE)
        self.assertIn("source release differs from CI-tested commit", RELEASE)

    def test_tag_version_and_sha_checks_precede_publication(self) -> None:
        """Never publish an archive that does not match its signed tag."""
        self.assertLess(
            RELEASE.index("Validate tag matches VERSION and CI-tested commit"),
            RELEASE.index("Build reproducible source assets"),
        )
        self.assertLess(
            RELEASE.index("Build reproducible source assets"),
            RELEASE.index("Create GitHub Release"),
        )
        self.assertIn('[[ "$release_version" == "$version" ]]', RELEASE)
        self.assertIn("--verify-tag", RELEASE)

    def test_source_blob_requires_pinned_keyless_cosign(self) -> None:
        """Sign source bytes with a pinned GitHub OIDC identity."""
        self.assertIn("id-token: write", RELEASE)
        self.assertIn(
            "sigstore/cosign-installer@"
            "6f9f17788090df1f26f669e9d70d6ae9567deba6",
            RELEASE,
        )
        self.assertIn("cosign sign-blob --yes --bundle", RELEASE)
        self.assertIn("cosign verify-blob --bundle", RELEASE)
        self.assertIn(
            "SOURCE_COMMIT: ${{ needs.ci.outputs.tested_commit }}",
            RELEASE,
        )
        self.assertIn(
            '--certificate-github-workflow-sha "$SOURCE_COMMIT"', RELEASE
        )
        self.assertIn(
            '--certificate-github-workflow-ref "refs/tags/$SOURCE_TAG"',
            RELEASE,
        )
        self.assertIn(
            '--certificate-github-workflow-repository "$GITHUB_REPOSITORY"',
            RELEASE,
        )
        self.assertIn("--certificate-identity", RELEASE)
        self.assertIn("--certificate-oidc-issuer", RELEASE)
        self.assertIn("https://token.actions.githubusercontent.com", RELEASE)
        self.assertIn("release.yml@refs/tags/$SOURCE_TAG", RELEASE)

    def test_manual_source_signing_requires_actual_tag_ref(self) -> None:
        """Dispatching from a branch may not impersonate a signed tag."""
        self.assertIn('"$GITHUB_REF" == "refs/tags/$tag"', RELEASE)
        self.assertIn('"$GITHUB_REF" == "refs/tags/$SOURCE_TAG"', RELEASE)
        self.assertIn(
            "source signing requires the exact tag event ref", RELEASE
        )

    def test_release_publishes_exact_blob_and_bundle(self) -> None:
        """Attach the cryptographic bundle for the exact source asset."""
        self.assertIn(
            'archive="dist/powerwatch-telegram-$version.tar.gz"',
            RELEASE,
        )
        self.assertIn('bundle="$archive.sigstore.json"', RELEASE)
        self.assertIn(
            'gh release upload "$RELEASE_TAG" "$archive" "$bundle" '
            "dist/SHA256SUMS",
            RELEASE,
        )
        self.assertNotIn("dist/powerwatch-telegram-*.tar.gz", RELEASE)

    def test_source_signing_before_public_release(self) -> None:
        """A failed signature verification must stop publication."""
        self.assertLess(
            RELEASE.index("Build reproducible source assets"),
            RELEASE.index("Sign and verify immutable source bundle"),
        )
        self.assertLess(
            RELEASE.index("Sign and verify immutable source bundle"),
            RELEASE.index("Create GitHub Release"),
        )
        self.assertNotIn("--insecure-ignore-tlog", RELEASE)
        self.assertNotIn(
            "|| true",
            RELEASE.split(
                "      - name: Sign and verify immutable source bundle"
            )[1].split("      - name: Create GitHub Release")[0],
        )

    def test_source_publication_waits_for_signed_public_oci(self) -> None:
        """A green source build alone may not publish a partial release."""
        source = RELEASE.index("Sign and verify immutable source bundle")
        gate = RELEASE.index(
            "Check public signed OCI before source publication"
        )
        publish = RELEASE.index("Create GitHub Release")
        self.assertLess(source, gate)
        self.assertLess(gate, publish)
        step = RELEASE[gate:publish]
        self.assertIn("scripts/qa-public-oci-tag-index.py", step)
        self.assertIn("scripts/verify-published-image.py", step)
        self.assertIn(
            'DOCKER_CONFIG="$anonymous_config" timeout 70 cosign verify', step
        )
        self.assertIn(
            '--certificate-github-workflow-sha "$SOURCE_COMMIT"', step
        )
        self.assertIn(
            "--certificate-oidc-issuer "
            '"https://token.actions.githubusercontent.com"',
            step,
        )
        self.assertIn(
            "timeout 45 python3 scripts/qa-public-oci-tag-index.py", step
        )
        self.assertIn(
            "timeout 90 python3 scripts/verify-published-image.py", step
        )
        self.assertIn("OCI release tag changed after signature check", step)
        self.assertIn(
            "OCI release tag unavailable after signature check", step
        )
        self.assertIn('[[ "$final_digest" != "$verified" ]]', step)
        self.assertIn("source release blocked", step)
        self.assertNotIn("continue-on-error:", step)
        self.assertNotIn("--insecure-ignore-tlog", step)

    def test_draft_assets_verified_before_release_publication(self) -> None:
        """A draft needs all exact signed bytes before publication."""
        created = RELEASE.index("Create GitHub Release")
        uploaded = RELEASE.index("Upload and verify draft source assets")
        published = RELEASE.index("Publish verified GitHub Release")
        self.assertLess(created, uploaded)
        self.assertLess(uploaded, published)
        self.assertIn(
            'gh release create "$RELEASE_TAG" \\',
            RELEASE[created:uploaded],
        )
        self.assertIn("--draft --verify-tag", RELEASE[created:uploaded])
        self.assertIn("gh release download", RELEASE[uploaded:published])
        self.assertIn("DRAFT_SOURCE_ASSET_METADATA: PASS", RELEASE)
        self.assertIn("DRAFT_SOURCE_UPLOAD_BYTE_PARITY: PASS", RELEASE)
        self.assertIn("cmp -s", RELEASE[uploaded:published])
        self.assertIn(
            'gh release edit "$RELEASE_TAG" --draft=false',
            RELEASE[published:],
        )
        self.assertNotIn("--clobber", RELEASE[created:])

    def test_failed_matrix_cannot_be_bypassed(self) -> None:
        """No failure-tolerant escape from the source publication gate."""
        self.assertNotIn("continue-on-error:", RELEASE)
        self.assertNotIn("always()", RELEASE)


if __name__ == "__main__":
    unittest.main()
