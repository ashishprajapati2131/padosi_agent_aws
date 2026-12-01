"""Admin routes served by views/qr_links.py (dynamic QR links)."""
from django.urls import path

from ..views.qr_links import (
    qr_link_open,
    qr_links_delete,
    qr_links_index,
    qr_links_save,
    qr_links_toggle,
)

urlpatterns = [
    path("admin/qr-links/", qr_links_index, name="admin_qr_links_index"),
    path("admin/qr-links/save/", qr_links_save, name="admin_qr_links_save"),
    path("admin/qr-links/<int:id>/toggle/", qr_links_toggle, name="admin_qr_links_toggle"),
    path("admin/qr-links/<int:id>/delete/", qr_links_delete, name="admin_qr_links_delete"),
    path("go/<str:code>/", qr_link_open, name="qr_link_open"),
]
