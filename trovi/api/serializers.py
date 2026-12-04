import logging
import re
from typing import Optional, Any, Union
from urllib.parse import urlparse

import cmarkgfm as commonmark
from django.conf import settings
from django.db import transaction, IntegrityError
from django.utils import timezone
from drf_spectacular.utils import extend_schema_serializer
from rest_framework import serializers
from rest_framework.exceptions import (
    ValidationError,
    PermissionDenied,
    NotFound,
)

from trovi.api.patches import ArtifactPatch
from trovi.api.tasks import (
    migrate_artifact_version,
    artifact_version_migration_executor,
)
from trovi.common.exceptions import ConflictError, InvalidToken
from trovi.common.serializers import (
    JsonPatchOperationSerializer,
    URNSerializerField,
    allow_force,
    strict_schema,
    _is_valid_force_request,
    get_requesting_user_urn,
)
from trovi.common.tokens import JWT
from trovi.fields import URNField
from trovi.importing.forks import fork_sources
from trovi.metrics import (
    ARTIFACT_METRICS,
    VERSION_METRICS,
    VERIFICATIONS,
    Metric,
    refresh_metrics,
)
from trovi.models import (
    Artifact,
    ArtifactLink,
    ArtifactTag,
    ArtifactAuthor,
    ArtifactVideo,
    ArtifactPublication,
    ArtifactProject,
    ArtifactVersion,
    ArtifactVersionLink,
    ArtifactEvent,
    ArtifactVersionMigration,
    ArtifactRole,
    ArtifactComment,
    ArtifactVersionSetup,
)
from util.types import JSON
from util.urn import ContentsUnavailable

LOG = logging.getLogger(__name__)

serializers.ModelSerializer.serializer_field_mapping.update(
    {URNField: URNSerializerField}
)


class ArtifactTagSerializer(serializers.ModelSerializer):
    """
    A tag which categorizes an artifact
    """

    class Meta:
        model = ArtifactTag
        fields = ["tag"]

    def create(self, validated_data: dict[str, str]) -> ArtifactTag:
        tag = validated_data["tag"]
        try:
            return ArtifactTag.objects.get(tag__iexact=tag)
        except ArtifactTag.DoesNotExist:
            raise NotFound(f"Unknown tag {tag}")

    def to_representation(self, instance: ArtifactTag) -> str:
        return instance.tag

    def to_internal_value(self, data: str) -> dict:
        # We skip the super call here to avoid running into the uniqueness validator
        return {"tag": data}


class ArtifactTagSerializerWritable(serializers.ModelSerializer):
    class Meta:
        model = ArtifactTag
        fields = ["tag"]


@extend_schema_serializer(exclude_fields=["id", "artifact"])
@allow_force
@strict_schema
class ArtifactAuthorSerializer(serializers.ModelSerializer):
    """
    Description of a single artifact author
    """

    class Meta:
        model = ArtifactAuthor
        exclude = ["id"]

    def to_representation(self, instance: ArtifactAuthor) -> dict:
        return {
            "full_name": instance.full_name,
            "affiliation": instance.affiliation,
            "email": instance.email,
        }


DOI_PATTERN = re.compile(r"^10\.\d{4,9}/\S+$")
DOI_URL_PREFIXES = (
    "https://doi.org/",
    "http://doi.org/",
    "https://dx.doi.org/",
    "http://dx.doi.org/",
    "doi:",
)


def validate_http_url(url: Optional[str]) -> Optional[str]:
    """
    Restricts a URL to http(s).

    The models declare a URLValidator with the same restriction, but DRF strips
    a model's URLValidator from a URLField and substitutes its own, whose
    default schemes also include ftp and ftps. These URLs are rendered as
    anchor hrefs and iframe sources, so the scheme has to be re-checked here.
    """
    if not url:
        return url
    if urlparse(url).scheme.lower() not in ("http", "https"):
        raise ValidationError(f"{url} must be an http(s) URL.")
    return url


class OrderedChildListSerializer(serializers.ListSerializer):
    """
    Assigns each child a stable display order based on its position in the
    request body. Artifact sub-collections are replaced wholesale on every
    write, so without this their display order is whatever the database
    happens to return.
    """

    def create(self, validated_data: list) -> list:
        for index, attrs in enumerate(validated_data):
            attrs["order"] = index
        return super(OrderedChildListSerializer, self).create(validated_data)


@allow_force
@strict_schema
class ArtifactVideoSerializer(serializers.ModelSerializer):
    """
    Description of a single video associated with an artifact
    """

    class Meta:
        model = ArtifactVideo
        exclude = ["id", "artifact", "order"]
        list_serializer_class = OrderedChildListSerializer

    def validate_url(self, url: Optional[str]) -> Optional[str]:
        return validate_http_url(url)

    def to_representation(self, instance: ArtifactVideo) -> dict:
        return {"url": instance.url}


@allow_force
@strict_schema
class ArtifactPublicationSerializer(serializers.ModelSerializer):
    """
    Description of a single publication associated with an artifact
    """

    class Meta:
        model = ArtifactPublication
        exclude = ["id", "artifact", "order"]
        list_serializer_class = OrderedChildListSerializer

    def validate_url(self, url: Optional[str]) -> Optional[str]:
        return validate_http_url(url)

    def validate_doi(self, doi: Optional[str]) -> Optional[str]:
        """
        Accepts a bare DOI or a resolver-prefixed one, and stores the bare DOI.
        Normalization has to stay idempotent, as already-normalized values are
        re-validated on update.
        """
        if not doi:
            return doi
        normalized = doi.strip()
        for prefix in DOI_URL_PREFIXES:
            if normalized.lower().startswith(prefix):
                normalized = normalized[len(prefix) :]
                break
        if not DOI_PATTERN.match(normalized):
            raise ValidationError(f"{doi} is not a valid DOI.")
        return normalized

    def to_representation(self, instance: ArtifactPublication) -> dict:
        return {
            "title": instance.title,
            "authors": instance.authors,
            "venue": instance.venue,
            "year": instance.year,
            "doi": instance.doi,
            "url": instance.url,
        }


