import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from anvil_dream_participant.submissions import bundle as bundle_module
from anvil_dream_participant.submissions.bundle import (
    ARCHIVE_MANIFEST,
    ARCHIVE_WEIGHTS,
    ARCHIVE_WDL,
    DEFAULT_BUNDLE_LIMITS,
    BundleValidationError,
    SubmissionBundleManifest,
    SubmissionBundle,
)


WDL = """version 1.0
struct PredictionInput {
  String prediction_id
  File microtubules_image
  File nucleus_image
  File er_image
  File fasta_file
}
task Predict {
  input {
    Array[PredictionInput] inputs
    File weights
  }
  command { echo ~{weights} }
  output { Array[File] predictions = [] }
  runtime { docker: \"ghcr.io/example/predict@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\" }
}
"""


class SubmissionBundleTests(unittest.TestCase):
    def _files(self, root: Path) -> tuple[Path, Path, Path]:
        wdl = root / "workflow.wdl"
        weights = root / "weights.pt"
        other = root / "other"
        wdl.write_text(WDL, encoding="utf-8")
        weights.write_bytes(b"weights")
        (other / "nested").mkdir(parents=True)
        (other / "nested" / "config.json").write_text("{}", encoding="utf-8")
        return wdl, weights, other

    def test_archive_is_deterministic_and_contains_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wdl, weights, other = self._files(root)
            first = SubmissionBundle.create(
                wdl=wdl,
                weights=weights,
                other_files=other,
                synapse_user_id="123",
                anvil_email="User@Example.org",
                anvil_subject_id="subject-1",
            )
            second = SubmissionBundle.create(
                wdl=wdl,
                weights=weights,
                other_files=other,
                synapse_user_id="123",
                anvil_email="user@example.org",
                anvil_subject_id="subject-1",
            )
            first_path = first.write_archive(root / "first.tar")
            second_path = second.write_archive(root / "second.tar")
            self.assertEqual(first_path.read_bytes(), second_path.read_bytes())
            with tarfile.open(first_path, mode="r:") as archive:
                self.assertEqual(
                    [item.name for item in archive.getmembers()],
                    [ARCHIVE_MANIFEST, ARCHIVE_WDL, ARCHIVE_WEIGHTS, "other/nested/config.json"],
                )
                manifest = json.loads(archive.extractfile(ARCHIVE_MANIFEST).read())
            self.assertEqual(manifest["schema_version"], 1)
            self.assertEqual(manifest["anvil_identity"]["email"], "user@example.org")
            self.assertEqual(manifest["wdl"]["path"], ARCHIVE_WDL)
            self.assertEqual(manifest["weights"]["path"], ARCHIVE_WEIGHTS)
            self.assertEqual(len(manifest["container_images"]), 1)
            for field in ("submission_name", "submission_team"):
                with self.subTest(field=field):
                    incomplete = dict(manifest)
                    del incomplete[field]
                    with self.assertRaisesRegex(BundleValidationError, rf"missing.*{field}"):
                        SubmissionBundleManifest.from_dict(incomplete)
            self.assertEqual(
                manifest["full_fingerprint"],
                hashlib.sha256(
                    json.dumps(
                        {
                            "core_fingerprint": manifest["core_fingerprint"],
                            "other_files": manifest["other_files"],
                        },
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest(),
            )


    def test_archive_can_store_a_weights_file_at_the_member_limit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wdl, weights, _ = self._files(root)
            weights = weights.resolve()
            size = 50 * 1024**3
            self.assertEqual(DEFAULT_BUNDLE_LIMITS["max_member_bytes"], size)
            weights_digest, _ = bundle_module.file_metadata(weights)
            real_metadata = bundle_module.file_metadata
            real_copy = tarfile.copyfileobj

            def metadata(path):
                if path == weights:
                    return weights_digest, size
                return real_metadata(path)

            def copy_payload(source, destination, length=None, *args, **kwargs):
                if length == size:
                    # Leave a sparse payload so tarfile writes and reads the real headers.
                    destination.seek(length, io.SEEK_CUR)
                    return
                return real_copy(source, destination, length, *args, **kwargs)

            with (
                patch.object(bundle_module, "file_metadata", side_effect=metadata),
                patch.object(tarfile, "copyfileobj", side_effect=copy_payload),
            ):
                bundle = SubmissionBundle.create(
                    wdl=wdl,
                    weights=weights,
                    other_files=None,
                    synapse_user_id="123",
                    anvil_email="user@example.org",
                    anvil_subject_id="subject-1",
                )
                path = bundle.write_archive(root / "submission.tar")

            with tarfile.open(path, mode="r:") as archive:
                member = archive.getmember(ARCHIVE_WEIGHTS)
                self.assertEqual(member.size, size)
                self.assertEqual(member.pax_headers["size"], str(size))

    def test_optional_directory_can_be_omitted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wdl, weights, _ = self._files(root)
            bundle = SubmissionBundle.create(
                wdl=wdl,
                weights=weights,
                other_files=None,
                synapse_user_id="123",
                anvil_email="user@example.org",
                anvil_subject_id="subject-1",
            )
            self.assertEqual(bundle.manifest.other_files, ())

    def test_archive_rejects_oversized_submissions_before_writing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wdl, weights, other = self._files(root)
            bundle = SubmissionBundle.create(
                wdl=wdl,
                weights=weights,
                other_files=other,
                synapse_user_id="123",
                anvil_email="user@example.org",
                anvil_subject_id="subject-1",
            )
            member_limit = DEFAULT_BUNDLE_LIMITS["max_member_bytes"]
            self.assertEqual(DEFAULT_BUNDLE_LIMITS["max_total_bytes"], 100 * 1024**3)
            manifest = bundle.manifest
            too_large = replace(manifest, weights=replace(manifest.weights, size_bytes=member_limit + 1))
            over_total = replace(
                manifest,
                weights=replace(manifest.weights, size_bytes=member_limit),
                other_files=(replace(manifest.other_files[0], size_bytes=member_limit),),
            )
            for invalid, message in (
                (too_large, "file exceeds the configured size limit"),
                (over_total, "submission files exceed the configured total size limit"),
            ):
                with self.subTest(message=message):
                    path = root / "submission.tar"
                    with self.assertRaisesRegex(BundleValidationError, message):
                        replace(bundle, manifest=invalid).write_archive(path)
                    self.assertFalse(path.exists())


    def test_rejects_other_files_that_conflict_with_runtime_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wdl, weights, other = self._files(root)
            (other / "predictions").mkdir()
            (other / "predictions" / "fake.png").write_bytes(b"fake")

            with self.assertRaisesRegex(BundleValidationError, "DREAM runtime path"):
                SubmissionBundle.create(
                    wdl=wdl,
                    weights=weights,
                    other_files=other,
                    synapse_user_id="123",
                    anvil_email="user@example.org",
                    anvil_subject_id="subject-1",
                )

    def test_rejects_symlink_and_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wdl, weights, other = self._files(root)
            (other / "link").symlink_to(weights)
            with self.assertRaisesRegex(BundleValidationError, "symbolic links"):
                SubmissionBundle.create(
                    wdl=wdl,
                    weights=weights,
                    other_files=other,
                    synapse_user_id="123",
                    anvil_email="user@example.org",
                    anvil_subject_id="subject-1",
                )

    def test_container_image_extraction_ignores_wdl_comments(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wdl, weights, _ = self._files(root)
            wdl.write_text(
                wdl.read_text(encoding="utf-8")
                + "\n# docker: \"ghcr.io/example/ignored@sha256:"
                + "b" * 64
                + "\"\n",
                encoding="utf-8",
            )
            bundle = SubmissionBundle.create(
                wdl=wdl,
                weights=weights,
                other_files=None,
                synapse_user_id="123",
                anvil_email="user@example.org",
                anvil_subject_id="subject-1",
            )

            self.assertEqual(len(bundle.manifest.container_images), 1)


    def test_bundle_does_not_have_dockerfile_or_workspace_fields(self) -> None:
        fields = set(SubmissionBundleManifest.__dataclass_fields__)
        self.assertNotIn("dockerfile", fields)
        self.assertNotIn("workspace_namespace", fields)
        self.assertNotIn("workspace_bucket", fields)
