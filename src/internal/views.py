from abc import ABC
from collections import defaultdict
from datetime import datetime, timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import PermissionRequiredMixin, UserPassesTestMixin
from django.db import transaction
from django.db.models import Prefetch, Sum
from django.db.models.functions import Lower
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.translation import gettext_lazy as _
from django.views.generic import (
    CreateView,
    DeleteView,
    ListView,
    TemplateView,
    UpdateView,
    View,
)
from django.views.generic.detail import SingleObjectMixin

from contentbox.views import ContentBoxDetailView, ContentBoxUpdateView
from internal.forms import (
    AddMemberForm,
    ChangeMemberForm,
    GuidanceHourForm,
    MemberQuitForm,
    MemberRetireForm,
    MemberStatusForm,
    QuoteForm,
    RestrictedChangeMemberForm,
    SecretsForm,
    SystemAccessValueForm,
)
from internal.models import GuidanceHour, Member, Quote, Secret, SystemAccess
from make_queue.models.course import Printer3DCourse
from make_queue.models.machine import Machine, MachineType
from make_queue.models.reservation import Reservation
from util.view_utils import (
    CustomFieldsetFormMixin,
    PreventGetRequestsMixin,
    UTF8JsonResponse,
)
from web.models import PageView


class InternalContentBoxDetailView(ContentBoxDetailView):
    extra_context = {
        "base_template": "internal/base.html",
    }

    change_perms = ContentBoxDetailView.change_perms + (
        "contentbox.change_internal_contentbox",
    )


class HomeView(InternalContentBoxDetailView):
    template_name = "internal/home.html"


class StatisticsView(TemplateView):
    """The internal statistics page."""

    TOP_PAGES_LIMIT = 10
    RANGE_PRESETS = {"week": 7, "month": 30, "year": 365}

    template_name = "internal/statistics.html"

    def get_range(self):
        """
        The time range the whole page is filtered by, read from the query
        string. `range` is week, month, year or custom; custom also reads the
        `from` and `to` dates. Returns (None, None) when nothing is selected,
        which means all time.
        """
        params = self.request.GET
        selected = params.get("range")
        now = timezone.now()

        if selected in self.RANGE_PRESETS:
            return now - timedelta(days=self.RANGE_PRESETS[selected]), now

        if selected == "custom":
            tz = timezone.get_current_timezone()
            from_date = parse_date(params.get("from") or "")
            to_date = parse_date(params.get("to") or "")
            start = (
                datetime.combine(from_date, datetime.min.time(), tzinfo=tz)
                if from_date
                else None
            )
            end = (
                datetime.combine(to_date, datetime.max.time(), tzinfo=tz)
                if to_date
                else None
            )
            return start, end

        return None, None

    def filtered_reservations(self, **extra):
        """
        The reservations the page counts: those inside the selected time
        range, leaving out special reservations and ones belonging to an
        event, so that the numbers show ordinary member usage.
        """
        qs = Reservation.objects.filter(special=False, event__isnull=True, **extra)
        start, end = self.get_range()
        if start:
            qs = qs.filter(start_time__gte=start)
        if end:
            qs = qs.filter(start_time__lte=end)
        return qs

    def get_time_distribution(self):
        """
        For each hour of the day, the average number of reservations that were
        active during that hour. Walks through every reservation, counts the
        hours it covers, and divides by the number of days that had any
        reservations at all.
        """
        counts_per_hour = [0] * 24
        days_seen = set()
        for r in self.filtered_reservations().values("start_time", "end_time"):
            # The database stores UTC; the chart should show Norwegian hours
            start = timezone.localtime(r["start_time"]).replace(
                minute=0, second=0, microsecond=0
            )
            end = timezone.localtime(r["end_time"])
            hour = start
            while hour < end:
                counts_per_hour[hour.hour] += 1
                days_seen.add(hour.date())
                hour += timedelta(hours=1)
        n_days = len(days_seen) or 1
        return {h: round(counts_per_hour[h] / n_days, 2) for h in range(24)}

    def get_machine_type_stats(self):
        """
        One entry per machine type that has machines, with the totals and the
        per-machine numbers the charts are drawn from.
        """
        groups = []
        for machine_type in MachineType.objects.order_by("priority"):
            machines = list(
                Machine.objects.filter(machine_type=machine_type).order_by(
                    Lower("name")
                )
            )
            if not machines:
                continue

            # Fetched in one query and grouped here, rather than one query per machine
            reservations_by_machine_pk = defaultdict(list)
            for r in self.filtered_reservations(
                machine__machine_type=machine_type
            ).values("start_time", "end_time", "machine_id"):
                reservations_by_machine_pk[r["machine_id"]].append(
                    (r["start_time"], r["end_time"])
                )

            per_machine = []
            for machine in machines:
                reservations = reservations_by_machine_pk.get(machine.pk, [])
                hours = (
                    sum((end - start).total_seconds() for start, end in reservations)
                    / 3600
                )
                per_machine.append(
                    {
                        "pk": machine.pk,
                        "name": machine.name,
                        "hours": round(hours, 1),
                        "count": len(reservations),
                    }
                )

            # Shown even when empty in the selected range, so the section header
            # does not disappear when someone picks a short time range
            groups.append(
                {
                    "name": str(machine_type.name),
                    "slug": f"mt-{machine_type.pk}",
                    "total_hours": [
                        {"pk": d["pk"], "name": d["name"], "len": d["hours"]}
                        for d in per_machine
                    ],
                    "counts": [
                        {
                            "pk": d["pk"],
                            "name": d["name"],
                            "number_of_reservations": d["count"],
                        }
                        for d in per_machine
                    ],
                    "reservation_count": sum(d["count"] for d in per_machine),
                    "total_hours_sum": round(sum(d["hours"] for d in per_machine), 1),
                }
            )
        return groups

    def get_page_view_stats(self):
        """
        Site traffic: how many page views there have been today, how many in
        total, and the most visited paths. Each path has one row per day, so
        the totals are sums rather than single values.
        """
        qs = PageView.objects.all()
        total = qs.aggregate(total=Sum("count"))["total"] or 0
        today = (
            qs.filter(date=timezone.localdate()).aggregate(total=Sum("count"))["total"]
            or 0
        )
        top = list(
            qs.values("path")
            .annotate(count=Sum("count"))
            .order_by("-count")[: self.TOP_PAGES_LIMIT]
        )
        return {
            "visits_today": today,
            "total_visits": total,
            "top_pages": top,
        }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        params = self.request.GET
        context.update(
            {
                "machine_type_groups": self.get_machine_type_stats(),
                "time": self.get_time_distribution(),
                "page_views": self.get_page_view_stats(),
                "selected_range": params.get("range") or "all",
                "custom_from": params.get("from", ""),
                "custom_to": params.get("to", ""),
            }
        )
        return context


