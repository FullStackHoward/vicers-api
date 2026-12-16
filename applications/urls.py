from django.urls import path

from . import views

urlpatterns = [
    path('sign-in/', views.SignInView.as_view(), name='applications-sign-in'),
    path('<slug:community>/form/', views.FormView.as_view(), name='applications-form'),
    path('<slug:community>/status/', views.StatusView.as_view(), name='applications-status'),
    path('<slug:community>/apply/', views.ApplyView.as_view(), name='applications-apply'),
    path('<slug:community>/withdraw/', views.WithdrawView.as_view(), name='applications-withdraw'),
]