class ArtifactProjectSerializer(serializers.ModelSerializer):
    """
    Describes a project linked to an artifact
    """

    class Meta:
        model = ArtifactProject
        fields = []

    def to_representation(self, instance: ArtifactProject) -> str:
        return instance.urn

    def to_internal_value(self, data: str) -> dict:
        return {"urn": data}

    def create(self, validated_data: dict) -> ArtifactProject:
        """
        Since all projects are unique, and can be applied to multiple ``Artifact``s,
        this class overrides the ``create`` method to return an existing project that
        matches the unique provided URN, or create one if it doesn't exist.
        """
        with transaction.atomic():
            project, _ = self.Meta.model.objects.get_or_create(
                urn__iexact=validated_data["urn"],
                defaults={"urn": validated_data["urn"]},
            )
        return project

    def validate_urn(self, urn: str) -> str:
        # TODO check if valid project
        return urn


def can_view_linked(artifact: Artifact, token: Optional[JWT]) -> bool:
    """
    Reports whether a user can see an artifact at the other end of a link
    """
    return (token and token.is_admin()) or artifact.can_be_viewed_by(token)


class ArtifactLinkToSerializer(serializers.ModelSerializer):
    linked_title = serializers.SerializerMethodField()
    linked_artifact = serializers.PrimaryKeyRelatedField(
        queryset=Artifact.objects.all(),
    )

    class Meta:
        model = ArtifactLink
        exclude = ["id", "source_artifact"]

    def get_linked_title(self, obj):
        return obj.linked_artifact.title if obj.linked_artifact else None

    def create(self, validated_data):
        view = self.context["view"]
        source_uuid = view.kwargs.get("uuid")
        linked_uuid = validated_data["linked_artifact"]

        return ArtifactLink.objects.create(
            source_artifact_id=source_uuid,
            linked_artifact_id=linked_uuid,
            relation=validated_data["relation"],
        )

    def validate_linked_artifact(self, value):
        view = self.context["view"]
        source_uuid = view.kwargs.get("uuid")
        if str(value.uuid) == source_uuid:
            raise ValidationError("Cannot link an artifact to itself.")
        if not can_view_linked(value, JWT.from_request(self.context["request"])):
            self.fields["linked_artifact"].fail("does_not_exist", pk_value=value.pk)
        return value.uuid


class ArtifactLinkFromSerializer(serializers.ModelSerializer):
    linked_from_title = serializers.SerializerMethodField()
    linked_from_owner = serializers.SerializerMethodField()

    class Meta:
        model = ArtifactLink
        exclude = ["id", "linked_artifact"]

    def get_linked_from_title(self, obj):
        return obj.source_artifact.title if obj.source_artifact else None

    def get_linked_from_owner(self, obj):
        return obj.source_artifact.owner_urn if obj.source_artifact else None


@extend_schema_serializer(exclude_fields=["artifact_version"])
@allow_force
@strict_schema
class ArtifactVersionLinkSerializer(serializers.ModelSerializer):
    """
    Describes an external link relevant to an artifact version
    """

    class Meta:
        model = ArtifactVersionLink
        exclude = ["id", "verified_at"]
        read_only_fields = ["verified"]

    def to_representation(self, instance: ArtifactVersionLink) -> dict:
        return {
            "label": instance.label,
            "verified": instance.verified,
            # TODO check if this is a valid resource
            "urn": instance.urn,
        }


SETUP_ARGUMENT_NAME = re.compile(r"^[a-z][a-z0-9_]*$")


@allow_force
@strict_schema
class ArtifactVersionSetupSerializer(serializers.ModelSerializer):
    """
    Describes a way to launch an artifact version on an integrated platform
    """

    class Meta:
        model = ArtifactVersionSetup
        fields = ["type", "arguments", "label"]

    arguments = serializers.JSONField(default=dict)

    def to_representation(self, instance: ArtifactVersionSetup) -> dict[str, JSON]:
        return {
            "type": instance.type,
            "arguments": instance.arguments,
            "label": instance.label,
        }

    def validate(self, data: dict[str, JSON]) -> dict[str, JSON]:
        """
        Single node arguments become fields the user can edit before launching,
        so they must be named like fields and hold plain values.
        """
        if data["type"] != ArtifactVersionSetup.ArtifactVersionSetupType.SINGLE_NODE:
            return data
        arguments = data["arguments"]
        if not isinstance(arguments, dict):
            raise ValidationError({"arguments": "Must be an object."})
        for name, value in arguments.items():
            if not SETUP_ARGUMENT_NAME.match(name):
                raise ValidationError(
                    {"arguments": f"Argument names must be snake_case, not {name!r}."}
                )
            if not isinstance(value, (str, int, float, bool)):
                raise ValidationError(
                    {"arguments": f"Argument {name} must be a string, number or bool."}
                )
        return data


@allow_force
@strict_schema
class ArtifactVersionContentsSerializer(serializers.Serializer):
    """
    Represents metadata regarding an artifact version's contents
    """

    urn = URNSerializerField(required=True)

    def create(self, validated_data: dict[str, JSON]) -> ArtifactVersion:
        self.instance.contents_urn = validated_data["urn"]
        with transaction.atomic():
            self.instance.save()
        return self.instance

    def update(self, _, validated_data: dict[str, JSON]) -> ArtifactVersion:
        return self.create(validated_data)

    def validate_urn(self, urn: str) -> str:
        # Since versions cannot be patched, we can skip uniqueness validation
        if self.instance:
            return urn
        if ArtifactVersion.objects.filter(contents_urn__iexact=urn).exists():
            raise ConflictError(f"Version with contents {urn} already exists.")
        # TODO check if this is a valid resource
        return urn

    def to_representation(self, instance: ArtifactVersion) -> dict[str, JSON]:
        return {"urn": instance.contents_urn}