class CommitteeBulletinBoardView(InternalContentBoxDetailView):
    template_name = "internal/committee_bulletin_board.html"


class InternalContentBoxUpdateView(ContentBoxUpdateView):
    permission_required = ("contentbox.change_internal_contentbox",)
    raise_exception = True

    base_template = "internal/base.html"

    def get_form_kwargs(self):
        return {
            **super().get_form_kwargs(),
            "single_language": settings.LANGUAGE_CODE,
        }


class MemberListView(ListView):
    model = Member
    queryset = Member.objects.select_related("user").prefetch_related(
        "committees__group", "system_accesses"
    )
    template_name = "internal/member_list.html"
    context_object_name = "members"

    def get_context_data(self, **kwargs):
        context_data = super().get_context_data(**kwargs)

        context_data["StatusAction"] = MemberStatusForm.StatusAction
        if pk := self.kwargs.get("pk"):
            context_data["selected_member"] = get_object_or_404(Member, pk=pk)
        return context_data


class MemberFormMixin(CustomFieldsetFormMixin, ABC):
    model = Member

    base_template = "internal/base.html"
    narrow = False
    centered_title = False
    back_button_text = _("Member list")


class MemberCreateView(PermissionRequiredMixin, MemberFormMixin, CreateView):
    permission_required = ("internal.add_member",)
    form_class = AddMemberForm
    template_name = "internal/member_create.html"

    form_title = _("Add New Member")
    back_button_link = reverse_lazy("member_list")
    save_button_text = _("Add")
    custom_fieldsets = [
        {"fields": ("user", "date_joined"), "layout_class": "ui two fields"},
        {"fields": ("committees",)},
    ]

    def get_success_url(self):
        return reverse("member_update", args=(self.object.pk,))

    def form_valid(self, form):
        user = form.cleaned_data["user"]
        registration = Printer3DCourse.objects.filter(username=user.username)
        if registration.exists():
            registration = registration.first()
            user.card_number = registration.card_number
            registration.user = user
            registration.save()
            user.save()
        return super().form_valid(form)


