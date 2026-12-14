import gzip
import io
import json
import random
import tarfile
import uuid
import zipfile
from datetime import timedelta
from typing import IO
from unittest import mock, skipIf
from urllib.parse import urlencode
from uuid import uuid4

import keystoneauth1.exceptions
import requests
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TransactionTestCase, TestCase, override_settings
from django.utils import timezone
from requests import Response
from rest_framework import status
from rest_framework.reverse import reverse

from trovi.api.tests import APITest
from trovi.celery.tasks import summarize_version
from trovi.common.tokens import JWT
from trovi.models import (
    ArtifactVersionMigration,
    Artifact,
    ArtifactTag,
    ArtifactVersion,
    ArtifactVersionSetup,
    ArtifactVersionSummary,
)
from trovi.storage.backends.swift import SwiftBackend
from trovi.storage.summary import summarize
from trovi.storage.urls import StoreContents, RetrieveContents
from util.test import (
    TEST_USER_URN,
    version_don_quixote_1,
    version_don_quixote_2,
    artifact_don_quixote,
)


class StorageTest(APITest):
    @classmethod
    def setUpClass(cls):
        super(StorageTest, cls).setUpClass()
        cls.swift = mock.Mock()
        cls.swift.head.side_effect = keystoneauth1.exceptions.NotFound
        cls.swift.get_endpoint.return_value = "https://swift.invalid/v1/AUTH_trovi"
        swift = mock.patch.object(
            SwiftBackend,
            "keystone",
            new_callable=mock.PropertyMock,
            return_value=cls.swift,
        )
        swift.start()
        cls.addClassCleanup(swift.stop)

    @staticmethod
    def get_test_data_gzip(n_bytes: int) -> IO:
        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w:gz") as tar:
            file_buf = io.BytesIO(random.randbytes(n_bytes))
            tar.addfile(tarfile.TarInfo("rand_bytes"), fileobj=file_buf)

        tar_buf.seek(0)
        out = f"/tmp/trovi-test-{uuid4()}.tar.gz"
        with open(out, mode="wb") as f:
            # Test files are automatically cleaned up by the test runner
            f.write(tar_buf.getvalue())
        return open(out, mode="rb")

    @property
    def test_data_small(self) -> IO:
        """
        Returns a 256 byte test archive (before compression)
        """
        return self.get_test_data_gzip(256)

    @property
    def test_data_large(self) -> IO:
        """
        Returns a 10 MB test archive (before compression)
        """
        return self.get_test_data_gzip(10 * 1024 * 1024)

    def store_contents_path(self, backend: str = "chameleon") -> str:
        return self.authenticate_url(
            f"{reverse(StoreContents)}?backend={backend}",
            scopes=[JWT.Scopes.ARTIFACTS_WRITE],
        )

    def retrieve_contents_path(self, urn: str) -> str:
        return self.authenticate_url(
            f"{reverse(RetrieveContents)}?{urlencode({'urn': urn})}",
            scopes=[JWT.Scopes.ARTIFACTS_READ],
        )

    def store_content(
        self,
        data: IO,
        storage_backend: str = "chameleon",
        compression: str = "gz",
    ) -> Response:
        return self.client.post(
            self.store_contents_path(backend=storage_backend),
            content_type=f"application/tar+{compression}",
            data=data.read(),
            HTTP_CONTENT_DISPOSITION=f"attachment; filename={data.name}",
        )


class TestStoreContents(TestCase, StorageTest):
    content_uuids = set()

    def test_endpoint_works(self):
        try:
            base_response = self.client.post(self.store_contents_path())
            self.assertIsNotNone(base_response)
        except Exception as e:
            self.fail(str(e))

    def store_content_test(self, data: IO):
        response = self.store_content(data)

        self.assertEqual(
            response.status_code, status.HTTP_201_CREATED, msg=response.content
        )

        obj = response.json()
        self.assertIn("contents", obj, msg=obj)
        urn = obj["contents"]["urn"]
        self.assertIsInstance(urn, str)

        content_id = urn.split(":")[-1]
        self.content_uuids.add(content_id)

        data.seek(0)
        self.assertEqual(self.swift.put.call_args.kwargs["data"], data.read())

    def test_store_contents_small(self):
        self.store_content_test(self.test_data_small)

    def test_store_contents_large(self):
        self.store_content_test(self.test_data_large)

    def test_store_contents_invalid_format(self):
        # TODO
        pass

    def test_store_contents_size_too_large(self):
        # TODO
        pass

    def test_store_contents_size_too_small(self):
        # TODO
        pass