def metric_fields(metrics: tuple[Metric, ...]) -> dict[str, serializers.Field]:
    return {m.name: serializers.IntegerField(read_only=True) for m in metrics}


def stored_metrics(
    instance: Union[Artifact, ArtifactVersion], metrics: tuple[Metric, ...]
) -> dict[str, int]:
    return {m.name: getattr(instance.metrics, m.name) for m in metrics}


@extend_schema_serializer(exclude_fields=["origin"])
@allow_force
@strict_schema
class ArtifactVersionMetricsSerializer(serializers.Serializer):
    """
    Describes an artifact version's metrics, which are related to events
    """

    # Translates to a launch event
    access_count = serializers.IntegerField(
        min_value=1, max_value=1000, allow_null=False, required=False
    )
    # Translates to a cell execution event
    cell_execution_count = serializers.IntegerField(
        min_value=1, max_value=50000, allow_null=False, required=False, write_only=True
    )
    # The Trovi token of the user who initiated the event(s)
    origin = URNSerializerField(write_only=True, required=True)

    def get_fields(self) -> dict[str, serializers.Field]:
        return {**metric_fields(VERSION_METRICS), **super().get_fields()}

    def update(
        self, instance: ArtifactVersion, validated_data: dict[str, Any]
    ) -> ArtifactVersion:
        """
        This serializer's update method is a touch different from other serializers.
        Rather than receive all the updated info, it will receive the amount by which
        to increment the metrics. The reason for this is because of how the metrics
        endpoint is designed, and that ArtifactEvents need to be created in bulk.
        If we were to use this in the way update methods are typically used, we would
        need to add the metric from the version to the amount in the request,
        and then subtract them here to determine how many events need to be created.
        This is not a huge deal, but it's unnecessary work that is confusing.
        """
        access_count = validated_data.pop("access_count", 0)
        cell_execution_count = validated_data.pop("cell_execution_count", 0)
        origin = validated_data["origin"]

        if access_count:
            event_type = ArtifactEvent.EventType.LAUNCH
            count = access_count
        elif cell_execution_count:
            event_type = ArtifactEvent.EventType.CELL_EXECUTION
            count = cell_execution_count
        else:
            # Because of strict_schema validation, this should be unreachable
            raise ValueError("Unknown event type")

        LOG.info(f"Recording {count} {event_type} event(s) from {origin}")

        ArtifactEvent.objects.bulk_create(
            (
                ArtifactEvent(
                    event_type=event_type,
                    event_origin=origin,
                    # bulk_create skips ArtifactEvent.set_artifact, which sets this
                    artifact_id=instance.artifact_id,
                    artifact_version=instance,
                )
                for _ in range(count)
            ),
            batch_size=1000,
        )
        refresh_metrics(instance.artifact_id, instance.pk, [event_type])

        return instance

    def create(self, validated_data):
        raise NotImplementedError("Initial metrics are set automatically")

    def to_representation(self, instance: ArtifactVersion) -> dict[str, JSON]:
        return stored_metrics(instance, VERSION_METRICS)

    def to_internal_value(self, data: dict[str, JSON]) -> dict[str, JSON]:
        """
        Performs JWT validation of the origin user and returns that user's URN
        This is done in here because DRF calls its own validators before ours :(
        """
        # We have to do a tiny bit of validation of the origin token here because
        # DRF calls its own validators before ours. So, we have to decode and turn it
        # into a URN before the serializer's validation step is run.
        # The token's signature is validated by the endpoint permissions, so
        # it does not need to repeat that step here.
        origin = data.get("origin")
        if not origin or type(origin) is not str:
            raise ValidationError({"origin": "Must be a valid JWT string"})

        try:
            origin_token = JWT.from_jws(origin, validate=False)
        except InvalidToken as e:
            exc_type = type(e)
            raise exc_type(detail={"origin": e.detail}, code=e.status_code) from e

        data["origin"] = origin_token.to_urn()
        return super(ArtifactVersionMetricsSerializer, self).to_internal_value(data)


class ArtifactMetricsSerializer(serializers.Serializer):
    """
    Describes an artifact level metrics, which are related to events
    """

    recent_window_days = serializers.IntegerField(read_only=True)

    def get_fields(self) -> dict[str, serializers.Field]:
        return {**metric_fields(ARTIFACT_METRICS), **super().get_fields()}

    def to_representation(self, instance: Artifact) -> dict[str, JSON]:
        return {
            **stored_metrics(instance, ARTIFACT_METRICS),
            "recent_window_days": settings.ARTIFACT_RECENT_METRICS_DAYS,
        }

    def create(self, validated_data):
        raise NotImplementedError(f"Incorrect use of {self.__class__.__name__}")

    def update(self, validated_data):
        raise NotImplementedError(f"Incorrect use of {self.__class__.__name__}")


class ArtifactChildSerializer(serializers.ModelSerializer):
    def to_internal_value(self, data: dict[str, JSON]) -> dict[str, JSON]:
        # On requests for child endpoints to /artifacts, the Artifact UUID is attached
        # to the view by the router, so we need to extract it from there.
        # It is safe to retrieve the artifact from the view's kwargs,
        # as it will be overwritten by the router if the user tries
        # to pass their own kwargs
        view = self.context["view"]
        data["artifact"] = view.kwargs.get("parent_lookup_artifact")

        try:
            return super(ArtifactChildSerializer, self).to_internal_value(data)
        except ValidationError as e:
            # This is to trap Validation errors thrown from non-existent artifacts.
            # By default, this will return a 400 error. We want to return 404 instead.
            if artifact_error := e.detail.get("artifact"):
                if any(detail.code == "does_not_exist" for detail in artifact_error):
                    raise NotFound(e.detail)
            raise e

    def validate_version(self, slug: str) -> ArtifactVersion:
        artifact_uuid = self.context["view"].kwargs.get("parent_lookup_artifact")
        try:
            return ArtifactVersion.objects.get(
                artifact=artifact_uuid, slug__iexact=slug
            )
        except ArtifactVersion.DoesNotExist:
            raise ValidationError(f"Unknown version {slug}")


