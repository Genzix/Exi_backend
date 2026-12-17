from django.urls import path, re_path

from . import views

urlpatterns = [
    # Server to server (Authorization: Integration <api key>)
    path('users/', views.UsersView.as_view()),
    path('calls/', views.CallsView.as_view()),
    path('calls/<uuid:call_id>/', views.CallDetailView.as_view()),
    path('calls/<uuid:call_id>/end/', views.CallEndView.as_view()),
    path('calls/<uuid:call_id>/participant-token/', views.ParticipantTokenView.as_view()),
    re_path(r'^calls/(?P<call_id>[0-9a-f-]{36})/recording/(?P<action>start|stop)/$', views.RecordingView.as_view()),
    re_path(r'^calls/(?P<call_id>[0-9a-f-]{36})/transcript/(?P<action>start|stop)/$', views.TranscriptView.as_view()),
    path('calls/<uuid:call_id>/recordings/<uuid:recording_id>/', views.RecordingDetailView.as_view()),
    # One person's app (Authorization: Participant <token>)
    path('participant/join/', views.JoinView.as_view()),
    path('participant/livekit-token/', views.LiveKitTokenView.as_view()),
    path('participant/call/', views.StateView.as_view()),
    path('participant/heartbeat/', views.StateView.as_view()),
    path('participant/leave/', views.LeaveView.as_view()),
    path('participant/decline/', views.DeclineView.as_view()),
    path('participant/captions/', views.CaptionView.as_view()),
]
