from django.urls import path

from . import views

urlpatterns = [
    # Staff
    path("admin/dashboard/", views.DashboardView.as_view()),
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
    path("admin/tickets/", views.TicketListView.as_view()),
    path("admin/tickets/<str:ticket_id>/", views.TicketDetailView.as_view()),
    path("admin/tickets/<str:ticket_id>/reply/", views.TicketReplyView.as_view()),
    path("admin/content-reports/", views.ContentReportListView.as_view()),
    path("admin/content-reports/<int:report_id>/", views.ContentReportDetailView.as_view()),
    path(
        "admin/content-reports/<int:report_id>/decision/",
        views.ContentReportDecisionView.as_view(),
    ),
    path("admin/flags/", views.AccountFlagListView.as_view()),
    path("admin/flags/<int:flag_id>/", views.AccountFlagDetailView.as_view()),
    path("admin/flags/<int:flag_id>/decision/", views.AccountFlagDecisionView.as_view()),
    path("admin/groups/disabled/", views.DisabledGroupListView.as_view()),
    path("admin/groups/<uuid:group_id>/restore/", views.RestoreGroupView.as_view()),
    path("admin/app-settings/", views.AppSettingsView.as_view()),
    path("admin/announcements/", views.AnnouncementListView.as_view()),
    path("admin/announcements/<int:announcement_id>/", views.AnnouncementDetailView.as_view()),
    path(
        "admin/announcements/<int:announcement_id>/cancel/",
        views.AnnouncementCancelView.as_view(),
    ),
    path("admin/pops/media/", views.AdminPopMediaListView.as_view()),
    path("admin/pops/media/<int:media_id>/", views.AdminPopMediaDetailView.as_view()),
    path("admin/pops/media/<int:media_id>/file/", views.AdminPopMediaFileView.as_view()),
    # Mobile app
    path("pops/media/", views.PopMediaListView.as_view()),
    path("app/config/", views.AppConfigView.as_view()),
    path("groups/<uuid:group_id>/report/", views.ReportGroupView.as_view()),
    path("status/<str:status_id>/report/", views.ReportStatusView.as_view()),
    path("help/tickets/", views.MyTicketsView.as_view()),
    path("help/tickets/<str:ticket_id>/", views.MyTicketView.as_view()),
    path("bans/send-otp/", views.BanSendOTPView.as_view()),
    path("bans/status/", views.BanStatusView.as_view()),
    path("bans/appeal/", views.BanAppealView.as_view()),
    path("reports/<uuid:report_id>/evidence/", views.ReportEvidenceView.as_view()),
]