@extend_schema_serializer(exclude_fields=["artifact"])
@allow_force
@strict_schema
class ArtifactVersionSerializer(ArtifactChildSerializer):
    """
    Describes a single version of an artifact
    """

    class Meta:
        model = ArtifactVersion
        exclude = ["id", "contents_urn"]
        read_only_fields = ["slug", "created_at"]

    contents = ArtifactVersionContentsSerializer(required=True)
    links = ArtifactVersionLinkSerializer(many=True, required=False)
    environment_setup = ArtifactVersionSetupSerializer(many=True, required=False)

    def create(self, validated_data: dict) -> ArtifactVersion:
        links = validated_data.pop("links", [])
        contents = validated_data.pop("contents", {})
        # Default environment setup used if non given
        environment_setup = validated_data.pop("environment_setup", [])
        if not environment_setup:
            environment_setup = [
                {
                    "type": ArtifactVersionSetup.ArtifactVersionSetupType.JUPYTERHUB,
                    "arguments": {},
                }
            ]

        with transaction.atomic():
            try:
                version = super(ArtifactVersionSerializer, self).create(validated_data)
            except IntegrityError as e:
                LOG.error(f"Failed to create ArtifactVersion: {str(e)}")
                raise e

            if links:
                link_serializer = ArtifactVersionLinkSerializer(
                    data=links, many=True, context=self.context
                )
                link_serializer.is_valid(raise_exception=True)
                version.links.add(*link_serializer.save())

            contents_serializer = ArtifactVersionContentsSerializer(
                data=contents, instance=version, context=self.context
            )
            contents_serializer.is_valid(raise_exception=True)
            contents_serializer.save()

            for es in environment_setup:
                setup_serializer = ArtifactVersionSetupSerializer(
                    data=es, context=self.context
                )
                setup_serializer.is_valid(raise_exception=True)
                setup_serializer.save(artifact_version=version)

        view = self.context["view"]
        artifact_uuid = view.kwargs.get("parent_lookup_artifact")
        LOG.info(f"Created new version for artifact {artifact_uuid}: {version.slug}")

        return version

    def to_representation(self, instance: ArtifactVersion) -> dict:
        return {
            "slug": instance.slug,
            "created_at": instance.created_at.strftime(settings.DATETIME_FORMAT),
            "contents": ArtifactVersionContentsSerializer(instance).data,
            "metrics": ArtifactVersionMetricsSerializer(instance).data,
            "links": ArtifactVersionLinkSerializer(
                instance.links.all(), many=True
            ).data,
            "environment_setup": ArtifactVersionSetupSerializer(
                instance.setupSteps.all(), many=True
            ).data,
        }


@extend_schema_serializer(exclude_fields=["artifact"])
@strict_schema
class ArtifactRoleSerializer(ArtifactChildSerializer):
    """
    Describes the user-roles attached to an Artifact
    """

    class Meta:
        model = ArtifactRole
        read_only_fields = ["assigned_by"]
        exclude = ["id"]

    def create(self, validated_data: dict) -> ArtifactRole:
        validated_data["assigned_by"] = get_requesting_user_urn(self)
        role = super(ArtifactRoleSerializer, self).create(validated_data)
        LOG.info(f"New role: {role.user} as {role.role} on {role.artifact.uuid}")
        return role

    def update(self, instance, validated_data: dict):
        raise NotImplementedError(f"Incorrect use of {self.__class__.__name__}")

    def to_representation(self, instance: ArtifactRole) -> dict[str, JSON]:
        return {
            "user": instance.user,
            "role": instance.role,
        }


