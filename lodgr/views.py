# lodgr/views.py
from __future__ import annotations

# --- Django / stdlib ---
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth import logout as auth_logout
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

# --- Google Calendar (party tab) ---
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request as GoogleRequest
from googleapiclient.discovery import build

# --- Payments (Stripe test mode) ---
import stripe

# --- App models ---
from lodgr.models import (
    Household,
    Membership,
    Chore,
    ChoreStatus,
    Expense,
    ExpenseShare,
    ShareStatus,
    Event,
    RSVP,
    RSVPStatus,
)

# =============================================================================
# Helpers
# =============================================================================

def _require_membership(request):
    """Return (membership, household) or (None, None) with a user-facing message."""
    mem = (
        Membership.objects.select_related("household")
        .filter(user=request.user)
        .first()
    )
    if not mem:
        messages.error(request, "Join or create a household to use this page.")
        return None, None
    return mem, mem.household


# ---------------- Google Calendar helper set ----------------

def _get_google_credentials(user):
    """
    Load/refresh OAuth credentials for Google APIs.
    Returns (creds, needs_connect, error_msg).
    """
    try:
        sa = user.social_auth.get(provider="google-oauth2")
    except Exception:
        return None, True, "Please connect your Google account first."

    data = sa.extra_data or {}
    access_token = data.get("access_token")
    refresh_token = data.get("refresh_token")

    if not access_token:
        return None, True, "No Google access token found."

    creds = Credentials(
        token=access_token,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=data.get("client_id"),
        client_secret=data.get("client_secret"),
        scopes=[
            "openid",
            "email",
            "profile",
            "https://www.googleapis.com/auth/calendar",  # full calendar access
        ],
    )

    try:
        if creds.expired and creds.refresh_token:
            creds.refresh(GoogleRequest())
            data.update({
                "access_token": creds.token,
                "expires": int(creds.expiry.timestamp()) if creds.expiry else data.get("expires"),
            })
            sa.extra_data = data
            sa.save(update_fields=["extra_data"])
    except Exception as e:
        return None, True, f"Failed to refresh Google token: {e}"

    return creds, False, None


def _create_household_calendar(user, household_name):
    """
    Create a shared Google Calendar for a household.
    Returns (calendar_id, embed_url, error_msg).
    """
    creds, needs_connect, error = _get_google_credentials(user)
    if needs_connect or error:
        return None, None, error or "Need to connect Google account"

    try:
        service = build("calendar", "v3", credentials=creds)

        calendar = {
            "summary": f"{household_name} - Lodgr Household",
            "description": f"Shared calendar for {household_name} household members",
            "timeZone": "America/New_York",
        }
        created = service.calendars().insert(body=calendar).execute()
        calendar_id = created["id"]

        # Public read (so members can see without manual shares if desired)
        rule = {"scope": {"type": "default"}, "role": "reader"}
        service.acl().insert(calendarId=calendar_id, body=rule).execute()

        embed_url = (
            "https://calendar.google.com/calendar/embed"
            f"?src={calendar_id}"
            "&ctz=America%2FNew_York&mode=MONTH&showTitle=1&showNav=1&showDate=1"
            "&showPrint=0&showTabs=0&showCalendars=0&showTz=0&wkst=1&bgcolor=%23ffffff"
        )
        return calendar_id, embed_url, None

    except Exception as e:
        return None, None, f"Failed to create calendar: {e}"

def _add_calendar_sharing(owner_user, household, member_email):
    """
    Grant writer access on the household calendar to a member email.
    Returns (success, error_msg).
    """
    if not household.gcal_id:
        return False, "No Google Calendar configured for this household"
    if not member_email:
        return False, "No email address provided for member"

    creds, needs_connect, error = _get_google_credentials(owner_user)
    if needs_connect or error:
        return False, error or "Need to connect Google account"

    try:
        service = build("calendar", "v3", credentials=creds)

        # Avoid duplicates
        acl_list = service.acl().list(calendarId=household.gcal_id).execute()
        for rule in acl_list.get("items", []):
            if rule.get("scope", {}).get("type") == "user" and rule["scope"].get("value") == member_email:
                return True, None

        rule = {"scope": {"type": "user", "value": member_email}, "role": "writer"}
        service.acl().insert(calendarId=household.gcal_id, body=rule).execute()
        return True, None

    except Exception as e:
        # Treat "already exists" as OK
        if any(s in str(e).lower() for s in ("already exists", "duplicate")):
            return True, None
        return False, f"Failed to share calendar: {e}"