class MemberUpdateView(PermissionRequiredMixin, MemberFormMixin, UpdateView):
    def has_permission(self):
        return self.request.user == self.get_object().user or self.user_has_edit_perm()

    def user_has_edit_perm(self):
        return self.request.user.has_perm("internal.can_edit_group_membership")

    def get_form_class(self):
        if not self.user_has_edit_perm():
            return RestrictedChangeMemberForm
        return ChangeMemberForm

    def get_form_title(self):
        full_name = self.get_object().user.get_full_name()
        return _("Change Information for {full_name}").format(full_name=full_name)

    def get_back_button_link(self):
        return self.get_success_url()

    def get_custom_fieldsets(self):
        full_form = self.user_has_edit_perm()
        return [
            {
                "fields": ("contact_email", "phone_number"),
                "layout_class": "ui two fields",
            },
            {
                "fields": ("google_email", "MAKE_email" if full_form else None),
                "layout_class": "ui two fields",
            },
            {
                "fields": ("study_program", "ntnu_starting_semester"),
                "layout_class": "ui two fields",
            },
            {"fields": ("card_number",), "layout_class": "ui two fields"},
            {"heading": _("Extra information"), "icon_class": "info circle"},
            {
                "fields": ("github_username", "discord_username"),
                "layout_class": "ui two fields",
            },
            {"fields": ("minecraft_username",), "layout_class": "ui two fields"},
            *(
                [
                    {"heading": _("Membership information"), "icon_class": "group"},
                    {"fields": ("committees", "role"), "layout_class": "ui two fields"},
                    {"fields": ("comment",)},
                    {
                        "fields": ("guidance_exemption", "active", "honorary"),
                        "layout_class": "ui three fields",
                    },
                ]
                if full_form
                else []
            ),
        ]

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        if self.object.user:
            kwargs["initial"]["card_number"] = self.object.user.card_number
        return kwargs

    def get_success_url(self):
        return self.object.get_absolute_url()


class MemberRetireView(PermissionRequiredMixin, CustomFieldsetFormMixin, UpdateView):
    permission_required = ("internal.can_edit_group_membership",)
    model = Member
    form_class = MemberRetireForm
    template_name = "internal/member_retire.html"

    base_template = "internal/base.html"
    narrow = False
    centered_title = False
    back_button_text = _("Member list")
    save_button_text = _("Set retired")
    custom_fieldsets = [
        {"fields": ("date_quit_or_retired",), "layout_class": "ui two fields"},
    ]

    def get_form_title(self):
        return _("Set member {name} as retired").format(
            name=self.object.user.get_full_name(),
        )

    def get_back_button_link(self):
        return self.get_success_url()

    def get_success_url(self):
        return self.object.get_absolute_url()


class MemberQuitView(MemberRetireView):
    form_class = MemberQuitForm
    template_name = "internal/member_quit.html"

    save_button_text = _("Set quit")
    custom_fieldsets = [
        {
            "fields": ("date_quit_or_retired", "reason_quit"),
            "layout_class": "ui two fields",
        },
    ]

    def get_form_title(self):
        return _("Set member {name} as quit").format(
            name=self.object.user.get_full_name(),
        )


class MemberStatusUpdateView(
    PermissionRequiredMixin, PreventGetRequestsMixin, UpdateView
):
    permission_required = ("internal.can_edit_group_membership",)
    model = Member
    form_class = MemberStatusForm

    def form_invalid(self, form):
        if "__all__" in form.errors:
            for error in form.errors["__all__"].data:
                if error.code == "warning_message":
                    messages.add_message(self.request, messages.WARNING, error.message)
        return HttpResponseRedirect(self.get_success_url())

    def get_success_url(self):
        return self.object.get_absolute_url()


class SystemAccessUpdateView(
    PermissionRequiredMixin, PreventGetRequestsMixin, UpdateView
):
    model = SystemAccess
    pk_url_kwarg = "system_access_pk"
    form_class = SystemAccessValueForm

    def get_queryset(self):
        return get_object_or_404(Member, pk=self.kwargs["pk"]).system_accesses

    def has_permission(self):
        system_access: SystemAccess = self.get_object()
        return system_access.should_be_changed() and (
            self.request.user == system_access.member.user
            or self.request.user.has_perm("internal.change_systemaccess")
        )

    def get_success_url(self):
        return self.object.member.get_absolute_url()


class SecretListView(ListView):
    model = Secret
    template_name = "internal/secret_list.html"
    context_object_name = "secrets"
    extra_context = {
        "secrets_shown_seconds": 10,
        "secrets_shown_delayed_seconds": 30,
    }

    def get_queryset(self):
        return Secret.objects.visible_to(self.request.user).default_order_by()