@extend_schema_serializer(exclude_fields=["artifact"])
@strict_schema
class ArtifactCommentSerializer(ArtifactChildSerializer):
    """
    Describes a single comment in an Artifact's comment thread
    """

    class Meta:
        model = ArtifactComment
        fields = [
            "id",
            "artifact",
            "parent",
            "version",
            "description",
            "user",
            "created_at",
            "updated_at",
            "decision",
            "reviewer",
            "reviewed_at",
            "decision_comment",
            "deleted",
        ]
        read_only_fields = [
            "id",
            "user",
            "created_at",
            "updated_at",
            "decision",
            "reviewer",
            "reviewed_at",
            "decision_comment",
        ]

    version = serializers.CharField(
        source="artifact_version", required=False, write_only=True
    )
    deleted = serializers.SerializerMethodField()

    def get_deleted(self, instance: ArtifactComment) -> bool:
        return instance.deleted_at is not None

    def can_moderate(self) -> bool:
        """
        Reports whether the requesting user may read comments which are not
        publicly visible. Cached because ``many=True`` reuses one child serializer,
        so the role lookup runs once per request rather than once per comment.
        """
        if not hasattr(self, "_can_moderate"):
            token = JWT.from_request(self.context.get("request"))
            self._can_moderate = bool(token) and (
                token.is_admin()
                or ArtifactRole.objects.filter(
                    artifact=self.context["view"].kwargs.get("parent_lookup_artifact"),
                    user=token.to_urn(),
                    role=ArtifactRole.RoleType.ADMINISTRATOR,
                ).exists()
            )
        return self._can_moderate

    def validate_parent(
        self, parent: Optional[ArtifactComment]
    ) -> Optional[ArtifactComment]:
        view = self.context["view"]
        if (
            parent
            and not view.get_queryset()
            .filter(
                pk=parent.pk,
                decision=ArtifactComment.Decision.APPROVED,
                deleted_at__isnull=True,
            )
            .exists()
        ):
            raise ValidationError(f"Unknown parent comment {parent.pk}")
        return parent

    def create(self, validated_data: dict) -> ArtifactComment:
        validated_data["user"] = get_requesting_user_urn(self)
        comment = super(ArtifactCommentSerializer, self).create(validated_data)
        LOG.info(f"New comment {comment.pk} by {comment.user} on {comment.artifact_id}")
        return comment

    def readable_in_full(self, instance: ArtifactComment) -> bool:
        """
        A deleted comment's text is withheld from everyone; the row survives only to
        keep its replies reachable. An unapproved comment is still readable by its
        author and by anyone who can moderate the Artifact.
        """
        if instance.deleted_at:
            return False
        if instance.decision == ArtifactComment.Decision.APPROVED:
            return True
        return instance.user == get_requesting_user_urn(self) or self.can_moderate()

    def to_representation(self, instance: ArtifactComment) -> dict[str, JSON]:
        # Removed comments are serialized as a stub so that their replies stay
        # reachable. The key set never changes, only which values are populated.
        stub = not self.readable_in_full(instance)
        return {
            "id": instance.pk,
            "parent": instance.parent_id,
            "version": (
                None
                if stub or not instance.artifact_version
                else instance.artifact_version.slug
            ),
            "user": None if stub else instance.user,
            "created_at": instance.created_at.strftime(settings.DATETIME_FORMAT),
            "updated_at": (
                None
                if stub or not instance.updated_at
                else instance.updated_at.strftime(settings.DATETIME_FORMAT)
            ),
            "description": None if stub else instance.description,
            "decision": instance.decision,
            "deleted": instance.deleted_at is not None,
            "reviewer": None if stub else instance.reviewer,
            "reviewed_at": (
                None
                if stub or not instance.reviewed_at
                else instance.reviewed_at.strftime(settings.DATETIME_FORMAT)
            ),
            "decision_comment": None if stub else instance.decision_comment,
        }


@strict_schema
class ArtifactCommentEditSerializer(serializers.ModelSerializer):
    """
    Edits the text of an existing comment
    """

    class Meta:
        model = ArtifactComment
        fields = ["description"]

    def update(
        self, instance: ArtifactComment, validated_data: dict
    ) -> ArtifactComment:
        validated_data["updated_at"] = timezone.now()
        return super(ArtifactCommentEditSerializer, self).update(
            instance, validated_data
        )

    def to_representation(self, instance: ArtifactComment) -> dict[str, JSON]:
        return ArtifactCommentSerializer(context=self.context).to_representation(
            instance
        )


@strict_schema
class ArtifactCommentReviewSerializer(serializers.ModelSerializer):
    """
    Records a moderation decision on a comment
    """

    class Meta:
        model = ArtifactComment
        fields = ["decision", "decision_comment"]
        extra_kwargs = {"decision": {"required": True}}

    def update(
        self, instance: ArtifactComment, validated_data: dict
    ) -> ArtifactComment:
        validated_data["reviewer"] = get_requesting_user_urn(self)
        validated_data["reviewed_at"] = timezone.now()
        validated_data.setdefault("decision_comment", None)
        comment = super(ArtifactCommentReviewSerializer, self).update(
            instance, validated_data
        )
        LOG.info(f"Comment {comment.pk} {comment.decision} by {comment.reviewer}")
        return comment

    def to_representation(self, instance: ArtifactComment) -> dict[str, JSON]:
        return ArtifactCommentSerializer(context=self.context).to_representation(
            instance
        )


@extend_schema_serializer(exclude_fields=["artifact"])
@strict_schema
class ArtifactVerificationSerializer(ArtifactChildSerializer):
    """
    Describes whether a user was able to verify a version of an Artifact
    """

    class Meta:
        model = ArtifactEvent
        fields = ["artifact", "version", "verified", "user", "timestamp"]

    version = serializers.CharField(source="artifact_version")
    verified = serializers.BooleanField()
    user = serializers.CharField(source="event_origin", read_only=True)

    def validate(self, attrs: dict) -> dict:
        if (
            settings.ARTIFACT_VERIFICATION_REQUIRES_LAUNCH
            and not ArtifactEvent.objects.filter(
                artifact=attrs["artifact"],
                event_type=ArtifactEvent.EventType.LAUNCH,
                event_origin=get_requesting_user_urn(self),
            ).exists()
        ):
            raise PermissionDenied(
                "Only users who have launched an artifact can verify it"
            )
        return attrs

    def create(self, validated_data: dict) -> ArtifactEvent:
        validated_data["event_type"] = (
            ArtifactEvent.EventType.VERIFY
            if validated_data.pop("verified")
            else ArtifactEvent.EventType.VERIFY_FAILED
        )
        validated_data["event_origin"] = get_requesting_user_urn(self)
        event = super(ArtifactVerificationSerializer, self).create(validated_data)
        refresh_metrics(event.artifact_id, event.artifact_version_id, VERIFICATIONS)
        LOG.info(
            f"{event.event_type} by {event.event_origin} "
            f"on {event.artifact_id} {event.artifact_version.slug}"
        )
        return event

    def to_representation(self, instance: ArtifactEvent) -> dict[str, JSON]:
        return {
            "version": instance.artifact_version.slug,
            "verified": instance.event_type == ArtifactEvent.EventType.VERIFY,
            "user": instance.event_origin,
            "timestamp": instance.timestamp.strftime(settings.DATETIME_FORMAT),
        }