def _remove_calendar_sharing(owner_user, household, member_email):
    """
    Remove a member's ACL rule from the household calendar.
    Returns (success, error_msg).
    """
    if not household.gcal_id:
        return True, None

    creds, needs_connect, error = _get_google_credentials(owner_user)
    if needs_connect or error:
        return False, error or "Need to connect Google account"

    try:
        service = build("calendar", "v3", credentials=creds)
        acl_list = service.acl().list(calendarId=household.gcal_id).execute()
        for rule in acl_list.get("items", []):
            if rule.get("scope", {}).get("type") == "user" and rule["scope"].get("value") == member_email:
                service.acl().delete(calendarId=household.gcal_id, ruleId=rule["id"]).execute()
                return True, None
        return True, None
    except Exception as e:
        if "not found" in str(e).lower() or "404" in str(e):
            return True, None
        return False, f"Failed to remove calendar sharing: {e}"


def _share_calendar_with_all_members(owner_user, household):
    """Share the calendar with all current members (writer role)."""
    if not household.gcal_id:
        return False, "No Google Calendar configured for this household"

    members = Membership.objects.filter(household=household).exclude(user=owner_user)
    errors = []
    for m in members:
        if m.user.email:
            ok, err = _add_calendar_sharing(owner_user, household, m.user.email)
            if not ok and err:
                errors.append(f"{m.user.email}: {err}")
    if errors:
        return False, "Some members couldn't be added: " + "; ".join(errors)
    return True, None

# =============================================================================
# Auth
# =============================================================================

def login(request):
    return render(request, "lodgr/login.html")


def logout(request):
    auth_logout(request)
    return redirect("login")

# =============================================================================
# Home / Households
# =============================================================================

@login_required
def home(request):
    mem = (
        Membership.objects.select_related("household")
        .filter(user=request.user)
        .first()
    )
    household = mem.household if mem else None

    is_owner = False
    members = []
    member_count = 0

    if household:
        is_owner = (mem.role == "owner") or (household.owner_id == request.user.id)
        member_count = Membership.objects.filter(household=household).count()

        qs = (
            Membership.objects.select_related("user")
            .filter(household=household)
            .order_by("user__first_name", "user__username")
        )
        for m in qs:
            members.append(
                {
                    "user_id": m.user_id,
                    "name": (m.user.get_full_name() or m.user.username),
                    "you": (m.user_id == request.user.id),
                    "is_owner": (m.role == "owner") or (household.owner_id == m.user_id),
                }
            )

    return render(
        request,
        "lodgr/home.html",
        {"household": household, "is_owner": is_owner, "members": members, "member_count": member_count},
    )


@login_required
@transaction.atomic
def createHousehold(request):
    if request.method != "POST":
        return redirect("home")

    if Membership.objects.filter(user=request.user).exists():
        messages.info(request, "You’re already in a household.")
        return redirect("home")

    name = (request.POST.get("name") or "").strip()
    password = request.POST.get("password") or ""
    if not name or not password:
        messages.error(request, "Household name and password are required.")
        return redirect("home")

    # unique join code
    for _ in range(10):
        code = Household.generate_join_code()
        if not Household.objects.filter(join_code=code).exists():
            break
    else:
        messages.error(request, "Couldn’t generate a join code. Try again.")
        return redirect("home")

    h = Household(name=name, owner=request.user, join_code=code)
    h.set_password(password)

    # Try to create a shared calendar
    cal_id, embed_url, cal_err = _create_household_calendar(request.user, name)
    if cal_id and embed_url:
        h.gcal_id = cal_id
        h.gcal_embed_src = embed_url

    h.save()
    Membership.objects.create(user=request.user, household=h, role="owner")

    if cal_id:
        messages.success(request, f'Household "{h.name}" created with shared calendar! Share code: {h.join_code}')
    elif cal_err:
        messages.warning(
            request,
            f'Household "{h.name}" created but calendar creation failed: {cal_err}. You can set it up later.',
        )
    else:
        messages.success(request, f'Household "{h.name}" created. Share code: {h.join_code}')
    return redirect("home")


