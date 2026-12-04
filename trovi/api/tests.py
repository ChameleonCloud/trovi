import copy
import json
import os
import random
from importlib import import_module
from io import StringIO
from unittest import mock, skipIf
from urllib.parse import urlencode
import uuid

from django.apps import apps
from django.conf import settings
from django.contrib.admin.sites import site
from django.core import mail
from django.core.management import call_command
from django.db import connection, models
from django.http import JsonResponse
from django.test import TestCase, override_settings, SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
import requests
from rest_framework import serializers, status
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.reverse import reverse

from trovi.api.admin import AutoCrawledArtifactAdmin
from trovi.api.serializers import (
    ArtifactSerializer,
    ArtifactVersionSerializer,
    ArtifactLinkToSerializer,
    ArtifactMetricsSerializer,
)
from trovi.api.urls import (
    ListArtifact,
    GetArtifact,
    CreateArtifact,
    UpdateArtifact,
    CreateArtifactVersion,
    DeleteArtifactVersion,
    IncrArtifactVersionMetrics,
    MigrateArtifactVersion,
    AssignArtifactRole,
    UnassignArtifactRole,
    ListArtifactComment,
    CreateArtifactComment,
    UpdateArtifactComment,
    DeleteArtifactComment,
    ReviewArtifactComment,
    ListArtifactVerification,
    CreateArtifactVerification,
)
from trovi.celery.tasks import refresh_all_metrics, send_comment_notification
from trovi.common.tokens import JWT
from trovi.metrics import (
    ARTIFACT_METRICS,
    VERSION_METRICS,
    VERIFICATIONS,
    refresh_metrics,
)
from trovi.models import (
    Artifact,
    ArtifactEvent,
    ArtifactMetrics,
    ArtifactTag,
    ArtifactVersion,
    ArtifactVersionMetrics,
    ArtifactVersionSetup,
    ArtifactAuthor,
    ArtifactVideo,
    ArtifactPublication,
    ArtifactRole,
    ArtifactComment,
    AutoCrawledArtifact,
    UserProfile,
)
from util.decorators import timed_lru_cache
from util.test import (
    TEST_USERNAME,
    TEST_USER_URN,
    artifact_don_quixote,
    version_don_quixote_1,
    version_don_quixote_2,
    make_admin,
    role_don_quixote_don,
    role_don_quixote_admin,
    video_don_quixote_1,
    video_don_quixote_2,
    publication_don_quixote,
)
from util.types import DummyRequest
from util.urn import ContentsUnavailable, git_contents_urn


class APITest(SimpleTestCase):
    renderer = JSONRenderer()
    maxDiff = None

    def get_test_context(self):
        request = DummyRequest(
            data={}, auth=JWT.from_jws(self.get_test_token()), query_params={}
        )
        return {"request": request, "view": None}

    @timed_lru_cache(timeout=settings.AUTH_TROVI_TOKEN_LIFESPAN_SECONDS)
    def get_test_token(self, scope: str = None) -> str:
        now = int(timezone.now().timestamp())
        return JWT(
            azp="chameleon",
            aud=[settings.TROVI_FQDN],
            iss=settings.TROVI_FQDN,
            iat=now,
            exp=now + settings.AUTH_TROVI_TOKEN_LIFESPAN_SECONDS,
            sub=TEST_USERNAME,
            scope=[JWT.Scopes(s) for s in (scope or JWT.Scopes.ARTIFACTS_READ).split()],
            alg=settings.AUTH_TROVI_TOKEN_SIGNING_ALGORITHM,
            key=settings.AUTH_TROVI_TOKEN_SIGNING_KEY,
        ).to_jws()

    def authenticate_url(self, url: str, scopes: list[JWT.Scopes] = None) -> str:
        scopes = scopes or [JWT.Scopes.ARTIFACTS_READ]
        return (
            url
            + ("?" if "?" not in url else "&")
            + f"access_token={self.get_test_token(scope=' '.join(scopes))}"
        )

    def list_artifact_path(self):
        return self.authenticate_url(reverse(ListArtifact))

    def get_artifact_path(self, artifact_uuid: str):
        return self.authenticate_url(reverse(GetArtifact, args=[artifact_uuid]))

    def create_artifact_path(self, is_admin=False):
        scope = [JWT.Scopes.ARTIFACTS_WRITE]
        if is_admin:
            scope.append(JWT.Scopes.TROVI_ADMIN)
        return self.authenticate_url(reverse(CreateArtifact), scopes=scope)

    def update_artifact_path(self, artifact_uuid: str):
        return self.authenticate_url(
            reverse(UpdateArtifact, args=[artifact_uuid]),
            scopes=[
                JWT.Scopes.ARTIFACTS_READ,
                JWT.Scopes.ARTIFACTS_WRITE,
                JWT.Scopes.TROVI_ADMIN,
            ],
        )

    def create_artifact_version_path(self, artifact_uuid: str):
        return self.authenticate_url(
            reverse(
                CreateArtifactVersion,
                args=[artifact_uuid],
            )
            # This tests that the user cannot overwrite the parent artifact ID
            + "?parent_lookup_artifact=foo",
            scopes=[JWT.Scopes.ARTIFACTS_WRITE],
        )

    def delete_artifact_version_path(self, artifact_uuid: str, version_slug: str):
        return self.authenticate_url(
            reverse(DeleteArtifactVersion, args=[artifact_uuid, version_slug]),
            scopes=[JWT.Scopes.ARTIFACTS_WRITE],
        )

    def incr_artifact_version_metrics_path(
        self, artifact_uuid: str, version_slug: str, metric: str, amount: int = None
    ):
        if amount:
            amount_arg = f"&amount={amount}"
        else:
            amount_arg = ""
        return self.authenticate_url(
            f"{reverse(IncrArtifactVersionMetrics, args=[artifact_uuid, version_slug])}"
            f"?metric={metric}&origin={self.get_test_token()}{amount_arg}",
            scopes=[JWT.Scopes.ARTIFACTS_WRITE_METRICS],
        )

    def migrate_artifact_version_path(self, artifact_uuid: str, version_slug: str):
        return self.authenticate_url(
            reverse(MigrateArtifactVersion, args=[artifact_uuid, version_slug]),
            scopes=[JWT.Scopes.ARTIFACTS_WRITE],
        )

    def assign_artifact_role_path(self, artifact_uuid: str) -> str:
        return self.authenticate_url(
            reverse(AssignArtifactRole, args=[artifact_uuid]),
            scopes=[JWT.Scopes.ARTIFACTS_WRITE],
        )

    def unassign_artifact_role_path(
        self, artifact_uuid: str, user: str, role: ArtifactRole.RoleType
    ) -> str:
        return self.authenticate_url(
            reverse(
                UnassignArtifactRole,
                args=[artifact_uuid],
            )
            + f"?user={user}&role={role}",
            scopes=[JWT.Scopes.ARTIFACTS_WRITE],
        )

    def list_artifact_comments_path(
        self, artifact_uuid: str, is_admin: bool = False
    ) -> str:
        scopes = [JWT.Scopes.ARTIFACTS_READ]
        if is_admin:
            scopes.append(JWT.Scopes.TROVI_ADMIN)
        return self.authenticate_url(
            reverse(ListArtifactComment, args=[artifact_uuid]), scopes=scopes
        )

    def create_artifact_comment_path(self, artifact_uuid: str) -> str:
        return self.authenticate_url(
            reverse(CreateArtifactComment, args=[artifact_uuid]),
            scopes=[JWT.Scopes.ARTIFACTS_WRITE],
        )

    def update_artifact_comment_path(self, artifact_uuid: str, comment_id: int) -> str:
        return self.authenticate_url(
            reverse(UpdateArtifactComment, args=[artifact_uuid, comment_id]),
            scopes=[JWT.Scopes.ARTIFACTS_WRITE],
        )

    def delete_artifact_comment_path(self, artifact_uuid: str, comment_id: int) -> str:
        return self.authenticate_url(
            reverse(DeleteArtifactComment, args=[artifact_uuid, comment_id]),
            scopes=[JWT.Scopes.ARTIFACTS_WRITE],
        )

    def review_artifact_comment_path(self, artifact_uuid: str, comment_id: int) -> str:
        return self.authenticate_url(
            reverse(ReviewArtifactComment, args=[artifact_uuid, comment_id]),
            scopes=[JWT.Scopes.ARTIFACTS_WRITE],
        )

    def list_artifact_verifications_path(self, artifact_uuid: str) -> str:
        return self.authenticate_url(
            reverse(ListArtifactVerification, args=[artifact_uuid])
        )

    def create_artifact_verification_path(self, artifact_uuid: str) -> str:
        return self.authenticate_url(
            reverse(CreateArtifactVerification, args=[artifact_uuid]),
            scopes=[JWT.Scopes.ARTIFACTS_WRITE],
        )

    def assertAPIModelContentEqual(self, actual: models.Model, expected: models.Model):
        self.assertJSONEqual(
            json.dumps(serializers.ModelSerializer(actual).data),
            json.dumps(serializers.ModelSerializer(expected).data),
        )

    def assertAPIResponseEqual(self, response: dict, model: serializers.Serializer):
        rendered = self.renderer.render(JsonResponse(model.data).content)
        as_dict = json.loads(json.loads(rendered))
        self.assertDictContainsSubset(
            response, as_dict, f"{rendered}\n-----------\n{as_dict}"
        )

    def assertDictContainsSubset(self, d1: dict, d2: dict, msg: str = None):
        """
        Deeply asserts that one dictionary is a subset of the other.

        This function is definitely fallible, but the hope is that other schema tests
        can make up for it's potential points of failure.
        """
        smaller = min((d1, d2), key=len)
        larger = max((d1, d2), key=len)

        for key, small_value in smaller.items():
            self.assertIn(key, larger)
            large_value = larger[key]
            if isinstance(small_value, dict):
                self.assertDictContainsSubset(small_value, large_value, msg=msg)
            elif isinstance(small_value, list):
                small_dict = {i: o for i, o in enumerate(small_value)}
                large_dict = {i: o for i, o in enumerate(large_value)}
                self.assertDictContainsSubset(small_dict, large_dict, msg=msg)
            else:
                self.assertEqual(small_value, large_value, msg=msg)


class TestListArtifacts(TestCase, APITest):
    def test_endpoint_works(self):
        try:
            base_response = self.client.get(self.list_artifact_path())
            self.assertIsNotNone(base_response)
        except Exception as e:
            self.fail(str(e))

    def test_response_format(self):
        response = self.client.get(self.list_artifact_path())
        as_json = json.loads(response.content)

        self.assertIn("artifacts", as_json)
        self.assertIn("next", as_json)
        self.assertIn("after", as_json["next"])
        self.assertIn("limit", as_json["next"])

        self.assertIsInstance(as_json["artifacts"], list)
        for artifact in as_json["artifacts"]:
            self.assertIsInstance(artifact, dict)
        # After parameter should be null in un-paginated responses,
        # but limit is always equal to the amount of returned artifacts
        self.assertIsNone(as_json["next"]["after"])
        self.assertIsInstance(as_json["next"]["limit"], int)

    def test_list_length(self):
        response = self.client.get(self.list_artifact_path())
        as_json = json.loads(response.content)

        public = Artifact.objects.filter(visibility=Artifact.Visibility.PUBLIC)
        has_doi = Artifact.objects.filter(versions__contents_urn__contains="zenodo")
        visible_objects_count = public.union(has_doi).count()
        self.assertEqual(visible_objects_count, len(as_json["artifacts"]), as_json)
        self.assertEqual(visible_objects_count, as_json["next"]["limit"], as_json)

    def test_private_doi(self):
        # This test is skipped for the empty tests
        if Artifact.objects.count() == 0:
            return
        private_artifacts = {
            str(a.uuid)
            for a in Artifact.objects.filter(visibility=Artifact.Visibility.PRIVATE)
        }
        # Assure that there is at least one private artifact without a DOI
        Artifact.objects.get(uuid=next(iter(private_artifacts), None)).versions.filter(
            contents_urn__contains="zenodo"
        ).delete()
        response = self.client.get(self.list_artifact_path())
        as_json = json.loads(response.content)

        for artifact in as_json["artifacts"]:
            if not any("zenodo" in v["contents"]["urn"] for v in artifact["versions"]):
                self.assertNotIn(artifact["uuid"], private_artifacts)

    def test_url_parameters(self):
        def after(url: str) -> str:
            return f"{url}&after={artifact_don_quixote.uuid}"

        def sort(url: str, by: str) -> str:
            return f"{url}&sort_by={by}"

        def test_after(body: dict[str, list[dict]], artifact: Artifact):
            self.assertEqual(str(artifact.uuid), body["artifacts"][0]["uuid"])

        def test_sorted(body: dict[str, list[dict]], by: str):
            artifact_models = Artifact.objects.filter(
                uuid__in={a["uuid"] for a in body["artifacts"]}
            )
            if by == "date":
                # Our ground truth is a sorted list of all the IDs
                # for every artifact returned by the API call
                # String timestamps are not precise enough to test sorting, and have too
                # many duplicate values. The order of the IDs sorted by creation time
                # is a more accurate representation.
                base = [
                    str(a.uuid)
                    for a in sorted(
                        artifact_models.all(), reverse=True, key=lambda a: a.created_at
                    )
                ]
                test = [a["uuid"] for a in body["artifacts"]]
            elif by == "access_count":
                # Our ground truth is a sorted list of the sums of all the versions'
                # access_counts for each artifact returned by the API call
                # The access_counts have the potential for repeat values which do not
                # guarantee that the artifacts with the same value will be sorted in
                # the same order. As such, we check against the sorted access_counts
                # themselves
                base = list(
                    a.metrics.access_count
                    for a in artifact_models.order_by("-metrics__access_count")
                )
                test = [
                    Artifact.objects.get(uuid=a["uuid"]).metrics.access_count
                    for a in body["artifacts"]
                ]
            else:
                base = []
                test = [1]

            self.assertListEqual(base, test, f"Improperly sorted for key {by}")

        # Test paging
        response = self.client.get(after(self.list_artifact_path()))
        body = response.json()
        if Artifact.objects.count() > 0:
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            test_after(body, artifact_don_quixote)
        else:
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        # Test sorting
        for sort_param in ("date", "access_count"):
            response = self.client.get(sort(self.list_artifact_path(), sort_param))
            body = response.json()
            if Artifact.objects.count() > 0:
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                test_sorted(body, sort_param)
            else:
                # We don't use 'after' here so there should be no 404
                self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Test sharing key
        # This test is skipped for the empty list
        if Artifact.objects.count() == 0:
            return
        a_private_artifact = Artifact.objects.filter(
            visibility=Artifact.Visibility.PRIVATE
        ).first()
        a_private_artifact.versions.filter(contents_urn__contains="zenodo").delete()
        if not a_private_artifact:
            a_private_artifact = Artifact()
        for sort_param in ("date", "access_count"):
            response = self.client.get(
                f"{sort(self.list_artifact_path(), sort_param)}"
                f"&sharing_key={a_private_artifact.sharing_key}"
            )
            body = response.json()
            if len(body.get("artifacts", [])) > 0:
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                test_sorted(body, sort_param)
                privs = {
                    a["uuid"] for a in body["artifacts"] if a["visibility"] == "private"
                }
                self.assertIn(str(a_private_artifact.uuid), privs)
            else:
                # We don't use 'after' here so there should be no 404
                self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_private_artifacts_for_user(self):
        if not Artifact.objects.exists():
            return
        artifact_don_quixote.visibility = Artifact.Visibility.PRIVATE
        artifact_don_quixote.save()

        response = self.client.get(self.list_artifact_path())

        self.assertIn(
            str(artifact_don_quixote.uuid),
            str(response.content),
            msg="Private artifact not listed for user with permission",
        )

    def test_private_artifact(self):
        if not Artifact.objects.exists():
            return
        artifact_don_quixote.visibility = Artifact.Visibility.PRIVATE
        for role in artifact_don_quixote.roles.all():
            role.delete()
        artifact_don_quixote.save()

        response = self.client.get(self.list_artifact_path())

        self.assertNotIn(
            str(artifact_don_quixote.uuid),
            str(response.content),
            msg="Private artifact listed for user without permission",
        )

    def test_public_artifacts(self):
        response = self.client.get(reverse(ListArtifact))
        as_json = response.json()

        self.assertEqual(response.status_code, status.HTTP_200_OK, msg=as_json)
        artifacts = set(a["uuid"] for a in as_json["artifacts"])

        public = [
            str(artifact.uuid)
            for artifact in Artifact.objects.filter(
                visibility=Artifact.Visibility.PUBLIC
            )
        ]

        # Ensures all public artifacts are always listed
        # DOI artifacts and private artifacts are covered by test_list_length
        for artifact in public:
            self.assertIn(
                artifact,
                artifacts,
                msg=f"Public artifact {artifact} not included in response",
            )


