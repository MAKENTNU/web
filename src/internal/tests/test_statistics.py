from datetime import timedelta
from http import HTTPStatus

from django.conf import settings
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from make_queue.models.machine import Machine, MachineType
from make_queue.models.reservation import Reservation
from users.models import User
from web.models import PageView

INTERNAL_CLIENT_DEFAULTS = {"SERVER_NAME": f"i.{settings.PARENT_HOST}"}

# Avoids `ManifestStaticFilesStorage` lookups that fail without a built manifest.
STATIC_STORAGE_OVERRIDE = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}


@override_settings(STORAGES=STATIC_STORAGE_OVERRIDE)
class StatisticsViewTestBase(TestCase):
    def setUp(self):
        self.printer_type = MachineType.objects.get(pk=1)
        self.sewing_type = MachineType.objects.get(pk=2)
        self.printer = Machine.objects.create(
            name="Printer A", machine_type=self.printer_type
        )
        self.sewing = Machine.objects.create(
            name="Sewing A", machine_type=self.sewing_type
        )

        self.user = User.objects.create_user("internal_user")
        self.user.add_perms("internal.is_internal")

        self.anon_client = Client(**INTERNAL_CLIENT_DEFAULTS)
        self.outsider_client = Client(**INTERNAL_CLIENT_DEFAULTS)
        outsider = User.objects.create_user("outsider")
        self.outsider_client.force_login(outsider)
        self.client = Client(**INTERNAL_CLIENT_DEFAULTS)
        self.client.force_login(self.user)

        self.url = "/statistics/"

    def make_reservation(self, machine, start, hours=1):
        # `bulk_create` skips `Reservation.save()` validation so we can plant
        # reservations at arbitrary timestamps (including in the past).
        Reservation.objects.bulk_create(
            [
                Reservation(
                    user=self.user,
                    machine=machine,
                    start_time=start,
                    end_time=start + timedelta(hours=hours),
                )
            ]
        )


class StatisticsPageAccessTests(StatisticsViewTestBase):
    def test_anonymous_user_redirected_or_denied(self):
        # Anonymous users cannot access the page.
        response = self.anon_client.get(self.url)
        self.assertIn(response.status_code, (HTTPStatus.FOUND, HTTPStatus.FORBIDDEN))

    def test_user_without_internal_perm_denied(self):
        # Logged-in users without `internal.is_internal` cannot access the page.
        response = self.outsider_client.get(self.url)
        self.assertIn(response.status_code, (HTTPStatus.FOUND, HTTPStatus.FORBIDDEN))

    def test_user_with_internal_perm_can_view(self):
        # Users with `internal.is_internal` get the page rendered with full context.
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertIn("machine_type_groups", response.context)
        self.assertIn("page_views", response.context)
        self.assertIn("time", response.context)

    def test_superuser_can_view(self):
        # Django superusers always pass `has_perm` checks.
        admin = User.objects.create_superuser("admin")
        admin_client = Client(**INTERNAL_CLIENT_DEFAULTS)
        admin_client.force_login(admin)
        response = admin_client.get(self.url)
        self.assertEqual(response.status_code, HTTPStatus.OK)


class StatisticsContextTests(StatisticsViewTestBase):
    def test_renders_each_machine_type_with_reservations(self):
        # Each machine type with at least one machine appears as its own section.
        now = timezone.now()
        self.make_reservation(self.printer, now - timedelta(days=2))
        response = self.client.get(self.url)
        groups = response.context["machine_type_groups"]
        slugs = [g["slug"] for g in groups]
        self.assertIn(f"mt-{self.printer_type.pk}", slugs)

    def test_special_reservations_excluded(self):
        # `special=True` reservations are filtered out so they don't inflate usage.
        now = timezone.now()
        Reservation.objects.bulk_create(
            [
                Reservation(
                    user=self.user,
                    machine=self.printer,
                    start_time=now,
                    end_time=now + timedelta(hours=1),
                    special=True,
                    special_text="x",
                )
            ]
        )
        response = self.client.get(self.url)
        printer_group = next(
            g
            for g in response.context["machine_type_groups"]
            if g["slug"] == f"mt-{self.printer_type.pk}"
        )
        self.assertEqual(printer_group["reservation_count"], 0)