@allow_force
@strict_schema
class ArtifactReproducibilitySerializer(serializers.Serializer):
    """
    Contains reproducibility metadata for an artifact
    """

    enable_requests = serializers.BooleanField(default=False)
    access_hours = serializers.IntegerField(
        min_value=1, required=False, allow_null=True, default=None
    )
    requests = serializers.IntegerField(
        min_value=0,
        max_value=settings.ARTIFACT_SHARING_MAX_REPRO_REQUESTS,
        read_only=True,
    )

    def create(self, validated_data: dict[str, JSON]) -> Artifact:
        return self.update(self.instance, validated_data)

    def update(self, instance: Artifact, validated_data: dict[str, JSON]) -> Artifact:
        access_hours = validated_data["access_hours"]
        is_reproducible = validated_data["enable_requests"]

        # If access hours were removed, the artifact is not reproducible
        if not access_hours and is_reproducible:
            raise ValidationError("Must set access hours for reproducible artifact.")

        # If the artifact is not reproducible, it doesn't have access hours
        if not is_reproducible:
            access_hours = None

        instance.repro_access_hours = access_hours
        instance.is_reproducible = is_reproducible
        with transaction.atomic():
            instance.save(update_fields=["repro_access_hours", "is_reproducible"])
        return instance

    def to_representation(self, instance: Artifact) -> dict[str, JSON]:
        return {
            "enable_requests": instance.is_reproducible,
            "access_hours": instance.repro_access_hours,
            "requests": instance.repro_requests,
        }


