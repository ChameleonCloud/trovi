import base64
import secrets
import uuid as uuid
from typing import Optional, Union

from django.conf import settings
from django.core import validators
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Max
from django.db.models.functions import Lower
from django.db.models.signals import pre_save, post_save
from django.utils import timezone
from rest_framework.exceptions import ValidationError as DRFValidationError

from trovi.common.tokens import JWT
from trovi.fields import URNField
from util.urn import parse_contents_urn


def generate_sharing_key() -> str:
    return secrets.token_urlsafe(nbytes=settings.SHARING_KEY_LENGTH)


def validate_sharing_key(k: bytes):
    if not len(base64.decodebytes(k)) == settings.SHARING_KEY_LENGTH:
        raise ValidationError(f"Invalid sharing key: {k}")


class Artifact(models.Model):
    """
    Represents artifacts
    These could be research projects, Zenodo depositions, etc.
    """

    class Meta:
        indexes = [
            models.Index("created_at", name="artifact__created_at"),
        ]

    uuid = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    # Descriptive information
    title = models.CharField(max_length=settings.ARTIFACT_TITLE_MAX_CHARS)
    short_description = models.CharField(
        max_length=settings.ARTIFACT_SHORT_DESCRIPTION_MAX_CHARS
    )
    long_description = models.TextField(
        max_length=settings.ARTIFACT_LONG_DESCRIPTION_MAX_CHARS, null=True
    )
    citation = models.TextField(null=True, blank=True)

    # If this artifact was promoted from an auto-crawled result, link back
    # to the originating AutoCrawledArtifact (nullable because not all
    # Artifacts are promoted from a crawl).
    auto_crawled_artifact = models.ForeignKey(
        "AutoCrawledArtifact",
        models.SET_NULL,
        null=True,
        blank=True,
        related_name="promoted_artifacts",
    )

    # Timestamps
    created_at = models.DateTimeField(
        default=timezone.now, editable=False, db_index=True
    )
    updated_at = models.DateTimeField(auto_now=True, editable=False, db_index=True)

    # Author who owns this Artifact
    owner_urn = URNField(max_length=settings.URN_MAX_CHARS)

    # Experiment reproduction metadata
    is_reproducible = models.BooleanField(default=False)
    repro_requests = models.IntegerField(
        default=0,
        validators=[
            validators.MinValueValidator(0),
        ],
    )
    repro_access_hours = models.IntegerField(null=True, blank=True)

    # No longer updated. Launches it counted which aren't in the event log
    # are kept in ArtifactMetrics.access_count_baseline.
    access_count = models.PositiveIntegerField(default=0)

    # Sharing metadata
    class Visibility(models.TextChoices):
        PUBLIC = "public"
        PRIVATE = "private"

    visibility = models.CharField(
        max_length=max(len(v) for v, _ in Visibility.choices),
        choices=Visibility.choices,
        default=Visibility.PRIVATE,
        db_index=True,
    )
    sharing_key = models.CharField(
        # Since sharing keys are base64 encoded, we use the base64 length formula here
        max_length=(((4 * settings.SHARING_KEY_LENGTH) // 3) + 3) & ~3,
        default=generate_sharing_key,
        validators=[validate_sharing_key],
    )

    comments_enabled = models.BooleanField(default=True)

    def save(self, *args, **kwargs) -> "Artifact":
        # For forced updates, the datetime is received as a string.
        # This ensures a datetime is stored
        if isinstance(self.created_at, str):
            try:
                self.created_at = timezone.datetime.strptime(
                    self.created_at, settings.DATETIME_FORMAT
                ).astimezone(timezone.get_current_timezone())
            except ValueError as e:
                raise DRFValidationError(str(e)) from e
        return super(Artifact, self).save(*args, **kwargs)

    def is_public(self) -> bool:
        return self.visibility == Artifact.Visibility.PUBLIC

    def doi_versions(self) -> models.QuerySet:
        """
        Returns all versions whose contents are associated with a DOI

        TODO not a great long-term solution. If there is ever a backend which allows
             user-defined IDs or something like that, this is not a guaranteed
             correct solution
        """
        return self.versions.filter(contents_urn__contains="zenodo")

    def has_doi(self) -> bool:
        """
        True if this artifact has at least one version whose contents are associated
        with a DOI
        """
        return self.doi_versions().exists()

    def has_admin(self, token: Optional[Union[JWT, str]]) -> bool:
        """
        Reports whether a user has the role of Administrator on this Artifact.
        The user string should be in the form of a user URN
        """
        if isinstance(token, JWT):
            urn = token.to_urn()
        else:
            urn = token
        return (
            token
            and self.roles.filter(
                user=urn, role=ArtifactRole.RoleType.ADMINISTRATOR
            ).exists()
        )

    def has_collaborator(self, token: Optional[JWT]) -> bool:
        """
        Reports whether a user has the role of Collaborator on this Artifact.
        The user string should be in the form of a user URN
        """
        return (
            token
            and self.roles.filter(
                user=token.to_urn(), role=ArtifactRole.RoleType.COLLABORATOR
            ).exists()
        )

    def can_be_edited_by(self, token: Optional[JWT]) -> bool:
        """
        Reports whether a user has permission to edit an Artifact.
        The user string should be in the form of a user URN
        """
        return (
            token
            and self.roles.filter(
                user=token.to_urn(),
                role__in=(
                    ArtifactRole.RoleType.COLLABORATOR,
                    ArtifactRole.RoleType.ADMINISTRATOR,
                ),
            ).exists()
        )

    def gives_permission_to(self, token: Optional[JWT]) -> bool:
        """
        Reports whether a user has any elevated permissions on an artifact
        The user string should be in the form of a user URN
        """
        if not token:
            return False
        urn = token.to_urn()
        return any(r.user == urn for r in self.roles.all())

    def can_be_viewed_by(self, token: Optional[JWT]) -> bool:
        """
        Reports whether a user has permission to view an artifact
        The user string should be in the form of a user URN
        """
        return (
            self.is_public()
            or self.has_doi()
            or (token and self.can_be_edited_by(token))
        )

    def can_be_deleted_by(self, token: JWT) -> bool:
        """
        Reports whether a user has permission to delete an artifact
        The user string should be in the form of a user URN
        """
        return token and token.to_urn() == self.owner_urn


class ArtifactVersion(models.Model):
    """Represents a single published version of an artifact"""

    class Meta:
        indexes = [
            models.Index(Lower("contents_urn"), name="version__contents_urn__iexact")
        ]

    artifact = models.ForeignKey(
        Artifact, models.CASCADE, related_name="versions", null=True
    )
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    contents_urn = URNField(max_length=settings.URN_MAX_CHARS, null=True)

    slug = models.SlugField(max_length=settings.SLUG_MAX_CHARS, editable=False)

    def has_doi(self) -> bool:
        """
        Determines if this version has a DOI (Digital Object Identifier), in which
        case it must be treated specially (cannot be deleted)
        """
        # A Zenodo URN should look like "urn:trovi:contents:zenodo:<doi>"
        urn_info = parse_contents_urn(self.contents_urn)
        return urn_info["provider"] == "zenodo"

    def can_be_viewed_by(self, token: Optional[JWT]) -> bool:
        """
        Reports whether a user has permission to view an ArtifactVersion
        The user string should be in the form of a user URN
        """
        return (
            # Private Artifacts are always publicly visible if any of their versions \
            # have a DOI.
            # When querying the versions for those Artifacts, we will only display
            # versions which have a DOI to public users. Non-DOI versions will remain
            # hidden. That is the reason why we don't just defer this entire check to
            # the Artifact itself.
            self.has_doi()
            or self.artifact.is_public()
            or (
                token
                and self.artifact.roles.filter(
                    user=token.to_urn(),
                    role__in=(
                        ArtifactRole.RoleType.ADMINISTRATOR,
                        ArtifactRole.RoleType.COLLABORATOR,
                    ),
                ).exists()
            )
        )

    @staticmethod
    def generate_slug(instance: "ArtifactVersion", created: bool = False, **_):
        """
        Generates a slug in the format of YYYY-MM-DD((.#)?) where ".#"
        is an index starting at 1 which increments automatically for each version
        published on the same given day.

        The slug is stored in the instance's slug field and saved
        """
        if created:
            time_stamp = instance.created_at.strftime("%Y-%m-%d")
            with transaction.atomic():
                if instance.artifact:
                    versions_today_query = instance.artifact.versions.filter(
                        created_at__date=instance.created_at.date(),
                    ).select_for_update()
                    versions_today = versions_today_query.exclude(
                        slug__exact=""
                    ).count()
                else:
                    versions_today = 0
                if versions_today:
                    time_stamp += f".{versions_today}"
                instance.slug = time_stamp
                instance.save(update_fields=["slug"])

    def save(self, *args, **kwargs) -> "ArtifactVersion":
        # For forced updates, the datetime is received as a string.
        # This ensures a datetime is stored
        if isinstance(self.created_at, str):
            try:
                self.created_at = timezone.datetime.strptime(
                    self.created_at, settings.DATETIME_FORMAT
                ).astimezone(timezone.get_current_timezone())
            except ValueError as e:
                raise DRFValidationError(str(e)) from e
        if self.artifact:
            self.artifact.updated_at = timezone.now()
            self.artifact.save()
        return super(ArtifactVersion, self).save(*args, **kwargs)


class ArtifactVersionSummary(models.Model):
    """
    Lists an Artifact Version's files and describes what they do, so users can see
    what's inside before launching it
    """

    class Status(models.TextChoices):
        PENDING = "pending"
        READY = "ready"
        # Something went wrong that might not next time, so admins can rebuild it
        FAILED = "failed"
        # The contents can't be summarized, like when they aren't an archive
        UNAVAILABLE = "unavailable"

    version = models.OneToOneField(
        ArtifactVersion, models.CASCADE, related_name="summary"
    )
    status = models.CharField(
        choices=Status.choices,
        max_length=max(len(c) for c in Status.values),
        default=Status.PENDING,
    )
    # Why the last build failed or the contents are unavailable
    error = models.TextField(blank=True)
    # [path, size] for each file, relative to the directory holding all of them
    files = models.JSONField(default=list)
    truncated = models.BooleanField(default=False)
    # Generated by an LLM from the file listing and excerpts of key files
    description = models.TextField(blank=True)
    # The author who agreed to send a private artifact's files to the LLM provider
    description_requested_by = URNField(
        max_length=settings.URN_MAX_CHARS, null=True, blank=True
    )
    # The author who marked the description inaccurate, which hides it
    rejected_by = URNField(max_length=settings.URN_MAX_CHARS, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def may_describe(self) -> bool:
        """Whether the files may be sent to the LLM provider to describe them"""
        return bool(settings.OPENAI_API_KEY) and bool(
            self.version.artifact.is_public() or self.description_requested_by
        )


class ArtifactVersionMigration(models.Model):
    """
    Holds metadata related to an Artifact Version storage migration
    """

    class MigrationBackends(models.TextChoices):
        CHAMELEON = "chameleon"
        ZENODO = "zenodo"

    class MigrationStatus(models.TextChoices):
        QUEUED = "queued"
        IN_PROGRESS = "in_progress"
        SUCCESS = "success"
        ERROR = "error"

    artifact_version = models.ForeignKey(
        ArtifactVersion, models.CASCADE, related_name="migrations"
    )

    # The current status of the migration
    status = models.CharField(
        choices=MigrationStatus.choices,
        max_length=max(len(c) for c in MigrationStatus.values),
        default=MigrationStatus.QUEUED,
    )
    # A more detailed description of the status
    message = models.CharField(max_length=140)
    # The percentage (0..1) completeness of the migration
    message_ratio = models.FloatField(
        default=0.0,
        validators=[validators.MaxValueValidator(1), validators.MinValueValidator(0)],
    )
    # The storage backend to which the version will be migrated
    backend = models.CharField(
        choices=MigrationBackends.choices,
        max_length=max(len(c) for c in MigrationBackends.values),
        editable=False,
    )
    # The URN from which the version was migrated
    source_urn = URNField(max_length=settings.URN_MAX_CHARS, editable=False)
    # The URN to which the version has been migrated
    destination_urn = URNField(max_length=settings.URN_MAX_CHARS, null=True)

    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)


class ArtifactEvent(models.Model):
    """Represents an event occurring on an artifact"""

    class EventType(models.TextChoices):
        LAUNCH = "launch"
        CITE = "cite"
        FORK = "fork"
        CELL_EXECUTION = "cell_execution"
        VERIFY = "verify"
        VERIFY_FAILED = "verify_failed"

    # Direct link to the parent artifact (preserved when a version is deleted)
    artifact = models.ForeignKey(
        Artifact, models.CASCADE, related_name="events", null=True
    )
    # The artifact version this event is for
    artifact_version = models.ForeignKey(
        ArtifactVersion, models.SET_NULL, related_name="events", null=True
    )

    # The type of event
    event_type = models.CharField(
        max_length=max(len(choice) for choice in EventType.values),
        choices=EventType.choices,
        db_index=True,
    )
    # The user who initiated the event
    event_origin = URNField(max_length=settings.URN_MAX_CHARS, null=True)

    # The time at which the event occurred
    timestamp = models.DateTimeField(auto_now_add=True, editable=False)

    @staticmethod
    def set_artifact(instance: "ArtifactEvent", **_):
        """
        Ensures the artifact FK is always populated from the version's parent,
        so events survive version deletion and remain queryable at the artifact level
        """
        if instance.artifact_id is None and instance.artifact_version_id is not None:
            instance.artifact_id = instance.artifact_version.artifact_id

    @staticmethod
    def latest_verifications(**filters) -> models.QuerySet:
        """
        Each user's most recent verification event on each artifact version.
        Users may change their answer, and only their latest one counts.
        Filters narrow the events considered before the latest are chosen.
        """
        # Not correlated with the outer query, so MariaDB materializes it once
        # per query rather than re-running it for every row
        newest = (
            ArtifactEvent.objects.filter(
                event_type__in=[
                    ArtifactEvent.EventType.VERIFY,
                    ArtifactEvent.EventType.VERIFY_FAILED,
                ],
                artifact_version__isnull=False,
                **filters,
            )
            .order_by()
            .values("artifact_version", "event_origin")
            .annotate(newest=Max("pk"))
            .values("newest")
        )
        return ArtifactEvent.objects.filter(pk__in=newest)

    class Meta:
        indexes = [
            models.Index(
                fields=["artifact_version", "event_type", "event_origin"],
                name="ae_version_type_origin_idx",
            ),
            models.Index(
                fields=["artifact", "event_type", "event_origin", "timestamp"],
                name="ae_artifact_type_origin_ts_idx",
            ),
        ]


class ArtifactMetrics(models.Model):
    """An artifact's metrics, precomputed from its events by trovi.metrics"""

    artifact = models.OneToOneField(
        Artifact, models.CASCADE, primary_key=True, related_name="metrics"
    )
    access_count = models.PositiveIntegerField(default=0)
    unique_access_count = models.PositiveIntegerField(default=0)
    unique_cell_execution_count = models.PositiveIntegerField(default=0)
    recent_access_count = models.PositiveIntegerField(default=0)
    recent_unique_access_count = models.PositiveIntegerField(default=0)
    verified_count = models.PositiveIntegerField(default=0)
    verify_failed_count = models.PositiveIntegerField(default=0)
    # Launches whose events were deleted along with their version, back when
    # deleting a version deleted its events. Included in access_count.
    access_count_baseline = models.PositiveIntegerField(default=0)

    @staticmethod
    def create_for(instance: Artifact, created: bool = False, **_):
        if created:
            ArtifactMetrics.objects.create(artifact=instance)


class ArtifactVersionMetrics(models.Model):
    """An artifact version's metrics, precomputed from its events by trovi.metrics"""

    artifact_version = models.OneToOneField(
        ArtifactVersion, models.CASCADE, primary_key=True, related_name="metrics"
    )
    access_count = models.PositiveIntegerField(default=0)
    unique_access_count = models.PositiveIntegerField(default=0)
    unique_cell_execution_count = models.PositiveIntegerField(default=0)
    verified_count = models.PositiveIntegerField(default=0)
    verify_failed_count = models.PositiveIntegerField(default=0)

    @staticmethod
    def create_for(instance: ArtifactVersion, created: bool = False, **_):
        if created:
            ArtifactVersionMetrics.objects.create(artifact_version=instance)


class ArtifactTag(models.Model):
    """Represents a searchable and sortable tag which can be applied to any artifact"""

    class Meta:
        indexes = [models.Index(Lower("tag"), name="tag__iexact")]

    artifacts = models.ManyToManyField(Artifact, related_name="tags", blank=True)
    tag = models.CharField(
        max_length=settings.ARTIFACT_TAG_MAX_CHARS, unique=True, db_index=True
    )


class ArtifactAuthor(models.Model):
    """Represents an author of an artifact"""

    artifact = models.ForeignKey(
        Artifact, models.CASCADE, related_name="authors", null=True
    )
    full_name = models.CharField(max_length=settings.ARTIFACT_AUTHOR_NAME_MAX_CHARS)
    affiliation = models.CharField(
        max_length=settings.ARTIFACT_AUTHOR_AFFILIATION_MAX_CHARS, blank=True, null=True
    )
    email = models.EmailField(max_length=settings.EMAIL_ADDRESS_MAX_CHARS)


class ArtifactVideo(models.Model):
    """Represents an externally hosted video associated with an artifact"""

    class Meta:
        # Videos are replaced wholesale on every write, so an explicit order
        # column is what keeps their display order stable. The id tiebreak
        # covers rows added via the admin inline, which all default to 0.
        ordering = ["order", "id"]

    artifact = models.ForeignKey(Artifact, models.CASCADE, related_name="videos")
    url = models.URLField(
        max_length=settings.ARTIFACT_VIDEO_URL_MAX_CHARS,
        validators=[validators.URLValidator(schemes=["http", "https"])],
    )
    order = models.PositiveIntegerField(default=0)


class ArtifactPublication(models.Model):
    """Represents a publication associated with an artifact"""

    class Meta:
        ordering = ["order", "id"]

    artifact = models.ForeignKey(Artifact, models.CASCADE, related_name="publications")
    title = models.CharField(max_length=settings.ARTIFACT_PUBLICATION_TITLE_MAX_CHARS)
    # Free text, because publication authors are display-only. They are not
    # Trovi users and need no affiliation or email.
    authors = models.TextField(
        max_length=settings.ARTIFACT_PUBLICATION_AUTHORS_MAX_CHARS,
        blank=True,
        null=True,
    )
    venue = models.CharField(
        max_length=settings.ARTIFACT_PUBLICATION_VENUE_MAX_CHARS, blank=True, null=True
    )
    # Publication dates are routinely known only to the year
    year = models.PositiveSmallIntegerField(null=True, blank=True)
    # Stored as a bare DOI, e.g. "10.1145/3555776.3577766"
    doi = models.CharField(
        max_length=settings.ARTIFACT_PUBLICATION_DOI_MAX_CHARS, blank=True, null=True
    )
    url = models.URLField(
        max_length=settings.ARTIFACT_PUBLICATION_URL_MAX_CHARS,
        blank=True,
        null=True,
        validators=[validators.URLValidator(schemes=["http", "https"])],
    )
    order = models.PositiveIntegerField(default=0)


class ArtifactProject(models.Model):
    """Represents the project associated with an artifact"""

    class Meta:
        indexes = [models.Index(Lower("urn"), name="artifact_project__urn__iexact")]

    artifacts = models.ManyToManyField(
        Artifact, related_name="linked_projects", blank=True
    )
    urn = URNField(max_length=settings.URN_MAX_CHARS, unique=True)


class ArtifactVersionLink(models.Model):
    """Represents a piece of data linked to an artifact"""

    artifact_version = models.ForeignKey(
        ArtifactVersion, models.CASCADE, related_name="links", null=True
    )
    urn = URNField(max_length=settings.URN_MAX_CHARS)
    label = models.TextField(max_length=settings.ARTIFACT_LINK_LABEL_MAX_CHARS)
    verified_at = models.DateTimeField(null=True)
    verified = models.BooleanField(default=False)


class ArtifactRole(models.Model):
    """Describes the role a user has on an Artifact.
    This defines the user's permissions to interact with the Artifact
    in various ways."""

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["artifact", "user", "role"],
                name="artifact_role_unique_constraint",
            )
        ]

    class RoleType(models.TextChoices):
        ADMINISTRATOR = "administrator"
        COLLABORATOR = "collaborator"

    artifact = models.ForeignKey(Artifact, models.CASCADE, related_name="roles")
    user = URNField(max_length=settings.URN_MAX_CHARS)
    assigned_by = URNField(max_length=settings.URN_MAX_CHARS)
    role = models.CharField(
        choices=RoleType.choices, max_length=max(len(c) for c in RoleType.values)
    )


