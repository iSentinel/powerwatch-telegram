import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


class WorkflowSecurityTests(unittest.TestCase):
    def test_permissions_are_explicit(self):
        for path in WORKFLOWS.glob("*.yml"):
            text = path.read_text(encoding="utf-8")
            self.assertIn("permissions:", text, path.name)

    def test_ci_enforces_maintainability_rules(self):
        """CI and local checks must share one pinned quality gate."""

        workflow = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
        quality = (ROOT / "scripts" / "quality.sh").read_text(encoding="utf-8")
        self.assertIn("./scripts/quality.sh", workflow)
        self.assertIn('REQUIRED_RUFF_VERSION="0.14.2"', quality)
        self.assertIn("ruff format --check .", quality)
        self.assertIn("ruff check .", quality)
        config = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn("line-length = 79", config)
        self.assertIn('select = ["E", "F", "I", "UP", "SIM"]', config)
        self.assertIn("scripts/check-quality.py", quality)

    def test_push_does_not_repeat_the_tests(self):
        """Pull requests, main and release tags have their own start.

        A release tag starts the tests twice on purpose: the image and the
        source archive each publish only what their own tests accepted.
        """

        text = {
            name: (WORKFLOWS / f"{name}.yml").read_text(encoding="utf-8")
            for name in ("ci", "image", "release")
        }
        triggers = text["ci"].partition("\npermissions:")[0]
        self.assertIn("\n  pull_request:\n", triggers)
        self.assertIn("\n  workflow_dispatch:\n", triggers)
        self.assertNotIn("\n  push:", triggers)
        self.assertIn(
            '\n  push:\n    branches: [main]\n    tags: ["v*"]\n',
            text["image"],
        )
        self.assertIn('\n  push:\n    tags:\n      - "v*"\n', text["release"])
        for name in ("image", "release"):
            self.assertIn("uses: ./.github/workflows/ci.yml", text[name])

    def test_only_an_older_commit_of_a_pull_request_is_stopped(self):
        """The tests of main and of a release always run to the end."""

        text = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
        group = "${{ github.event.pull_request.number || github.run_id }}"
        self.assertIn(f"  group: ci-{group}\n", text)

    def test_font_dependency_retries_fail_closed(self):
        """Transient apt mirrors must not bypass required visual fonts."""
        text = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("for attempt in 1 2 3", text)
        self.assertIn("Acquire::Retries=2", text)
        self.assertIn("Acquire::http::Timeout=20", text)
        self.assertIn("Acquire::https::Timeout=20", text)
        self.assertIn("fonts-inter fonts-noto-core", text)
        self.assertIn('grep -qx "install ok installed"', text)
        self.assertIn("required v5 fonts unavailable", text)
        self.assertNotIn("continue-on-error: true", text)
        self.assertNotIn("fonts-inter fonts-noto-core || true", text)

    def test_ci_syntax_checks_shared_quality_gate(self):
        """CI must syntax-check the shared shell quality gate."""

        text = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("bash -n scripts/quality.sh", text)

    def test_ci_bounds_font_installation_and_requires_both_packages(self):
        """Keep network retries bounded and both rendering fonts required."""
        text = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
        start = text.index("- name: Install v5 font packages")
        end = text.index("- name:", start + 1)
        step = text[start:end]
        self.assertIn("timeout-minutes: 6", step)
        self.assertIn("for attempt in 1 2 3", step)
        self.assertIn("Acquire::http::Timeout=20", step)
        self.assertIn("Acquire::https::Timeout=20", step)
        self.assertIn("APT::Update::Error-Mode=any", step)
        self.assertIn("ERROR: required v5 fonts unavailable", step)
        self.assertIn("for package in fonts-inter fonts-noto-core", step)
        self.assertIn('grep -qx "install ok installed"', step)

    def test_no_pull_request_target(self):
        for path in WORKFLOWS.glob("*.yml"):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("pull_request_target:", text, path.name)

    def test_image_has_sbom_and_provenance(self):
        text = (WORKFLOWS / "image.yml").read_text(encoding="utf-8")
        self.assertIn("sbom: true", text)
        self.assertIn("provenance: mode=max", text)

    def test_image_dispatch_restricts_manual_tag_namespace(self):
        text = (WORKFLOWS / "image.yml").read_text(encoding="utf-8")
        self.assertIn(
            'description: "Existing branch, tag or commit to build"', text
        )
        self.assertIn(
            "ref: ${{ github.event_name == 'workflow_dispatch'", text
        )
        self.assertIn("type=raw,value=${{ inputs.image_tag }}", text)
        self.assertIn("manual builds may only publish manual-* tags", text)
        self.assertIn("scripts/image_release_policy.py", text)
        self.assertIn("fetch-depth: 0", text)

    def test_image_dispatch_uses_checked_out_source_metadata(self):
        text = (WORKFLOWS / "image.yml").read_text(encoding="utf-8")
        self.assertIn('sha="$(git rev-parse HEAD)"', text)
        revision_label = (
            "org.opencontainers.image.revision=${{ steps.source.outputs.sha }}"
        )
        version_label = (
            "org.opencontainers.image.version="
            "${{ steps.source.outputs.version }}"
        )
        self.assertIn(revision_label, text)
        self.assertIn(version_label, text)
        self.assertIn(
            "annotations: ${{ steps.meta.outputs.annotations }}", text
        )
        self.assertIn(
            "enable=${{ github.event_name != 'workflow_dispatch' }}", text
        )
        self.assertIn("manual-${{ steps.source.outputs.short_sha }}", text)

    def test_release_images_are_keyless_signed_by_digest(self):
        """Versioned GHCR images must be signed with Sigstore Cosign."""
        text = (WORKFLOWS / "image.yml").read_text(encoding="utf-8")
        self.assertIn("id-token: write", text)
        self.assertIn(
            "sigstore/cosign-installer@"
            "6f9f17788090df1f26f669e9d70d6ae9567deba6",
            text,
        )
        self.assertIn("id: build", text)
        self.assertIn("IMAGE_DIGEST: ${{ steps.build.outputs.digest }}", text)
        self.assertIn("IMAGE_REPOSITORY: ${{ github.repository }}", text)
        self.assertIn('image_name="ghcr.io/${IMAGE_REPOSITORY,,}"', text)
        self.assertIn(
            'cosign sign --yes "${image_name}@${IMAGE_DIGEST}"', text
        )
        self.assertIn(
            "github.event_name == 'push' && "
            "startsWith(github.ref, 'refs/tags/v')",
            text,
        )
        self.assertNotIn("startsWith(inputs.image_tag, 'v')", text)

    def test_public_oci_signature_must_verify_after_signing(self):
        """The tag build must reject signatures invisible to public clients."""
        image = (WORKFLOWS / "image.yml").read_text(encoding="utf-8")
        self.assertLess(
            image.index("Sign versioned image by digest"),
            image.index("Verify published release signature anonymously"),
        )
        self.assertIn('DOCKER_CONFIG="$anonymous_config" cosign verify', image)
        self.assertIn("PUBLIC ANONYMOUS OCI COSIGN VERIFICATION: PASS", image)
        self.assertIn("ERROR: public OCI signature not verifiable", image)

    def test_release_requires_public_version_promotion(self):
        """Final publication must explicitly promote RELEASE_VERSION."""
        text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
        self.assertIn("< RELEASE_VERSION", text)
        self.assertIn('[[ "$release_version" == "$version" ]]', text)

    def test_source_archive_requires_release_version(self):
        """Source release validation must include RELEASE_VERSION."""
        text = (ROOT / "scripts" / "release.sh").read_text(encoding="utf-8")
        self.assertIn("VERSION RELEASE_VERSION LIVE_VERSION", text)

    def test_release_uses_exact_tag_and_checksum(self):
        text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
        self.assertIn("ref: ${{ steps.tag.outputs.tag }}", text)
        self.assertIn("sha256sum -c SHA256SUMS", text)
        self.assertIn("--verify-tag", text)

    def test_release_rejects_operational_files(self):
        text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
        for marker in ("validation/", "dist-publish/", "ROADMAP\\.md\\.pre-"):
            self.assertIn(marker, text)

    def test_external_actions_are_pinned_to_full_commit_sha(self):
        pattern = re.compile(r"uses:\s+([^\s@]+)@([^\s#]+)")
        for path in WORKFLOWS.glob("*.yml"):
            text = path.read_text(encoding="utf-8")
            for action, ref in pattern.findall(text):
                if action.startswith("./"):
                    continue
                self.assertRegex(
                    ref, r"^[0-9a-f]{40}$", f"{path.name}: {action}@{ref}"
                )

    def test_docker_base_image_is_pinned_to_digest(self):
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        first_line = dockerfile.splitlines()[0]
        self.assertRegex(
            first_line,
            r"^FROM\s+[^@\s]+@sha256:[0-9a-f]{64}$",
            first_line,
        )

    def test_runtime_dependencies_have_upper_bounds(self):
        for line in (ROOT / "requirements.txt").read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                self.assertIn(",<", line, line)


if __name__ == "__main__":
    unittest.main()
