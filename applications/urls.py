from django.urls import path

from . import bot, views

urlpatterns = [
    path('bot/<slug:community>/applications/', bot.ApplicationListView.as_view(), name='applications-bot-list'),
    path('bot/people/', bot.PeopleView.as_view(), name='applications-bot-people'),
    path('bot/people/<int:discord_id>/waive/', bot.WaiveView.as_view(), name='applications-bot-waive'),
    path('bot/applications/<int:pk>/joined/', bot.JoinedView.as_view(), name='applications-bot-joined'),
    path('bot/applications/<int:pk>/posted/', bot.PostedView.as_view(), name='applications-bot-posted'),
    path('bot/applications/<int:pk>/post-removed/', bot.PostRemovedView.as_view(), name='applications-bot-post-removed'),
    path('bot/applications/<int:pk>/ask/', bot.AskView.as_view(), name='applications-bot-ask'),
    path('bot/applications/<int:pk>/decide/', bot.DecisionView.as_view(), name='applications-bot-decide'),
    path('bot/questions/<int:pk>/relayed/', bot.RelayedView.as_view(), name='applications-bot-relayed'),
    path('sign-in/', views.SignInView.as_view(), name='applications-sign-in'),
    path('<slug:community>/form/', views.FormView.as_view(), name='applications-form'),
    path('<slug:community>/status/', views.StatusView.as_view(), name='applications-status'),
    path('<slug:community>/apply/', views.ApplyView.as_view(), name='applications-apply'),
    path('<slug:community>/answer/', views.AnswerView.as_view(), name='applications-answer'),
    path('<slug:community>/withdraw/', views.WithdrawView.as_view(), name='applications-withdraw'),
]
