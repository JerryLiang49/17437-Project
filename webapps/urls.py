from django.contrib import admin
from django.urls import path, include
from lodgr import views

urlpatterns = [
    path('admin/', admin.site.urls),

    path('', views.home, name='home'),

    path('login/', views.login, name='login'),
    path('logout/', views.logout, name='logout'),

    path('oauth/', include('social_django.urls', namespace='social')),

    path('households/create/', views.createHousehold, name='household-create'),
    path('households/join/', views.join_household, name='household-join'),
    path('households/leave/', views.leave_household, name='household-leave'),
]