class SecretFormMixin(CustomFieldsetFormMixin, ABC):
    model = Secret
    form_class = SecretsForm
    template_name = "internal/secret_form.html"
    success_url = reverse_lazy("secret_list")

    base_template = "internal/base.html"
    back_button_link = success_url
    back_button_text = _("Secrets list")


class SecretCreateView(PermissionRequiredMixin, SecretFormMixin, CreateView):
    permission_required = ("internal.add_secret",)

    form_title = _("Add Secret")
    save_button_text = _("Add")


class ExistingSecretPermissionRequiredMixin(
    PermissionRequiredMixin, SingleObjectMixin, ABC
):
    def get_permission_required(self):
        return self.permission_required + self.get_object().extra_view_perms_str_tuple


class SecretUpdateView(
    ExistingSecretPermissionRequiredMixin, SecretFormMixin, UpdateView
):
    permission_required = ("internal.change_secret",)

    form_title = _("Change Secret")


class SecretDeleteView(
    ExistingSecretPermissionRequiredMixin, PreventGetRequestsMixin, DeleteView
):
    permission_required = ("internal.delete_secret",)
    model = Secret
    success_url = reverse_lazy("secret_list")


class QuoteListView(ListView):
    model = Quote
    template_name = "internal/quote_list.html"
    context_object_name = "quotes"
    queryset = Quote.objects.order_by("-date").select_related("author")


class QuoteFormMixin(CustomFieldsetFormMixin, ABC):
    model = Quote
    form_class = QuoteForm
    success_url = reverse_lazy("quote_list")

    base_template = "internal/base.html"
    back_button_link = success_url
    back_button_text = _("Quotes page")


class QuoteCreateView(PermissionRequiredMixin, QuoteFormMixin, CreateView):
    permission_required = ("internal.add_quote",)
    initial = {
        "date": timezone.localdate,
    }

    form_title = _("Add Quote")
    save_button_text = _("Add")

    def form_valid(self, form):
        form.instance.author = self.request.user
        return super().form_valid(form)


class QuoteUpdateView(PermissionRequiredMixin, QuoteFormMixin, UpdateView):
    form_title = _("Change Quote")

    def has_permission(self):
        return (
            self.request.user.has_perm("internal.change_quote")
            or self.request.user == self.get_object().author
        )


class QuoteDeleteView(PermissionRequiredMixin, PreventGetRequestsMixin, DeleteView):
    model = Quote
    success_url = reverse_lazy("quote_list")

    def has_permission(self):
        return (
            self.request.user.has_perm("internal.delete_quote")
            or self.request.user == self.get_object().author
        )