class TestArtifactFiltering(TestCase, APITest):
    def setUp(self):
        super().setUp()
        self.owner_1_urn = "urn:trovi:user:chameleon:testuser1"

        self.artifact_1 = Artifact.objects.create(
            title="Python Notebook",
            short_description="An artifact for testing filters.",
            owner_urn=self.owner_1_urn,
            visibility=Artifact.Visibility.PUBLIC,
        )
        self.artifact_1.authors.create(full_name="Dr. Jane Doe")
        self.artifact_1.tags.create(tag="Python")
        self.artifact_1.tags.create(tag="Jupyter")

        self.owner_2_urn = "urn:trovi:user:chameleon:testuser2"
        self.artifact_2 = Artifact.objects.create(
            title="Jupyter Tutorial",
            short_description="A tutorial for testing filters.",
            owner_urn=self.owner_2_urn,
            visibility=Artifact.Visibility.PUBLIC,
        )
        self.artifact_2.authors.create(full_name="Dr. John Smith")
        self.artifact_2.tags.add(ArtifactTag.objects.get(tag="Jupyter"))

        self.artifact_3 = Artifact.objects.create(
            title="More Python",
            short_description="An artifact for testing boolean logic.",
            owner_urn=self.owner_1_urn,
            visibility=Artifact.Visibility.PUBLIC,
        )
        self.artifact_3.authors.create(full_name="Dr. Jane Doe")
        self.artifact_3.authors.create(full_name="Dr. John Smith")
        self.artifact_3.tags.add(ArtifactTag.objects.get(tag="Python"))

        for artifact, access_count in (
            (self.artifact_1, 10),
            (self.artifact_2, 100),
            (self.artifact_3, 50),
        ):
            ArtifactMetrics.objects.filter(pk=artifact.pk).update(
                access_count=access_count
            )

    def get_uuids_for_query(self, params: dict) -> set[str]:
        """Helper to fetch artifact UUIDs for a given query."""
        url = f"{self.list_artifact_path()}&{urlencode(params, doseq=True)}"
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        # Only return UUIDs created in this test's setup
        expected_uuids = {
            str(self.artifact_1.uuid),
            str(self.artifact_2.uuid),
            str(self.artifact_3.uuid),
        }
        return {a["uuid"] for a in response.json()["artifacts"]} & expected_uuids

    def test_owner_filter(self):
        self.assertEqual(
            self.get_uuids_for_query({"owner": self.owner_1_urn}),
            {str(self.artifact_1.uuid), str(self.artifact_3.uuid)},
        )
        self.assertEqual(
            self.get_uuids_for_query({"owner": self.owner_2_urn}),
            {str(self.artifact_2.uuid)},
        )

    def test_author_name_filter(self):
        self.assertEqual(
            self.get_uuids_for_query({"author_name": "Jane Doe"}),
            {str(self.artifact_1.uuid), str(self.artifact_3.uuid)},
        )
        self.assertEqual(
            self.get_uuids_for_query({"author_name": "Smith"}),
            {str(self.artifact_2.uuid), str(self.artifact_3.uuid)},
        )

    def test_tag_filter(self):
        self.assertEqual(
            self.get_uuids_for_query({"tag": "Python"}),
            {str(self.artifact_1.uuid), str(self.artifact_3.uuid)},
        )
        self.assertEqual(
            self.get_uuids_for_query({"tag": "Jupyter"}),
            {str(self.artifact_1.uuid), str(self.artifact_2.uuid)},
        )
        self.assertEqual(
            self.get_uuids_for_query({"tag": ["Python", "Jupyter"]}),
            {str(self.artifact_1.uuid)},
        )

    def test_access_count_filter(self):
        self.assertEqual(
            self.get_uuids_for_query({"min_access_count": 50}),
            {str(self.artifact_2.uuid), str(self.artifact_3.uuid)},
        )
        self.assertEqual(
            self.get_uuids_for_query({"max_access_count": 50}),
            {str(self.artifact_1.uuid), str(self.artifact_3.uuid)},
        )
        self.assertEqual(
            self.get_uuids_for_query({"min_access_count": 20, "max_access_count": 80}),
            {str(self.artifact_3.uuid)},
        )

        # Test invalid input
        url = f"{self.list_artifact_path()}&min_access_count=foo"
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Must be an integer", str(response.json()))

    def test_search_filter(self):
        self.assertEqual(
            self.get_uuids_for_query({"q": "Notebook"}), {str(self.artifact_1.uuid)}
        )
        self.assertEqual(
            self.get_uuids_for_query({"q": "More Python"}),
            {str(self.artifact_3.uuid)},
        )
        self.assertEqual(
            self.get_uuids_for_query({"q": "Notebook OR Tutorial"}),
            {str(self.artifact_1.uuid), str(self.artifact_2.uuid)},
        )
        self.assertEqual(
            self.get_uuids_for_query({"q": "Python -More"}),
            {str(self.artifact_1.uuid)},
        )
        self.assertEqual(
            self.get_uuids_for_query({"q": '"Python Notebook"'}),
            {str(self.artifact_1.uuid)},
        )


class TestListArtifactsEmpty(TestListArtifacts):
    @classmethod
    def setUpClass(cls):
        TestCase.setUpClass()
        Artifact.objects.all().delete()


class TestRecentArtifactMetrics(TestCase, APITest):
    expected_metrics = {
        "access_count": 4,
        "unique_access_count": 3,
        "unique_cell_execution_count": 1,
        "recent_access_count": 3,
        "recent_unique_access_count": 2,
        "recent_window_days": settings.ARTIFACT_RECENT_METRICS_DAYS,
        "verified_count": 0,
        "verify_failed_count": 0,
    }

    def setUp(self):
        super().setUp()
        launch = ArtifactEvent.EventType.LAUNCH
        days = settings.ARTIFACT_RECENT_METRICS_DAYS
        self.recent = self.create_artifact_with_events(
            [
                (launch, "a", 0),
                (launch, "a", 0),
                (launch, "b", days - 1),
                (launch, "c", days + 1),
                (ArtifactEvent.EventType.CELL_EXECUTION, "d", 0),
            ]
        )
        self.stale = self.create_artifact_with_events(
            [(launch, user, days + 1) for user in ("e", "f", "g", "h")]
        )
        refresh_metrics()

    def create_artifact_with_events(
        self, events: list[tuple[ArtifactEvent.EventType, str, int]]
    ) -> Artifact:
        """Creates a public artifact with (event type, user, days ago) events"""
        artifact = Artifact.objects.create(
            title="Recent Metrics",
            short_description="An artifact for testing recent metrics.",
            owner_urn="urn:trovi:user:chameleon:testuser1",
            visibility=Artifact.Visibility.PUBLIC,
        )
        version = artifact.versions.create(
            contents_urn=f"urn:trovi:contents:chameleon:{uuid.uuid4()}"
        )
        for event_type, user, days_ago in events:
            event = version.events.create(
                event_type=event_type,
                event_origin=f"urn:trovi:user:chameleon:{user}",
            )
            ArtifactEvent.objects.filter(pk=event.pk).update(
                timestamp=timezone.now() - timezone.timedelta(days=days_ago)
            )
        return artifact

    def get_sorted_uuids(self, sort_by: str) -> list[str]:
        """Lists artifacts by sort_by, asserting that its values are descending"""
        response = self.client.get(f"{self.list_artifact_path()}&sort_by={sort_by}")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        artifacts = response.json()["artifacts"]
        values = [a["metrics"][sort_by] for a in artifacts]
        self.assertListEqual(values, sorted(values, reverse=True), sort_by)
        return [a["uuid"] for a in artifacts]

    def test_recent_metrics(self):
        response = self.client.get(self.get_artifact_path(str(self.recent.uuid)))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertDictEqual(response.json()["metrics"], self.expected_metrics)

    def test_recent_metrics_unannotated(self):
        artifact = Artifact.objects.get(uuid=self.recent.uuid)
        self.assertDictEqual(
            ArtifactMetricsSerializer(artifact).data, self.expected_metrics
        )

    def test_recent_metrics_window(self):
        with self.settings(ARTIFACT_RECENT_METRICS_DAYS=30):
            refresh_metrics()
            response = self.client.get(self.get_artifact_path(str(self.recent.uuid)))
        metrics = response.json()["metrics"]
        self.assertEqual(metrics["recent_window_days"], 30)
        self.assertEqual(metrics["recent_access_count"], 2)
        self.assertEqual(metrics["recent_unique_access_count"], 1)

    def test_sort_by_recent(self):
        recent, stale = str(self.recent.uuid), str(self.stale.uuid)
        for sort_by in ("recent_access_count", "recent_unique_access_count"):
            uuids = self.get_sorted_uuids(sort_by)
            self.assertLess(uuids.index(recent), uuids.index(stale), sort_by)
        uuids = self.get_sorted_uuids("unique_access_count")
        self.assertLess(uuids.index(stale), uuids.index(recent))


class TestStoredArtifactMetrics(TestCase, APITest):
    def test_reads_skip_events(self):
        for path in (
            self.list_artifact_path(),
            self.get_artifact_path(str(artifact_don_quixote.uuid)),
        ):
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(path)
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertFalse(
                [q for q in queries if ArtifactEvent._meta.db_table in q["sql"]]
            )

    def test_multi_key_sort(self):
        response = self.client.get(
            f"{self.list_artifact_path()}&sort_by=unique_access_count,access_count"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        values = [
            (a["metrics"]["unique_access_count"], a["metrics"]["access_count"])
            for a in response.json()["artifacts"]
        ]
        self.assertListEqual(values, sorted(values, reverse=True))


class TestGetArtifact(TestCase, APITest):
    def test_get_artifact(self):
        artifact_don_quixote.refresh_from_db()
        response = self.client.get(self.get_artifact_path(artifact_don_quixote.uuid))
        as_json = json.loads(response.content)

        self.assertEqual(response.status_code, status.HTTP_200_OK, msg=as_json)

        self.assertAPIResponseEqual(
            as_json,
            ArtifactSerializer(artifact_don_quixote, context=self.get_test_context()),
        )

    def test_get_artifact_unauthenticated(self):
        artifact_don_quixote.refresh_from_db()
        artifact_don_quixote.visibility = Artifact.Visibility.PUBLIC
        artifact_don_quixote.save()
        response = self.client.get(
            reverse(GetArtifact, args=[artifact_don_quixote.uuid])
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, msg=response.json())

    def test_get_private_artifact(self):
        artifact_don_quixote.refresh_from_db()
        artifact_don_quixote.visibility = Artifact.Visibility.PRIVATE
        for role in artifact_don_quixote.roles.all():
            role.delete()
        artifact_don_quixote.save()

        response = self.client.get(self.get_artifact_path(artifact_don_quixote.uuid))
        as_json = response.json()

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND, msg=as_json)

    def test_get_private_artifact_for_user(self):
        artifact_don_quixote.refresh_from_db()
        artifact_don_quixote.visibility = Artifact.Visibility.PRIVATE
        artifact_don_quixote.save()

        response = self.client.get(self.get_artifact_path(artifact_don_quixote.uuid))
        as_json = response.json()

        self.assertEqual(response.status_code, status.HTTP_200_OK, msg=as_json)
        self.assertAPIResponseEqual(
            as_json,
            ArtifactSerializer(artifact_don_quixote, context=self.get_test_context()),
        )

    def test_get_missing_artifact(self):
        fake_uuid = uuid.uuid4()
        while True:
            try:
                Artifact.objects.get(uuid=fake_uuid)
                fake_uuid = uuid.uuid4()
            except Artifact.DoesNotExist:
                break
        response = self.client.get(self.get_artifact_path(str(fake_uuid)))
        self.assertEqual(
            response.status_code, status.HTTP_404_NOT_FOUND, msg=response.content
        )

    def test_get_private_artifact_with_sharing_key(self):
        artifact_don_quixote.refresh_from_db()
        artifact_don_quixote.visibility = Artifact.Visibility.PRIVATE
        for role in artifact_don_quixote.roles.all():
            role.delete()
        artifact_don_quixote.save()

        response = self.client.get(
            f"{self.get_artifact_path(artifact_don_quixote.uuid)}"
            f"&sharing_key={artifact_don_quixote.sharing_key}"
        )
        as_json = response.json()

        self.assertEqual(response.status_code, status.HTTP_200_OK, msg=as_json)
        self.assertAPIResponseEqual(
            as_json,
            ArtifactSerializer(artifact_don_quixote, context=self.get_test_context()),
        )

    def test_sharing_key_in_response(self):
        artifact_don_quixote.refresh_from_db()
        for role in artifact_don_quixote.roles.all():
            role.delete()
        response = self.client.get(self.get_artifact_path(artifact_don_quixote.uuid))
        as_json = response.json()
        self.assertEqual(response.status_code, status.HTTP_200_OK, msg=as_json)
        self.assertNotIn("sharing_key", as_json)

        test_token = JWT.from_jws(self.get_test_token())
        artifact_don_quixote.roles.create(
            user=test_token.to_urn(),
            assigned_by=test_token.to_urn(),
            role=ArtifactRole.RoleType.COLLABORATOR,
        )

        response = self.client.get(self.get_artifact_path(artifact_don_quixote.uuid))
        as_json = response.json()
        self.assertEqual(response.status_code, status.HTTP_200_OK, msg=as_json)
        self.assertIn("sharing_key", as_json)


