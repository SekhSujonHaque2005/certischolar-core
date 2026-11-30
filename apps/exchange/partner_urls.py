from django.urls import path

from . import disclosures, events, partners

urlpatterns = [
    path("clients/", partners.partner_clients, name="partner-clients"),
    path("clients/<uuid:partner_id>/", partners.partner_client, name="partner-client"),
    path("clients/<uuid:partner_id>/transition/", partners.partner_transition, name="partner-transition"),
    path("clients/<uuid:partner_id>/keys/", partners.partner_keys, name="partner-keys"),
    path("clients/<uuid:partner_id>/keys/<uuid:key_id>/", partners.partner_key, name="partner-key"),
    path("clients/<uuid:partner_id>/webhook-subscriptions/", events.subscriptions, name="partner-webhook-subscriptions"),
    path("clients/<uuid:partner_id>/webhook-subscriptions/<uuid:subscription_id>/", events.revoke_subscription,
         name="partner-webhook-subscription"),
    path("clients/<uuid:partner_id>/webhook-deliveries/", events.event_deliveries, name="partner-webhook-deliveries"),
    path("sandbox/events/", events.pending_events, name="partner-sandbox-events"),
    path("sandbox/events/<uuid:event_id>/deliver/", events.deliver_event, name="partner-sandbox-event-delivery"),
    path("sandbox/events/<uuid:event_id>/ack/", events.acknowledge_event, name="partner-sandbox-event-ack"),
    path("sandbox/referrals/", disclosures.sandbox_referrals, name="partner-sandbox-referrals"),
    path("sandbox/referrals/<uuid:referral_id>/disclosure/", disclosures.sandbox_disclose, name="partner-sandbox-disclosure"),
    path("sandbox/referrals/<uuid:referral_id>/status/", disclosures.sandbox_status, name="partner-sandbox-status"),
]