class GuidanceHourView(ListView):
    model = GuidanceHour
    template_name = "internal/guidance_hour.html"
    context_object_name = "slots"

    def get_queryset(self):
        return GuidanceHour.objects.prefetch_related(
            Prefetch(
                "members",
                queryset=Member.objects.select_related("user").prefetch_related(
                    "committees__group"
                ),
                to_attr="all_members",
            )
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        current_guidance_members = []
        current_guidance_member_ids = set()
        current_weekday = timezone.localdate().weekday()
        current_time = timezone.localtime().time()

        all_slots = list(context["slots"])

        for slot in all_slots:
            if (
                slot.weekday == current_weekday
                and slot.from_time <= current_time < slot.to_time
            ):
                for member in slot.all_members:
                    if member.pk not in current_guidance_member_ids:
                        current_guidance_member_ids.add(member.pk)
                        current_guidance_members.append(member)

        context["current_guidance_members"] = current_guidance_members

        weekday_order = [weekday for weekday, _label in GuidanceHour.WEEKDAYS]
        weekday_labels = {weekday: label for weekday, label in GuidanceHour.WEEKDAYS}
        slots_by_weekday_and_time = {
            (slot.weekday, slot.from_time, slot.to_time): slot for slot in all_slots
        }
        time_ranges = sorted({(slot.from_time, slot.to_time) for slot in all_slots})

        matrix_rows = []
        for from_time, to_time in time_ranges:
            matrix_rows.append(
                {
                    "from_time": from_time,
                    "to_time": to_time,
                    "slots": [
                        slots_by_weekday_and_time.get((weekday, from_time, to_time))
                        for weekday in weekday_order
                    ],
                }
            )

        context["weekday_columns"] = [
            {"label": weekday_labels[weekday]} for weekday in weekday_order
        ]
        context["matrix_rows"] = matrix_rows

        try:
            current_member = self.request.user.member
        except Member.DoesNotExist:
            current_member = None
        context["current_member"] = current_member
        context["current_member_slots"] = [
            slot for slot in all_slots if current_member in slot.all_members
        ]

        if self.request.user.has_perm(
            "internal.add_guidancehour"
        ) or self.request.user.has_perm("internal.change_guidancehour"):
            context["unassigned_members"] = (
                Member.objects.filter(
                    active=True,
                    quit=False,
                    retired=False,
                    guidance_exemption=False,
                    user__isnull=False,
                    guidance_hour__isnull=True,
                )
                .select_related("user")
                .order_by("user__first_name", "user__last_name")
            )

        return context


class APIGuidanceHourNotesView(View):
    def get_edit_error(self, request, slot):
        try:
            member = Member.objects.get(user=request.user)
        except Member.DoesNotExist:
            return _("You need to be booked to this slot to edit comments.")

        if not slot.members.filter(pk=member.pk).exists():
            return _("Only booked members can edit comments for this slot.")

        return None

    def get(self, request, pk):
        slot = get_object_or_404(GuidanceHour, pk=pk)
        return UTF8JsonResponse({"notes": slot.notes})

    def post(self, request, pk):
        slot = get_object_or_404(GuidanceHour, pk=pk)
        error_message = self.get_edit_error(request, slot)
        if error_message:
            return UTF8JsonResponse(
                {"error": "forbidden", "message": error_message},
                status=403,
            )
        notes = request.POST.get("notes", "")
        if len(notes) > GuidanceHour.MAX_NOTES_LENGTH:
            return UTF8JsonResponse(
                {
                    "error": "notes_too_long",
                    "message": _(
                        "Comment is too long (maximum %(max_length)s characters)."
                    )
                    % {"max_length": GuidanceHour.MAX_NOTES_LENGTH},
                },
                status=400,
            )
        slot.notes = notes
        slot.save(update_fields=["notes"])
        return UTF8JsonResponse({"notes": slot.notes})


class GuidanceHourBookView(PreventGetRequestsMixin, View):
    def post(self, request, pk):
        try:
            member = Member.objects.get(user=request.user)
        except Member.DoesNotExist:
            messages.error(request, _("You need to be a member to book."))
            return redirect("guidance_hour")
        with transaction.atomic():
            slot = get_object_or_404(GuidanceHour.objects.select_for_update(), pk=pk)
            if slot.is_full():
                messages.error(request, _("This guidance slot is already full."))
                return redirect("guidance_hour")
            slot.members.add(member)
        return redirect("guidance_hour")


class GuidanceHourCancelView(PreventGetRequestsMixin, View):
    def post(self, request, pk):
        slot = get_object_or_404(GuidanceHour, pk=pk)
        member = get_object_or_404(Member, user=request.user)
        slot.members.remove(member)
        return redirect("guidance_hour")


class GuidanceHourClearView(UserPassesTestMixin, PreventGetRequestsMixin, View):
    raise_exception = True

    def test_func(self):
        return self.request.user.is_superuser

    def post(self, request):
        with transaction.atomic():
            GuidanceHour.members.through.objects.all().delete()
            GuidanceHour.objects.update(notes="")
        messages.success(
            request,
            _("All guidance hour bookings and comments have been cleared."),
        )
        return redirect("guidance_hour")


class GuidanceHourFormMixin(CustomFieldsetFormMixin, ABC):
    model = GuidanceHour
    form_class = GuidanceHourForm
    template_name = "internal/add_guidance_hour_slot.html"
    success_url = reverse_lazy("guidance_hour")

    base_template = "internal/base.html"
    back_button_link = success_url
    back_button_text = _("Guidance hours")


class GuidanceHourAddView(PermissionRequiredMixin, GuidanceHourFormMixin, CreateView):
    permission_required = ("internal.add_guidancehour",)

    form_title = _("Add Guidance Hour Slot")
    save_button_text = _("Add")


class GuidanceHourUpdateView(
    PermissionRequiredMixin, GuidanceHourFormMixin, UpdateView
):
    permission_required = ("internal.change_guidancehour",)

    form_title = _("Update Guidance Hour Slot")
    save_button_text = _("Update")


class GuidanceHourDeleteView(
    PermissionRequiredMixin, PreventGetRequestsMixin, DeleteView
):
    permission_required = ("internal.delete_guidancehour",)
    model = GuidanceHour
    success_url = reverse_lazy("guidance_hour")
