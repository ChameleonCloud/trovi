from functools import partial

from django.contrib import admin, messages
from django.db import transaction
from django.conf import settings
from django import forms
from django.utils import timezone

from trovi.celery.tasks import summarize_version
from util.urn import ContentsUnavailable, launch_contents_urn

from ..models import (
    Artifact,
    ArtifactLink,
    ArtifactVersion,
    ArtifactVersionMigration,
    ArtifactVersionSummary,
    ArtifactEvent,
    ArtifactTag,
    ArtifactAuthor,
    ArtifactVideo,
    ArtifactPublication,
    ArtifactProject,
    ArtifactVersionLink,
    ArtifactRole,
    ArtifactComment,
    CrawlRequest,
    AutoCrawledArtifact,
    ArtifactVersionSetup,
    UserProfile,
)


class ArtifactAuthorInline(admin.TabularInline):
    model = ArtifactAuthor
    extra = 0


class ArtifactVideoInline(admin.TabularInline):
    model = ArtifactVideo
    extra = 0


class ArtifactPublicationInline(admin.TabularInline):
    model = ArtifactPublication
    extra = 0


class ArtifactProjectInline(admin.TabularInline):
    model = Artifact.linked_projects.through
    extra = 0


class ArtifactRoleInline(admin.TabularInline):
    model = ArtifactRole
    extra = 0


class ArtifactTagInline(admin.TabularInline):
    model = Artifact.tags.through
    extra = 0


class ArtifactVersionLinkInline(admin.TabularInline):
    model = ArtifactVersionLink
    extra = 0


class ArtifactVersionMigrationInline(admin.TabularInline):
    model = ArtifactVersionMigration
    extra = 0


class ArtifactLinkInline(admin.TabularInline):
    model = ArtifactLink
    extra = 0
    fk_name = "source_artifact"


class ArtifactVersionSetupForm(forms.ModelForm):
    class Meta:
        model = ArtifactVersionSetup
        fields = "__all__"
        widgets = {
            "arguments": forms.Textarea(attrs={"rows": 4, "cols": 40}),
        }


class ArtifactVersionSetupInline(admin.StackedInline):
    model = ArtifactVersionSetup
    form = ArtifactVersionSetupForm
    extra = 0
    fields = ("type", "arguments")


@admin.register(ArtifactVersionSetup)
class ArtifactVersionSetupAdmin(admin.ModelAdmin):
    form = ArtifactVersionSetupForm
    list_display = ("artifact_version", "type", "arguments")
    list_filter = ("type",)
    search_fields = ("artifact_version__artifact__title",)


@admin.register(Artifact)
class ArtifactAdmin(admin.ModelAdmin):
    list_display = (
        "uuid",
        "title",
        "get_auto_crawled_source",
        "visibility",
        "created_at",
        "updated_at",
        "owner_urn",
    )
    search_fields = ("title", "short_description", "owner_urn", "citation")
    list_filter = ("visibility", "created_at", "updated_at")
    readonly_fields = ("sharing_key",)
    exclude = ("access_count",)
    ordering = ("-created_at",)
    inlines = [
        ArtifactAuthorInline,
        ArtifactVideoInline,
        ArtifactPublicationInline,
        ArtifactProjectInline,
        ArtifactRoleInline,
        ArtifactTagInline,
        ArtifactLinkInline,
    ]

    def get_auto_crawled_source(self, obj):
        if getattr(obj, "auto_crawled_artifact", None):
            a = obj.auto_crawled_artifact
            return f"{a.title} ({a.source_url})"
        return ""

    get_auto_crawled_source.short_description = "Crawled From"


@admin.register(ArtifactVersion)
class ArtifactVersionAdmin(admin.ModelAdmin):
    list_display = ("artifact", "created_at", "contents_urn", "slug")
    search_fields = ("contents_urn",)
    list_filter = ("created_at",)
    inlines = [
        ArtifactVersionLinkInline,
        ArtifactVersionMigrationInline,
        ArtifactVersionSetupInline,
    ]


@admin.register(ArtifactVersionMigration)
class ArtifactVersionMigrationAdmin(admin.ModelAdmin):
    list_display = ("artifact_version", "status", "backend", "created_at", "message")
    search_fields = ("message", "source_urn", "destination_urn")
    list_filter = ("status", "backend", "created_at")