@allow_force
@strict_schema
class ArtifactSerializer(serializers.ModelSerializer):
    """
    Represents a single artifact
    """

    class Meta:
        model = Artifact
        exclude = [
            "sharing_key",
            "access_count",
            "is_reproducible",
            "repro_access_hours",
            "repro_requests",
        ]
        read_only_fields = ["uuid", "created_at", "updated_at"]

    # Related fields used for validating on writes
    tags = ArtifactTagSerializer(many=True, required=False)
    authors = ArtifactAuthorSerializer(many=True, required=False)
    videos = ArtifactVideoSerializer(many=True, required=False)
    publications = ArtifactPublicationSerializer(many=True, required=False)
    roles = ArtifactRoleSerializer(many=True, read_only=True)
    linked_projects = ArtifactProjectSerializer(many=True, required=False)
    linked_artifacts = ArtifactLinkToSerializer(many=True, required=False)
    reproducibility = ArtifactReproducibilitySerializer(required=False)
    versions = ArtifactVersionSerializer(many=True, read_only=True)
    version = ArtifactVersionSerializer(required=False, write_only=True)
    metrics = ArtifactMetricsSerializer(read_only=True)

    def to_representation(self, instance: Artifact) -> dict[str, JSON]:
        request = self.context["request"]
        token = JWT.from_request(request)
        sharing_key = request.query_params.get("sharing_key")
        is_admin = token.is_admin() if token else False
        if (
            instance.is_public()
            or instance.gives_permission_to(token)
            or is_admin
            or sharing_key == instance.sharing_key
        ):
            versions = instance.versions.all()
        else:
            versions = [v for v in instance.versions.all() if v.can_be_viewed_by(token)]

        artifact_json = {
            "uuid": str(instance.uuid),
            "created_at": instance.created_at.strftime(settings.DATETIME_FORMAT),
            "updated_at": instance.updated_at.strftime(settings.DATETIME_FORMAT),
            "title": instance.title,
            "short_description": instance.short_description,
            "long_description": instance.long_description,
            "citation": instance.citation,
            "tags": ArtifactTagSerializer(instance.tags.all(), many=True).data,
            "authors": ArtifactAuthorSerializer(instance.authors.all(), many=True).data,
            "videos": ArtifactVideoSerializer(instance.videos.all(), many=True).data,
            "publications": ArtifactPublicationSerializer(
                instance.publications.all(), many=True
            ).data,
            "owner_urn": instance.owner_urn,
            "roles": ArtifactRoleSerializer(instance.roles.all(), many=True).data,
            "visibility": instance.visibility,
            "comments_enabled": instance.comments_enabled,
            "linked_projects": ArtifactProjectSerializer(
                instance.linked_projects.all(), many=True
            ).data,
            "linked_from": ArtifactLinkFromSerializer(
                [
                    link
                    for link in instance.linked_from.all()
                    if can_view_linked(link.source_artifact, token)
                ],
                many=True,
            ).data,
            "linked_artifacts": ArtifactLinkToSerializer(
                [
                    link
                    for link in instance.linked_artifacts.all()
                    if can_view_linked(link.linked_artifact, token)
                ],
                many=True,
            ).data,
            "reproducibility": ArtifactReproducibilitySerializer(instance).data,
            "versions": ArtifactVersionSerializer(
                sorted(versions, key=lambda v: v.created_at, reverse=True),
                many=True,
            ).data,
            "metrics": ArtifactMetricsSerializer(instance).data,
        }
        if instance.gives_permission_to(token):
            artifact_json["sharing_key"] = instance.sharing_key
        return artifact_json

    def create(self, validated_data: dict) -> Artifact:
        # All nested fields have to be manually created, so that is done here
        tags = [t["tag"] for t in validated_data.pop("tags", [])]
        authors = validated_data.pop("authors", [])
        videos = validated_data.pop("videos", [])
        publications = validated_data.pop("publications", [])
        linked_projects = validated_data.pop("linked_projects", [])
        linked_artifacts = validated_data.pop("linked_artifacts", [])
        version = validated_data.pop("version", {})
        reproducibility = validated_data.pop("reproducibility", {})

        # An artifact from a fork on GitHub credits the artifact that was forked,
        # unless it's sent with the artifacts it's based on
        if version and all(link["relation"] != "based_on" for link in linked_artifacts):
            token = JWT.from_request(self.context["request"])
            linked = {link["linked_artifact"] for link in linked_artifacts}
            try:
                sources = fork_sources(version["contents"]["urn"])
            except ContentsUnavailable as e:
                LOG.warning(f"Not crediting the artifact this one was forked from: {e}")
                sources = []
            for source in sources:
                if source.uuid not in linked and can_view_linked(source, token):
                    linked_artifacts.append(
                        {"relation": "based_on", "linked_artifact": source.uuid}
                    )
                    break

        with transaction.atomic():
            artifact = super(ArtifactSerializer, self).create(validated_data)

            # New relationships have to be created here
            if tags:
                tag_serializer = ArtifactTagSerializer(
                    data=tags, many=True, context=self.context
                )
                tag_serializer.is_valid(raise_exception=True)
                artifact.tags.add(*tag_serializer.save())
            if authors:
                author_serializer = ArtifactAuthorSerializer(
                    data=authors, many=True, context=self.context
                )
                author_serializer.is_valid(raise_exception=True)
                artifact.authors.add(*author_serializer.save())
            if videos:
                video_serializer = ArtifactVideoSerializer(
                    data=videos, many=True, context=self.context
                )
                video_serializer.is_valid(raise_exception=True)
                video_serializer.save(artifact=artifact)
            if publications:
                publication_serializer = ArtifactPublicationSerializer(
                    data=publications, many=True, context=self.context
                )
                publication_serializer.is_valid(raise_exception=True)
                publication_serializer.save(artifact=artifact)
            if linked_projects:
                project_serializer = ArtifactProjectSerializer(
                    data=linked_projects, many=True, context=self.context
                )
                project_serializer.is_valid(raise_exception=True)
                artifact.linked_projects.add(*project_serializer.save())
            for link in linked_artifacts:
                link["linked_artifact_id"] = link.pop("linked_artifact")
                artifact.linked_artifacts.create(**link)
            if version:
                version_serializer = ArtifactVersionSerializer(
                    data=version, context=self.context
                )
                version_serializer.is_valid(raise_exception=True)
                artifact.versions.add(version_serializer.save())
            if reproducibility:
                reproducibility_serializer = ArtifactReproducibilitySerializer(
                    data=reproducibility, instance=artifact, context=self.context
                )
                reproducibility_serializer.is_valid(raise_exception=True)
                artifact = reproducibility_serializer.save()

            # The only default role is the artifact owner as an administrator
            owner_urn = get_requesting_user_urn(self)
            artifact.roles.create(
                user=owner_urn,
                assigned_by=owner_urn,
                role=ArtifactRole.RoleType.ADMINISTRATOR,
            )

        LOG.info(f"Created new artifact: {artifact.uuid}")

        return artifact

    def update(self, instance: Artifact, validated_data: dict) -> Artifact:
        # Special exception for forced updates
        # DRF bypasses the Django DB-level validation (WHY), so if an admin attempts
        # to update the Artifact's primary key, all the related fields break
        if "uuid" in validated_data:
            raise ValidationError(
                "Cannot edit Artifact UUID. Primary keys are immutable"
            )
        # All nested fields have to be manually updated, so that is done here
        authors = validated_data.pop("authors", None)
        videos = validated_data.pop("videos", None)
        publications = validated_data.pop("publications", None)
        linked_projects = validated_data.pop("linked_projects", None)
        if linked_projects is not None:
            linked_projects = [p["urn"] for p in linked_projects]
        linked_artifacts = validated_data.pop("linked_artifacts", None)
        tags = validated_data.pop("tags", None)
        if tags is not None:
            tags = [t["tag"] for t in tags]
        reproducibility = validated_data.pop("reproducibility", None)
        owner_urn = validated_data.pop("owner_urn", None)
        # Forced updates pass read-only fields through, and metrics can't be set
        validated_data.pop("metrics", None)

        with transaction.atomic():
            if authors is not None:
                # Since authors are ManyToOne, and it's hard to tell what is an update
                # vs removal, we just rewrite all the authors
                instance.authors.clear()
                author_serializer = ArtifactAuthorSerializer(
                    data=authors, many=True, context=self.context
                )
                author_serializer.is_valid(raise_exception=True)
                instance.authors.add(*author_serializer.save())

            # Videos and publications are replaced wholesale, since JSON Patch
            # resolves nested collections as a shallow diff. Unlike clear(),
            # delete() does not leave orphaned rows behind.
            if videos is not None:
                instance.videos.all().delete()
                video_serializer = ArtifactVideoSerializer(
                    data=videos, many=True, context=self.context
                )
                video_serializer.is_valid(raise_exception=True)
                video_serializer.save(artifact=instance)

            if publications is not None:
                instance.publications.all().delete()
                publication_serializer = ArtifactPublicationSerializer(
                    data=publications, many=True, context=self.context
                )
                publication_serializer.is_valid(raise_exception=True)
                publication_serializer.save(artifact=instance)

            if tags is not None:
                tag_serializer = ArtifactTagSerializer(
                    data=tags, many=True, context=self.context
                )
                tag_serializer.is_valid(raise_exception=True)
                instance.tags.clear()
                instance.tags.add(*tag_serializer.save())

            if linked_projects is not None:
                instance.linked_projects.clear()
                # Add new/updated projects to the relationship
                project_serializer = ArtifactProjectSerializer(
                    data=linked_projects, many=True, context=self.context
                )
                project_serializer.is_valid(raise_exception=True)
                instance.linked_projects.clear()
                instance.linked_projects.add(*project_serializer.save())

            if linked_artifacts is not None:
                # Links the requester can't see aren't in what they sent, so they
                # are kept rather than replaced
                token = JWT.from_request(self.context["request"])
                instance.linked_artifacts.exclude(
                    pk__in=[
                        link.pk
                        for link in instance.linked_artifacts.all()
                        if not can_view_linked(link.linked_artifact, token)
                    ]
                ).delete()
                link_serializer = ArtifactLinkToSerializer(
                    data=linked_artifacts, many=True, context=self.context
                )
                link_serializer.is_valid(raise_exception=True)
                link_serializer.save()

            # Handle reproducibility changes
            if reproducibility is not None:
                repro_serializer = ArtifactReproducibilitySerializer(
                    data=reproducibility, instance=instance, context=self.context
                )
                repro_serializer.is_valid(raise_exception=True)
                repro_serializer.save()

            # Special exception for sharing_key, which is regenerated on remove
            if (sharing_key := "sharing_key") in validated_data:
                sharing_key_field = instance._meta.local_fields[sharing_key]
                validated_data[sharing_key] = sharing_key_field.default()

            # If the owner URN is changed, the new owner should be made admin.
            # The old owner will retain their admin role unless manually removed.
            if owner_urn and not instance.has_admin(owner_urn):
                instance.roles.create(
                    user=owner_urn,
                    assigned_by=instance.owner_urn,
                    role=ArtifactRole.RoleType.ADMINISTRATOR,
                )

            updated = super(ArtifactSerializer, self).update(instance, validated_data)
            LOG.info(f"Updated artifact {updated.uuid}: {', '.join(validated_data)}")
            return updated

    def to_internal_value(self, data: dict) -> dict:
        # If this is a new Artifact, its default owner is the user who is creating it
        if not self.instance:
            data.setdefault("owner_urn", get_requesting_user_urn(self))

        return super(ArtifactSerializer, self).to_internal_value(data)

    def validate_roles(self, roles: dict):
        raise ValidationError(
            "Cannot edit roles via UpdateArtifact request. Roles can be"
            "assigned or unassigned via the role endpoints"
        )

    def validate_owner_urn(self, owner_urn: str) -> str:
        token_urn = get_requesting_user_urn(self)
        if not token_urn:
            raise PermissionDenied("Setting the owner_urn requires authentication.")
        if JWT.Scopes.TROVI_ADMIN in JWT.from_request(self.context["request"]).scope:
            return owner_urn
        # Check for owner_urn edit
        elif self.instance and self.instance.owner_urn != token_urn:
            raise PermissionDenied("Non-owners cannot modify owner_urn")
        # Check if owner_urn is specified on artifact creation
        elif not self.instance and owner_urn != token_urn:
            raise PermissionDenied(
                "The owner of an artifact can only be edited by the artifact owner "
                "after creation. "
                "The default artifact owner is the user who created the artifact."
            )
        return owner_urn

    def validate_linked_projects(self, linked_projects: list[str]) -> list[str]:
        token = JWT.from_request(self.context["request"])
        if token and token.is_admin():
            return linked_projects
        raise PermissionDenied(
            "Only Trovi admins are allowed to modify an artifact's linked projects."
        )

    def validate_long_description(
        self, long_description: Optional[str]
    ) -> Optional[str]:
        if not long_description:
            return long_description
        try:
            commonmark.github_flavored_markdown_to_html(long_description)
        except ValueError as e:
            raise ValidationError(f"Invalid CommonMark syntax: {str(e)}")
        return long_description


