from django.db import models
from django.utils.translation import gettext_lazy as _


class PageView(models.Model):
    path = models.CharField(max_length=255, verbose_name=_("path"))
    date = models.DateField(verbose_name=_("date"))
    count = models.PositiveIntegerField(default=0, verbose_name=_("count"))
    last_visited = models.DateTimeField(auto_now=True, verbose_name=_("last visited"))

    class Meta:
        ordering = ["-date", "-count"]
        constraints = [
            models.UniqueConstraint(fields=["path", "date"], name="unique_path_per_day")
        ]
        verbose_name = _("page view")
        verbose_name_plural = _("page views")

    def __str__(self):
        return f"{self.path} ({self.count})"
