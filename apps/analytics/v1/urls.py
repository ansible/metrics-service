"""v1 URL routes for the analytics API."""

from django.urls import path, re_path

from apps.analytics.v1 import views
from apps.analytics.v1.parquet import ParquetGenerationsView, ParquetRowsView

app_name = "analytics_v1"

urlpatterns = [
    path("", views.AnalyticsRootView.as_view(), name="root"),
    # Keep these routes and the Parquet routes before the one-segment
    # collection route because ``<group>/collect/`` would otherwise be
    # ambiguous with a collector named ``<group>.collect``. The Parquet
    # generations route must precede the two-segment rows route, which would
    # otherwise swallow ``parquet/generations/``.
    path("parquet/generations/", ParquetGenerationsView.as_view(), name="parquet-generations"),
    path("<str:collector>/parquet/<uuid:generation>/", ParquetRowsView.as_view(), name="parquet-rows"),
    re_path(
        r"^(?P<group>[^./]+)/(?P<collector>[^./]+)/collect/?$",
        views.CollectorCollectView.as_view(),
        name="collect_slash",
    ),
    re_path(
        r"^(?P<group>[^./]+)/(?P<collector>[^./]+)/?$",
        views.CollectorRowsView.as_view(),
        name="rows_slash",
    ),
    path("<str:collector>/collect/", views.CollectorCollectView.as_view(), name="collect"),
    path("<str:collector>/collect", views.CollectorCollectView.as_view(), name="collect_no_trailing"),
    path("<str:collector>/", views.CollectorRowsView.as_view(), name="rows"),
    path("<str:collector>", views.CollectorRowsView.as_view(), name="rows_no_trailing"),
]