class TestCreateArtifact(TestCase, APITest):
    allowed_tag1 = "!!CreateArtifactTag1!!"
    allowed_tag2 = "!!CreateArtifactTag2!!"

    @classmethod
    def setUpClass(cls):
        super(TestCreateArtifact, cls).setUpClass()
        ArtifactTag.objects.create(tag=cls.allowed_tag1)
        ArtifactTag.objects.create(tag=cls.allowed_tag2)

    def get_new_artifact(self):
        return {
            "title": "Testing CreateObject",
            "short_description": "Testing out the CreateArtifact API Endpoint.",
            "long_description": "Well, it sure is a fine day out here to create "
            "some unit tests for the Trovi CreateArtifact API endpoint. "
            "Yes siree, this sure is a mighty fine endpoint, "
            "if I do say so myself.",
            "tags": [ArtifactTag.objects.first().tag, ArtifactTag.objects.last().tag],
            "authors": [
                {
                    "full_name": "Dr. Leon Cloudly",
                    "affiliation": "Chameleon Cloud",
                    "email": "no-reply@chameleoncloud.org",
                },
                {
                    "full_name": "Dr. RIC FABulous",
                    "affiliation": "FABRIC Testbed",
                    "email": "no-reply@fabric-testbed.net",
                },
            ],
            "videos": [
                {"url": "https://www.youtube.com/watch?v=oHg5SJYRHA0"},
                {"url": "https://vimeo.com/123456789"},
            ],
            "publications": [
                {
                    "title": "A Study of Testing CreateObject",
                    "authors": "Cloudly, L.; FABulous, R.",
                    "venue": "SC'26",
                    "year": 2026,
                    "doi": "10.1145/1234567.8901234",
                    "url": "https://example.org/paper.pdf",
                },
            ],
            "visibility": "public",
            # "linked_projects": [  TODO eventually, users will be allowed to set this
            #     "urn:trovi:chameleon:CH-1111",
            #     "urn:trovi:chameleon:CH-2222",
            # ],
            "reproducibility": {"enable_requests": True, "access_hours": 3},
            "version": {
                "contents": {
                    "urn": "urn:trovi:contents:chameleon:"
                    "108beeac-564f-4030-b126-ec4d903e680e"
                },
                "links": [
                    {
                        "label": "Training data",
                        "urn": "urn:globus:dataset:"
                        "979a1221-8c42-41bf-bb08-4a16ed981447:"
                        "/training_set",
                    },
                    {
                        "label": "Our training image",
                        "urn": "urn:trovi:chameleon:disk-image:CHI@TACC:"
                        "fd13fbc0-2d53-4084-b348-3dbd60cdc5e1",
                    },
                ],
            },
        }

    def test_create_artifact_all_params(self):
        new_artifact = self.get_new_artifact()
        response = self.client.post(
            self.create_artifact_path(),
            content_type="application/json",
            data=json.dumps(new_artifact),
        )

        # If the request is bad, sometimes a tuple is returned
        self.assertIsInstance(response, Response)
        response_body = json.loads(response.content)
        self.assertEqual(
            response.status_code, status.HTTP_201_CREATED, msg=response_body
        )

        # TODO test that automatic fields are created properly
        model = Artifact.objects.get(uuid=response_body["uuid"])
        new_artifact["versions"] = [new_artifact.pop("version")]
        self.assertAPIResponseEqual(
            new_artifact, ArtifactSerializer(model, context=self.get_test_context())
        )

        # Create another artifact and link it to the newly created artifact
        linked = Artifact.objects.create(
            title="Linked artifact",
            short_description="linked",
            long_description=None,
            owner_urn=model.owner_urn,
            visibility=Artifact.Visibility.PUBLIC,
        )

        from types import SimpleNamespace

        view = SimpleNamespace(kwargs={"uuid": str(model.uuid)})
        link_data = {
            "relation": "collection",
            "linked_artifact": str(linked.uuid),
            "source_artifact": str(model.uuid),
        }
        link_serializer = ArtifactLinkToSerializer(
            data=link_data, context=self.get_test_context() | {"view": view}
        )
        link_serializer.is_valid(raise_exception=True)
        link_obj = link_serializer.save()

        # Verify link exists and is associated with the source artifact
        model.refresh_from_db()
        self.assertTrue(
            model.linked_artifacts.filter(pk=link_obj.pk).exists(),
            "Created ArtifactLink was not associated with the source artifact",
        )

    def test_create_artifact_owner_admin(self):
        new_artifact = self.get_new_artifact()
        response = self.client.post(
            self.create_artifact_path(),
            content_type="application/json",
            data=json.dumps(new_artifact),
        )

        # If the request is bad, sometimes a tuple is returned
        self.assertIsInstance(response, Response)
        response_body = json.loads(response.content)
        self.assertEqual(
            response.status_code, status.HTTP_201_CREATED, msg=response_body
        )

        model = Artifact.objects.get(uuid=response_body["uuid"])
        self.assertTrue(
            model.roles.filter(
                user=model.owner_urn, role=ArtifactRole.RoleType.ADMINISTRATOR
            ).exists(),
            "New artifact owner was not automatically set as admin!",
        )

    def test_request_schema(self):
        # TODO
        pass

    def test_cannot_create_tags(self):
        # TODO
        pass

    def test_create_no_write_scope(self):
        # TODO
        pass

    def test_get_or_create_project(self):
        # TODO
        pass

    def test_create_body_field_matrix(self):
        # TODO test object creation with all different combinations
        #  of present/missing fields
        pass

    @override_settings(ARTIFACT_ALLOW_ADMIN_FORCED_WRITES=True)
    def test_force(self):
        new_artifact = self.get_new_artifact()
        new_uuid = "dbc7b853-e7b9-4897-ad01-67606dd4c499"
        created_at = timezone.datetime(
            year=2049, month=7, day=6, tzinfo=timezone.get_current_timezone()
        ).strftime(settings.DATETIME_FORMAT)
        new_artifact["uuid"] = new_uuid
        new_artifact["created_at"] = created_at

        response = self.client.post(
            self.create_artifact_path(),
            content_type="application/json",
            data=new_artifact,
        )

        # Initially calling this without the force flag should fail
        self.assertIsNotNone(response)
        as_json = response.json()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, msg=as_json)

        # Add the force flag and it should succeed
        response = self.client.post(
            self.create_artifact_path(is_admin=True) + "&force",
            content_type="application/json",
            data=new_artifact,
        )

        self.assertIsNotNone(response)
        as_json = response.json()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, msg=as_json)

        qs = Artifact.objects.filter(uuid=new_uuid)
        self.assertTrue(qs.exists())
        self.assertEqual(qs.count(), 1)
        model = qs.first()
        new_artifact["versions"] = [new_artifact.pop("version")]
        self.assertAPIResponseEqual(
            new_artifact, ArtifactSerializer(model, context=self.get_test_context())
        )