class TestRetrieveContents(TestCase, StorageTest):
    real_contents_urn = False

    def setUp(self):
        if not self.real_contents_urn:
            response1 = self.store_content(self.test_data_small)
            response2 = self.store_content(self.test_data_small)
            json1 = response1.json()
            json2 = response2.json()
            self.assertEqual(response1.status_code, status.HTTP_201_CREATED, msg=json1)
            self.assertEqual(response2.status_code, status.HTTP_201_CREATED, msg=json2)
            version_don_quixote_1.contents_urn = json1["contents"]["urn"]
            version_don_quixote_2.contents_urn = json2["contents"]["urn"]
            version_don_quixote_1.save()
            version_don_quixote_2.save()
            print(f"SETUP URN {version_don_quixote_1.contents_urn}")
            self.real_contents_urn = True

    def test_endpoint_works(self):
        try:
            base_response = self.client.get(self.retrieve_contents_path("placeholder"))
            self.assertIsNotNone(base_response)
        except Exception as e:
            self.fail(str(e))

    def test_retrieve_contents(self):
        response = self.client.get(
            self.retrieve_contents_path(version_don_quixote_1.contents_urn)
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, msg=response.content)
        json = response.json()

        self.assertIn("contents", json)
        self.assertEqual(json["contents"]["urn"], version_don_quixote_1.contents_urn)

        self.assertIn("access_methods", json)
        for method in json["access_methods"]:
            self.assertIsInstance(method, dict)

    def test_retrieve_version_contents(self):
        response = self.client.get(
            self.authenticate_url(
                reverse(
                    "artifact-version-contents",
                    args=[artifact_don_quixote.uuid, version_don_quixote_1.slug],
                )
            )
        )

        as_json = response.json()

        self.assertEqual(response.status_code, status.HTTP_200_OK, msg=as_json)

        self.assertIn("contents", as_json, msg=as_json)
        self.assertEqual(
            as_json["contents"]["urn"], version_don_quixote_1.contents_urn, msg=as_json
        )

        self.assertIn("access_methods", as_json, msg=as_json)
        for method in as_json["access_methods"]:
            self.assertIsInstance(method, dict, msg=as_json)

    def test_retrieve_contents_artifact_not_found(self):
        fake_uuid = uuid.uuid4()
        while True:
            try:
                Artifact.objects.get(uuid=fake_uuid)
                fake_uuid = uuid.uuid4()
            except Artifact.DoesNotExist:
                break
        response = self.client.get(
            self.authenticate_url(
                reverse(
                    "artifact-version-contents",
                    args=[fake_uuid, version_don_quixote_1.slug],
                )
            )
        )
        self.assertEqual(
            response.status_code, status.HTTP_404_NOT_FOUND, msg=response.content
        )

    def test_retrive_contents_version_not_found(self):
        response = self.client.get(
            self.authenticate_url(
                reverse(
                    "artifact-version-contents",
                    args=[artifact_don_quixote.uuid, "retrive-contents-not-found-slug"],
                )
            )
        )
        self.assertEqual(
            response.status_code, status.HTTP_404_NOT_FOUND, msg=response.content
        )

    def test_retrive_version_contents_private(self):
        artifact_don_quixote.refresh_from_db()
        artifact_don_quixote.visibility = Artifact.Visibility.PRIVATE
        artifact_don_quixote.save()

        response = self.client.get(
            self.authenticate_url(
                reverse(
                    "artifact-version-contents",
                    args=[artifact_don_quixote.uuid, version_don_quixote_1.slug],
                )
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, msg=response.content)

    def test_retrieve_version_contents_private_no_permission(self):
        artifact_don_quixote.refresh_from_db()
        artifact_don_quixote.visibility = Artifact.Visibility.PRIVATE
        for role in artifact_don_quixote.roles.all():
            role.delete()
        artifact_don_quixote.save()

        response = self.client.get(
            self.authenticate_url(
                reverse(
                    "artifact-version-contents",
                    args=[artifact_don_quixote.uuid, version_don_quixote_1.slug],
                )
            )
        )
        self.assertEqual(
            response.status_code, status.HTTP_403_FORBIDDEN, msg=response.content
        )

    def test_retrieve_contents_access_methods(self):
        # TODO
        pass

    def test_invalid_storage_backend(self):
        # TODO
        pass


@override_settings(OPENAI_API_KEY=None)
class TestVersionSummary(TestCase, StorageTest):
    @staticmethod
    def tar_gz(files: dict[str, bytes]) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return buf.getvalue()

    @staticmethod
    def zip(files: dict[str, bytes]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            for name, data in files.items():
                archive.writestr(name, data)
        return buf.getvalue()

    def summarize(
        self,
        contents: bytes = b"",
        link: bool = True,
        headers: dict[str, str] = None,
        error: Exception = None,
    ) -> ArtifactVersionSummary:
        summary, _ = ArtifactVersionSummary.objects.get_or_create(
            version=version_don_quixote_1
        )
        backend = mock.Mock()
        backend.get_temporary_download_url.return_value = (
            mock.Mock(url="https://example.invalid", headers={}, method="GET")
            if link
            else None
        )
        request = mock.MagicMock(side_effect=error)
        response = request.return_value.__enter__.return_value
        response.headers = headers or {}
        response.iter_content.return_value = [contents]
        with mock.patch(
            "trovi.storage.summary.get_backend", return_value=backend
        ), mock.patch("trovi.storage.summary.requests.request", request):
            summarize(ArtifactVersion.objects.get(pk=version_don_quixote_1.pk))
        summary.refresh_from_db()
        return summary

    def mock_llm(self, content: str = "Tilts at windmills.") -> mock.MagicMock:
        patcher = mock.patch("trovi.storage.summary.requests.post")
        post = patcher.start()
        self.addCleanup(patcher.stop)
        post.return_value.ok = True
        post.return_value.json.return_value = {
            "choices": [{"message": {"content": content}}]
        }
        return post

    def ready(self, **fields) -> ArtifactVersionSummary:
        return ArtifactVersionSummary.objects.create(
            version=version_don_quixote_1,
            status=ArtifactVersionSummary.Status.READY,
            files=[["README.md", 11]],
            **fields,
        )

    def url(self, name: str, scopes: list[JWT.Scopes] = None, **params) -> str:
        url = reverse(
            name, args=[artifact_don_quixote.uuid, version_don_quixote_1.slug]
        )
        return self.authenticate_url(
            f"{url}?{urlencode(params)}" if params else url, scopes
        )

    def summary_url(self, **params) -> str:
        return self.url("artifact-version-summary", **params)

    def write_url(self, name: str, *scopes: JWT.Scopes) -> str:
        return self.url(name, [JWT.Scopes.ARTIFACTS_WRITE, *scopes])

    @staticmethod
    def make_private():
        Artifact.objects.filter(uuid=artifact_don_quixote.uuid).update(
            visibility=Artifact.Visibility.PRIVATE
        )

    @staticmethod
    def leave_artifact():
        artifact_don_quixote.roles.filter(user=TEST_USER_URN).delete()

    def test_tar_root_stripped(self):
        summary = self.summarize(
            self.tar_gz(
                {
                    "home/donq/mills/run.sh": b"echo tilt",
                    "home/donq/mills/README.md": b"# Windmills",
                    "home/donq/mills/.git/config": b"[core]",
                }
            )
        )
        self.assertEqual(summary.status, ArtifactVersionSummary.Status.READY)
        self.assertEqual(summary.files, [["README.md", 11], ["run.sh", 9]])
        self.assertFalse(summary.truncated)
        self.assertEqual(summary.description, "")

    @override_settings(TROVI_SUMMARY_MAX_FILES=1)
    def test_zip_truncated(self):
        summary = self.summarize(self.zip({"a.py": b"", "data/b.csv": b"1"}))
        self.assertEqual(summary.files, [["a.py", 0]])
        self.assertTrue(summary.truncated)

    def test_tar_holding_zip(self):
        inner = self.zip({"inner/evil.txt": b""})
        summary = self.summarize(
            gzip.decompress(
                self.tar_gz({"README.md": b"# Windmills", "data.zip": inner})
            )
        )
        self.assertEqual(summary.files, [["README.md", 11], ["data.zip", len(inner)]])

    @override_settings(TROVI_SUMMARY_MAX_MEMBERS=2)
    def test_too_many_files(self):
        files = {"a.py": b"", "b.py": b"", "c.py": b""}
        for archive in (self.tar_gz(files), self.zip(files)):
            with mock.patch("trovi.storage.summary.zipfile.ZipFile") as open_zip:
                summary = self.summarize(archive)
            open_zip.assert_not_called()
            self.assertEqual(summary.status, ArtifactVersionSummary.Status.UNAVAILABLE)
            self.assertIn("more than 2 files", summary.error)

    @override_settings(TROVI_SUMMARY_MAX_FILES=2, OPENAI_API_KEY="key")
    def test_truncated_from_top_level(self):
        post = self.mock_llm()
        summary = self.summarize(
            self.tar_gz(
                {
                    "repo/src/a.py": b"",
                    "repo/src/b.py": b"",
                    "repo/src/c.py": b"",
                    "repo/README.md": b"# Windmills",
                }
            )
        )
        self.assertEqual(summary.files, [["README.md", 11], ["src/a.py", 0]])
        self.assertTrue(summary.truncated)
        prompt = post.call_args.kwargs["json"]["messages"][1]["content"]
        self.assertIn("src/c.py", prompt)
        self.assertIn("# Windmills", prompt)

    def test_unavailable(self):
        summary = self.summarize(b"<html>A landing page</html>")
        self.assertEqual(summary.status, ArtifactVersionSummary.Status.UNAVAILABLE)
        self.assertIn("aren't a zip or tar archive", summary.error)
        summary = self.summarize(link=False)
        self.assertEqual(summary.status, ArtifactVersionSummary.Status.UNAVAILABLE)

    @override_settings(TROVI_SUMMARY_MAX_ARCHIVE_BYTES=10)
    def test_too_large(self):
        archive = self.tar_gz({"README.md": b"# Windmills"})
        for headers in ({}, {"Content-Length": str(len(archive))}):
            summary = self.summarize(archive, headers=headers)
            self.assertEqual(summary.status, ArtifactVersionSummary.Status.UNAVAILABLE)
            self.assertIn("larger than 10 bytes", summary.error)

    def test_http_contents_only_from_zenodo(self):
        ArtifactVersionSummary.objects.create(version=version_don_quixote_1)
        for url, downloaded in (
            ("http://10.0.0.1:6379/a.tar.gz", False),
            ("https://zenodo.org/records/1/files/a.tar.gz?download=1", True),
        ):
            ArtifactVersion.objects.filter(pk=version_don_quixote_1.pk).update(
                contents_urn=f"urn:trovi:contents:http:{url}"
            )
            with mock.patch("trovi.storage.summary.requests.request") as request:
                summarize(ArtifactVersion.objects.get(pk=version_don_quixote_1.pk))
            self.assertEqual(request.called, downloaded, msg=url)
        self.assertEqual(
            ArtifactVersionSummary.objects.get(version=version_don_quixote_1).status,
            ArtifactVersionSummary.Status.UNAVAILABLE,
        )

    def test_download_failure_retryable(self):
        summary = self.summarize(error=requests.ConnectionError("Swift is down"))
        self.assertEqual(summary.status, ArtifactVersionSummary.Status.FAILED)
        self.assertEqual(summary.error, "ConnectionError: Swift is down")

    def test_corrupt_member_still_listed(self):
        archive = self.zip({"README.md": b"# Windmills", "run.sh": b"echo tilt"})
        summary = self.summarize(archive.replace(b"# Windmills", b"# Windmillz"))
        self.assertEqual(summary.status, ArtifactVersionSummary.Status.READY)
        self.assertEqual(summary.files, [["README.md", 11], ["run.sh", 9]])

    @override_settings(OPENAI_API_KEY="key")
    def test_description(self):
        post = self.mock_llm(" Tilts at windmills. ")
        notebook = {
            "cells": [
                {
                    "cell_type": "code",
                    "source": ["import chi"],
                    "outputs": [{"data": {"image/png": "iVBORw0KGgo"}}],
                }
            ]
        }
        Artifact.objects.filter(uuid=artifact_don_quixote.uuid).update(
            long_description="Giants, or windmills?"
        )
        ArtifactTag.objects.create(tag="threat-models").artifacts.add(
            artifact_don_quixote
        )
        ArtifactVersionSetup.objects.create(
            artifact_version=version_don_quixote_1,
            type=ArtifactVersionSetup.ArtifactVersionSetupType.SINGLE_NODE,
            arguments={"site": "CHI@UC"},
        )
        summary = self.summarize(
            self.tar_gz(
                {
                    "mills/tilt.ipynb": json.dumps(notebook).encode(),
                    "mills/README.md": b"# Windmills",
                }
            )
        )
        self.assertEqual(summary.description, "Tilts at windmills.")
        prompt = post.call_args.kwargs["json"]["messages"][1]["content"]
        self.assertIn("Tags: threat-models", prompt)
        self.assertIn("Giants, or windmills?", prompt)
        self.assertIn("Bare Metal Launch: reserves", prompt)
        self.assertIn('{"site": "CHI@UC"}', prompt)
        self.assertLess(prompt.index("# Windmills"), prompt.index("import chi"))
        self.assertNotIn("iVBORw0KGgo", prompt)

    @override_settings(OPENAI_API_KEY="key")
    def test_secrets_left_out(self):
        post = self.mock_llm()
        notebook = {
            "cells": [
                {"cell_type": "code", "source": ['os.environ["OS_PASSWORD"] = "pw1"']}
            ]
        }
        self.summarize(
            self.tar_gz(
                {
                    "app-cred-donq-openrc.sh": b"export OS_USERNAME=donq",
                    "run.sh": b"export OS_APPLICATION_CREDENTIAL_SECRET=pw2\nmake tilt",
                    "tilt.ipynb": json.dumps(notebook).encode(),
                }
            )
        )
        prompt = post.call_args.kwargs["json"]["messages"][1]["content"]
        self.assertIn("app-cred-donq-openrc.sh", prompt)
        self.assertIn("make tilt", prompt)
        for secret in ("OS_USERNAME=donq", "pw1", "pw2"):
            self.assertNotIn(secret, prompt)

    @override_settings(OPENAI_API_KEY="key")
    def test_description_failure_retryable(self):
        post = self.mock_llm("")
        archive = self.tar_gz({"README.md": b"# Windmills"})
        summary = self.summarize(archive)
        self.assertIn("empty description", summary.error)

        post.return_value.ok = False
        post.return_value.status_code = 429
        post.return_value.text = "Slow down"
        summary = self.summarize(archive)
        self.assertIn("The LLM responded 429: Slow down", summary.error)

        post.side_effect = requests.ConnectionError
        summary = self.summarize(archive)
        self.assertEqual(summary.status, ArtifactVersionSummary.Status.FAILED)
        self.assertEqual(summary.files, [["README.md", 11]])

    @override_settings(OPENAI_API_KEY="key")
    def test_private_described_only_with_consent(self):
        post = self.mock_llm()
        self.make_private()
        archive = self.tar_gz({"README.md": b"# Windmills"})
        summary = self.summarize(archive)
        post.assert_not_called()
        self.assertEqual(summary.files, [["README.md", 11]])
        self.assertEqual(summary.description, "")

        summary.description_requested_by = TEST_USER_URN
        summary.save()
        summary = self.summarize(archive)
        post.assert_called_once()
        self.assertEqual(summary.description, "Tilts at windmills.")

    def assert_queued(self, queued: bool, msg: str = None):
        with mock.patch(
            "trovi.celery.tasks.summarize_version.delay"
        ) as delay, self.captureOnCommitCallbacks(execute=True):
            response = self.client.get(self.summary_url())
        self.assertEqual(delay.called, queued, msg=msg)
        if queued:
            delay.assert_called_once_with(version_don_quixote_1.pk)
            self.assertEqual(
                response.json()["status"], ArtifactVersionSummary.Status.PENDING
            )

    def test_summary_queued_once(self):
        self.assert_queued(True)
        self.assert_queued(False)

    @override_settings(OPENAI_API_KEY="key")
    def test_existing_summaries_not_rebuilt(self):
        summary = self.ready()
        for state in ArtifactVersionSummary.Status:
            ArtifactVersionSummary.objects.filter(pk=summary.pk).update(
                status=state, updated_at=timezone.now() - timedelta(days=1)
            )
            self.assert_queued(False, msg=state)

    def test_built_only_when_pending(self):
        summary = self.ready()
        with mock.patch("trovi.celery.tasks.summarize") as build:
            summarize_version(version_don_quixote_1.pk)
            summary.delete()
            summarize_version(version_don_quixote_1.pk)
            build.assert_not_called()
            ArtifactVersionSummary.objects.create(version=version_don_quixote_1)
            summarize_version(version_don_quixote_1.pk)
        build.assert_called_once()
        self.assertEqual(build.call_args.args[0].pk, version_don_quixote_1.pk)

    def test_summary_private(self):
        self.make_private()
        self.leave_artifact()
        self.assertEqual(
            self.client.get(self.summary_url()).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.client.get(
                self.summary_url(sharing_key=artifact_don_quixote.sharing_key)
            ).status_code,
            status.HTTP_200_OK,
        )

    def test_error_shown_to_authors(self):
        ArtifactVersionSummary.objects.create(
            version=version_don_quixote_1,
            status=ArtifactVersionSummary.Status.FAILED,
            error="Unauthorized: keystone.invalid",
        )
        self.assertEqual(
            self.client.get(self.summary_url()).json()["error"],
            "Unauthorized: keystone.invalid",
        )
        self.leave_artifact()
        self.assertEqual(self.client.get(self.summary_url()).json()["error"], "")

    @override_settings(TROVI_SUMMARY_ENABLED=False)
    def test_summaries_turned_off(self):
        self.assert_queued(False)
        self.assertEqual(
            self.client.get(self.summary_url()).json()["status"],
            ArtifactVersionSummary.Status.UNAVAILABLE,
        )
        self.assertFalse(ArtifactVersionSummary.objects.exists())

    def test_summary_rejection(self):
        self.ready(description="Giants, not windmills")
        url = self.write_url("artifact-version-summary-rejection")
        response = self.client.put(url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        as_json = self.client.get(self.summary_url()).json()
        self.assertEqual((as_json["description"], as_json["rejected"]), ("", True))
        self.assertEqual(
            ArtifactVersionSummary.objects.get(
                version=version_don_quixote_1
            ).rejected_by,
            TEST_USER_URN,
        )

        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        as_json = self.client.get(self.summary_url()).json()
        self.assertEqual(
            (as_json["description"], as_json["rejected"]),
            ("Giants, not windmills", False),
        )

    def test_summary_rejection_errors(self):
        url = self.write_url("artifact-version-summary-rejection")
        self.assertEqual(self.client.put(url).status_code, status.HTTP_404_NOT_FOUND)
        self.ready()
        self.leave_artifact()
        self.assertEqual(self.client.put(url).status_code, status.HTTP_403_FORBIDDEN)

    @override_settings(OPENAI_API_KEY="key")
    def test_summary_description_requested_once(self):
        self.ready()
        self.make_private()
        url = self.write_url("artifact-version-summary-description")
        with mock.patch(
            "trovi.celery.tasks.summarize_version.delay"
        ) as delay, self.captureOnCommitCallbacks(execute=True):
            responses = [self.client.post(url) for _ in range(2)]
        self.assertEqual(
            [r.status_code for r in responses], [status.HTTP_202_ACCEPTED] * 2
        )
        delay.assert_called_once_with(version_don_quixote_1.pk)
        summary = ArtifactVersionSummary.objects.get(version=version_don_quixote_1)
        self.assertEqual(summary.status, ArtifactVersionSummary.Status.PENDING)
        self.assertEqual(summary.description_requested_by, TEST_USER_URN)

    @override_settings(OPENAI_API_KEY="key")
    def test_summary_description_only_by_authors(self):
        self.ready()
        self.leave_artifact()
        for scopes in ((), (JWT.Scopes.TROVI_ADMIN,)):
            url = self.write_url("artifact-version-summary-description", *scopes)
            response = self.client.post(url)
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_summary_description_needs_llm(self):
        self.ready()
        url = self.write_url("artifact-version-summary-description")
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_admin(self):
        summary = self.ready()
        staff = get_user_model().objects.create_superuser("staff", "s@x.invalid", "pw")
        self.client.force_login(staff)
        url = reverse("admin:trovi_artifactversionsummary_changelist")
        for query in (str(artifact_don_quixote.uuid), "windmill", "nothing"):
            response = self.client.get(url, {"q": query})
            self.assertEqual(response.status_code, status.HTTP_200_OK, msg=query)
            self.assertEqual(
                artifact_don_quixote.title in response.content.decode(),
                query != "nothing",
                msg=query,
            )
        with mock.patch(
            "trovi.celery.tasks.summarize_version.delay"
        ) as delay, self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                url, {"action": "rebuild", "_selected_action": [summary.pk]}
            )
        delay.assert_called_once_with(version_don_quixote_1.pk)
        response = self.client.get(reverse("admin:trovi_artifactversionsummary_add"))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


@skipIf(
    settings.DATABASES["default"]["ENGINE"] == "django.db.backends.sqlite3",
    "Skipping Version Migration test; SQLite has difficulties with transactions.",
)
class TestMigrateArtifactVersion(TransactionTestCase, StorageTest):
    """
    Since migrations run in a separate thread, this test class needs to be
    a little special. The base ``TestCase`` class runs all tests inside a transaction
    so that when they end, changes to the database are rolled back. This lets you
    make whatever changes in the test case and still have fresh state for every test.
    However, this transaction locks the database from other threads, so using this
    type of test case here results in an infinite hang. Instead, we use
    a ``TransactionTestCase``, which is designed to test transactions i.e. does not hold
    its own transaction.

    Special care needs to be directed to two things:
    1. Only one test can live inside this class. It will fail if the ``setUp`` method
       is run more than once.
    2. Significant changes inside these tests should be avoided, as the state will be
       retained into other tests.
    """

    real_contents_urn = False

    def setUp(self):
        if not self.real_contents_urn:
            response1 = self.store_content(self.test_data_small)
            response2 = self.store_content(self.test_data_small)
            json1 = response1.json()
            json2 = response2.json()
            self.assertEqual(response1.status_code, status.HTTP_201_CREATED, msg=json1)
            self.assertEqual(response2.status_code, status.HTTP_201_CREATED, msg=json2)
            version_don_quixote_1.contents_urn = json1["contents"]["urn"]
            version_don_quixote_2.contents_urn = json2["contents"]["urn"]
            version_don_quixote_1.save()
            version_don_quixote_2.save()
            print(f"SETUP URN {version_don_quixote_1.contents_urn}")
            self.real_contents_urn = True

    def test_migrate_storage(self):
        artifact_don_quixote.refresh_from_db()
        artifact_don_quixote.owner_urn = TEST_USER_URN
        artifact_don_quixote.save()
        response = self.client.post(
            self.migrate_artifact_version_path(
                artifact_don_quixote.uuid, version_don_quixote_1.slug
            ),
            content_type="application/json",
            data={"backend": "zenodo"},
        )

        as_json = response.json()

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, msg=as_json)

        migration = version_don_quixote_1.migrations.first()
        migration_status = ArtifactVersionMigration.MigrationStatus
        self.assertNotEqual(migration.status, migration_status.ERROR)
        while migration.status != migration_status.SUCCESS:
            # This probably deserves a better check.
            migration.refresh_from_db()
            self.assertNotEqual(
                migration.status, migration_status.ERROR, msg=migration.message
            )