@login_required
@transaction.atomic
def join_household(request):
    if request.method != "POST":
        return redirect("home")

    if Membership.objects.filter(user=request.user).exists():
        messages.info(request, "You’re already in a household.")
        return redirect("home")

    join_code = (request.POST.get("join_code") or "").strip().upper()
    password = (request.POST.get("password") or "").strip()
    if not join_code or not password:
        messages.error(request, "Join code and password are required.")
        return redirect("home")

    try:
        h = Household.objects.select_for_update().get(join_code=join_code)
    except Household.DoesNotExist:
        messages.error(request, "Invalid join code.")
        return redirect("home")

    if not h.check_password(password):
        messages.error(request, "Incorrect household password.")
        return redirect("home")

    Membership.objects.create(user=request.user, household=h, role="member")

    # Share calendar with the new member using the owner's credentials
    if h.gcal_id and request.user.email:
        ok, err = _add_calendar_sharing(h.owner, h, request.user.email)
        if not ok and err:
            messages.warning(request, f'Joined household but calendar sharing failed: {err}')
        else:
            messages.success(request, f'Joined household "{h.name}" and added to shared calendar.')
    else:
        messages.success(request, f'Joined household "{h.name}".')

    return redirect("home")


@login_required
@transaction.atomic
def leave_household(request):
    if request.method != "POST":
        return redirect("home")

    mem = (
        Membership.objects.select_for_update()
        .select_related("household")
        .filter(user=request.user)
        .first()
    )
    if not mem:
        messages.info(request, "You’re not in a household.")
        return redirect("home")

    h = mem.household
    member_count = Membership.objects.filter(household=h).count()
    is_owner = (mem.role == "owner") or (h.owner_id == request.user.id)

    if is_owner and member_count > 1:
        messages.error(request, "You are the owner. Transfer ownership or remove other members first.")
        return redirect("home")

    # Remove calendar sharing for non-owner leaving
    if h.gcal_id and request.user.email and not is_owner:
        ok, err = _remove_calendar_sharing(h.owner, h, request.user.email)
        if not ok and err:
            messages.warning(request, f'Left household but calendar sharing removal failed: {err}')

    mem.delete()
    if is_owner and member_count == 1:
        h.delete()
        messages.success(request, "You left and the household was deleted (no members remained).")
    else:
        messages.success(request, "You left the household.")
    return redirect("home")


@login_required
@transaction.atomic
def remove_member(request, user_id: int):
    if request.method != "POST":
        return redirect("home")

    your_mem = (
        Membership.objects.select_for_update()
        .select_related("household")
        .filter(user=request.user)
        .first()
    )
    if not your_mem:
        messages.error(request, "You’re not in a household.")
        return redirect("home")

    h = your_mem.household
    is_owner = (your_mem.role == "owner") or (h.owner_id == request.user.id)
    if not is_owner:
        messages.error(request, "Only the household owner can remove members.")
        return redirect("home")

    if user_id == request.user.id:
        messages.error(request, "Use Leave Household to remove yourself.")
        return redirect("home")

    target = Membership.objects.filter(household=h, user_id=user_id).first()
    if not target:
        messages.error(request, "Member not found.")
        return redirect("home")

    if (target.role == "owner") or (h.owner_id == target.user_id):
        messages.error(request, "You cannot remove the household owner.")
        return redirect("home")

    if h.gcal_id and target.user.email:
        ok, err = _remove_calendar_sharing(request.user, h, target.user.email)
        if not ok and err:
            messages.warning(request, f"Member removed but calendar sharing removal failed: {err}")

    target.delete()
    messages.success(request, "Member removed from the household.")
    return redirect("home")

# =============================================================================
# Chores
# =============================================================================

@login_required
def chores(request):
    mem, household = _require_membership(request)
    if not mem:
        return redirect("home")

    chores_qs = (
        Chore.objects.select_related("assigned_to")
        .filter(household=household)
        .order_by("status", "due_date", "-created_at")
    )

    members_qs = (
        Membership.objects.select_related("user")
        .filter(household=household)
        .order_by("user__first_name", "user__username")
    )
    members = [
        {"id": m.user_id, "name": (m.user.get_full_name() or m.user.username), "user": m.user}
        for m in members_qs
    ]

    members_assigned = []
    for m in members:
        mine = [c for c in chores_qs if c.assigned_to_id == m["id"] and c.status != ChoreStatus.DONE]
        members_assigned.append(
            {"id": m["id"], "name": m["name"], "chores": mine, "total_difficulty": sum(c.difficulty for c in mine)}
        )

    return render(
        request,
        "lodgr/chores.html",
        {"household": household, "chores": chores_qs, "members": members, "members_assigned": members_assigned, "ChoreStatus": ChoreStatus},
    )