class TestUpdateArtifact(TestCase, APITest):
    def get_patch(self) -> dict:
        return {
            "patch": [
                {
                    "op": "replace",
                    "path": "/short_description",
                    "value": "I've been patched!!!",
                },
                {
                    "op": "remove",
                    "path": "/reproducibility/enable_requests",
                },
                {
                    "op": "move",
                    "from": "/long_description",
                    "path": "/title",
                },
                {
                    "op": "add",
                    "path": "/authors/1",
                    "value": {
                        "full_name": "Petey Patch",
                        "email": "petey@patchme.io",
                        "affiliation": "The Patch People",
                    },
                },
                {
                    "op": "replace",
                    "path": "/tags",
                    "value": [
                        t.tag for t in random.choices(ArtifactTag.objects.all(), k=1)
                    ],
                },
                {
                    "op": "add",
                    "path": "/linked_projects/-",
                    "value": "urn:trovi:chameleon:CH-99999",
                },
                {
                    "op": "replace",
                    "path": "/videos",
                    "value": [{"url": "https://www.youtube.com/watch?v=patched"}],
                },
                {
                    "op": "add",
                    "path": "/publications/-",
                    "value": {
                        "title": "Patching Considered Harmful",
                        "authors": "Patch, P.",
                        "venue": "PatchConf",
                        "year": 2026,
                        "doi": "10.9999/patch.1",
                        "url": "https://example.org/patch.pdf",
                    },
                },
            ]
        }

    def test_update_artifact(self, forced: bool = False):
        # Ensures that the update endpoint is functioning
        # Extensive testing is not needed here, as most of the logic is
        # handled by json-patch
        artifact_don_quixote.refresh_from_db()
        old_donq_as_json = ArtifactSerializer(
            artifact_don_quixote, context=self.get_test_context()
        ).data

        patch = self.get_patch()

        # Add a new linked artifact via JSON Patch for this update test
        new_linked = Artifact.objects.create(
            title="Update linked",
            short_description="update-linked",
            long_description=None,
            owner_urn=artifact_don_quixote.owner_urn,
        )
        patch["patch"].append(
            {
                "op": "add",
                "path": "/linked_artifacts/-",
                "value": {
                    "relation": "collection",
                    "linked_artifact": str(new_linked.uuid),
                },
            }
        )

        if forced:
            new_timestamp = timezone.datetime(
                year=2049, month=7, day=6, tzinfo=timezone.get_current_timezone()
            ).strftime(settings.DATETIME_FORMAT)
            patch["patch"].append(
                {"op": "replace", "path": "/created_at", "value": new_timestamp}
            )
            # Assure write fails without ?force
            response = self.client.patch(
                self.update_artifact_path(artifact_don_quixote.uuid),
                content_type="application/json",
                data=patch,
            )
            self.assertEqual(
                response.status_code, status.HTTP_400_BAD_REQUEST, msg=response.json()
            )

        response = self.client.patch(
            self.update_artifact_path(artifact_don_quixote.uuid)
            + ("&force" if forced else ""),
            content_type="application/json",
            data=patch,
        )

        # If the request is bad, sometimes a tuple is returned
        self.assertIsInstance(response, Response)
        new_donq_as_json = json.loads(response.content)
        self.assertEqual(response.status_code, status.HTTP_200_OK, msg=new_donq_as_json)
        new_donq = new_donq_as_json

        # Test that the intended fields changed
        diff_msg = f"{old_donq_as_json=} {new_donq_as_json=}"
        new_description = new_donq["short_description"]
        self.assertEqual(new_description, patch["patch"][0]["value"], msg=diff_msg)
        self.assertNotEqual(
            new_description, artifact_don_quixote.short_description, msg=diff_msg
        )

        self.assertIsNone(new_donq["long_description"], msg=diff_msg)
        self.assertEqual(new_donq["title"], artifact_don_quixote.long_description)

        new_tags = patch["patch"][4]["value"]
        self.assertListEqual(
            list(sorted(new_donq_as_json["tags"])), list(sorted(new_tags)), msg=diff_msg
        )

        new_authors = new_donq["authors"]
        target_author = patch["patch"][3]["value"]
        self.assertIn(target_author, new_authors, msg=diff_msg)
        self.assertEqual(new_authors[1], target_author, msg=diff_msg)

        new_projects = new_donq["linked_projects"]
        target_project = patch["patch"][5]["value"]
        self.assertIn(target_project, new_projects, msg=diff_msg)

        # Ensure the new linked artifact is present in the response
        linked_uuids = {
            link["linked_artifact"] for link in new_donq.get("linked_artifacts", [])
        }
        self.assertIn(str(new_linked.uuid), linked_uuids)

        if forced:
            self.assertEqual(new_donq["created_at"], new_timestamp, msg=diff_msg)

        self.assertListEqual(
            new_donq["videos"], patch["patch"][6]["value"], msg=diff_msg
        )
        target_publication = patch["patch"][7]["value"]
        self.assertIn(target_publication, new_donq["publications"], msg=diff_msg)

        # Test that nothing unexpected changed
        new_donq_as_json.pop("videos")
        old_donq_as_json.pop("videos")
        old_donq_as_json["publications"] = [
            p for p in old_donq_as_json["publications"] if p != target_publication
        ]
        new_donq_as_json["publications"] = [
            p for p in new_donq_as_json["publications"] if p != target_publication
        ]
        new_donq_as_json.pop("updated_at")
        old_donq_as_json.pop("updated_at")
        new_donq_as_json.pop("short_description")
        old_donq_as_json.pop("short_description")
        new_donq_as_json.pop("long_description")
        old_donq_as_json.pop("long_description")
        new_donq_as_json.pop("reproducibility")
        old_donq_as_json.pop("reproducibility")
        new_donq_as_json.pop("title")
        old_donq_as_json.pop("title")
        old_donq_as_json.pop("tags")
        new_donq_as_json.pop("tags")
        new_donq_as_json.pop("sharing_key", None)
        old_donq_as_json.pop("sharing_key", None)
        old_donq_as_json["authors"] = [
            a for a in old_donq_as_json["authors"] if a != target_author
        ]
        new_donq_as_json["authors"] = [
            a for a in new_donq_as_json["authors"] if a != target_author
        ]
        old_donq_as_json["linked_projects"] = [
            p
            for p in sorted(old_donq_as_json["linked_projects"])
            if p != target_project
        ]
        new_donq_as_json["linked_projects"] = [
            p
            for p in sorted(new_donq_as_json["linked_projects"])
            if p != target_project
        ]
        # Remove the linked_artifact we added so the final equality check ignores it
        new_donq_as_json["linked_artifacts"] = [
            link
            for link in new_donq_as_json.get("linked_artifacts", [])
            if link.get("linked_artifact") != str(new_linked.uuid)
        ]
        if forced:
            old_donq_as_json.pop("created_at")
            new_donq_as_json.pop("created_at")
        self.assertDictEqual(new_donq_as_json, old_donq_as_json)

    def test_update_artifact_abilities(self):
        # TODO ensure that restrictions of certain operations on certain fields are met
        pass

    def test_update_artifact_updated_automatic_fields(self):
        # TODO test fields that should be updated automatically by a PATCH
        pass

    def test_update_sharing_key(self):
        # TODO ensure that a delete actually rotates the sharing key
        pass

    def test_update_artifact_no_write_scope(self):
        # TODO
        pass

    def test_update_artifact_no_permission(self):
        # TODO
        pass

    @override_settings(ARTIFACT_ALLOW_ADMIN_FORCED_WRITES=True)
    def test_update_artifact_force(self):
        self.test_update_artifact(forced=True)

    @override_settings(ARTIFACT_ALLOW_ADMIN_FORCED_WRITES=True)
    def test_update_artifact_force_metrics(self):
        response = self.client.patch(
            self.update_artifact_path(artifact_don_quixote.uuid) + "&force",
            content_type="application/json",
            data={
                "patch": [
                    {"op": "replace", "path": "/metrics/access_count", "value": 1605}
                ]
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertNotEqual(response.json()["metrics"]["access_count"], 1605)

    def disable_comments(self) -> Response:
        return self.client.put(
            self.authenticate_url(
                reverse(UpdateArtifact, args=[artifact_don_quixote.uuid]),
                scopes=[JWT.Scopes.ARTIFACTS_READ, JWT.Scopes.ARTIFACTS_WRITE],
            ),
            content_type="application/json",
            data={
                "patch": [
                    {"op": "replace", "path": "/comments_enabled", "value": False}
                ]
            },
        )

    def test_disable_comments(self):
        response = self.disable_comments()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertFalse(response.json()["comments_enabled"])
        self.assertFalse(
            Artifact.objects.get(uuid=artifact_don_quixote.uuid).comments_enabled
        )

    def test_disable_comments_collaborator(self):
        artifact_don_quixote.roles.filter(user=role_don_quixote_admin.user).update(
            role=ArtifactRole.RoleType.COLLABORATOR
        )
        response = self.disable_comments()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)


class TestArtifactVideosAndPublications(TestCase, APITest):
    """
    Covers the video and publication metadata collections, which are read via
    the artifact representation and written via JSON Patch on the artifact.
    """

    def patch_artifact(self, ops: list[dict]) -> Response:
        return self.client.put(
            self.update_artifact_path(artifact_don_quixote.uuid),
            content_type="application/json",
            data={"patch": ops},
        )

    def create_artifact(self, body: dict) -> Response:
        return self.client.post(
            self.create_artifact_path(),
            content_type="application/json",
            data=body,
        )

    def minimal_artifact(self) -> dict:
        return {
            "title": "Videos and publications",
            "short_description": "Testing new metadata collections.",
            "long_description": "Testing new metadata collections.",
            "authors": [
                {
                    "full_name": "Dr. Leon Cloudly",
                    "affiliation": "Chameleon Cloud",
                    "email": "no-reply@chameleoncloud.org",
                }
            ],
            "visibility": "public",
        }

    def test_representation_shape(self):
        # Both collections appear on reads, and expose exactly the writable
        # keys -- no id, artifact, or server-assigned order leakage
        artifact_don_quixote.refresh_from_db()
        response = self.client.get(self.get_artifact_path(artifact_don_quixote.uuid))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        body = response.json()

        self.assertIn("videos", body)
        self.assertIn("publications", body)
        self.assertIn(
            publication_don_quixote.title,
            [p["title"] for p in body["publications"]],
        )
        for video in body["videos"]:
            self.assertSetEqual(set(video), {"url"})
        for publication in body["publications"]:
            self.assertSetEqual(
                set(publication),
                {"title", "authors", "venue", "year", "doi", "url"},
            )

    def test_representation_respects_order(self):
        # Ordering comes from the explicit order column, not insertion luck
        artifact_don_quixote.refresh_from_db()
        response = self.client.get(self.get_artifact_path(artifact_don_quixote.uuid))
        self.assertEqual(
            [v["url"] for v in response.json()["videos"]],
            [
                video_don_quixote_1.url,
                video_don_quixote_2.url,
            ],
        )

    def test_create_without_videos_or_publications(self):
        # Both collections are optional, so existing clients and the RO-Crate
        # importer are unaffected
        response = self.create_artifact(self.minimal_artifact())
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        body = response.json()
        self.assertListEqual(body["videos"], [])
        self.assertListEqual(body["publications"], [])

    def test_create_persists_videos_and_publications(self):
        body = self.minimal_artifact()
        body["videos"] = [
            {"url": "https://youtu.be/aaaaaaaaaaa"},
            {"url": "https://youtu.be/bbbbbbbbbbb"},
        ]
        body["publications"] = [
            {
                "title": "A Paper",
                "authors": "Author, A.",
                "venue": "Venue",
                "year": 2024,
                "doi": "10.1145/1.2",
                "url": "https://example.org/a.pdf",
            }
        ]
        response = self.create_artifact(body)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())

        artifact = Artifact.objects.get(uuid=response.json()["uuid"])
        self.assertListEqual(
            [v.url for v in artifact.videos.all()],
            ["https://youtu.be/aaaaaaaaaaa", "https://youtu.be/bbbbbbbbbbb"],
        )
        self.assertListEqual([v.order for v in artifact.videos.all()], [0, 1])
        self.assertEqual(artifact.publications.count(), 1)

    def test_create_rejects_non_http_video_url(self):
        for url in (
            "javascript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "ftp://example.org/video.mp4",
        ):
            with self.subTest(url=url):
                body = self.minimal_artifact()
                body["videos"] = [{"url": url}]
                response = self.create_artifact(body)
                self.assertEqual(
                    response.status_code,
                    status.HTTP_400_BAD_REQUEST,
                    f"{url} should be rejected",
                )

    def test_create_rejects_unknown_video_field(self):
        # strict_schema rejects keys that are not writable, including the
        # server-assigned order
        for extra in (
            {"provider": "youtube"},
            {"order": 5},
            {"title": "no longer a field"},
            {"description": "no longer a field"},
        ):
            with self.subTest(extra=extra):
                body = self.minimal_artifact()
                body["videos"] = [{"url": "https://youtu.be/ccccccccccc", **extra}]
                response = self.create_artifact(body)
                self.assertEqual(
                    response.status_code, status.HTTP_400_BAD_REQUEST, response.json()
                )

    def test_create_normalizes_doi(self):
        for given in (
            "https://doi.org/10.1145/1.2",
            "http://dx.doi.org/10.1145/1.2",
            "doi:10.1145/1.2",
            "  10.1145/1.2  ",
        ):
            with self.subTest(doi=given):
                body = self.minimal_artifact()
                body["publications"] = [{"title": "P", "doi": given}]
                response = self.create_artifact(body)
                self.assertEqual(
                    response.status_code,
                    status.HTTP_201_CREATED,
                    response.json(),
                )
                self.assertEqual(
                    response.json()["publications"][0]["doi"], "10.1145/1.2"
                )

    def test_create_rejects_invalid_doi(self):
        for given in ("not-a-doi", "11.1145/x", "10.1/"):
            with self.subTest(doi=given):
                body = self.minimal_artifact()
                body["publications"] = [{"title": "P", "doi": given}]
                self.assertEqual(
                    self.create_artifact(body).status_code,
                    status.HTTP_400_BAD_REQUEST,
                )

    def test_patch_replaces_without_orphaning(self):
        # The regression guard for clear() vs delete(): a nullable FK would
        # leave the old rows behind with a NULL artifact_id
        artifact_don_quixote.refresh_from_db()
        before = ArtifactVideo.objects.count()
        existing = artifact_don_quixote.videos.count()

        for url in ("https://youtu.be/ddddddddddd", "https://youtu.be/eeeeeeeeeee"):
            response = self.patch_artifact(
                [{"op": "replace", "path": "/videos", "value": [{"url": url}]}]
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
            self.assertEqual([v["url"] for v in response.json()["videos"]], [url])

        self.assertEqual(ArtifactVideo.objects.count(), before - existing + 1)

    def test_patch_replaces_publications_without_orphaning(self):
        artifact_don_quixote.refresh_from_db()
        before = ArtifactPublication.objects.count()
        existing = artifact_don_quixote.publications.count()

        for title in ("first", "second"):
            response = self.patch_artifact(
                [
                    {
                        "op": "replace",
                        "path": "/publications",
                        "value": [{"title": title}],
                    }
                ]
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        self.assertEqual(ArtifactPublication.objects.count(), before - existing + 1)

    def test_patch_clears_collection(self):
        artifact_don_quixote.refresh_from_db()
        response = self.patch_artifact(
            [{"op": "replace", "path": "/videos", "value": []}]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertListEqual(response.json()["videos"], [])
        self.assertEqual(artifact_don_quixote.videos.count(), 0)

    def test_patch_reorders(self):
        artifact_don_quixote.refresh_from_db()
        urls = {
            "A": "https://youtu.be/fffffffffff",
            "B": "https://youtu.be/ggggggggggg",
            "C": "https://youtu.be/hhhhhhhhhhh",
        }
        for expected in (["A", "B", "C"], ["C", "A", "B"]):
            self.patch_artifact(
                [
                    {
                        "op": "replace",
                        "path": "/videos",
                        "value": [{"url": urls[k]} for k in expected],
                    }
                ]
            )
            # Re-fetch rather than trusting the write response, so this
            # exercises Meta.ordering rather than in-memory order
            response = self.client.get(
                self.get_artifact_path(artifact_don_quixote.uuid)
            )
            self.assertListEqual(
                [v["url"] for v in response.json()["videos"]],
                [urls[k] for k in expected],
            )

    def test_patch_indexed_subpath(self):
        artifact_don_quixote.refresh_from_db()
        new_url = "https://youtu.be/iiiiiiiiiii"
        response = self.patch_artifact(
            [{"op": "replace", "path": "/videos/0/url", "value": new_url}]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(response.json()["videos"][0]["url"], new_url)

    def test_patch_non_integer_index_is_rejected(self):
        artifact_don_quixote.refresh_from_db()
        for path in ("/videos/x", "/publications/x"):
            with self.subTest(path=path):
                response = self.patch_artifact(
                    [{"op": "replace", "path": path, "value": "x"}]
                )
                self.assertEqual(
                    response.status_code,
                    status.HTTP_400_BAD_REQUEST,
                    f"{path} returned {response.status_code}",
                )

    def test_patch_rejects_bad_url(self):
        # Validators still fire on the patch path, where strict_schema's
        # unknown-key check is relaxed
        artifact_don_quixote.refresh_from_db()
        response = self.patch_artifact(
            [
                {
                    "op": "replace",
                    "path": "/videos",
                    "value": [{"url": "javascript:alert(1)"}],
                }
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_patch_publications(self):
        artifact_don_quixote.refresh_from_db()
        value = [
            {
                "title": "Replaced",
                "authors": "A, B",
                "venue": "V",
                "year": 2020,
                "doi": "10.1145/9.9",
                "url": "https://example.org/r.pdf",
            }
        ]
        response = self.patch_artifact(
            [{"op": "replace", "path": "/publications", "value": value}]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertListEqual(response.json()["publications"], value)


class TestArtifactLinks(TestCase, APITest):
    """
    Covers links between artifacts, which only expose artifacts the requester
    can see
    """

    def setUp(self):
        artifact_don_quixote.refresh_from_db()
        self.hidden = self.private_artifact("Hidden")
        artifact_don_quixote.linked_artifacts.create(
            linked_artifact=self.hidden, relation="collection"
        )
        self.hidden.linked_artifacts.create(
            linked_artifact=artifact_don_quixote, relation="collection"
        )

    def private_artifact(self, title: str) -> Artifact:
        return Artifact.objects.create(
            title=title,
            short_description=title,
            owner_urn="urn:trovi:user:chameleon:sancho@rosinante.io",
        )

    def patch_artifact(self, ops: list[dict]) -> Response:
        # Not as an admin, who can see every artifact
        return self.client.put(
            self.authenticate_url(
                reverse(UpdateArtifact, args=[artifact_don_quixote.uuid]),
                scopes=[JWT.Scopes.ARTIFACTS_READ, JWT.Scopes.ARTIFACTS_WRITE],
            ),
            content_type="application/json",
            data={"patch": ops},
        )

    def get_links(self) -> tuple[list[str], list[str]]:
        body = self.client.get(self.get_artifact_path(artifact_don_quixote.uuid)).json()
        return (
            [link["linked_artifact"] for link in body["linked_artifacts"]],
            [link["source_artifact"] for link in body["linked_from"]],
        )

    def test_hides_links_to_private_artifacts(self):
        linked, linked_from = self.get_links()
        self.assertNotIn(str(self.hidden.uuid), linked)
        self.assertNotIn(str(self.hidden.uuid), linked_from)

    def test_shows_links_to_artifacts_with_role(self):
        self.hidden.roles.create(
            user=TEST_USER_URN,
            assigned_by=self.hidden.owner_urn,
            role=ArtifactRole.RoleType.COLLABORATOR,
        )
        linked, linked_from = self.get_links()
        self.assertIn(str(self.hidden.uuid), linked)
        self.assertIn(str(self.hidden.uuid), linked_from)

    def test_cannot_link_to_hidden_artifact(self):
        other = self.private_artifact("Other")
        response = self.patch_artifact(
            [
                {
                    "op": "add",
                    "path": "/linked_artifacts/-",
                    "value": {
                        "relation": "collection",
                        "linked_artifact": str(other.uuid),
                    },
                }
            ]
        )
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.json()
        )
        self.assertIn("does not exist", str(response.json()))
        self.assertFalse(other.linked_from.exists())

    def test_replace_keeps_hidden_links(self):
        visible = self.private_artifact("Visible")
        visible.visibility = Artifact.Visibility.PUBLIC
        visible.save()
        artifact_don_quixote.linked_artifacts.create(
            linked_artifact=visible, relation="collection"
        )
        response = self.patch_artifact(
            [{"op": "replace", "path": "/linked_artifacts", "value": []}]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertQuerySetEqual(
            artifact_don_quixote.linked_artifacts.values_list(
                "linked_artifact", flat=True
            ),
            [self.hidden.uuid],
        )

    def test_create_with_links(self):
        response = self.client.post(
            self.create_artifact_path(),
            content_type="application/json",
            data={
                "title": "Linked on creation",
                "short_description": "Linked on creation",
                "linked_artifacts": [
                    {
                        "relation": "collection",
                        "linked_artifact": str(artifact_don_quixote.uuid),
                    }
                ],
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        self.assertEqual(
            [link["linked_artifact"] for link in response.json()["linked_artifacts"]],
            [str(artifact_don_quixote.uuid)],
        )

    def test_based_on(self):
        # An artifact can credit several others it builds on
        sources = []
        for title in ("First", "Second"):
            source = self.private_artifact(title)
            source.visibility = Artifact.Visibility.PUBLIC
            source.save()
            sources.append(source)
        response = self.patch_artifact(
            [
                {
                    "op": "replace",
                    "path": "/linked_artifacts",
                    "value": [
                        {"relation": "based_on", "linked_artifact": str(s.uuid)}
                        for s in sources
                    ],
                }
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        for source in sources:
            body = self.client.get(self.get_artifact_path(source.uuid)).json()
            self.assertIn(
                (str(artifact_don_quixote.uuid), "based_on"),
                [
                    (link["source_artifact"], link["relation"])
                    for link in body["linked_from"]
                ],
            )

    def public_artifact(self, title: str) -> Artifact:
        artifact = self.private_artifact(title)
        artifact.visibility = Artifact.Visibility.PUBLIC
        artifact.save()
        return artifact

    def create_from_fork(self, **data) -> Response:
        remote = f"https://github.com/fork/{uuid.uuid4()}.git"
        return self.client.post(
            self.create_artifact_path(),
            content_type="application/json",
            data={
                "title": "Fork",
                "short_description": "Fork",
                "version": {
                    "contents": {"urn": f"urn:trovi:contents:git:{remote}@main"}
                },
                **data,
            },
        )

    def test_create_credits_fork_source(self):
        # The first one the user can see
        source = self.public_artifact("Source")
        with mock.patch(
            "trovi.api.serializers.fork_sources", return_value=[self.hidden, source]
        ):
            response = self.create_from_fork()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        self.assertEqual(
            [
                (link["linked_artifact"], link["relation"])
                for link in response.json()["linked_artifacts"]
            ],
            [(str(source.uuid), "based_on")],
        )

    def test_create_with_credits_skips_fork_sources(self):
        credit = {
            "relation": "based_on",
            "linked_artifact": str(artifact_don_quixote.uuid),
        }
        with mock.patch("trovi.api.serializers.fork_sources") as fork_sources:
            response = self.create_from_fork(linked_artifacts=[credit])
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        fork_sources.assert_not_called()

    def test_create_when_github_unreachable(self):
        with mock.patch(
            "trovi.api.serializers.fork_sources",
            side_effect=ContentsUnavailable("GitHub is down"),
        ):
            response = self.create_from_fork()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        self.assertListEqual(response.json()["linked_artifacts"], [])


class TestCreateArtifactVersion(TestCase, APITest):
    example_version = {
        "contents": {
            "urn": "urn:trovi:contents:chameleon:108beeac-564f-4030-b126-ec4d903e680e"
        },
        "links": [
            {
                "label": "Training data",
                "urn": "urn:globus:dataset:"
                "979a1221-8c42-41bf-bb08-4a16ed981447:"
                "/training_set",
            },
            {
                "label": "Our training image",
                "urn": "urn:trovi:chameleon:disk-image:CHI@TACC:"
                "fd13fbc0-2d53-4084-b348-3dbd60cdc5e1",
            },
        ],
    }

    def test_endpoint_works(self):
        try:
            base_response = self.client.post(
                self.create_artifact_version_path(artifact_don_quixote.uuid),
                content_type="application/json",
                data={},
            )
            self.assertIsNotNone(base_response)
        except Exception as e:
            self.fail(str(e))

    def test_create_artifact_version_insufficient_role(self):
        artifact_don_quixote.refresh_from_db()
        test_token = JWT.from_jws(self.get_test_token())
        artifact_don_quixote.roles.get(user=test_token.to_urn()).delete()
        response = self.client.post(
            self.create_artifact_version_path(artifact_don_quixote.uuid),
            content_type="application/json",
            data=self.example_version,
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_create_artifact_version(self):
        artifact_don_quixote.refresh_from_db()
        old_updated_at = artifact_don_quixote.updated_at

        response = self.client.post(
            self.create_artifact_version_path(artifact_don_quixote.uuid),
            content_type="application/json",
            data=self.example_version,
        )

        self.assertEqual(
            response.status_code, status.HTTP_201_CREATED, msg=response.content
        )
        response_body = response.json()
        artifact_don_quixote.refresh_from_db()
        new_updated_at = artifact_don_quixote.updated_at

        model = ArtifactVersion.objects.get(
            contents_urn=response_body["contents"]["urn"]
        )
        self.assertAPIResponseEqual(response_body, ArtifactVersionSerializer(model))
        self.assertEqual(artifact_don_quixote.uuid, model.artifact.uuid)
        self.assertIn(model, artifact_don_quixote.versions.all())
        self.assertGreater(
            new_updated_at,
            old_updated_at,
            msg="Creating new version did not mark parent artifact as updated.",
        )

    def test_link_to_non_existent_artifact(self):
        fake_uuid = uuid.uuid4()
        while True:
            try:
                Artifact.objects.get(uuid=fake_uuid)
                fake_uuid = uuid.uuid4()
            except Artifact.DoesNotExist:
                break
        response = self.client.post(
            self.create_artifact_version_path(str(fake_uuid)),
            content_type="application/json",
            data=self.example_version,
        )
        self.assertEqual(
            response.status_code, status.HTTP_404_NOT_FOUND, msg=response.content
        )

    @skipIf(
        "sqlite" in os.getenv("DB_ENGINE"),
        "This test fails locally due to a difference with the sqlite3 engine",
    )
    def test_non_unique_artifact_contents(self):
        example = self.example_version.copy()
        example["contents"]["urn"] = version_don_quixote_1.contents_urn

        # Test against same artifact
        response_1 = self.client.post(
            self.create_artifact_version_path(artifact_don_quixote.uuid),
            content_type="application/json",
            data=example,
        )

        self.assertEqual(
            response_1.status_code, status.HTTP_409_CONFLICT, msg=response_1.content
        )

        # Test against different artifact
        random_artifact = random.choice(Artifact.objects.all())
        make_admin(random_artifact)
        response_2 = self.client.post(
            self.create_artifact_version_path(random_artifact.uuid),
            content_type="application/json",
            data=example,
        )

        self.assertEqual(
            response_2.status_code, status.HTTP_409_CONFLICT, msg=response_2.content
        )

    def test_create_artifact_version_slug(self):
        example_1 = copy.deepcopy(self.example_version)
        example_1["contents"]["urn"] = f"urn:trovi:contents:chameleon:{uuid.uuid4()}"
        example_2 = copy.deepcopy(self.example_version)
        example_2["contents"]["urn"] = f"urn:trovi:contents:chameleon:{uuid.uuid4()}"

        response_1 = self.client.post(
            self.create_artifact_version_path(artifact_don_quixote.uuid),
            content_type="application/json",
            data=example_1,
        )

        self.assertEqual(
            response_1.status_code, status.HTTP_201_CREATED, msg=response_1.json()
        )

        response_2 = self.client.post(
            self.create_artifact_version_path(artifact_don_quixote.uuid),
            content_type="application/json",
            data=example_2,
        )

        self.assertEqual(
            response_2.status_code, status.HTTP_201_CREATED, msg=response_2.json()
        )

        version_1 = ArtifactVersion.objects.get(
            contents_urn=example_1["contents"]["urn"]
        )

        version_2 = ArtifactVersion.objects.get(
            contents_urn=example_2["contents"]["urn"]
        )

        # Assert that versions created on the same day have an incrementing '.n' suffix
        self.assertIn(".", version_1.slug)
        self.assertIn(".", version_2.slug)
        suffix_1 = version_1.slug.split(".")[-1]
        suffix_2 = version_2.slug.split(".")[-1]
        self.assertEqual(
            int(suffix_2),
            int(suffix_1) + 1,
            msg="Versions from the same day do not properly increment suffixes",
        )

    def post_version(self, environment_setup, urn=None):
        repo = f"https://github.com/org/{uuid.uuid4()}.git"
        return self.client.post(
            self.create_artifact_version_path(artifact_don_quixote.uuid),
            content_type="application/json",
            data={
                "contents": {"urn": urn or f"urn:trovi:contents:git:{repo}"},
                "environment_setup": environment_setup,
            },
        )

    def test_create_single_node_setups_in_order(self):
        gpu = {
            "type": "single_node",
            "label": "GPU node",
            "arguments": {"site": "CHI@TACC", "lease_duration_hours": 4, "gpu": True},
        }
        response = self.post_version([gpu, {"type": "single_node"}])

        self.assertEqual(
            response.status_code, status.HTTP_201_CREATED, msg=response.content
        )
        self.assertListEqual(
            response.json()["environment_setup"],
            [gpu, {"type": "single_node", "arguments": {}, "label": ""}],
        )

    def test_single_node_accepts_http_contents(self):
        response = self.post_version(
            [{"type": "single_node"}],
            urn=f"urn:trovi:contents:http:https://example.org/{uuid.uuid4()}.zip",
        )

        self.assertEqual(
            response.status_code, status.HTTP_201_CREATED, msg=response.content
        )

    def test_rejects_invalid_setups(self):
        for setup in [
            {"type": "unknown"},
            {"type": "single_node", "arguments": "node_type=compute_skylake"},
            {"type": "single_node", "arguments": {"Node Type": "compute_skylake"}},
            {"type": "single_node", "arguments": {"node_types": ["a", "b"]}},
            {"type": "single_node", "arguments": {"site": None}},
            {"type": "single_node", "artifact_version": 1},
        ]:
            with self.subTest(setup=setup):
                response = self.post_version([setup])
                self.assertEqual(
                    response.status_code,
                    status.HTTP_400_BAD_REQUEST,
                    msg=response.content,
                )

    def test_other_setup_types_accept_any_arguments(self):
        # The dashboard sends the template or image as a string
        response = self.post_version(
            [{"type": "heat_template", "arguments": "heat_template_version: 2018"}],
            urn=f"urn:trovi:contents:chameleon:{uuid.uuid4()}",
        )

        self.assertEqual(
            response.status_code, status.HTTP_201_CREATED, msg=response.content
        )

    def test_create_artifact_version_no_write_scope(self):
        # TODO
        pass


class TestDeleteArtifactVersion(TestCase, APITest):
    def test_endpoint_works(self):
        try:
            base_response = self.client.delete(
                self.delete_artifact_version_path(str(artifact_don_quixote.uuid), "foo")
            )
            self.assertIsNotNone(base_response)
        except Exception as e:
            self.fail(e)

    def test_delete_artifact_version(self):
        for version in (version_don_quixote_1, version_don_quixote_2):
            response = self.client.delete(
                self.delete_artifact_version_path(
                    str(artifact_don_quixote.uuid), version.slug
                )
            )
            self.assertIsNotNone(response)

            self.assertEqual(
                response.status_code, status.HTTP_204_NO_CONTENT, msg=response.content
            )

            # Ensure version has been deleted
            exists = True
            try:
                ArtifactVersion.objects.get(contents_urn=version.contents_urn)
            except ArtifactVersion.DoesNotExist:
                exists = False
            finally:
                self.assertFalse(exists)

            # Ensure version is no longer associated with artifact
            self.assertNotIn(version, version.artifact.versions.all())

        self.assertEqual(0, artifact_don_quixote.versions.count())

    def test_delete_version_no_artifact(self):
        fake_uuid = uuid.uuid4()
        while True:
            try:
                Artifact.objects.get(uuid=fake_uuid)
                fake_uuid = uuid.uuid4()
            except Artifact.DoesNotExist:
                break
        response = self.client.delete(
            self.delete_artifact_version_path(
                str(fake_uuid), version_don_quixote_1.slug
            )
        )
        self.assertEqual(
            response.status_code, status.HTTP_404_NOT_FOUND, msg=response.content
        )

    def test_delete_artifact_version_no_write_scope(self):
        request_url = self.authenticate_url(
            reverse(
                DeleteArtifactVersion,
                args=[
                    artifact_don_quixote.uuid,
                    version_don_quixote_1.slug,
                ],
            ),
            scopes=[JWT.Scopes.ARTIFACTS_READ],
        )
        response = self.client.delete(request_url)

        self.assertEqual(
            response.status_code,
            status.HTTP_403_FORBIDDEN,
            "Deleted artifact version with insufficient scope",
        )

    def test_delete_artifact_version_not_collaborator(self):
        for role in artifact_don_quixote.roles.all():
            role.delete()

        response = self.client.delete(
            self.delete_artifact_version_path(
                str(artifact_don_quixote.uuid), version_don_quixote_1.slug
            )
        )
        self.assertIsNotNone(response)

        self.assertEqual(
            response.status_code,
            status.HTTP_403_FORBIDDEN,
            msg="Deleted artifact version with insufficient role",
        )

    def test_delete_artifact_version_has_doi(self):
        version_don_quixote_1.contents_urn = "urn:trovi:contents:zenodo:foobar"
        version_don_quixote_1.save()
        response = self.client.delete(
            self.delete_artifact_version_path(
                str(artifact_don_quixote.uuid), version_don_quixote_1.slug
            )
        )
        self.assertIsNotNone(response)

        self.assertEqual(
            response.status_code,
            status.HTTP_403_FORBIDDEN,
            msg="Deleted artifact version with DOI",
        )

    def test_delete_version_events_survive(self):
        before = ArtifactEvent.objects.filter(artifact=artifact_don_quixote).count()

        response = self.client.delete(
            self.delete_artifact_version_path(
                str(artifact_don_quixote.uuid), version_don_quixote_1.slug
            )
        )
        self.assertEqual(
            response.status_code, status.HTTP_204_NO_CONTENT, msg=response.content
        )

        # Events must still be linked to the artifact after version deletion
        self.assertEqual(
            before,
            ArtifactEvent.objects.filter(artifact=artifact_don_quixote).count(),
        )
        # The deleted version's events are now orphaned (artifact_version=NULL)
        self.assertGreater(
            ArtifactEvent.objects.filter(
                artifact=artifact_don_quixote, artifact_version__isnull=True
            ).count(),
            0,
        )

    def test_delete_version_artifact_metrics_unchanged(self):
        before = self.client.get(
            self.get_artifact_path(str(artifact_don_quixote.uuid))
        ).json()["metrics"]

        response = self.client.delete(
            self.delete_artifact_version_path(
                str(artifact_don_quixote.uuid), version_don_quixote_1.slug
            )
        )
        self.assertEqual(
            response.status_code, status.HTTP_204_NO_CONTENT, msg=response.content
        )

        after = self.client.get(
            self.get_artifact_path(str(artifact_don_quixote.uuid))
        ).json()["metrics"]

        self.assertEqual(before["unique_access_count"], after["unique_access_count"])
        self.assertEqual(
            before["unique_cell_execution_count"],
            after["unique_cell_execution_count"],
        )

    def test_delete_version_retracts_verifications(self):
        version_don_quixote_1.events.create(
            event_type=ArtifactEvent.EventType.VERIFY,
            event_origin="urn:trovi:user:chameleon:sancho@rocinante.io",
        )
        refresh_metrics()
        metrics = ArtifactMetrics.objects.get(pk=artifact_don_quixote.pk)
        self.assertEqual(metrics.verified_count, 1)

        response = self.client.delete(
            self.delete_artifact_version_path(
                str(artifact_don_quixote.uuid), version_don_quixote_1.slug
            )
        )
        self.assertEqual(
            response.status_code, status.HTTP_204_NO_CONTENT, msg=response.content
        )

        metrics.refresh_from_db()
        self.assertEqual(metrics.verified_count, 0)
        self.assertEqual(refresh_metrics(), 0)


class TestDeleteArtifact(TestCase, APITest):
    def test_endpoint_works(self):
        try:
            base_response = self.client.delete(
                self.authenticate_url(
                    reverse(
                        DeleteArtifactVersion, args=[artifact_don_quixote.uuid, "foo"]
                    )
                )
            )
            self.assertIsNotNone(base_response)
        except Exception as e:
            self.fail(e)

    def test_delete_artifact(self):
        artifact = Artifact.objects.create(
            title="To Be Deleted",
            short_description="This artifact will be deleted",
            long_description="This artifact will be deleted",
            visibility=Artifact.Visibility.PUBLIC,
            owner_urn=artifact_don_quixote.owner_urn,
        )
        test_token = JWT.from_jws(
            self.get_test_token(
                scope=" ".join([JWT.Scopes.ARTIFACTS_WRITE, JWT.Scopes.ARTIFACTS_READ])
            )
        )
        artifact.roles.create(
            user=test_token.to_urn(),
            role=ArtifactRole.RoleType.ADMINISTRATOR,
            assigned_by=test_token.to_urn(),
        )
        url = self.authenticate_url(
            reverse(GetArtifact, args=[artifact.uuid]),
            scopes=[
                JWT.Scopes.ARTIFACTS_WRITE,
                JWT.Scopes.ARTIFACTS_READ,
            ],
        )
        response = self.client.delete(url)
        self.assertIsNotNone(response)
        self.assertEqual(
            response.status_code, status.HTTP_204_NO_CONTENT, msg=response.content
        )
        with self.assertRaises(Artifact.DoesNotExist):
            Artifact.objects.get(uuid=artifact.uuid)

    def test_delete_artifact_missing(self):
        fake_uuid = uuid.uuid4()
        while True:
            try:
                Artifact.objects.get(uuid=fake_uuid)
                fake_uuid = uuid.uuid4()
            except Artifact.DoesNotExist:
                break
        url = self.authenticate_url(
            reverse(GetArtifact, args=[str(fake_uuid)]),
            scopes=[
                JWT.Scopes.ARTIFACTS_WRITE,
                JWT.Scopes.ARTIFACTS_READ,
            ],
        )
        response = self.client.delete(url)
        self.assertIsNotNone(response)
        self.assertEqual(
            response.status_code, status.HTTP_404_NOT_FOUND, msg=response.content
        )

    def test_delete_artifact_no_write_scope(self):
        url = self.authenticate_url(
            reverse(GetArtifact, args=[artifact_don_quixote.uuid]),
            scopes=[JWT.Scopes.ARTIFACTS_READ],
        )
        response = self.client.delete(url)
        self.assertIsNotNone(response)
        self.assertEqual(
            response.status_code, status.HTTP_403_FORBIDDEN, msg=response.content
        )

    def test_delete_artfiact_no_permission(self):
        artifact_don_quixote.refresh_from_db()
        for role in artifact_don_quixote.roles.all():
            role.delete()
        url = self.authenticate_url(
            reverse(GetArtifact, args=[artifact_don_quixote.uuid]),
            scopes=[JWT.Scopes.ARTIFACTS_WRITE],
        )
        response = self.client.delete(url)
        self.assertIsNotNone(response)
        self.assertEqual(
            response.status_code, status.HTTP_403_FORBIDDEN, msg=response.content
        )

    def test_delete_artifact_removes_versions(self):
        artifact = Artifact.objects.create(
            title="To Be Deleted",
            short_description="This artifact will be deleted",
            long_description="This artifact will be deleted",
            visibility=Artifact.Visibility.PUBLIC,
            owner_urn=artifact_don_quixote.owner_urn,
        )
        test_token = JWT.from_jws(
            self.get_test_token(
                scope=" ".join([JWT.Scopes.ARTIFACTS_WRITE, JWT.Scopes.ARTIFACTS_READ])
            )
        )
        artifact.roles.create(
            user=test_token.to_urn(),
            role=ArtifactRole.RoleType.ADMINISTRATOR,
            assigned_by=test_token.to_urn(),
        )
        version = ArtifactVersion.objects.create(
            artifact=artifact,
            contents_urn="urn:trovi:contents:chameleon:delete-test-1",
        )
        version2 = ArtifactVersion.objects.create(
            artifact=artifact,
            contents_urn="urn:trovi:contents:chameleon:delete-test-2",
        )
        self.assertTrue(ArtifactVersion.objects.filter(artifact=artifact).count() == 2)
        url = self.authenticate_url(
            reverse(GetArtifact, args=[artifact.uuid]),
            scopes=[
                JWT.Scopes.ARTIFACTS_WRITE,
                JWT.Scopes.ARTIFACTS_READ,
            ],
        )
        response = self.client.delete(url)
        self.assertIsNotNone(response)
        self.assertEqual(
            response.status_code, status.HTTP_204_NO_CONTENT, msg=response.content
        )
        self.assertFalse(ArtifactVersion.objects.filter(pk=version.pk).exists())
        self.assertFalse(ArtifactVersion.objects.filter(pk=version2.pk).exists())
        with self.assertRaises(Artifact.DoesNotExist):
            Artifact.objects.get(uuid=artifact.uuid)


class TestIncrArtifactVersionMetrics(TestCase, APITest):
    def test_endpoint_works(self):
        try:
            base_response = self.client.put(
                self.incr_artifact_version_metrics_path(
                    str(artifact_don_quixote.uuid), "foo", "access_count"
                )
            )
            self.assertIsNotNone(base_response)
        except Exception as e:
            self.fail(e)

    def do_access_count_test(self, amount: int = None):
        version_don_quixote_1.refresh_from_db()
        artifact_don_quixote.refresh_from_db()
        target_version_access_count = version_don_quixote_1.metrics.access_count + (
            amount or 1
        )
        target_artifact_access_count = artifact_don_quixote.metrics.access_count + (
            amount or 1
        )
        base_response = self.client.put(
            self.incr_artifact_version_metrics_path(
                str(artifact_don_quixote.uuid),
                version_don_quixote_1.slug,
                "access_count",
                amount=amount,
            )
        )

        self.assertEqual(base_response.status_code, status.HTTP_204_NO_CONTENT)

        version_don_quixote_1.refresh_from_db()
        artifact_don_quixote.refresh_from_db()
        self.assertEqual(
            target_version_access_count,
            version_don_quixote_1.metrics.access_count,
            msg=f"{amount=}",
        )
        self.assertEqual(
            target_artifact_access_count,
            artifact_don_quixote.metrics.access_count,
            msg=f"{amount=}",
        )

    def do_unique_access_count_test(self, amount: int = None):
        version_don_quixote_1.refresh_from_db()
        artifact_don_quixote.refresh_from_db()
        target_version_unique_access_count = (
            version_don_quixote_1.metrics.unique_access_count
        )
        base_response = self.client.put(
            self.incr_artifact_version_metrics_path(
                str(artifact_don_quixote.uuid),
                version_don_quixote_1.slug,
                "access_count",
                amount=amount,
            )
        )

        self.assertEqual(base_response.status_code, status.HTTP_204_NO_CONTENT)

        version_don_quixote_1.refresh_from_db()
        self.assertEqual(
            target_version_unique_access_count,
            version_don_quixote_1.metrics.unique_access_count,
            msg=f"{amount=}",
        )

    def do_unique_cell_execution_count_test(self, amount: int = None):
        version_don_quixote_1.refresh_from_db()
        artifact_don_quixote.refresh_from_db()
        target_version_cell_execution_count = (
            version_don_quixote_1.metrics.unique_cell_execution_count + (amount or 1)
        )
        base_response = self.client.put(
            self.incr_artifact_version_metrics_path(
                str(artifact_don_quixote.uuid),
                version_don_quixote_1.slug,
                "cell_execution_count",
                amount=amount,
            )
        )

        self.assertEqual(base_response.status_code, status.HTTP_204_NO_CONTENT)

        version_don_quixote_1.refresh_from_db()
        self.assertEqual(
            target_version_cell_execution_count,
            version_don_quixote_1.metrics.unique_cell_execution_count,
            msg=f"{amount=}",
        )

    def test_increment_access_count(self):
        self.do_access_count_test()
        self.do_access_count_test(amount=5)
        self.do_unique_access_count_test()

    def test_increment_cell_execution_count(self):
        self.do_unique_cell_execution_count_test()
        self.do_access_count_test(amount=5)

    def test_increment_refreshes_metrics(self):
        for metric in ("access_count", "cell_execution_count"):
            response = self.client.put(
                self.incr_artifact_version_metrics_path(
                    str(artifact_don_quixote.uuid),
                    version_don_quixote_1.slug,
                    metric,
                    amount=2,
                )
            )
            self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
            self.assertEqual(refresh_metrics(), 0, metric)

    def test_increment_sets_artifact(self):
        response = self.client.put(
            self.incr_artifact_version_metrics_path(
                str(artifact_don_quixote.uuid),
                version_don_quixote_1.slug,
                "cell_execution_count",
                amount=1000,
            )
        )
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(
            version_don_quixote_1.events.filter(
                artifact=artifact_don_quixote,
                event_type=ArtifactEvent.EventType.CELL_EXECUTION,
            ).count(),
            1000,
        )

    def test_increment_metrics_no_scope(self):
        metrics_path_no_scope = self.authenticate_url(
            f"{reverse(IncrArtifactVersionMetrics, args=[artifact_don_quixote.uuid, version_don_quixote_1.slug])}"
            f"?metric=cell_execution_count&origin={self.get_test_token()}&amount=1",
            scopes=[JWT.Scopes.ARTIFACTS_WRITE],
        )
        base_response = self.client.put(metrics_path_no_scope)

        self.assertEqual(
            base_response.status_code,
            status.HTTP_403_FORBIDDEN,
            msg=base_response.content,
        )

    def test_increment_metrics_private(self):
        artifact_don_quixote.refresh_from_db()
        artifact_don_quixote.visibility = Artifact.Visibility.PRIVATE
        for role in artifact_don_quixote.roles.all():
            role.delete()
        artifact_don_quixote.save()

        response = self.client.put(
            self.incr_artifact_version_metrics_path(
                artifact_don_quixote.uuid,
                version_don_quixote_1.slug,
                "cell_execution_count",
                amount=1,
            )
        )

        self.assertEqual(
            response.status_code, status.HTTP_403_FORBIDDEN, msg=response.content
        )


class TestAssignArtifactRole(TestCase, APITest):
    test_user = "urn:trovi:user:chameleon:foobar@baz.biz"

    def test_endpoint_works(self):
        try:
            base_response = self.client.post(
                self.assign_artifact_role_path(artifact_don_quixote.uuid)
            )
            self.assertIsNotNone(base_response)
        except Exception as e:
            self.fail(e)

    def test_assign_role(self):
        artifact_don_quixote.refresh_from_db()
        response = self.client.post(
            self.assign_artifact_role_path(artifact_don_quixote.uuid),
            content_type="application/json",
            data={"user": self.test_user, "role": ArtifactRole.RoleType.COLLABORATOR},
        )

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

        new_role_query = artifact_don_quixote.roles.filter(
            user=self.test_user, role=ArtifactRole.RoleType.COLLABORATOR
        )

        self.assertEqual(new_role_query.count(), 1)

    def test_assign_role_non_admin(self):
        artifact_don_quixote.refresh_from_db()
        for role in artifact_don_quixote.roles.all():
            role.delete()
        response = self.client.post(
            self.assign_artifact_role_path(artifact_don_quixote.uuid),
            content_type="application/json",
            data={"user": self.test_user, "role": ArtifactRole.RoleType.COLLABORATOR},
        )
        self.assertEqual(
            response.status_code, status.HTTP_403_FORBIDDEN, response.content
        )

        test_token = JWT.from_jws(self.get_test_token())
        artifact_don_quixote.roles.create(
            user=test_token.to_urn(),
            role=ArtifactRole.RoleType.COLLABORATOR,
            assigned_by=artifact_don_quixote.owner_urn,
        )
        response = self.client.post(
            self.assign_artifact_role_path(artifact_don_quixote.uuid),
            content_type="application/json",
            data={"user": self.test_user, "role": ArtifactRole.RoleType.COLLABORATOR},
        )
        self.assertEqual(
            response.status_code, status.HTTP_403_FORBIDDEN, response.content
        )

    def assign_role_conflict(self):
        test_role = artifact_don_quixote.roles.first()
        response = self.client.post(
            self.assign_artifact_role_path(artifact_don_quixote.uuid),
            content_type="application/json",
            data={"user": test_role.user, "role": test_role.role},
        )

        self.assertEqual(
            response.status_code, status.HTTP_409_CONFLICT, "Created duplicate role"
        )


class TestUnassignArtifactRole(TestCase, APITest):
    def test_endpoint_works(self):
        try:
            base_response = self.client.delete(
                self.unassign_artifact_role_path(
                    artifact_don_quixote.uuid, "foo", ArtifactRole.RoleType.COLLABORATOR
                )
            )
            self.assertIsNotNone(base_response)
        except Exception as e:
            self.fail(e)

    def test_unassign_role(self):
        response = self.client.delete(
            self.unassign_artifact_role_path(
                artifact_don_quixote.uuid,
                role_don_quixote_admin.user,
                role_don_quixote_admin.role,
            )
        )

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

        self.assertFalse(
            artifact_don_quixote.roles.filter(
                user=role_don_quixote_admin.user, role=role_don_quixote_admin.role
            ).exists(),
            "UnassignRole did not delete target role",
        )

    def test_unassign_role_non_admin(self):
        artifact_don_quixote.refresh_from_db()
        for role in artifact_don_quixote.roles.all():
            role.delete()
        test_user = "urn:trovi:user:chameleon:foo@bar.baz"
        artifact_don_quixote.roles.create(
            user=test_user,
            role=ArtifactRole.RoleType.COLLABORATOR,
            assigned_by=test_user,
        )

        response = self.client.delete(
            self.unassign_artifact_role_path(
                artifact_don_quixote.uuid, test_user, ArtifactRole.RoleType.COLLABORATOR
            )
        )

        self.assertEqual(
            response.status_code,
            status.HTTP_403_FORBIDDEN,
            "Unassigned role without admin access",
        )

    def test_unassign_owner_as_admin(self):
        response = self.client.delete(
            self.unassign_artifact_role_path(
                artifact_don_quixote.uuid,
                role_don_quixote_don.user,
                role_don_quixote_don.role,
            )
        )

        self.assertEqual(
            response.status_code,
            status.HTTP_403_FORBIDDEN,
            "Unassigned admin role from owner",
        )


class TestCreateArtifactComment(TestCase, APITest):
    other_user = "urn:trovi:user:chameleon:sancho@rocinante.io"

    def test_create_comment(self):
        response = self.client.post(
            self.create_artifact_comment_path(artifact_don_quixote.uuid),
            content_type="application/json",
            data={"description": "Are they giants?"},
        )
        self.assertEqual(
            response.status_code, status.HTTP_201_CREATED, response.content
        )

        body = response.json()
        self.assertEqual(body["user"], role_don_quixote_admin.user)
        self.assertEqual(body["decision"], ArtifactComment.Decision.APPROVED)
        self.assertIsNone(body["parent"])
        self.assertIsNone(body["version"])
        self.assertTrue(artifact_don_quixote.comments.filter(pk=body["id"]).exists())

    def test_create_reply(self):
        parent = artifact_don_quixote.comments.create(
            user=self.other_user, description="Windmills, sir."
        )
        response = self.client.post(
            self.create_artifact_comment_path(artifact_don_quixote.uuid),
            content_type="application/json",
            data={"description": "Giants!", "parent": parent.pk},
        )
        self.assertEqual(
            response.status_code, status.HTTP_201_CREATED, response.content
        )
        self.assertEqual(response.json()["parent"], parent.pk)

    def test_create_comment_on_version(self):
        response = self.client.post(
            self.create_artifact_comment_path(artifact_don_quixote.uuid),
            content_type="application/json",
            data={"description": "Giants!", "version": version_don_quixote_1.slug},
        )
        self.assertEqual(
            response.status_code, status.HTTP_201_CREATED, response.content
        )
        self.assertEqual(response.json()["version"], version_don_quixote_1.slug)

    def test_create_comment_unknown_version(self):
        response = self.client.post(
            self.create_artifact_comment_path(artifact_don_quixote.uuid),
            content_type="application/json",
            data={"description": "Giants!", "version": "1605-01-16"},
        )
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.content
        )

    def test_create_reply_other_artifact(self):
        other_artifact = Artifact.objects.exclude(
            uuid=artifact_don_quixote.uuid
        ).first()
        parent = other_artifact.comments.create(
            user=self.other_user, description="Windmills, sir."
        )
        response = self.client.post(
            self.create_artifact_comment_path(artifact_don_quixote.uuid),
            content_type="application/json",
            data={"description": "Giants!", "parent": parent.pk},
        )
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.content
        )

    def test_create_reply_hidden_parent(self):
        artifact_don_quixote.roles.all().delete()
        parent = artifact_don_quixote.comments.create(
            user=self.other_user,
            description="Windmills, sir.",
            decision=ArtifactComment.Decision.REJECTED,
        )
        response = self.client.post(
            self.create_artifact_comment_path(artifact_don_quixote.uuid),
            content_type="application/json",
            data={"description": "Giants!", "parent": parent.pk},
        )
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.content
        )

    def test_create_comment_invalid_field(self):
        response = self.client.post(
            self.create_artifact_comment_path(artifact_don_quixote.uuid),
            content_type="application/json",
            data={"description": "Giants!", "decision": "approved"},
        )
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.content
        )

    def test_create_comment_no_write_scope(self):
        response = self.client.post(
            self.authenticate_url(
                reverse(CreateArtifactComment, args=[artifact_don_quixote.uuid])
            ),
            content_type="application/json",
            data={"description": "Giants!"},
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_create_comment_disabled(self):
        Artifact.objects.filter(uuid=artifact_don_quixote.uuid).update(
            comments_enabled=False
        )
        response = self.client.post(
            self.create_artifact_comment_path(artifact_don_quixote.uuid),
            content_type="application/json",
            data={"description": "Giants!"},
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class TestCommentNotifications(TestCase):
    owner = artifact_don_quixote.owner_urn
    other_user = "urn:trovi:user:chameleon:sancho@rocinante.io"
    third_user = "urn:trovi:user:chameleon:dulcinea@toboso.gov"

    def setUp(self):
        for urn in (self.owner, self.other_user, self.third_user):
            UserProfile.objects.create(urn=urn, email=urn.split(":")[-1])

    def comment(self, user: str, parent: ArtifactComment = None) -> ArtifactComment:
        return artifact_don_quixote.comments.create(
            user=user, description="Giants!", parent=parent
        )

    def recipients(self) -> list[str]:
        return sorted(r for message in mail.outbox for r in message.to)

    def test_comment_notifies_owner(self):
        send_comment_notification(self.comment(self.other_user).pk)
        self.assertEqual(self.recipients(), ["donquixote@rosinante.io"])
        self.assertIn("Giants!", mail.outbox[0].body)
        self.assertIn(str(artifact_don_quixote.uuid), mail.outbox[0].body)

    def test_reply_notifies_owner_and_parent_author(self):
        parent = self.comment(self.other_user)
        send_comment_notification(self.comment(self.third_user, parent).pk)
        self.assertEqual(
            self.recipients(), ["donquixote@rosinante.io", "sancho@rocinante.io"]
        )
        self.assertIn("New reply", mail.outbox[0].subject)

    def test_own_comment_not_notified(self):
        send_comment_notification(self.comment(self.owner).pk)
        self.assertEqual(mail.outbox, [])

    def test_opted_out_recipient(self):
        UserProfile.objects.filter(urn=self.owner).update(comment_notifications=False)
        send_comment_notification(self.comment(self.other_user).pk)
        self.assertEqual(mail.outbox, [])

    def test_recipient_without_profile(self):
        UserProfile.objects.filter(urn=self.owner).delete()
        send_comment_notification(self.comment(self.other_user).pk)
        self.assertEqual(mail.outbox, [])


class TestListArtifactComments(TestCase, APITest):
    other_user = "urn:trovi:user:chameleon:sancho@rocinante.io"

    def list_comments(self, url: str = None) -> dict[int, dict]:
        response = self.client.get(
            url or self.list_artifact_comments_path(artifact_don_quixote.uuid)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        return {c["id"]: c for c in response.json()}

    def list_comment_ids(self, url: str = None) -> set[int]:
        return set(self.list_comments(url))

    def assertStub(self, comment: dict):
        for field in ("user", "description", "decision_comment", "reviewer"):
            self.assertIsNone(comment[field], f"{field} leaked on a stub")

    def test_list_comments(self):
        top = artifact_don_quixote.comments.create(
            user=self.other_user, description="Windmills, sir."
        )
        reply = artifact_don_quixote.comments.create(
            user=role_don_quixote_admin.user, description="Giants!", parent=top
        )
        response = self.client.get(
            self.list_artifact_comments_path(artifact_don_quixote.uuid)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)

        comments = {c["id"]: c for c in response.json()}
        self.assertEqual(set(comments), {top.pk, reply.pk})
        self.assertIsNone(comments[top.pk]["parent"])
        self.assertEqual(comments[reply.pk]["parent"], top.pk)

    def test_rejected_redacted_for_others(self):
        artifact_don_quixote.roles.all().delete()
        rejected = artifact_don_quixote.comments.create(
            user=self.other_user,
            description="Windmills, sir.",
            decision=ArtifactComment.Decision.REJECTED,
            decision_comment="Heresy.",
        )
        comment = self.list_comments()[rejected.pk]
        self.assertStub(comment)
        self.assertEqual(comment["decision"], ArtifactComment.Decision.REJECTED)
        self.assertFalse(comment["deleted"])

    def test_rejected_readable_by_author(self):
        artifact_don_quixote.roles.all().delete()
        rejected = artifact_don_quixote.comments.create(
            user=role_don_quixote_admin.user,
            description="Giants!",
            decision=ArtifactComment.Decision.REJECTED,
            decision_comment="Heresy.",
        )
        comment = self.list_comments()[rejected.pk]
        self.assertEqual(comment["description"], "Giants!")
        self.assertEqual(comment["decision_comment"], "Heresy.")

    def test_rejected_readable_by_artifact_admin(self):
        rejected = artifact_don_quixote.comments.create(
            user=self.other_user,
            description="Windmills, sir.",
            decision=ArtifactComment.Decision.REJECTED,
        )
        self.assertEqual(
            self.list_comments()[rejected.pk]["description"], "Windmills, sir."
        )

    def test_rejected_readable_by_trovi_admin(self):
        artifact_don_quixote.roles.all().delete()
        rejected = artifact_don_quixote.comments.create(
            user=self.other_user,
            description="Windmills, sir.",
            decision=ArtifactComment.Decision.REJECTED,
        )
        comments = self.list_comments(
            self.list_artifact_comments_path(artifact_don_quixote.uuid, is_admin=True)
        )
        self.assertEqual(comments[rejected.pk]["description"], "Windmills, sir.")

    def test_rejected_redacted_for_unauthenticated(self):
        approved = artifact_don_quixote.comments.create(
            user=self.other_user, description="Windmills, sir."
        )
        rejected = artifact_don_quixote.comments.create(
            user=self.other_user,
            description="Giants!",
            decision=ArtifactComment.Decision.REJECTED,
            decision_comment="Heresy.",
        )
        comments = self.list_comments(
            reverse(ListArtifactComment, args=[artifact_don_quixote.uuid])
        )
        self.assertEqual(comments[approved.pk]["description"], "Windmills, sir.")
        self.assertStub(comments[rejected.pk])

    def test_reply_under_rejected_parent_stays_readable(self):
        artifact_don_quixote.roles.all().delete()
        parent = artifact_don_quixote.comments.create(
            user=self.other_user,
            description="Windmills, sir.",
            decision=ArtifactComment.Decision.REJECTED,
        )
        reply = artifact_don_quixote.comments.create(
            user=self.other_user, description="Giants!", parent=parent
        )
        comments = self.list_comments(
            reverse(ListArtifactComment, args=[artifact_don_quixote.uuid])
        )
        self.assertStub(comments[parent.pk])
        self.assertEqual(comments[reply.pk]["description"], "Giants!")
        self.assertEqual(comments[reply.pk]["parent"], parent.pk)

    def test_list_comments_private_artifact(self):
        artifact_don_quixote.refresh_from_db()
        artifact_don_quixote.visibility = Artifact.Visibility.PRIVATE
        artifact_don_quixote.roles.all().delete()
        artifact_don_quixote.save()

        response = self.client.get(
            self.list_artifact_comments_path(artifact_don_quixote.uuid)
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_list_comments_disabled(self):
        Artifact.objects.filter(uuid=artifact_don_quixote.uuid).update(
            comments_enabled=False
        )
        response = self.client.get(
            self.list_artifact_comments_path(artifact_don_quixote.uuid)
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class TestUpdateArtifactComment(TestCase, APITest):
    other_user = "urn:trovi:user:chameleon:sancho@rocinante.io"

    def test_edit_comment(self):
        comment = artifact_don_quixote.comments.create(
            user=role_don_quixote_admin.user, description="Giants!"
        )
        self.assertIsNone(comment.updated_at)
        response = self.client.patch(
            self.update_artifact_comment_path(artifact_don_quixote.uuid, comment.pk),
            content_type="application/json",
            data={"description": "Giants, surely."},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual(response.json()["description"], "Giants, surely.")

        comment.refresh_from_db()
        self.assertEqual(comment.description, "Giants, surely.")
        self.assertGreater(comment.updated_at, comment.created_at)

    def test_edit_other_users_comment(self):
        comment = artifact_don_quixote.comments.create(
            user=self.other_user, description="Windmills, sir."
        )
        response = self.client.patch(
            self.update_artifact_comment_path(artifact_don_quixote.uuid, comment.pk),
            content_type="application/json",
            data={"description": "Giants!"},
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_edit_immutable_fields(self):
        comment = artifact_don_quixote.comments.create(
            user=role_don_quixote_admin.user, description="Giants!"
        )
        for data in ({"parent": None}, {"decision": "approved"}):
            response = self.client.patch(
                self.update_artifact_comment_path(
                    artifact_don_quixote.uuid, comment.pk
                ),
                content_type="application/json",
                data=data,
            )
            self.assertEqual(
                response.status_code, status.HTTP_400_BAD_REQUEST, response.content
            )

    def test_edit_comment_disabled(self):
        comment = artifact_don_quixote.comments.create(
            user=role_don_quixote_admin.user, description="Giants!"
        )
        Artifact.objects.filter(uuid=artifact_don_quixote.uuid).update(
            comments_enabled=False
        )
        response = self.client.patch(
            self.update_artifact_comment_path(artifact_don_quixote.uuid, comment.pk),
            content_type="application/json",
            data={"description": "Giants, surely."},
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class TestDeleteArtifactComment(TestCase, APITest):
    other_user = "urn:trovi:user:chameleon:sancho@rocinante.io"

    def delete_comment(self, comment_id: int):
        response = self.client.delete(
            self.delete_artifact_comment_path(artifact_don_quixote.uuid, comment_id)
        )
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def list_comments(self) -> dict[int, dict]:
        response = self.client.get(
            reverse(ListArtifactComment, args=[artifact_don_quixote.uuid])
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        return {c["id"]: c for c in response.json()}

    def test_delete_comment_preserves_replies(self):
        comment = artifact_don_quixote.comments.create(
            user=role_don_quixote_admin.user, description="Giants!"
        )
        reply = artifact_don_quixote.comments.create(
            user=self.other_user, description="Windmills, sir.", parent=comment
        )
        self.delete_comment(comment.pk)

        self.assertEqual(
            ArtifactComment.objects.filter(pk__in=[comment.pk, reply.pk]).count(), 2
        )
        comment.refresh_from_db()
        self.assertIsNotNone(comment.deleted_at)

        comments = self.list_comments()
        self.assertTrue(comments[comment.pk]["deleted"])
        self.assertIsNone(comments[comment.pk]["description"])
        self.assertEqual(comments[reply.pk]["description"], "Windmills, sir.")
        self.assertEqual(comments[reply.pk]["parent"], comment.pk)

    def test_deleted_body_withheld_from_author(self):
        comment = artifact_don_quixote.comments.create(
            user=role_don_quixote_admin.user, description="Giants!"
        )
        self.delete_comment(comment.pk)
        response = self.client.get(
            self.list_artifact_comments_path(artifact_don_quixote.uuid)
        )
        body = {c["id"]: c for c in response.json()}[comment.pk]
        self.assertIsNone(body["description"])
        self.assertIsNone(body["user"])

    def test_delete_is_idempotent(self):
        comment = artifact_don_quixote.comments.create(
            user=role_don_quixote_admin.user, description="Giants!"
        )
        self.delete_comment(comment.pk)
        comment.refresh_from_db()
        first_deleted_at = comment.deleted_at

        self.delete_comment(comment.pk)
        comment.refresh_from_db()
        self.assertEqual(comment.deleted_at, first_deleted_at)

    def test_edit_deleted_comment(self):
        comment = artifact_don_quixote.comments.create(
            user=role_don_quixote_admin.user, description="Giants!"
        )
        self.delete_comment(comment.pk)
        response = self.client.patch(
            self.update_artifact_comment_path(artifact_don_quixote.uuid, comment.pk),
            content_type="application/json",
            data={"description": "Giants, surely."},
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_reply_to_deleted_comment(self):
        comment = artifact_don_quixote.comments.create(
            user=role_don_quixote_admin.user, description="Giants!"
        )
        self.delete_comment(comment.pk)
        response = self.client.post(
            self.create_artifact_comment_path(artifact_don_quixote.uuid),
            content_type="application/json",
            data={"description": "Windmills, sir.", "parent": comment.pk},
        )
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.content
        )

    def test_delete_as_artifact_admin(self):
        comment = artifact_don_quixote.comments.create(
            user=self.other_user, description="Windmills, sir."
        )
        self.delete_comment(comment.pk)
        comment.refresh_from_db()
        self.assertIsNotNone(comment.deleted_at)

    def test_delete_other_users_comment(self):
        artifact_don_quixote.roles.all().delete()
        comment = artifact_don_quixote.comments.create(
            user=self.other_user, description="Windmills, sir."
        )
        response = self.client.delete(
            self.delete_artifact_comment_path(artifact_don_quixote.uuid, comment.pk)
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(ArtifactComment.objects.filter(pk=comment.pk).exists())


class TestReviewArtifactComment(TestCase, APITest):
    other_user = "urn:trovi:user:chameleon:sancho@rocinante.io"

    def test_reject_comment(self):
        comment = artifact_don_quixote.comments.create(
            user=self.other_user, description="Windmills, sir."
        )
        response = self.client.post(
            self.review_artifact_comment_path(artifact_don_quixote.uuid, comment.pk),
            content_type="application/json",
            data={
                "decision": ArtifactComment.Decision.REJECTED,
                "decision_comment": "Heresy.",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)

        body = response.json()
        self.assertEqual(body["decision"], ArtifactComment.Decision.REJECTED)
        self.assertEqual(body["reviewer"], role_don_quixote_admin.user)
        self.assertIsNotNone(body["reviewed_at"])
        self.assertEqual(body["decision_comment"], "Heresy.")

        comment.refresh_from_db()
        self.assertEqual(comment.decision, ArtifactComment.Decision.REJECTED)

    def test_review_does_not_mark_edited(self):
        comment = artifact_don_quixote.comments.create(
            user=self.other_user, description="Windmills, sir."
        )
        response = self.client.post(
            self.review_artifact_comment_path(artifact_don_quixote.uuid, comment.pk),
            content_type="application/json",
            data={"decision": ArtifactComment.Decision.REJECTED},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertIsNone(response.json()["updated_at"])

        comment.refresh_from_db()
        self.assertIsNone(comment.updated_at)

    def test_approve_clears_rejection_reason(self):
        comment = artifact_don_quixote.comments.create(
            user=self.other_user, description="Windmills, sir."
        )
        for data in (
            {
                "decision": ArtifactComment.Decision.REJECTED,
                "decision_comment": "Heresy.",
            },
            {"decision": ArtifactComment.Decision.APPROVED},
        ):
            response = self.client.post(
                self.review_artifact_comment_path(
                    artifact_don_quixote.uuid, comment.pk
                ),
                content_type="application/json",
                data=data,
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)

        comment.refresh_from_db()
        self.assertIsNone(comment.decision_comment)

        # Once approved, the comment is readable by anyone, so a leftover
        # moderation reason would be public
        response = self.client.get(
            reverse(ListArtifactComment, args=[artifact_don_quixote.uuid])
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        public = {c["id"]: c for c in response.json()}
        self.assertIn(comment.pk, public)
        self.assertIsNone(public[comment.pk]["decision_comment"])

    def test_review_requires_decision(self):
        comment = artifact_don_quixote.comments.create(
            user=self.other_user, description="Windmills, sir."
        )
        response = self.client.post(
            self.review_artifact_comment_path(artifact_don_quixote.uuid, comment.pk),
            content_type="application/json",
            data={"decision_comment": "Heresy."},
        )
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.content
        )

    def test_review_non_admin(self):
        artifact_don_quixote.roles.all().delete()
        comment = artifact_don_quixote.comments.create(
            user=self.other_user, description="Windmills, sir."
        )
        response = self.client.post(
            self.review_artifact_comment_path(artifact_don_quixote.uuid, comment.pk),
            content_type="application/json",
            data={"decision": ArtifactComment.Decision.REJECTED},
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class TestCreateArtifactVerification(TestCase, APITest):
    def verify(self, data: dict) -> Response:
        return self.client.post(
            self.create_artifact_verification_path(artifact_don_quixote.uuid),
            content_type="application/json",
            data=data,
        )

    def test_create_verification(self):
        artifact_don_quixote.roles.all().delete()
        version_don_quixote_1.events.create(
            event_type=ArtifactEvent.EventType.LAUNCH,
            event_origin=role_don_quixote_admin.user,
        )
        for verified, event_type in (
            (True, ArtifactEvent.EventType.VERIFY),
            (False, ArtifactEvent.EventType.VERIFY_FAILED),
        ):
            response = self.verify(
                {"version": version_don_quixote_1.slug, "verified": verified}
            )
            self.assertEqual(
                response.status_code, status.HTTP_201_CREATED, response.content
            )
            body = response.json()
            self.assertEqual(body["user"], role_don_quixote_admin.user)
            self.assertEqual(body["version"], version_don_quixote_1.slug)
            self.assertEqual(body["verified"], verified)
            self.assertTrue(
                version_don_quixote_1.events.filter(
                    event_type=event_type, event_origin=role_don_quixote_admin.user
                ).exists()
            )

    @override_settings(ARTIFACT_VERIFICATION_REQUIRES_LAUNCH=False)
    def test_create_verification_updates_metrics(self):
        artifact_don_quixote.roles.all().delete()
        for verified, counts in ((True, (1, 0)), (False, (0, 1))):
            response = self.verify(
                {"version": version_don_quixote_1.slug, "verified": verified}
            )
            self.assertEqual(
                response.status_code, status.HTTP_201_CREATED, response.content
            )
            for metrics in (
                ArtifactMetrics.objects.get(pk=artifact_don_quixote.pk),
                ArtifactVersionMetrics.objects.get(pk=version_don_quixote_1.pk),
            ):
                self.assertEqual(
                    (metrics.verified_count, metrics.verify_failed_count), counts
                )
        self.assertEqual(refresh_metrics(), 0)

    def test_create_verification_by_author(self):
        response = self.verify(
            {"version": version_don_quixote_1.slug, "verified": True}
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_create_verification_unknown_version(self):
        artifact_don_quixote.roles.all().delete()
        for data in ({"version": "1605-01-16", "verified": True}, {"verified": True}):
            response = self.verify(data)
            self.assertEqual(
                response.status_code, status.HTTP_400_BAD_REQUEST, response.content
            )

    def test_create_verification_invalid_field(self):
        artifact_don_quixote.roles.all().delete()
        response = self.verify(
            {
                "version": version_don_quixote_1.slug,
                "verified": True,
                "event_type": ArtifactEvent.EventType.LAUNCH,
            }
        )
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.content
        )

    def test_create_verification_no_write_scope(self):
        artifact_don_quixote.roles.all().delete()
        response = self.client.post(
            self.authenticate_url(
                reverse(CreateArtifactVerification, args=[artifact_don_quixote.uuid])
            ),
            content_type="application/json",
            data={"version": version_don_quixote_1.slug, "verified": True},
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_create_verification_requires_launch(self):
        artifact_don_quixote.roles.all().delete()
        data = {"version": version_don_quixote_1.slug, "verified": True}
        with self.settings(ARTIFACT_VERIFICATION_REQUIRES_LAUNCH=True):
            self.assertEqual(self.verify(data).status_code, status.HTTP_403_FORBIDDEN)
            version_don_quixote_2.events.create(
                event_type=ArtifactEvent.EventType.LAUNCH,
                event_origin=role_don_quixote_admin.user,
            )
            self.assertEqual(self.verify(data).status_code, status.HTTP_201_CREATED)


class TestListArtifactVerifications(TestCase, APITest):
    other_user = "urn:trovi:user:chameleon:sancho@rocinante.io"

    def test_list_latest_verifications(self):
        verify = ArtifactEvent.EventType.VERIFY
        failed = ArtifactEvent.EventType.VERIFY_FAILED
        for version, user, event_type in (
            (version_don_quixote_1, self.other_user, verify),
            (version_don_quixote_1, self.other_user, failed),
            (version_don_quixote_2, self.other_user, verify),
            (version_don_quixote_1, role_don_quixote_don.user, failed),
            (version_don_quixote_1, role_don_quixote_don.user, verify),
        ):
            version.events.create(event_type=event_type, event_origin=user)

        response = self.client.get(
            self.list_artifact_verifications_path(artifact_don_quixote.uuid)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertCountEqual(
            [(v["version"], v["user"], v["verified"]) for v in response.json()],
            [
                (version_don_quixote_1.slug, self.other_user, False),
                (version_don_quixote_2.slug, self.other_user, True),
                (version_don_quixote_1.slug, role_don_quixote_don.user, True),
            ],
        )

    def test_list_verifications_private_artifact(self):
        artifact_don_quixote.refresh_from_db()
        artifact_don_quixote.visibility = Artifact.Visibility.PRIVATE
        artifact_don_quixote.roles.all().delete()
        artifact_don_quixote.save()

        response = self.client.get(
            self.list_artifact_verifications_path(artifact_don_quixote.uuid)
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class TestArtifactVerificationMetrics(TestCase, APITest):
    def setUp(self):
        super().setUp()
        self.artifact = Artifact.objects.create(
            title="Verification Metrics",
            short_description="An artifact for testing verification metrics.",
            owner_urn="urn:trovi:user:chameleon:testuser1",
            visibility=Artifact.Visibility.PUBLIC,
        )
        self.v1, self.v2 = (
            self.artifact.versions.create(
                contents_urn=f"urn:trovi:contents:chameleon:{uuid.uuid4()}"
            )
            for _ in range(2)
        )
        verify = ArtifactEvent.EventType.VERIFY
        failed = ArtifactEvent.EventType.VERIFY_FAILED
        for version, user, event_type in (
            (self.v1, "a", verify),
            (self.v1, "a", failed),
            (self.v1, "b", verify),
            (self.v1, "b", verify),
            (self.v2, "a", verify),
            (self.v2, "c", failed),
            (self.v2, "c", verify),
        ):
            version.events.create(
                event_type=event_type, event_origin=f"urn:trovi:user:chameleon:{user}"
            )
        refresh_metrics()
        self.expected_versions = {self.v1.slug: (1, 1), self.v2.slug: (2, 0)}

    def test_verification_metrics(self):
        response = self.client.get(self.get_artifact_path(str(self.artifact.uuid)))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        body = response.json()
        self.assertEqual(body["metrics"]["verified_count"], 3)
        self.assertEqual(body["metrics"]["verify_failed_count"], 1)
        self.assertDictEqual(
            {
                v["slug"]: (
                    v["metrics"]["verified_count"],
                    v["metrics"]["verify_failed_count"],
                )
                for v in body["versions"]
            },
            self.expected_versions,
        )

    def test_verification_metrics_unannotated(self):
        metrics = ArtifactMetricsSerializer(
            Artifact.objects.get(uuid=self.artifact.uuid)
        ).data
        self.assertEqual(metrics["verified_count"], 3)
        self.assertEqual(metrics["verify_failed_count"], 1)
        self.assertDictEqual(
            {
                v.slug: (v.metrics.verified_count, v.metrics.verify_failed_count)
                for v in ArtifactVersion.objects.filter(artifact=self.artifact)
            },
            self.expected_versions,
        )

    def test_sort_by_verified_count(self):
        response = self.client.get(
            f"{self.list_artifact_path()}&sort_by=verified_count"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        artifacts = response.json()["artifacts"]
        values = [a["metrics"]["verified_count"] for a in artifacts]
        self.assertListEqual(values, sorted(values, reverse=True))
        self.assertIn(
            (str(self.artifact.uuid), 3),
            [(a["uuid"], a["metrics"]["verified_count"]) for a in artifacts],
        )


class TestRefreshMetrics(TestCase):
    @staticmethod
    def count_in_python(events: list[ArtifactEvent], recent: bool) -> dict[str, int]:
        """Counts each metric from a list of events, without the database"""
        launch = ArtifactEvent.EventType.LAUNCH
        cell = ArtifactEvent.EventType.CELL_EXECUTION
        latest = {}
        for event in sorted(events, key=lambda e: e.pk):
            if event.event_type in VERIFICATIONS and event.artifact_version_id:
                latest[event.artifact_version_id, event.event_origin] = event.event_type

        def users(origins) -> int:
            return len(set(origins) - {None})

        counts = {
            "access_count": sum(e.event_type == launch for e in events),
            "unique_access_count": users(
                e.event_origin for e in events if e.event_type == launch
            ),
            "unique_cell_execution_count": users(
                e.event_origin for e in events if e.event_type == cell
            ),
            "verified_count": users(
                user
                for (_, user), event_type in latest.items()
                if event_type == ArtifactEvent.EventType.VERIFY
            ),
            "verify_failed_count": users(
                user
                for (_, user), event_type in latest.items()
                if event_type == ArtifactEvent.EventType.VERIFY_FAILED
            ),
        }
        if recent:
            since = timezone.now() - timezone.timedelta(
                days=settings.ARTIFACT_RECENT_METRICS_DAYS
            )
            launches = [
                e for e in events if e.event_type == launch and e.timestamp >= since
            ]
            counts["recent_access_count"] = len(launches)
            counts["recent_unique_access_count"] = users(
                e.event_origin for e in launches
            )
        return counts

    def test_refresh_matches_events(self):
        ArtifactMetrics.objects.update(**{m.name: 0 for m in ARTIFACT_METRICS})
        ArtifactVersionMetrics.objects.update(**{m.name: 0 for m in VERSION_METRICS})
        self.assertGreater(refresh_metrics(), 0)
        for artifact in Artifact.objects.prefetch_related(
            "events", "versions__events", "versions__metrics"
        ).select_related("metrics"):
            self.assertEqual(
                {m.name: getattr(artifact.metrics, m.name) for m in ARTIFACT_METRICS},
                self.count_in_python(list(artifact.events.all()), recent=True),
                artifact.uuid,
            )
            for version in artifact.versions.all():
                self.assertEqual(
                    {m.name: getattr(version.metrics, m.name) for m in VERSION_METRICS},
                    self.count_in_python(list(version.events.all()), recent=False),
                    version.slug,
                )
        self.assertEqual(refresh_metrics(), 0)

    def test_scoped_refresh(self):
        version = ArtifactVersion.objects.filter(
            events__event_type=ArtifactEvent.EventType.LAUNCH
        ).first()
        ArtifactMetrics.objects.filter(pk=version.artifact_id).update(
            access_count=99, verified_count=99
        )
        ArtifactVersionMetrics.objects.filter(pk=version.pk).update(access_count=99)
        launch = ArtifactEvent.EventType.LAUNCH
        self.assertEqual(refresh_metrics(version.artifact_id, version.pk, [launch]), 2)
        self.assertEqual(
            ArtifactMetrics.objects.get(pk=version.artifact_id).verified_count, 99
        )
        self.assertEqual(refresh_metrics(version.artifact_id), 1)
        self.assertEqual(refresh_metrics(), 0)

    def test_refresh_keeps_baseline(self):
        ArtifactMetrics.objects.filter(pk=artifact_don_quixote.pk).update(
            access_count_baseline=5
        )
        self.assertEqual(refresh_metrics(), 1)
        self.assertEqual(refresh_metrics(), 0)
        metrics = ArtifactMetrics.objects.get(pk=artifact_don_quixote.pk)
        self.assertEqual((metrics.access_count, metrics.access_count_baseline), (8, 5))

    def test_refresh_task(self):
        ArtifactMetrics.objects.filter(pk=artifact_don_quixote.pk).update(
            access_count=99
        )
        refresh_all_metrics()
        self.assertEqual(
            ArtifactMetrics.objects.get(pk=artifact_don_quixote.pk).access_count, 3
        )

    def test_refresh_command(self):
        out = StringIO()
        call_command("refresh_metrics", stdout=out)
        self.assertIn(" 0 row(s) changed", out.getvalue())

    def test_seed_migration(self):
        seed_metrics = import_module(
            "trovi.migrations.0029_artifact_metrics"
        ).seed_metrics
        ArtifactMetrics.objects.all().delete()
        ArtifactVersionMetrics.objects.all().delete()
        # Don Quixote has 3 launch events, so 7 were lost with deleted versions
        Artifact.objects.filter(pk=artifact_don_quixote.pk).update(access_count=10)
        undercounted = Artifact.objects.filter(
            events__event_type=ArtifactEvent.EventType.LAUNCH
        ).exclude(pk=artifact_don_quixote.pk)[0]
        Artifact.objects.filter(pk=undercounted.pk).update(access_count=0)

        seed_metrics(apps, None)

        metrics = ArtifactMetrics.objects.get(pk=artifact_don_quixote.pk)
        self.assertEqual((metrics.access_count, metrics.access_count_baseline), (10, 7))
        metrics = ArtifactMetrics.objects.get(pk=undercounted.pk)
        self.assertGreater(metrics.access_count, 0)
        self.assertEqual(metrics.access_count_baseline, 0)
        self.assertEqual(refresh_metrics(), 0)


class TestCrawledArtifacts(TestCase):
    commit = "0123456789abcdef0123456789abcdef01234567"

    def setUp(self):
        # Stand-ins for git repositories and Zenodo, so nothing reaches the network
        self.patch("util.urn.latest_commit", return_value=self.commit)
        self.patch("util.urn.requests.get", side_effect=self.zenodo)

    def patch(self, target, **kwargs):
        patcher = mock.patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def approve(self, source_url):
        crawled = AutoCrawledArtifact.objects.create(
            source_url=source_url, origin_type="test", title="Crawled"
        )
        AutoCrawledArtifactAdmin(AutoCrawledArtifact, site)._create_artifact(crawled)
        return ArtifactVersion.objects.get(artifact__auto_crawled_artifact=crawled)

    def external_artifact(self, repo_url):
        """An artifact as crawled artifacts were made before single node setups"""
        artifact = Artifact.objects.create(
            title="External",
            short_description="s",
            long_description="l",
            owner_urn="urn:trovi:user:admin",
        )
        version = ArtifactVersion.objects.create(
            artifact=artifact, contents_urn=f"urn:trovi:contents:http:{artifact.uuid}"
        )
        ArtifactVersionSetup.objects.create(
            artifact_version=version,
            type=ArtifactVersionSetup.ArtifactVersionSetupType.SOURCE_CODE,
            arguments={
                "url": settings.ARTIFACT_JUPYTERHUB_DEFAULT_URL,
                "repo_url": repo_url,
                "protocol": "git",
            },
        )
        return version

    def test_git_contents_urn(self):
        for url, urn in [
            ("https://github.com/org/repo", "https://github.com/org/repo.git"),
            (
                "https://www.github.com/org/repo/tree/main/docs",
                "https://github.com/org/repo.git",
            ),
            (
                "https://gitlab.com/group/sub/repo.git",
                "https://gitlab.com/group/sub/repo.git",
            ),
            ("https://zenodo.org/records/1", None),
            ("not a url", None),
        ]:
            with self.subTest(url=url):
                self.assertEqual(
                    git_contents_urn(url),
                    urn and f"urn:trovi:contents:git:{urn}@{self.commit}",
                )

    def test_approved_crawls_launch_on_a_node(self):
        repo = f"https://github.com/org/{uuid.uuid4()}"
        archive = (
            "urn:trovi:contents:http:"
            "https://zenodo.org/records/1/files/repo-v1.zip?download=1"
        )
        page = f"https://dl.acm.org/doi/10.1145/{uuid.uuid4()}"
        for source, urn, launchable in [
            (repo, git_contents_urn(repo), True),
            ("https://zenodo.org/records/1", archive, True),
            # Only listed, as there's nothing to launch
            (page, f"urn:trovi:contents:http:{page}", False),
        ]:
            with self.subTest(source=source):
                version = self.approve(source)

                self.assertEqual(version.contents_urn, urn)
                self.assertEqual(
                    [(s.type, s.arguments) for s in version.setupSteps.all()],
                    (
                        [
                            (
                                ArtifactVersionSetup.ArtifactVersionSetupType.SINGLE_NODE,
                                {},
                            )
                        ]
                        if launchable
                        else []
                    ),
                )
                # Approving the same source again updates that artifact, even
                # once its contents have been changed
                ArtifactVersion.objects.filter(pk=version.pk).update(
                    contents_urn=f"urn:trovi:contents:http:{uuid.uuid4()}"
                )
                crawled = AutoCrawledArtifact.objects.create(
                    source_url=source, origin_type="test", title="Recrawled"
                )
                admin = AutoCrawledArtifactAdmin(AutoCrawledArtifact, site)
                admin._create_artifact(crawled)
                version.artifact.refresh_from_db()
                self.assertEqual(version.artifact.title, "Recrawled")
                self.assertEqual(version.artifact.versions.count(), 1)

    def test_approval_waits_for_contents(self):
        crawled = AutoCrawledArtifact.objects.create(
            source_url="https://zenodo.org/records/3", origin_type="test", title="Down"
        )
        admin = AutoCrawledArtifactAdmin(AutoCrawledArtifact, site)

        with mock.patch.object(admin, "message_user") as message_user:
            admin.approve_artifacts(
                None, AutoCrawledArtifact.objects.filter(pk=crawled.pk)
            )

        crawled.refresh_from_db()
        self.assertFalse(crawled.approved)
        self.assertFalse(
            Artifact.objects.filter(auto_crawled_artifact=crawled).exists()
        )
        self.assertIn("records/3 failed", message_user.call_args.args[1])

    @staticmethod
    def zenodo(url, timeout):
        files = {
            "https://zenodo.org/api/records/1": ["repo-v1.zip", "README.md"],
            "https://zenodo.org/api/records/2": ["a.tar.gz", "b.zip"],
        }
        if url not in files:
            raise requests.ConnectionError("unreachable")
        return mock.Mock(
            **{"json.return_value": {"files": [{"key": key} for key in files[url]]}}
        )

    def test_convert_external_artifacts(self):
        repo = f"https://github.com/org/{uuid.uuid4()}"
        convertible = self.external_artifact(repo)
        # The second artifact for a repository can't have it as contents too
        same_repo = self.external_artifact(repo)
        zenodo = self.external_artifact("https://zenodo.org/records/1")
        archive = (
            "urn:trovi:contents:http:"
            "https://zenodo.org/records/1/files/repo-v1.zip?download=1"
        )
        archives = self.external_artifact("https://zenodo.org/records/2")
        unreachable = self.external_artifact("https://zenodo.org/records/3")
        paper = f"https://dl.acm.org/doi/10.1145/{uuid.uuid4()}"
        not_downloadable = self.external_artifact(paper)
        taken_repo = f"https://github.com/org/{uuid.uuid4()}"
        taken = self.external_artifact(taken_repo)
        ArtifactVersion.objects.create(
            artifact=artifact_don_quixote, contents_urn=git_contents_urn(taken_repo)
        )
        updated_at = Artifact.objects.get(pk=convertible.artifact.pk).updated_at

        out = StringIO()
        call_command("convert_external_artifacts", "--dry-run", stdout=out)
        convertible.refresh_from_db()
        self.assertTrue(convertible.contents_urn.startswith("urn:trovi:contents:http:"))
        call_command("convert_external_artifacts", stdout=StringIO())

        self.assertIn(f"-> {git_contents_urn(repo)}", out.getvalue())
        self.assertIn(f"-> {archive}", out.getvalue())
        self.assertIn(
            f"Skip {same_repo.artifact_id}: {git_contents_urn(repo)} is taken",
            out.getvalue(),
        )
        self.assertIn(
            "-> urn:trovi:contents:http:https://zenodo.org/records/2, with no setup",
            out.getvalue(),
        )
        self.assertIn("looking up https://zenodo.org/records/3 failed", out.getvalue())
        self.assertIn(
            "Would convert 1 to git and 1 to HTTP contents, and 2 to listings with "
            "no setup; skipped 3.",
            out.getvalue(),
        )
        skipped = (same_repo, unreachable, taken)
        for version in (convertible, zenodo, archives, not_downloadable, *skipped):
            version.refresh_from_db()
        for version, urn in [(convertible, git_contents_urn(repo)), (zenodo, archive)]:
            self.assertEqual(version.contents_urn, urn)
            self.assertEqual(
                version.setupSteps.get().type,
                ArtifactVersionSetup.ArtifactVersionSetupType.SINGLE_NODE,
            )
        self.assertEqual(
            Artifact.objects.get(pk=convertible.artifact.pk).updated_at, updated_at
        )
        for version, source in [
            (archives, "https://zenodo.org/records/2"),
            (not_downloadable, paper),
        ]:
            self.assertEqual(version.contents_urn, f"urn:trovi:contents:http:{source}")
            self.assertFalse(version.setupSteps.exists())
        for version in skipped:
            self.assertTrue(version.contents_urn.startswith("urn:trovi:contents:http:"))
            self.assertEqual(
                version.setupSteps.get().type,
                ArtifactVersionSetup.ArtifactVersionSetupType.SOURCE_CODE,
            )