class ArtifactComment(models.Model):
    """Represents a threaded comment on an artifact"""

    class Meta:
        ordering = ["created_at"]

    class Decision(models.TextChoices):
        PENDING = "pending"
        APPROVED = "approved"
        REJECTED = "rejected"

    artifact = models.ForeignKey(Artifact, models.CASCADE, related_name="comments")
    artifact_version = models.ForeignKey(
        ArtifactVersion,
        models.SET_NULL,
        related_name="comments",
        null=True,
        blank=True,
    )
    parent = models.ForeignKey(
        "self", models.CASCADE, related_name="replies", null=True, blank=True
    )

    user = URNField(max_length=settings.URN_MAX_CHARS)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(null=True, blank=True, editable=False)
    deleted_at = models.DateTimeField(null=True, blank=True)
    description = models.TextField(max_length=settings.ARTIFACT_COMMENT_MAX_CHARS)

    decision = models.CharField(
        choices=Decision.choices,
        max_length=max(len(c) for c in Decision.values),
        default=Decision.APPROVED,
    )
    reviewer = URNField(max_length=settings.URN_MAX_CHARS, null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    decision_comment = models.TextField(null=True, blank=True)


class ArtifactLink(models.Model):
    """Represents a link between two artifacts"""

    source_artifact = models.ForeignKey(
        Artifact, models.CASCADE, related_name="linked_artifacts", null=False
    )
    linked_artifact = models.ForeignKey(
        Artifact, models.CASCADE, related_name="linked_from", null=False
    )
    relation = models.CharField(
        choices=[("collection", "collection"), ("based_on", "based_on")],
        max_length=256,
    )

    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order"]  # ensures queryset returns them in order
        unique_together = ("source_artifact", "linked_artifact")


class ArtifactVersionSetup(models.Model):
    """A way to launch an artifact version; a version can offer several"""

    class Meta:
        ordering = ["id"]

    class ArtifactVersionSetupType(models.TextChoices):
        JUPYTERHUB = "jupyterhub"
        ISOLATED_JUPYTER = "isolated_jupyter"
        SOURCE_CODE = "source_code"
        IMAGE = "image"
        HEAT_TEMPLATE = "heat_template"
        # Provision one node and load the contents onto it. The arguments are
        # defaults for the platform's provisioner, which the user can change.
        SINGLE_NODE = "single_node"

    artifact_version = models.ForeignKey(
        ArtifactVersion, models.CASCADE, related_name="setupSteps"
    )
    type = models.CharField(choices=ArtifactVersionSetupType.choices, max_length=255)
    arguments = models.JSONField()
    label = models.CharField(
        max_length=settings.ARTIFACT_SETUP_LABEL_MAX_CHARS, blank=True
    )


class CrawlRequest(models.Model):
    """Represents a request to crawl a URL for artifacts"""

    class CrawlStatus(models.TextChoices):
        PENDING = "pending"
        RUNNING = "running"
        COMPLETE = "complete"
        FAILED = "failed"

    url = models.URLField()
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.CASCADE)
    status = models.CharField(
        max_length=max(len(c) for c in CrawlStatus.values),
        choices=CrawlStatus.choices,
        default=CrawlStatus.PENDING,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    crawled_data = models.TextField(null=True, blank=True)


class AutoCrawledArtifact(models.Model):
    """Represents an artifact discovered by a crawl, pending admin approval"""

    crawl_request = models.ForeignKey(
        "CrawlRequest",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="crawled_artifacts",
    )
    source_url = models.URLField()
    origin_type = models.CharField(max_length=100)
    title = models.CharField(max_length=settings.ARTIFACT_TITLE_MAX_CHARS)
    abstract = models.TextField(
        max_length=settings.ARTIFACT_LONG_DESCRIPTION_MAX_CHARS, null=True, blank=True
    )
    citation = models.TextField(null=True, blank=True)
    conference = models.CharField(max_length=255, null=True, blank=True)
    authors = models.JSONField(null=True, blank=True)
    tags = models.JSONField(null=True, blank=True)
    extra_info = models.JSONField(null=True, blank=True)
    approved = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)


class UserProfile(models.Model):
    """Contact details and preferences for a user, refreshed from their IdP token"""

    urn = URNField(max_length=settings.URN_MAX_CHARS, unique=True)
    email = models.EmailField(max_length=settings.EMAIL_ADDRESS_MAX_CHARS)
    full_name = models.CharField(
        max_length=settings.ARTIFACT_AUTHOR_NAME_MAX_CHARS, blank=True
    )
    keycloak_sub = models.CharField(max_length=255, blank=True)
    comment_notifications = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)


# Signals
pre_save.connect(ArtifactEvent.set_artifact, sender=ArtifactEvent)
post_save.connect(ArtifactVersion.generate_slug, sender=ArtifactVersion)
post_save.connect(ArtifactMetrics.create_for, sender=Artifact)
post_save.connect(ArtifactVersionMetrics.create_for, sender=ArtifactVersion)