@login_required
@transaction.atomic
def chore_create(request):
    mem, household = _require_membership(request)
    if not mem or request.method != "POST":
        return redirect("chores")

    title = (request.POST.get("title") or "").strip()
    assigned_to_id = request.POST.get("assigned_to") or ""
    due = (request.POST.get("due_date") or "").strip()
    difficulty_raw = request.POST.get("difficulty", "").strip()

    if not title:
        messages.error(request, "Title is required.")
        return redirect("chores")

    try:
        difficulty = int(difficulty_raw) if difficulty_raw else 1
        if difficulty < 1 or difficulty > 5:
            raise ValueError
    except ValueError:
        messages.error(request, "Difficulty must be an integer between 1 and 5.")
        return redirect("chores")

    assigned_to = None
    if assigned_to_id and Membership.objects.filter(household=household, user_id=assigned_to_id).exists():
        assigned_to = get_user_model().objects.filter(id=assigned_to_id).first()

    due_date = None
    if due:
        try:
            from datetime import datetime
            due_date = datetime.strptime(due, "%Y-%m-%d").date()
        except ValueError:
            messages.error(request, "Invalid due date.")
            return redirect("chores")

    Chore.objects.create(
        household=household,
        title=title,
        assigned_to=assigned_to,
        due_date=due_date,
        created_by=request.user,
        difficulty=difficulty,
    )
    messages.success(request, "Chore created.")
    return redirect("chores")


@login_required
@transaction.atomic
def chore_assign(request):
    """
    Greedy balancing by difficulty: assign TODO chores to members with the lowest current total.
    """
    mem, household = _require_membership(request)
    if not mem or request.method != "POST":
        return redirect("chores")

    members = [m.user for m in Membership.objects.select_related("user").filter(household=household)]
    if not members:
        messages.error(request, "No household members to assign chores to.")
        return redirect("chores")

    chores_to_assign = list(
        Chore.objects.select_for_update().filter(household=household, status=ChoreStatus.TODO)
    )
    if not chores_to_assign:
        messages.info(request, "No TODO chores to assign.")
        return redirect("chores")

    # randomize equal difficulties, then assign largest first
    from random import SystemRandom

    rng = SystemRandom()
    rng.shuffle(chores_to_assign)
    chores_to_assign.sort(key=lambda c: c.difficulty, reverse=True)
    rng.shuffle(members)

    totals = {u.id: 0 for u in members}

    for chore in chores_to_assign:
        min_total = min(totals.values())
        candidates = [uid for uid, t in totals.items() if t == min_total]
        chosen_id = rng.choice(candidates)
        user_obj = next(u for u in members if u.id == chosen_id)

        chore.assigned_to = user_obj
        chore.save(update_fields=["assigned_to", "updated_at"])
        totals[chosen_id] += chore.difficulty

    messages.success(request, "Chores assigned randomly and balanced by difficulty.")
    return redirect("chores")


@login_required
@transaction.atomic
def chore_toggle_done(request, chore_id: int):
    """
    Only assignee can mark TODO->DONE, and must attach an image as proof.
    """
    mem, household = _require_membership(request)
    if not mem or request.method != "POST":
        return redirect("chores")

    chore = get_object_or_404(Chore.objects.select_for_update(), id=chore_id, household=household)

    if chore.status == ChoreStatus.DONE:
        messages.info(request, "This chore is already marked as done.")
        return redirect("chores")

    if not chore.assigned_to_id or chore.assigned_to_id != request.user.id:
        messages.error(request, "Only the assigned user can complete this chore.")
        return redirect("chores")

    proof = request.FILES.get("proof_image")
    if not proof:
        messages.error(request, "Please attach a photo as proof to complete this chore.")
        return redirect("chores")
    if getattr(proof, "content_type", "").split("/")[0] != "image":
        messages.error(request, "The uploaded file must be an image.")
        return redirect("chores")

    chore.proof_image = proof
    chore.status = ChoreStatus.DONE
    chore.completed_by = request.user
    chore.completed_at = timezone.now()
    chore.save(update_fields=["proof_image", "status", "completed_by", "completed_at", "updated_at"])

    messages.success(request, "Chore completed with proof. Nice work!")
    return redirect("chores")


