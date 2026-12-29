from django.urls import path

from . import public_views, views

urlpatterns = [
    # Staff
    path("admin/users/<int:user_id>/devices/", views.UserDevicesView.as_view()),
    path("admin/users/<int:user_id>/bans/", views.UserBansView.as_view()),
    path("admin/users/<int:user_id>/warnings/", views.UserWarningsView.as_view()),
    path("admin/security-logs/", views.SecurityLogView.as_view()),
    path("admin/business/verifications/", views.BusinessVerificationListView.as_view()),
    path(
        "admin/business/verifications/<int:user_id>/",
        views.BusinessVerificationDetailView.as_view(),
    ),
    path("admin/appeals/", views.AppealListView.as_view()),
    path("admin/appeals/<int:appeal_id>/decision/", views.AppealDecisionView.as_view()),
    # Mobile app
    path("bans/send-otp/", public_views.BanSendOTPView.as_view()),
    path("bans/status/", public_views.BanStatusView.as_view()),
    path("bans/appeal/", public_views.BanAppealView.as_view()),
    path("reports/<uuid:report_id>/evidence/", public_views.ReportEvidenceView.as_view()),
]