@admin.register(ArtifactVersionSummary)
class ArtifactVersionSummaryAdmin(admin.ModelAdmin):
    list_display = ("artifact", "slug", "status", "error", "rejected_by", "updated_at")
    list_select_related = ("version__artifact",)
    search_fields = (
        "version__artifact__uuid",
        "version__artifact__title",
        "version__slug",
        "version__contents_urn",
        "error",
    )
    list_filter = (
        "status",
        ("rejected_by", admin.EmptyFieldListFilter),
        ("description_requested_by", admin.EmptyFieldListFilter),
        "updated_at",
    )
    readonly_fields = (
        "version",
        "files",
        "truncated",
        "description_requested_by",
        "updated_at",
    )
    actions = ["rebuild"]

    def has_add_permission(self, request) -> bool:
        return False

    @admin.display(ordering="version__artifact__title")
    def artifact(self, summary: ArtifactVersionSummary) -> str:
        return f"{summary.version.artifact.title} ({summary.version.artifact_id})"

    @admin.display(description="Version", ordering="version__slug")
    def slug(self, summary: ArtifactVersionSummary) -> str:
        return summary.version.slug

    @admin.action(description="Rebuild selected summaries")
    def rebuild(self, request, queryset):
        version_ids = list(queryset.values_list("version_id", flat=True))
        queryset.update(
            status=ArtifactVersionSummary.Status.PENDING, updated_at=timezone.now()
        )
        for version_id in version_ids:
            transaction.on_commit(
                partial(summarize_version.delay, version_id), robust=True
            )
        self.message_user(request, f"Queued {len(version_ids)} summaries to rebuild")


@admin.register(ArtifactEvent)
class ArtifactEventAdmin(admin.ModelAdmin):
    list_display = ("artifact_version", "event_type", "event_origin", "timestamp")
    search_fields = ("event_origin",)
    list_filter = ("event_type", "timestamp")


@admin.register(ArtifactTag)
class ArtifactTagAdmin(admin.ModelAdmin):
    list_display = ("tag",)
    search_fields = ("tag",)


@admin.register(ArtifactAuthor)
class ArtifactAuthorAdmin(admin.ModelAdmin):
    list_display = ("artifact", "full_name", "affiliation", "email")
    search_fields = ("full_name", "affiliation", "email")


@admin.register(ArtifactVideo)
class ArtifactVideoAdmin(admin.ModelAdmin):
    list_display = ("artifact", "url", "order")
    search_fields = ("url",)


@admin.register(ArtifactPublication)
class ArtifactPublicationAdmin(admin.ModelAdmin):
    list_display = ("artifact", "title", "venue", "year", "doi")
    search_fields = ("title", "authors", "venue", "doi")
    list_filter = ("year",)


@admin.register(ArtifactProject)
class ArtifactProjectAdmin(admin.ModelAdmin):
    list_display = ("urn",)
    search_fields = ("urn",)


@admin.register(ArtifactVersionLink)
class ArtifactVersionLinkAdmin(admin.ModelAdmin):
    list_display = ("artifact_version", "urn", "label", "verified", "verified_at")
    search_fields = ("urn", "label")
    list_filter = ("verified",)


@admin.register(ArtifactRole)
class ArtifactRoleAdmin(admin.ModelAdmin):
    list_display = ("artifact", "user", "role", "assigned_by")
    search_fields = ("user", "assigned_by")
    list_filter = ("role",)


@admin.register(ArtifactComment)
class ArtifactCommentAdmin(admin.ModelAdmin):
    list_display = ("artifact", "user", "decision", "created_at", "reviewer")
    list_filter = ("decision", "created_at")
    search_fields = ("description", "user")


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = ("urn", "email", "full_name", "comment_notifications", "updated_at")
    list_filter = ("comment_notifications",)
    search_fields = ("urn", "email", "full_name")


@admin.register(CrawlRequest)
class CrawlRequestAdmin(admin.ModelAdmin):
    list_display = ("url", "requested_by", "status", "created_at")
    list_filter = ("status", "created_at")
    search_fields = ("url",)
    readonly_fields = ("status", "created_at", "crawled_data")