@login_required
@transaction.atomic
def chore_delete(request, chore_id: int):
    """
    Policy: only deletable when already DONE.
    """
    mem, household = _require_membership(request)
    if not mem or request.method != "POST":
        return redirect("chores")

    chore = get_object_or_404(Chore.objects.select_for_update(), id=chore_id, household=household)
    if chore.status != ChoreStatus.DONE:
        messages.error(request, "You can only delete chores that are already completed.")
        return redirect("chores")

    chore.delete()
    messages.success(request, "Completed chore deleted.")
    return redirect("chores")

# =============================================================================
# Expenses (with Stripe test flow)
# =============================================================================

@login_required
def expenses(request):
    mem, household = _require_membership(request)
    if not mem:
        return redirect("home")

    expenses_qs = (
        Expense.objects.filter(household=household)
        .select_related("paid_by")
        .prefetch_related("shares__user")
        .order_by("-created_at")
    )

    members_qs = (
        Membership.objects.select_related("user")
        .filter(household=household)
        .order_by("user__first_name", "user__username")
    )
    members = [{"id": m.user_id, "name": (m.user.get_full_name() or m.user.username)} for m in members_qs]

    return render(
        request,
        "lodgr/expenses.html",
        {"household": household, "expenses": expenses_qs, "members": members, "ShareStatus": ShareStatus},
    )


@login_required
@transaction.atomic
def expense_create(request):
    mem, household = _require_membership(request)
    if not mem or request.method != "POST":
        return redirect("expenses")

    title = (request.POST.get("title") or "").strip()
    amount_str = (request.POST.get("total") or "").strip()
    paid_by_id = (request.POST.get("paid_by") or "").strip()
    note = (request.POST.get("note") or "").strip()

    if not title or not amount_str or not paid_by_id:
        messages.error(request, "Title, amount, and payer are required.")
        return redirect("expenses")

    if not Membership.objects.filter(household=household, user_id=paid_by_id).exists():
        messages.error(request, "Payer must be a household member.")
        return redirect("expenses")

    try:
        amt = Decimal(amount_str).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        total_cents = int(amt * 100)
    except Exception:
        messages.error(request, "Invalid amount.")
        return redirect("expenses")

    expense = Expense.objects.create(
        household=household,
        title=title,
        total_cents=total_cents,
        paid_by_id=int(paid_by_id),
        created_by=request.user,
        note=note,
    )

    member_ids = list(
        Membership.objects.filter(household=household).values_list("user_id", flat=True)
    )
    if not member_ids:
        messages.warning(request, "No members to split with; expense created without shares.")
        return redirect("expenses")

    per = total_cents // len(member_ids)
    remainder = total_cents % len(member_ids)
    for idx, uid in enumerate(member_ids):
        share_cents = per + (1 if idx < remainder else 0)
        ExpenseShare.objects.create(
            expense=expense,
            user_id=uid,
            amount_cents=share_cents,
            status=ShareStatus.UNPAID if uid != expense.paid_by_id else ShareStatus.PAID,
            paid_at=timezone.now() if uid == expense.paid_by_id else None,
        )

    messages.success(request, "Expense created and split equally.")
    return redirect("expenses")


@login_required
@transaction.atomic
def expense_share_toggle(request, share_id: int):
    """
    One-way manual mark to PAID (for external payments).
    Only the share owner, the expense payer, or the household owner may do this.
    """
    mem, household = _require_membership(request)
    if not mem or request.method != "POST":
        return redirect("expenses")

    share = get_object_or_404(
        ExpenseShare.objects.select_for_update().select_related("expense"),
        id=share_id,
        expense__household=household,
    )

    if share.status == ShareStatus.PAID:
        messages.error(request, "This share is already paid and cannot be changed.")
        return redirect("expenses")

    is_owner = (mem.role == "owner") or (household.owner_id == request.user.id)
    if share.user_id != request.user.id and share.expense.paid_by_id != request.user.id and not is_owner:
        messages.error(request, "You cannot change this share’s status.")
        return redirect("expenses")

    share.status = ShareStatus.PAID
    share.paid_at = timezone.now()
    share.stripe_payment_status = share.stripe_payment_status or "manually_marked_paid"
    share.save(update_fields=["status", "paid_at", "stripe_payment_status", "updated_at"])
    messages.success(request, "Marked as paid.")
    return redirect("expenses")