@allow_force
@strict_schema
class ArtifactPatchSerializer(serializers.Serializer):
    """
    Serializes an Artifact Update (JSON Patch) request and converts it into a
    new Artifact representation, which is then passed to the ArtifactSerializer,
    where the actual update is performed
    """

    patch = JsonPatchOperationSerializer(many=True, required=True, write_only=True)

    def update(self, instance: Artifact, validated_data: dict[str, JSON]) -> Artifact:
        patch = ArtifactPatch(
            validated_data["patch"], forced=_is_valid_force_request(self)
        )
        diff = patch.apply(ArtifactSerializer(instance, context=self.context).data)
        artifact_serializer = ArtifactSerializer(
            instance, data=diff, partial=True, context=self.context
        )
        artifact_serializer.is_valid(raise_exception=True)
        updated_artifact = artifact_serializer.save()

        return updated_artifact

    def create(self, _):
        raise ValueError("Incorrect usage of ArtifactPatchSerializer")

    @transaction.atomic
    def to_representation(self, instance: Artifact) -> dict[str, JSON]:
        serializer = ArtifactSerializer(context=self.context)
        return serializer.to_representation(instance)

    @property
    def context(self):
        return super(ArtifactPatchSerializer, self).context | {"patch": True}


class ArtifactVersionMigrationSerializer(serializers.ModelSerializer):
    """
    Serializes a MigrateArtifactVersion request and response
    """

    class Meta:
        model = ArtifactVersionMigration
        read_only_fields = ["status", "message", "message_ratio"]
        extra_kwargs = {"backend": {"write_only": True, "read_only": False}}
        exclude = [
            "id",
            "artifact_version",
            "source_urn",
            "destination_urn",
            "created_at",
            "started_at",
            "finished_at",
        ]

    def update(self, instance: ArtifactVersion, validated_data: dict):
        raise NotImplementedError(f"Incorrect use of {self.__class__.__name__}")

    def create(self, validated_data: dict[str, JSON]) -> ArtifactVersionMigration:
        view = self.context["view"]
        parent_artifact = view.kwargs.get("parent_lookup_artifact")
        parent_version = view.kwargs.get("parent_lookup_version")
        artifact = Artifact.objects.get(uuid=parent_artifact)
        version = artifact.versions.get(slug=parent_version)

        if version.migrations.filter(
            status=ArtifactVersionMigration.MigrationStatus.IN_PROGRESS
        ).exists():
            raise ConflictError(
                f"Artifact version {artifact.uuid}/{version.slug} "
                f"already has a migration in progress."
            )

        migration = version.migrations.create(
            backend=validated_data["backend"],
            message="Submitted.",
            source_urn=version.contents_urn,
        )
        artifact_version_migration_executor.submit(
            lambda: migrate_artifact_version(migration)
        )
        return migration

    def validate_backend(self, backend: str) -> str:
        if not backend.lower() in ["chameleon", "zenodo"]:
            raise ValidationError(f"Unknown backend {backend}")
        return backend.lower()
