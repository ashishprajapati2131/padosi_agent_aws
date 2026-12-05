"""Admin routes served by views/ai_agents.py."""
from django.urls import path

from ..views.ai_agents import (
    ai_agents_action,
    ai_agents_assign,
    ai_agents_detail,
    ai_agents_grant,
    ai_agents_index,
    ai_agents_mailbox,
    ai_agents_order_verify,
    ai_agents_sales_config,
    ai_agents_settings_save,
    ai_agents_sync,
    ai_agents_whatsapp,
    ai_agents_whatsapp_assistant,
)

urlpatterns = [
    path("admin/ai-agents/",                            ai_agents_index,         name="admin_ai_agents"),
    path("admin/ai-agents/assign/",                     ai_agents_assign,        name="admin_ai_agents_assign"),
    path("admin/ai-agents/grant/",                      ai_agents_grant,         name="admin_ai_agents_grant"),
    path("admin/ai-agents/sync/",                       ai_agents_sync,          name="admin_ai_agents_sync"),
    path("admin/ai-agents/settings/",                   ai_agents_settings_save, name="admin_ai_agents_settings_save"),
    path("admin/ai-agents/orders/<int:order_id>/verify/", ai_agents_order_verify, name="admin_ai_agents_order_verify"),
    path("admin/ai-agents/<int:hire_id>/",              ai_agents_detail,        name="admin_ai_agents_detail"),
    path("admin/ai-agents/<int:hire_id>/action/",       ai_agents_action,        name="admin_ai_agents_action"),
    path("admin/ai-agents/<int:hire_id>/sales-config/", ai_agents_sales_config,  name="admin_ai_agents_sales_config"),
    path("admin/ai-agents/<int:hire_id>/whatsapp/",     ai_agents_whatsapp,      name="admin_ai_agents_whatsapp"),
    path("admin/ai-agents/<int:hire_id>/whatsapp-assistant/", ai_agents_whatsapp_assistant, name="admin_ai_agents_whatsapp_assistant"),
    path("admin/ai-agents/<int:hire_id>/mailbox/",      ai_agents_mailbox,       name="admin_ai_agents_mailbox"),
]