@login_required
@transaction.atomic
def expense_delete(request, expense_id: int):
    mem, household = _require_membership(request)
    if not mem or request.method != "POST":
        return redirect("expenses")

    exp = get_object_or_404(Expense.objects.select_for_update(), id=expense_id, household=household)
    is_owner = (mem.role == "owner") or (household.owner_id == request.user.id)
    if exp.created_by_id != request.user.id and not is_owner:
        messages.error(request, "Only the creator or household owner can delete this expense.")
        return redirect("expenses")

    exp.delete()
    messages.success(request, "Expense deleted.")
    return redirect("expenses")


@login_required
@transaction.atomic
def expense_share_checkout(request, share_id: int):
    """Create a Stripe Checkout Session for an unpaid share (test mode)."""
    if request.method != "POST":
        return redirect("expenses")

    mem, household = _require_membership(request)
    if not mem:
        return redirect("home")

    share = get_object_or_404(
        ExpenseShare.objects.select_for_update().select_related("expense", "user"),
        id=share_id,
        expense__household=household,
    )

    is_owner = (mem.role == "owner") or (household.owner_id == request.user.id)
    if share.user_id != request.user.id and not is_owner:
        messages.error(request, "You can only pay your own share.")
        return redirect("expenses")

    if share.status == ShareStatus.PAID:
        messages.info(request, "This share is already paid.")
        return redirect("expenses")

    stripe.api_key = settings.STRIPE_SECRET_KEY

    line_items = [
        {
            "price_data": {
                "currency": settings.STRIPE_CURRENCY,
                "product_data": {
                    "name": f"{share.expense.title} — {share.user.get_full_name() or share.user.username}",
                },
                "unit_amount": int(share.amount_cents),
            },
            "quantity": 1,
        }
    ]

    success_url = request.build_absolute_uri(reverse("stripe-success")) + f"?share_id={share.id}"
    cancel_url = request.build_absolute_uri(reverse("stripe-cancel")) + f"?share_id={share.id}"

    session = stripe.checkout.Session.create(
        mode="payment",
        payment_method_types=["card"],
        line_items=line_items,
        customer_email=(request.user.email or None),
        success_url=success_url,
        cancel_url=cancel_url,
        metadata={"share_id": str(share.id), "expense_id": str(share.expense_id), "user_id": str(share.user_id)},
        payment_intent_data={
            "metadata": {"share_id": str(share.id), "expense_id": str(share.expense_id), "user_id": str(share.user_id)}
        },
    )

    share.stripe_session_id = session.id
    share.stripe_payment_intent_id = session.payment_intent or ""
    share.stripe_payment_status = "created"
    share.save(update_fields=["stripe_session_id", "stripe_payment_intent_id", "stripe_payment_status", "updated_at"])

    return redirect(session.url, permanent=False)


@login_required
def stripe_success(request):
    messages.success(request, "If your payment succeeded, it’ll show as paid shortly.")
    return redirect("expenses")


@login_required
def stripe_cancel(request):
    messages.info(request, "Payment canceled.")
    return redirect("expenses")


@csrf_exempt
def stripe_webhook(request):
    """
    Stripe webhook: mark share as PAID on checkout.session.completed or payment_intent.succeeded.
    """
    payload = request.body
    sig_header = request.META.get("HTTP_STRIPE_SIGNATURE", "")

    try:
        event = stripe.Webhook.construct_event(
            payload=payload, sig_header=sig_header, secret=settings.STRIPE_WEBHOOK_SECRET
        )
    except Exception:
        return HttpResponse(status=400)

    if event["type"] in ("checkout.session.completed", "payment_intent.succeeded"):
        data = event["data"]["object"]
        meta = data.get("metadata", {}) if isinstance(data, dict) else {}
        share_id = meta.get("share_id")

        if not share_id and "id" in data and event["type"] == "checkout.session.completed":
            try:
                share = ExpenseShare.objects.get(stripe_session_id=data["id"])
                share_id = str(share.id)
            except ExpenseShare.DoesNotExist:
                share_id = None

        if share_id:
            try:
                share = ExpenseShare.objects.select_for_update().get(id=int(share_id))
            except ExpenseShare.DoesNotExist:
                share = None

            if share and share.status != ShareStatus.PAID:
                share.status = ShareStatus.PAID
                share.paid_at = timezone.now()
                share.stripe_payment_status = data.get("payment_status") or data.get("status") or "succeeded"
                share.save(update_fields=["status", "paid_at", "stripe_payment_status", "updated_at"])

    return HttpResponse(status=200)

