"""Compatibility command for a single manual dispatcherd scheduling tick."""

import logging

from django.core.management.base import BaseCommand

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    """Run the same scheduling scan as the dispatcherd producer, once."""

    help = "Run one scheduling scan and exit. For continuous scheduling use run_dispatcherd."

    def add_arguments(self, parser) -> None:
        """Accept legacy scheduler arguments for old launch scripts."""
        parser.add_argument("--log-level", default="INFO")
        parser.add_argument("--check-interval", type=int, help="Deprecated and ignored")

    def handle(self, *args, **options) -> None:
        """Run one scan without starting a scheduler process."""
        from apps.tasks.tasks_system import process_due_tasks

        logger.warning("run_task_scheduler is now one-shot; run_dispatcherd schedules tasks automatically")
        process_due_tasks()