class StatisticsFilterTests(StatisticsViewTestBase):
    def printer_group(self, response):
        slug = f"mt-{self.printer_type.pk}"
        return next(
            g for g in response.context["machine_type_groups"] if g["slug"] == slug
        )

    def test_range_week_excludes_older_reservations(self):
        # `range=week` keeps only reservations from the last 7 days.
        now = timezone.now()
        self.make_reservation(self.printer, now - timedelta(days=2))  # in range
        self.make_reservation(self.printer, now - timedelta(days=60))  # out of range

        response = self.client.get(self.url, {"range": "week"})
        self.assertEqual(self.printer_group(response)["reservation_count"], 1)

    def test_no_range_includes_everything(self):
        # Without a `range` param the page shows all time.
        now = timezone.now()
        self.make_reservation(self.printer, now - timedelta(days=2))
        self.make_reservation(self.printer, now - timedelta(days=60))

        response = self.client.get(self.url)
        self.assertEqual(self.printer_group(response)["reservation_count"], 2)

    def test_custom_range_with_from_and_to(self):
        # `range=custom` restricts to the interval given by `from` and `to`.
        now = timezone.now()
        self.make_reservation(self.printer, now - timedelta(days=10))  # in range
        self.make_reservation(self.printer, now - timedelta(days=30))  # out of range

        response = self.client.get(
            self.url,
            {
                "range": "custom",
                "from": (now - timedelta(days=15)).date().isoformat(),
                "to": (now - timedelta(days=5)).date().isoformat(),
            },
        )
        self.assertEqual(self.printer_group(response)["reservation_count"], 1)

    def test_range_applies_to_every_machine_type(self):
        # One range covers the whole page, not one section at a time.
        now = timezone.now()
        self.make_reservation(self.printer, now - timedelta(days=60))
        self.make_reservation(self.sewing, now - timedelta(days=60))

        response = self.client.get(self.url, {"range": "week"})
        groups = {g["slug"]: g for g in response.context["machine_type_groups"]}
        self.assertEqual(groups[f"mt-{self.printer_type.pk}"]["reservation_count"], 0)
        self.assertEqual(groups[f"mt-{self.sewing_type.pk}"]["reservation_count"], 0)

    def test_selected_range_is_passed_back_to_the_template(self):
        # So that the form keeps showing what the user picked.
        response = self.client.get(self.url, {"range": "month"})
        self.assertEqual(response.context["selected_range"], "month")


class StatisticsHourOfDayTests(StatisticsViewTestBase):
    def test_reservation_counted_in_local_hour(self):
        # The database stores UTC, but the chart shows Norwegian hours.
        start = timezone.localtime(timezone.now()).replace(
            hour=14, minute=0, second=0, microsecond=0
        ) - timedelta(days=1)
        self.make_reservation(self.printer, start, hours=1)

        distribution = self.client.get(self.url).context["time"]
        self.assertEqual(distribution[14], 1.0)
        self.assertEqual(distribution[13], 0)


class StatisticsPageViewsTests(StatisticsViewTestBase):
    def test_page_view_context_has_counts(self):
        # Site-traffic context aggregates `PageView` totals
        today = timezone.localdate()
        PageView.objects.create(path="/x/", date=today, count=5)
        PageView.objects.create(path="/y/", date=today, count=3)
        PageView.objects.create(path="/x/", date=today - timedelta(days=1), count=4)

        response = self.client.get(self.url)
        page_views = response.context["page_views"]
        self.assertEqual(len(page_views["top_pages"]), 2)
        self.assertEqual(page_views["total_visits"], 12)
        self.assertEqual(page_views["visits_today"], 8)
        self.assertEqual(page_views["top_pages"][0]["path"], "/x/")
