from django.core.management.base import BaseCommand

from apps.notifications.publisher import replay_pending_outbox


class Command(BaseCommand):
    help = "Republish pending or stale EmailOutbox records to the Redis notification stream."

    def add_arguments(self, parser):
        parser.add_argument("--batch-size", type=int, default=50)
        parser.add_argument("--stale-minutes", type=int, default=2)

    def handle(self, *args, **options):
        summary = replay_pending_outbox(
            batch_size=options["batch_size"],
            stale_minutes=options["stale_minutes"],
        )
        self.stdout.write(
            f"Outbox replay: checked={summary['checked']} republished={summary['republished']} expired={summary['expired']}"
        )