@admin.register(AutoCrawledArtifact)
class AutoCrawledArtifactAdmin(admin.ModelAdmin):
    list_display = (
        "source_url",
        "origin_type",
        "title",
        "conference",
        "crawl_request",
        "approved",
        "created_at",
        "updated_at",
    )
    list_filter = (
        "approved",
        "origin_type",
        "conference",
        "crawl_request",
        "created_at",
        "updated_at",
    )
    search_fields = ("source_url", "title", "citation", "conference")
    actions = ["approve_artifacts"]

    def _create_artifact(self, crawled_artifact):
        owner_urn = "urn:trovi:user:admin"
        # Format the description
        long_description = (
            f"Source: {crawled_artifact.origin_type}\n\n"
            f"Link: {crawled_artifact.source_url}\n\n"
            f"Conference: {crawled_artifact.conference or 'Not Found'}\n\n"
        )
        if crawled_artifact.abstract:
            long_description += crawled_artifact.abstract

        long_description += (
            "\n\n--\n\n"
            "This artifact was auto-generated from a crawl. Please contact "
            f"Chameleon support at {settings.TROVI_SUPPORT_EMAIL} for more information "
            "or if you are the author and would like to claim the artifact."
        )

        # Check if an artifact was already made from this source_url
        existing = Artifact.objects.filter(
            auto_crawled_artifact__source_url=crawled_artifact.source_url
        ).first()
        # Looked up before anything is saved, so a lookup that fails saves nothing
        contents_urn = (
            None if existing else launch_contents_urn(crawled_artifact.source_url)
        )

        if existing:
            # Update existing artifact
            artifact_to_update = existing
            artifact_to_update.title = crawled_artifact.title
            artifact_to_update.short_description = long_description[:200]
            artifact_to_update.long_description = long_description
            artifact_to_update.citation = (
                crawled_artifact.citation or "No citation found. View source link."
            )
            artifact_to_update.auto_crawled_artifact = crawled_artifact
            artifact_to_update.save()
            new_artifact = artifact_to_update

            # Remove old authors and tags
            new_artifact.authors.all().delete()
            new_artifact.tags.clear()
        else:
            new_artifact = Artifact.objects.create(
                title=crawled_artifact.title,
                short_description=long_description[:200],
                long_description=long_description,
                citation=crawled_artifact.citation
                or "No citation found. View source link.",
                owner_urn=owner_urn,
                visibility=Artifact.Visibility.PUBLIC,
                auto_crawled_artifact=crawled_artifact,
            )

        # Create author records from the JSON data
        if crawled_artifact.authors:
            for author_data in crawled_artifact.authors:
                if isinstance(author_data, str):
                    author_data = {"name": author_data}
                if not isinstance(author_data, dict):
                    continue

                ArtifactAuthor.objects.create(
                    artifact=new_artifact,
                    full_name=author_data.get("name")
                    or settings.TROVI_SUPPORT_FULL_NAME,
                    email=author_data.get("email") or settings.TROVI_SUPPORT_EMAIL,
                    affiliation=author_data.get("affiliation"),
                )
        else:
            ArtifactAuthor.objects.create(
                artifact=new_artifact,
                full_name=settings.TROVI_SUPPORT_FULL_NAME,
                email=settings.TROVI_SUPPORT_EMAIL,
                affiliation=settings.TROVI_SUPPORT_AFFILIATION,
            )

        if crawled_artifact.tags:
            for tag_name in crawled_artifact.tags:
                try:
                    tag = ArtifactTag.objects.get(tag__iexact=tag_name)
                    new_artifact.tags.add(tag)
                except ArtifactTag.DoesNotExist:
                    # Tag does not exist, so we do not create it
                    pass

        if not existing:
            # Create the initial version and setup only if it's a new artifact
            # Without contents to launch, it's only listed, with its source as the
            # contents
            version = ArtifactVersion.objects.create(
                artifact=new_artifact,
                contents_urn=contents_urn
                or f"urn:trovi:contents:http:{crawled_artifact.source_url}",
            )
            if contents_urn:
                # The contents launch onto a node; the user picks the hardware
                ArtifactVersionSetup.objects.create(
                    artifact_version=version,
                    type=ArtifactVersionSetup.ArtifactVersionSetupType.SINGLE_NODE,
                    arguments={},
                )

    @transaction.atomic
    def approve_artifacts(self, request, queryset):
        for crawled_artifact in queryset.filter(approved=False):
            try:
                self._create_artifact(crawled_artifact)
            except ContentsUnavailable as e:
                self.message_user(
                    request,
                    f"Didn't approve {crawled_artifact.title}: {e}",
                    messages.ERROR,
                )
                continue
            crawled_artifact.approved = True
            crawled_artifact.save()

    def get_auto_crawled_source(self, obj):
        if obj.auto_crawled_artifact:
            # show the title and source url for clarity
            return f"{obj.auto_crawled_artifact.title} ({obj.auto_crawled_artifact.source_url})"
        return ""

    get_auto_crawled_source.short_description = "Crawled From"

    @transaction.atomic
    def save_model(self, request, obj, form, change):
        if obj.approved and (not change or "approved" in form.changed_data):
            try:
                self._create_artifact(obj)
            except ContentsUnavailable as e:
                obj.approved = False
                self.message_user(request, f"Didn't approve it: {e}", messages.ERROR)
        super().save_model(request, obj, form, change)

    approve_artifacts.short_description = "Approve and promote selected artifacts"