# =============================================================================
# Party (events & RSVPs + Google Calendar read)
# =============================================================================

def _google_calendar_fetch(request, *, max_results=10, days_ahead=14):
    """
    Fetch primary calendar events for the next N days.
    Returns (events, needs_connect, error_msg).
    """
    try:
        sa = request.user.social_auth.get(provider="google-oauth2")
    except Exception:
        return [], True, None

    data = sa.extra_data or {}
    access_token = data.get("access_token")
    refresh_token = data.get("refresh_token")
    if not access_token:
        return [], True, None

    creds = Credentials(
        token=access_token,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=data.get("client_id"),
        client_secret=data.get("client_secret"),
        scopes=[
            "openid",
            "email",
            "profile",
            "https://www.googleapis.com/auth/calendar",  # ok if you requested full scope
        ],
    )

    try:
        if creds.expired and creds.refresh_token:
            creds.refresh(GoogleRequest())
            data.update({
                "access_token": creds.token,
                "expires": int(creds.expiry.timestamp()) if creds.expiry else data.get("expires"),
            })
            sa.extra_data = data
            sa.save(update_fields=["extra_data"])
    except Exception:
        return [], True, "Authorization expired. Please connect Google Calendar again."

    try:
        service = build("calendar", "v3", credentials=creds)
        now = timezone.now()
        resp = service.events().list(
            calendarId="primary",
            timeMin=now.isoformat(),
            timeMax=(now + timezone.timedelta(days=days_ahead)).isoformat(),
            singleEvents=True,
            orderBy="startTime",
            maxResults=max_results,
        ).execute()

        events = []
        for it in resp.get("items", []):
            start = it.get("start", {}).get("dateTime") or it.get("start", {}).get("date")
            end = it.get("end", {}).get("dateTime") or it.get("end", {}).get("date")
            events.append(
                {
                    "summary": it.get("summary", "(no title)"),
                    "location": it.get("location", ""),
                    "start": start,
                    "end": end,
                    "htmlLink": it.get("htmlLink"),
                }
            )
        return events, False, None
    except Exception:
        return [], True, "Google Calendar access not authorized."


@login_required
def party(request):
    mem, household = _require_membership(request)
    if not mem:
        return redirect("home")

    events_qs = Event.objects.filter(household=household).order_by("starts_at")
    my_rsvps = {
        r.event_id: r.status
        for r in RSVP.objects.filter(event__household=household, user=request.user)
    }

    gcal_events, needs_connect, gcal_error = _google_calendar_fetch(request, max_results=10, days_ahead=14)

    return render(
        request,
        "lodgr/party.html",
        {
            "household": household,
            "events": events_qs,
            "my_rsvps": my_rsvps,
            "RSVPStatus": RSVPStatus,
            "now": timezone.now(),
            "gcal_events": gcal_events,
            "gcal_needs_connect": needs_connect,
            "gcal_error": gcal_error,
        },
    )

@login_required
@transaction.atomic
def create_household_calendar(request):
    """
    Owner action to create a calendar for an existing household and share with members.
    """
    mem, household = _require_membership(request)
    if not mem or request.method != "POST":
        return redirect("party")

    is_owner = (mem.role == "owner") or (household.owner_id == request.user.id)
    if not is_owner:
        messages.error(request, "Only the household owner can create a shared calendar.")
        return redirect("party")

    if household.gcal_id and household.gcal_embed_src:
        messages.info(request, "This household already has a shared calendar.")
        return redirect("party")

    cal_id, embed_url, cal_err = _create_household_calendar(request.user, household.name)
    if cal_id and embed_url:
        household.gcal_id = cal_id
        household.gcal_embed_src = embed_url
        household.save(update_fields=["gcal_id", "gcal_embed_src"])

        ok, share_err = _share_calendar_with_all_members(request.user, household)
        if ok:
            messages.success(request, "Shared calendar created and shared with all members!")
        else:
            messages.warning(request, f"Calendar created but sharing failed: {share_err}")
    else:
        messages.error(request, f"Failed to create calendar: {cal_err or 'Unknown error'}")

    return redirect("party")
