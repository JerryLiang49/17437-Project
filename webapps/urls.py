from django.contrib import admin
from django.urls import path, include
from lodgr import views

urlpatterns = [
    path('admin/', admin.site.urls),

    # App pages
    path('', views.home, name='home'),
    path('login/', views.login, name='login'),
    path('logout/', views.logout, name='logout'),

    # OAuth (social-auth)
    path('oauth/', include('social_django.urls', namespace='social')),

    # Household actions
    path('households/create/', views.createHousehold, name='household-create'),
    path('households/join/', views.join_household, name='household-join'),
    path('households/leave/', views.leave_household, name='household-leave'),
    path('households/members/<int:user_id>/remove/', views.remove_member, name='household-member-remove'),

    # ===== Chores =====
    path('chores/', views.chores, name='chores'),
    path('chores/create/', views.chore_create, name='chore-create'),
    path('chores/<int:chore_id>/toggle/', views.chore_toggle_done, name='chore-toggle'),
    path('chores/<int:chore_id>/delete/', views.chore_delete, name='chore-delete'),
    path('chores/assign/', views.chore_assign, name='chore-assign'),

    # ===== Expenses =====
    path('expenses/', views.expenses, name='expenses'),
    path('expenses/create/', views.expense_create, name='expense-create'),
    path('expenses/<int:expense_id>/delete/', views.expense_delete, name='expense-delete'),
    path('expenses/share/<int:share_id>/toggle/', views.expense_share_toggle, name='expense-share-toggle'),

    # ===== Party / Events =====
    path('party/', views.party, name='party'),
    path('party/create/', views.event_create, name='event-create'),
    path('party/<int:event_id>/cancel/', views.event_cancel, name='event-cancel'),
    path('party/<int:event_id>/rsvp/<str:status>/', views.event_rsvp, name='event-rsvp'),
    path('party/calendar/create/', views.create_household_calendar, name='create-household-calendar'),

    # Payments (Stripe)
    path('expenses/share/<int:share_id>/checkout/', views.expense_share_checkout, name='expense-share-checkout'),
    path('stripe/webhook/', views.stripe_webhook, name='stripe-webhook'),
    path('stripe/success/', views.stripe_success, name='stripe-success'),
    path('stripe/cancel/', views.stripe_cancel, name='stripe-cancel'),
]

from django.conf import settings
from django.conf.urls.static import static
if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)