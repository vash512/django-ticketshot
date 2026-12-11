"""Model changes always ship with their migration."""
from importlib import import_module
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.db import connections
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TransactionTestCase


class MigrationsTests(SimpleTestCase):
    databases = {"default", "ticketshot"}

    def test_no_model_change_is_missing_a_migration(self):
        # Labels and choices count too: a project's `makemigrations` would
        # otherwise create a migration inside the installed package.
        out = StringIO()
        try:
            call_command("makemigrations", "ticketshot", check=True, dry_run=True, stdout=out)
        except SystemExit:
            self.fail("ticketshot has model changes without a migration:\n" + out.getvalue())


class PriorityMigrationTests(TransactionTestCase):
    """0003 keeps every project's tickets, and older servers can keep writing."""

    databases = {"default", "ticketshot"}
    before = [("ticketshot", "0002_english_labels")]
    after = [("ticketshot", "0003_priority_and_annotation_texts")]

    def setUp(self):
        self.executor = MigrationExecutor(connections["ticketshot"])
        self.executor.migrate(self.before)
        self.addCleanup(self.migrate_to_latest)

    def migrate_to_latest(self):
        executor = MigrationExecutor(connections["ticketshot"])
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes("ticketshot"))

    def test_tickets_of_two_projects_become_normal(self):
        old = self.executor.loader.project_state(self.before).apps.get_model("ticketshot", "Ticket")
        for project in ("silvia", "otro"):
            old.objects.using("ticketshot").create(project=project, number=1, note="x")
        executor = MigrationExecutor(connections["ticketshot"])
        executor.loader.build_graph()
        executor.migrate(self.after)
        new = executor.loader.project_state(self.after).apps.get_model("ticketshot", "Ticket")
        rows = new.objects.using("ticketshot").order_by("project").values_list("project", "priority")
        self.assertEqual(list(rows), [("otro", 2), ("silvia", 2)])

    def test_the_database_default_is_set_where_it_can_be_kept(self):
        step = import_module("ticketshot.migrations.0003_priority_and_annotation_texts")
        apps = self.executor.loader.project_state(self.after).apps
        for vendor, expected in (("postgresql", 1), ("mysql", 1), ("sqlite", 0)):
            with self.subTest(vendor=vendor):
                editor = mock.Mock(connection=mock.Mock(vendor=vendor), quote_name=lambda name: f'"{name}"')
                step.keep_older_servers_writing(apps, editor)
                self.assertEqual(editor.execute.call_count, expected)
                if expected:
                    editor.execute.assert_called_with(
                        'ALTER TABLE "ticketshot_ticket" ALTER COLUMN "priority" SET DEFAULT 2')
