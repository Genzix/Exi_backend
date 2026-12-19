from django.urls import path

from . import views

urlpatterns = [
    path('hub/', views.HubView.as_view()),
    path('digest/', views.DigestView.as_view()),
    path('items/', views.ItemsView.as_view()),
    path('items/<uuid:item_id>/', views.ItemView.as_view()),
    path('items/<uuid:item_id>/action/', views.ItemActionView.as_view()),
    path('controls/', views.ControlsView.as_view()),
    path('controls/chats/<uuid:chat_id>/', views.ChatControlView.as_view()),
    path('controls/muted/', views.MutedView.as_view()),
    path('controls/muted/<int:pref_id>/', views.MutedView.as_view()),
    path('contacts/', views.ContactsView.as_view()),
    path('contacts/<int:pk>/', views.ContactView.as_view()),
    path('data/', views.KnownDataView.as_view()),
]
