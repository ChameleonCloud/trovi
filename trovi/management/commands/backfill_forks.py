from collections import Counter

from django.core.management.base import BaseCommand

from trovi.importing.forks import fork_sources
from trovi.models import Artifact
from util.urn import ContentsUnavailable


class Command(BaseCommand):
    help = (
        "Credit the public artifact that each artifact's GitHub repository was "
        "forked from with a based_on link, unless the artifact credits one already."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Don't save changes, just print what would be done.",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        counts = Counter()
        artifacts = Artifact.objects.exclude(linked_artifacts__relation="based_on")
        for artifact in artifacts.prefetch_related("linked_artifacts"):
            # The first version is in the repository the artifact was made from
            version = artifact.versions.order_by("created_at").first()
            if not version:
                continue
            try:
                sources = fork_sources(version.contents_urn)
            except ContentsUnavailable as e:
                counts["skipped"] += 1
                self.stdout.write(f"Skip {artifact.uuid}: {e}")
                continue
            linked = {artifact.pk} | {
                link.linked_artifact_id for link in artifact.linked_artifacts.all()
            }
            source = next(
                (s for s in sources if s.pk not in linked and s.can_be_viewed_by(None)),
                None,
            )
            if not source:
                continue
            counts["linked"] += 1
            self.stdout.write(f"{artifact.uuid} is based on {source.uuid}")
            if not dry_run:
                artifact.linked_artifacts.create(
                    linked_artifact=source, relation="based_on"
                )

        self.stdout.write(
            self.style.SUCCESS(
                f"{'Would link' if dry_run else 'Linked'} {counts['linked']} forks "
                f"to the artifacts they're based on; skipped {counts['skipped']}."
            )
        )
