from django.urls import path, re_path
from django.views.generic import RedirectView
from .views import pages, seo, calculators
from .views.message_translate import translate_message


app_name = 'home'

urlpatterns = [
    # IndexNow key file; 404 unless the path matches settings.INDEXNOW_KEY.
    re_path(r'^(?P<key>[a-zA-Z0-9-]{8,128})\.txt$', seo.indexnow_key, name='indexnow_key'),
    path('favicon.ico',      pages.favicon,         name='favicon'),
    path('message-translate/', translate_message,   name='message_translate'),
    path('',                 pages.home,            name='home'),
    path('about/',           pages.about,           name='about'),
    path('faq/',             pages.faq,             name='faq'),
    path('contact/',         pages.contact,         name='contact'),
    path('contact/submit/',  pages.contact_submit,  name='contact_submit'),
    path('find-agents/',     pages.find_agents,     name='find_agents'),
    path('insurance-agents/', RedirectView.as_view(pattern_name='home:find_agents', permanent=True, query_string=True), name='insurance_agents_hub'),
    path('insurance-agents/<slug:city_slug>/', pages.city_agents_directory, name='city_agents_directory'),
    path('insurance-agents/<slug:city_slug>/<slug:category_slug>/', pages.city_agents_directory, name='city_category_agents_directory'),
    path('insurance-claim-assistance/<slug:city_slug>/', pages.city_agents_directory, {'service_slug': 'insurance-claim-assistance'}, name='city_claim_assistance'),
    path('insurance-renewal/<slug:city_slug>/', pages.city_agents_directory, {'service_slug': 'insurance-renewal'}, name='city_insurance_renewal'),
    path('find-agents/ai-picks/', pages.ai_picks_comparison, name='ai_picks_comparison'),
    path('find-agents/top-picks/', pages.hero_top_agents, name='hero_top_agents'),
    path('terms/',          pages.terms,          name='terms'),
    path('privacy/',        pages.privacy,        name='privacy'),
    path('privacy-policy/', RedirectView.as_view(pattern_name='home:privacy', permanent=True), name='privacy_policy_redirect'),
    path('insurance/api/pincode/fetch/<str:pincode>', pages.pincode_fetch, name='pincode_fetch'),
    path('api/pincode/check-agents/<str:pincode>', pages.check_pincode_agents, name='check_pincode_agents'),
    path('api/save-location/', pages.save_user_location, name='save_user_location'),
    path('check-pincode', pages.check_pincode, name='check_pincode'),
    path('marketing/', pages.marketing, name='marketing'),
    path('calculators/', calculators.hub, name='calculators'),
    path('calculators/<slug:slug>/', calculators.detail_or_category, name='calculator_detail'),
    # The health calculator is not live (404); send legacy links to the hub.
    path('calculator/', RedirectView.as_view(pattern_name='home:calculators', permanent=True), name='calculator'),
    path('coming-soon/', pages.coming_soon, name='coming_soon'),
    path('lic-agent/', pages.lic_event, name='lic_event'),
    path('cancellation-refund-policy/', pages.cancellation_refund_policy, name='cancellation_refund'),
    path('delete-account/', pages.delete_account, name='delete_account'),
    path('blacklisted-agents/', pages.blacklisted_agents, name='blacklisted_agents'),
    path('api/quick-lead-capture/', pages.quick_lead_capture, name='quick_lead_capture'),
    path('<slug:slug>/',     pages.custom_page,    name='custom_page'),
]
