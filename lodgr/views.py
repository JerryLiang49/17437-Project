from django.contrib import messages
from django.contrib.auth import logout as auth_logout
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import redirect, render, get_object_or_404
from django.utils import timezone
from decimal import Decimal, ROUND_HALF_UP
from random import shuffle
from django.contrib import messages
from django.db import transaction
from django.contrib.auth import get_user_model

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request as GoogleRequest
from googleapiclient.discovery import build
from django.utils.dateparse import parse_datetime

import stripe
from django.conf import settings
from django.views.decorators.csrf import csrf_exempt
from django.http import JsonResponse, HttpResponse
from django.urls import reverse

import random
from random import SystemRandom
from django.contrib import messages
from django.db import transaction
from django.shortcuts import redirect
from django.contrib.auth.decorators import login_required

from lodgr.models import (
    Household, Membership,
    Chore, ChoreStatus,
    Expense, ExpenseShare, ShareStatus,
    Event, RSVP, RSVPStatus,
)


# ===== Common small helpers =====

def _require_membership(request):
    mem = (Membership.objects
           .select_related("household")
           .filter(user=request.user)
           .first())
    if not mem:
        messages.error(request, "Join or create a household to use this page.")
        return None, None
    return mem, mem.household


def _get_google_credentials(user):
    """
    Get Google credentials for the user.
    Returns (credentials, needs_connect, error_msg)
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

    # Build credentials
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
            "https://www.googleapis.com/auth/calendar",  # Full calendar access
        ],
    )

    # Refresh if needed
    try:
        if creds.expired and creds.refresh_token:
            creds.refresh(GoogleRequest())
            # Save refreshed token
            data.update({
                "access_token": creds.token,
                "expires": int(creds.expiry.timestamp()) if creds.expiry else data.get("expires"),
            })
            sa.extra_data = data
            sa.save()
    except Exception as e:
        return None, True, f"Failed to refresh Google token: {str(e)}"

    return creds, False, None


def _create_household_calendar(user, household_name):
    """
    Create a new Google Calendar for the household.
    Returns (calendar_id, embed_url, error_msg)
    """
    creds, needs_connect, error = _get_google_credentials(user)
    if needs_connect or error:
        return None, None, error or "Need to connect Google account"

    try:
        service = build("calendar", "v3", credentials=creds)
        
        # Create the calendar
        calendar = {
            'summary': f'{household_name} - Lodgr Household',
            'description': f'Shared calendar for {household_name} household members',
            'timeZone': 'America/New_York'  # Default timezone, could be configurable
        }
        
        created_calendar = service.calendars().insert(body=calendar).execute()
        calendar_id = created_calendar['id']
        
        # Make it public so household members can view it
        rule = {
            'scope': {
                'type': 'default'
            },
            'role': 'reader'
        }
        service.acl().insert(calendarId=calendar_id, body=rule).execute()
        
        # Generate embed URL with better interaction settings
        embed_url = f"https://calendar.google.com/calendar/embed?src={calendar_id}&ctz=America%2FNew_York&mode=MONTH&showTitle=1&showNav=1&showDate=1&showPrint=0&showTabs=0&showCalendars=0&showTz=0&wkst=1&bgcolor=%23ffffff"
        
        return calendar_id, embed_url, None
        
    except Exception as e:
        return None, None, f"Failed to create calendar: {str(e)}"


def _add_event_to_google_calendar(user, household, event):
    """
    Add a Lodgr event to the household's Google Calendar.
    Returns (success, error_msg)
    """
    if not household.gcal_id:
        return False, "No Google Calendar configured for this household"
    
    creds, needs_connect, error = _get_google_credentials(user)
    if needs_connect or error:
        return False, error or "Need to connect Google account"

    try:
        service = build("calendar", "v3", credentials=creds)
        
        # Create the event
        start_time = event.starts_at.isoformat()
        end_time = event.ends_at.isoformat() if event.ends_at else (event.starts_at + timezone.timedelta(hours=1)).isoformat()
        
        google_event = {
            'summary': event.title,
            'description': f"{event.description}\n\nCreated via Lodgr by {event.created_by.get_full_name() or event.created_by.username}",
            'start': {
                'dateTime': start_time,
                'timeZone': 'America/New_York',
            },
            'end': {
                'dateTime': end_time,
                'timeZone': 'America/New_York',
            },
        }
        
        created_event = service.events().insert(calendarId=household.gcal_id, body=google_event).execute()
        return True, None
        
    except Exception as e:
        return False, f"Failed to add event to calendar: {str(e)}"


def _add_calendar_sharing(user, household, member_email):
    """
    Add calendar sharing permissions for a household member.
    Returns (success, error_msg)
    """
    if not household.gcal_id:
        return False, "No Google Calendar configured for this household"
    
    if not member_email:
        return False, "No email address provided for member"
    
    creds, needs_connect, error = _get_google_credentials(user)
    if needs_connect or error:
        return False, error or "Need to connect Google account"

    try:
        service = build("calendar", "v3", credentials=creds)
        
        # Check if user is already shared with this calendar
        try:
            acl_list = service.acl().list(calendarId=household.gcal_id).execute()
            for rule in acl_list.get('items', []):
                if (rule.get('scope', {}).get('type') == 'user' and 
                    rule.get('scope', {}).get('value') == member_email):
                    return True, None  # Already shared
        except Exception:
            pass  # Continue with sharing attempt
        
        # Add sharing rule for the member
        rule = {
            'scope': {
                'type': 'user',
                'value': member_email
            },
            'role': 'writer'  # Members can read and write to the calendar
        }
        
        service.acl().insert(calendarId=household.gcal_id, body=rule).execute()
        return True, None
        
    except Exception as e:
        # If the user is already shared with, that's okay
        if any(phrase in str(e).lower() for phrase in ["already exists", "duplicate", "already shared"]):
            return True, None
        return False, f"Failed to share calendar: {str(e)}"


def _remove_calendar_sharing(user, household, member_email):
    """
    Remove calendar sharing permissions for a household member.
    Returns (success, error_msg)
    """
    if not household.gcal_id:
        return True, None  # No calendar to remove sharing from
    
    creds, needs_connect, error = _get_google_credentials(user)
    if needs_connect or error:
        return False, error or "Need to connect Google account"

    try:
        service = build("calendar", "v3", credentials=creds)
        
        # Get all ACL rules to find the one for this user
        acl_list = service.acl().list(calendarId=household.gcal_id).execute()
        
        for rule in acl_list.get('items', []):
            if (rule.get('scope', {}).get('type') == 'user' and 
                rule.get('scope', {}).get('value') == member_email):
                # Delete this ACL rule
                service.acl().delete(
                    calendarId=household.gcal_id, 
                    ruleId=rule['id']
                ).execute()
                return True, None
        
        # User wasn't found in ACL, which is fine
        return True, None
        
    except Exception as e:
        # If the rule doesn't exist, that's okay
        if "not found" in str(e).lower() or "404" in str(e):
            return True, None
        return False, f"Failed to remove calendar sharing: {str(e)}"


def _share_calendar_with_all_members(user, household):
    """
    Share the household calendar with all current members.
    Returns (success, error_msg)
    """
    if not household.gcal_id:
        return False, "No Google Calendar configured for this household"
    
    # Get all household members except the owner
    members = Membership.objects.filter(household=household).exclude(user=user)
    
    errors = []
    for membership in members:
        member_email = membership.user.email
        if member_email:
            success, error = _add_calendar_sharing(user, household, member_email)
            if not success and error:
                errors.append(f"{member_email}: {error}")
    
    if errors:
        return False, "Some members couldn't be added: " + "; ".join(errors)
    
    return True, None


# ===== Auth pages =====

def login(request):
    return render(request, "lodgr/login.html")


def logout(request):
    auth_logout(request)
    return redirect("login")


# ===== Home (household dashboard) =====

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

        # one COUNT() query
        member_count = Membership.objects.filter(household=household).count()

        # list members for display
        qs = (
            Membership.objects
            .select_related("user")
            .filter(household=household)
            .order_by("user__first_name", "user__username")
        )
        for m in qs:
            members.append({
                "user_id": m.user_id,
                "name": (m.user.get_full_name() or m.user.username),
                "you": (m.user_id == request.user.id),
                "is_owner": (m.role == "owner") or (household.owner_id == m.user_id),
            })

    return render(request, "lodgr/home.html", {
        "household": household,
        "is_owner": is_owner,
        "members": members,
        "member_count": member_count,
    })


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

    for _ in range(10):
        code = Household.generate_join_code()
        if not Household.objects.filter(join_code=code).exists():
            break
    else:
        messages.error(request, "Couldn’t generate a join code. Try again.")
        return redirect("home")

    h = Household(name=name, owner=request.user, join_code=code)
    h.set_password(password)
    
    # Try to create Google Calendar for the household
    calendar_id, embed_url, cal_error = _create_household_calendar(request.user, name)
    if calendar_id and embed_url:
        h.gcal_id = calendar_id
        h.gcal_embed_src = embed_url
        h.save()
        Membership.objects.create(user=request.user, household=h, role="owner")
        
        # Note: No need to share with members yet since owner is the only member at creation
        messages.success(request, f'Household "{h.name}" created with shared calendar! Share code: {h.join_code}')
    else:
        # Save without calendar if there's an issue
        h.save()
        Membership.objects.create(user=request.user, household=h, role="owner")
        messages.warning(request, f'Household "{h.name}" created but calendar creation failed: {cal_error or "Unknown error"}. You can set up a calendar later.')
    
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
    password = request.POST.get("password") or ""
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
    
    # Add calendar sharing for the new member
    if h.gcal_id and request.user.email:
        # Try to get the household owner's credentials to manage calendar sharing
        owner = h.owner
        success, error = _add_calendar_sharing(owner, h, request.user.email)
        if not success and error:
            messages.warning(request, f'Joined household but calendar sharing failed: {error}')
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

    mem = (Membership.objects
           .select_for_update()
           .select_related("household")
           .filter(user=request.user)
           .first())
    if not mem:
        messages.info(request, "You’re not in a household.")
        return redirect("home")

    h = mem.household
    member_count = Membership.objects.filter(household=h).count()
    is_owner = (mem.role == "owner") or (h.owner_id == request.user.id)

    if is_owner and member_count > 1:
        messages.error(request, "You are the owner. Transfer ownership or remove other members first.")
        return redirect("home")

    # Remove calendar sharing before deleting membership
    if h.gcal_id and request.user.email and not is_owner:
        # Get household owner to manage calendar permissions
        owner = h.owner
        success, error = _remove_calendar_sharing(owner, h, request.user.email)
        if not success and error:
            messages.warning(request, f'Left household but calendar sharing removal failed: {error}')
    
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

    your_mem = (Membership.objects
                .select_for_update()
                .select_related("household")
                .filter(user=request.user)
                .first())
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

    # Remove calendar sharing before deleting membership
    if h.gcal_id and target.user.email:
        success, error = _remove_calendar_sharing(request.user, h, target.user.email)
        if not success and error:
            messages.warning(request, f'Member removed but calendar sharing removal failed: {error}')
    
    target.delete()
    messages.success(request, "Member removed from the household.")
    return redirect("home")


# ===== Chores =====

@login_required
def chores(request):
    mem, household = _require_membership(request)
    if not mem:
        return redirect("home")

    # All chores for the household (select_related to avoid extra queries)
    chores_qs = (Chore.objects
                 .select_related("assigned_to")
                 .filter(household=household)
                 .order_by("status", "due_date", "-created_at"))

    # Members in household
    members_qs = (Membership.objects
                  .select_related("user")
                  .filter(household=household)
                  .order_by("user__first_name", "user__username"))

    members = [{"id": m.user_id, "name": (m.user.get_full_name() or m.user.username), "user": m.user} for m in members_qs]

    # Build per-member assigned chores list for display (bottom of page)
    members_assigned = []
    for m in members:
        member_chores = [c for c in chores_qs if c.assigned_to_id == m["id"] and c.status != ChoreStatus.DONE]
        members_assigned.append({
            "id": m["id"],
            "name": m["name"],
            "chores": member_chores,
            "total_difficulty": sum(c.difficulty for c in member_chores),
        })

    return render(request, "lodgr/chores.html", {
        "household": household,
        "chores": chores_qs,
        "members": members,
        "members_assigned": members_assigned,
        "ChoreStatus": ChoreStatus,
    })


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

    # Validate difficulty, default to 1 if invalid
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
    POST-only endpoint: randomly assign all TODO chores (not DONE) among household members
    attempting to balance total difficulty per person using a greedy balancing algorithm:
      - shuffle chores, sort by difficulty desc, assign each chore to one of the members
        who currently has the lowest total (break ties randomly).
    """
    mem, household = _require_membership(request)
    if not mem or request.method != "POST":
        return redirect("chores")

    # Get members (as actual user objects)
    members_qs = Membership.objects.select_related("user").filter(household=household)
    members = [m.user for m in members_qs]
    if not members:
        messages.error(request, "No household members to assign chores to.")
        return redirect("chores")

    # Select chores to assign: all NOT DONE (you can limit to only unassigned if desired)
    chores_to_assign = list(
        Chore.objects.select_for_update().filter(household=household, status=ChoreStatus.TODO)
    )

    if not chores_to_assign:
        messages.info(request, "No TODO chores to assign.")
        return redirect("chores")

    # Use a secure RNG for randomness
    rng = SystemRandom()

    # Shuffle chores to add randomness between equal difficulties, then sort by difficulty desc
    rng.shuffle(chores_to_assign)
    chores_to_assign.sort(key=lambda c: c.difficulty, reverse=True)

    # Shuffle members so initial tie-breaker isn't deterministic
    rng.shuffle(members)

    # track totals & assignments
    totals = {user.id: 0 for user in members}
    assignments = {user.id: [] for user in members}

    # Greedy assignment: give each chore to one of the members with the smallest current total (random tie-break)
    for chore in chores_to_assign:
        # find the minimal total value
        min_total = min(totals.values())
        # all user ids who currently have that minimal total
        candidate_ids = [uid for uid, tot in totals.items() if tot == min_total]
        # choose randomly among tied minima
        chosen_member_id = rng.choice(candidate_ids)

        # get the user object
        user_obj = next(u for u in members if u.id == chosen_member_id)

        chore.assigned_to = user_obj
        # save per-chore so updated_at etc. are set correctly
        chore.save(update_fields=["assigned_to", "updated_at"])

        totals[chosen_member_id] += chore.difficulty
        assignments[chosen_member_id].append(chore)

    messages.success(request, "Chores assigned randomly and balanced by difficulty.")
    return redirect("chores")

@login_required
@transaction.atomic
def chore_toggle_done(request, chore_id: int):
    """
    New policy:
      - Only the assignee can mark a TODO chore as DONE.
      - Marking DONE requires a proof_image upload (multipart/form-data).
      - Once DONE, users cannot revert to TODO (owner could add an admin flow later).
    """
    mem, household = _require_membership(request)
    if not mem or request.method != "POST":
        return redirect("chores")

    chore = get_object_or_404(
        Chore.objects.select_for_update(),
        id=chore_id, household=household
    )

    # If already DONE, disallow toggling back via this endpoint
    if chore.status == ChoreStatus.DONE:
        messages.info(request, "This chore is already marked as done.")
        return redirect("chores")

    # Must be assigned and the current user must be the assignee
    if not chore.assigned_to_id or chore.assigned_to_id != request.user.id:
        messages.error(request, "Only the assigned user can complete this chore.")
        return redirect("chores")

    # Require a proof photo
    proof = request.FILES.get("proof_image")
    if not proof:
        messages.error(request, "Please attach a photo as proof to complete this chore.")
        return redirect("chores")

    # (Optional) basic content-type check
    if getattr(proof, "content_type", "").split("/")[0] != "image":
        messages.error(request, "The uploaded file must be an image.")
        return redirect("chores")

    # Save proof & mark done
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
    mem, household = _require_membership(request)
    if not mem or request.method != "POST":
        return redirect("chores")

    chore = get_object_or_404(
        Chore.objects.select_for_update(),
        id=chore_id, household=household
    )

    # New rule: only deletable when DONE, and anyone in the household may do it
    if chore.status != ChoreStatus.DONE:
        messages.error(request, "You can only delete chores that are already completed.")
        return redirect("chores")

    chore.delete()
    messages.success(request, "Completed chore deleted.")
    return redirect("chores")

# ===== Expenses =====
# lodgr/views.py (only the expenses() view)
@login_required
def expenses(request):
    mem, household = _require_membership(request)
    if not mem:
        return redirect("home")

    # Pull expenses and prefetch their shares (and share users)
    expenses_qs = (
        Expense.objects
        .filter(household=household)
        .select_related("paid_by")
        .prefetch_related("shares__user")
        .order_by("-created_at")
    )

    # Members for the "paid by" dropdown
    members_qs = (
        Membership.objects
        .select_related("user")
        .filter(household=household)
        .order_by("user__first_name", "user__username")
    )
    members = [{"id": m.user_id, "name": (m.user.get_full_name() or m.user.username)} for m in members_qs]

    return render(request, "lodgr/expenses.html", {
        "household": household,
        "expenses": expenses_qs,
        "members": members,
        "ShareStatus": ShareStatus,
    })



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

    # Validate payer is a household member
    if not Membership.objects.filter(household=household, user_id=paid_by_id).exists():
        messages.error(request, "Payer must be a household member.")
        return redirect("expenses")

    # Parse dollars → cents safely
    try:
        amt = (Decimal(amount_str).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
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

    # Equal split across current members
    member_ids = list(Membership.objects.filter(household=household).values_list("user_id", flat=True))
    if not member_ids:
        messages.warning(request, "No members to split with; expense created without shares.")
        return redirect("expenses")

    # Split cents as evenly as possible (distribute remainder to first N)
    per = total_cents // len(member_ids)
    remainder = total_cents % len(member_ids)
    for idx, uid in enumerate(member_ids):
        share_cents = per + (1 if idx < remainder else 0)
        ExpenseShare.objects.create(
            expense=expense,
            user_id=uid,
            amount_cents=share_cents,
            status=ShareStatus.UNPAID if uid != expense.paid_by_id else ShareStatus.PAID,  # payer considered paid
            paid_at=timezone.now() if uid == expense.paid_by_id else None,
        )

    messages.success(request, "Expense created and split equally.")
    return redirect("expenses")

@login_required
@transaction.atomic
def expense_share_toggle(request, share_id: int):
    mem, household = _require_membership(request)
    if not mem or request.method != "POST":
        return redirect("expenses")

    share = get_object_or_404(
        ExpenseShare.objects.select_for_update().select_related("expense"),
        id=share_id, expense__household=household
    )

    # If already paid, do NOT allow toggling back to unpaid.
    if share.status == ShareStatus.PAID:
        messages.error(request, "This share is already paid and cannot be changed.")
        return redirect("expenses")

    # Only allow setting UNPAID -> PAID manually (external payment),
    # and only by the share owner, expense payer, or household owner.
    is_owner = (mem.role == "owner") or (household.owner_id == request.user.id)
    if share.user_id != request.user.id and share.expense.paid_by_id != request.user.id and not is_owner:
        messages.error(request, "You cannot change this share’s status.")
        return redirect("expenses")

    # Set to PAID (one-way)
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
    # Only allow POST
    if request.method != "POST":
        return redirect("expenses")

    # Must belong to a household
    mem, household = _require_membership(request)
    if not mem:
        return redirect("home")

    # Load the share safely
    share = get_object_or_404(
        ExpenseShare.objects.select_for_update().select_related("expense", "user"),
        id=share_id, expense__household=household
    )

    # Permission: the share owner OR household owner can initiate payment
    is_owner = (mem.role == "owner") or (household.owner_id == request.user.id)
    if share.user_id != request.user.id and not is_owner:
        messages.error(request, "You can only pay your own share.")
        return redirect("expenses")

    # Already paid? nothing to do
    if share.status == ShareStatus.PAID:
        messages.info(request, "This share is already paid.")
        return redirect("expenses")

    # Stripe setup
    stripe.api_key = settings.STRIPE_SECRET_KEY

    # Build line item (amount in integer cents)
    line_items = [{
        "price_data": {
            "currency": settings.STRIPE_CURRENCY,
            "product_data": {
                "name": f"{share.expense.title} — {share.user.get_full_name() or share.user.username}",
            },
            "unit_amount": int(share.amount_cents),
        },
        "quantity": 1,
    }]

    # Redirects
    success_url = request.build_absolute_uri(reverse("stripe-success")) + f"?share_id={share.id}"
    cancel_url  = request.build_absolute_uri(reverse("stripe-cancel"))  + f"?share_id={share.id}"

    # Create Checkout Session
    session = stripe.checkout.Session.create(
        mode="payment",
        payment_method_types=["card"],
        line_items=line_items,
        customer_email=(request.user.email or None),
        success_url=success_url,
        cancel_url=cancel_url,

        # Put metadata on BOTH Session and PaymentIntent so webhook can find share_id
        metadata={
            "share_id": str(share.id),
            "expense_id": str(share.expense_id),
            "user_id": str(share.user_id),
        },
        payment_intent_data={
            "metadata": {
                "share_id": str(share.id),
                "expense_id": str(share.expense_id),
                "user_id": str(share.user_id),
            }
        },
    )

    # Persist Stripe IDs
    share.stripe_session_id = session.id
    share.stripe_payment_intent_id = session.payment_intent or ""
    share.stripe_payment_status = "created"
    share.save(update_fields=["stripe_session_id", "stripe_payment_intent_id", "stripe_payment_status", "updated_at"])

    # Send user to Stripe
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
    Stripe calls this endpoint on payment events.
    We verify the signature and mark shares as PAID on success.
    """
    payload = request.body
    sig_header = request.META.get("HTTP_STRIPE_SIGNATURE", "")

    try:
        event = stripe.Webhook.construct_event(
            payload=payload,
            sig_header=sig_header,
            secret=settings.STRIPE_WEBHOOK_SECRET
        )
    except Exception as e:
        return HttpResponse(status=400)

    # Handle the events we care about
    if event["type"] in ("checkout.session.completed", "payment_intent.succeeded"):
        data = event["data"]["object"]

        # Extract identifiers (session has metadata; payment_intent may have it too)
        meta = data.get("metadata", {}) if isinstance(data, dict) else {}
        share_id = meta.get("share_id")

        # Fallback: if we only have session id, try to locate share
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
                # update latest stripe status if available
                if "payment_status" in data:
                    share.stripe_payment_status = data["payment_status"]
                elif "status" in data:
                    share.stripe_payment_status = data["status"]
                share.save(update_fields=["status", "paid_at", "stripe_payment_status", "updated_at"])

    return HttpResponse(status=200)


# ===== Party (Events & RSVPs) =====

def _google_calendar_fetch(request, *, max_results=10, days_ahead=14):
    """
    Return (events, needs_connect, error_msg).
    - events: list of dicts with 'start', 'end', 'summary', 'location'
    - needs_connect: True if user must re-consent with calendar scope
    - error_msg: string if something went wrong
    """
    try:
        sa = request.user.social_auth.get(provider="google-oauth2")
    except Exception:
        return [], True, None  # not even logged in with Google

    data = sa.extra_data or {}
    access_token = data.get("access_token")
    refresh_token = data.get("refresh_token")  # may be missing until user consents with offline access
    token_uri = "https://oauth2.googleapis.com/token"
    client_id = sa.extra_data.get("client_id") or None
    client_secret = sa.extra_data.get("client_secret") or None

    # If we never received calendar scope, prompt connect
    scopes = set(data.get("scope", "").split()) if isinstance(data.get("scope"), str) else set()
    if "https://www.googleapis.com/auth/calendar" not in scopes and "https://www.googleapis.com/auth/calendar.readonly" not in scopes:
        # Some social-auth setups don’t store scope in extra_data; we still try with credentials below.
        pass

    if not access_token:
        return [], True, None

    # Build credentials; allow refresh if we have a refresh_token
    creds = Credentials(
        token=access_token,
        refresh_token=refresh_token,
        token_uri=token_uri,
        client_id=client_id,
        client_secret=client_secret,
        scopes=[
            "openid",
            "email",
            "profile",
            "https://www.googleapis.com/auth/calendar",  # Full calendar access
        ],
    )

    # Refresh if expired and we can
    try:
        if creds.expired and creds.refresh_token:
            creds.refresh(GoogleRequest())
            # Persist refreshed access token back into social_auth extra_data
            data.update({
                "access_token": creds.token,
                "expires": int(creds.expiry.timestamp()) if creds.expiry else data.get("expires"),
            })
            sa.extra_data = data
            sa.save(update_fields=["extra_data"])
    except Exception as e:
        # Likely missing refresh_token (user didn’t re-consent with offline access)
        return [], True, "Authorization expired. Please connect Google Calendar again."

    try:
        service = build("calendar", "v3", credentials=creds)
        now = timezone.now()
        time_min = now.isoformat()
        time_max = (now + timezone.timedelta(days=days_ahead)).isoformat()

        resp = service.events().list(
            calendarId="primary",
            timeMin=time_min,
            timeMax=time_max,
            singleEvents=True,
            orderBy="startTime",
            maxResults=max_results,
        ).execute()

        raw = resp.get("items", [])
        events = []
        for it in raw:
            start = it.get("start", {}).get("dateTime") or it.get("start", {}).get("date")
            end = it.get("end", {}).get("dateTime") or it.get("end", {}).get("date")
            summary = it.get("summary", "(no title)")
            location = it.get("location", "")
            events.append({
                "summary": summary,
                "location": location,
                "start": start,  # ISO strings (date or datetime)
                "end": end,
                "htmlLink": it.get("htmlLink"),
            })
        return events, False, None
    except Exception as e:
        # Most common: insufficient scopes, revoked, or no permission
        return [], True, "Google Calendar access not authorized."


@login_required
def party(request):
    mem, household = _require_membership(request)
    if not mem:
        return redirect("home")

    events_qs = (Event.objects
                 .filter(household=household)
                 .order_by("starts_at"))

    # Your RSVPs
    my_rsvps = {r.event_id: r.status for r in RSVP.objects.filter(event__household=household, user=request.user)}

    # NEW: Google Calendar
    gcal_events, needs_connect, gcal_error = _google_calendar_fetch(request, max_results=10, days_ahead=14)

    return render(request, "lodgr/party.html", {
        "household": household,
        "events": events_qs,
        "my_rsvps": my_rsvps,
        "RSVPStatus": RSVPStatus,
        "now": timezone.now(),
        "gcal_events": gcal_events,
        "gcal_needs_connect": needs_connect,
        "gcal_error": gcal_error,
    })


@login_required
@transaction.atomic
def event_create(request):
    mem, household = _require_membership(request)
    if not mem or request.method != "POST":
        return redirect("party")

    title = (request.POST.get("title") or "").strip()
    starts = (request.POST.get("starts_at") or "").strip()
    ends = (request.POST.get("ends_at") or "").strip()
    desc = (request.POST.get("description") or "").strip()

    if not title or not starts:
        messages.error(request, "Title and start time are required.")
        return redirect("party")

    try:
        # Expecting HTML datetime-local format: YYYY-MM-DDTHH:MM
        from datetime import datetime
        starts_at = datetime.strptime(starts, "%Y-%m-%dT%H:%M")
        starts_at = timezone.make_aware(starts_at, timezone.get_current_timezone())
        ends_at = None
        if ends:
            ends_at = datetime.strptime(ends, "%Y-%m-%dT%H:%M")
            ends_at = timezone.make_aware(ends_at, timezone.get_current_timezone())
    except ValueError:
        messages.error(request, "Invalid date/time.")
        return redirect("party")

    ev = Event.objects.create(
        household=household,
        title=title,
        starts_at=starts_at,
        ends_at=ends_at,
        description=desc,
        created_by=request.user,
    )
    # Default RSVP for creator: Going
    RSVP.objects.update_or_create(event=ev, user=request.user, defaults={"status": RSVPStatus.GOING})
    
    # Try to add event to household's Google Calendar
    if household.gcal_id:
        success, gcal_error = _add_event_to_google_calendar(request.user, household, ev)
        if success:
            messages.success(request, "Event created and added to household calendar!")
        else:
            messages.success(request, "Event created, but couldn't add to calendar: " + (gcal_error or "Unknown error"))
    else:
        messages.success(request, "Event created.")
    
    return redirect("party")


@login_required
@transaction.atomic
def event_rsvp(request, event_id: int, status: str):
    mem, household = _require_membership(request)
    if not mem or request.method != "POST":
        return redirect("party")

    if status not in RSVPStatus.values:
        messages.error(request, "Invalid RSVP.")
        return redirect("party")

    ev = get_object_or_404(Event.objects.select_for_update(), id=event_id, household=household, canceled=False)
    RSVP.objects.update_or_create(event=ev, user=request.user, defaults={"status": status})
    return redirect("party")


@login_required
@transaction.atomic
def event_cancel(request, event_id: int):
    mem, household = _require_membership(request)
    if not mem or request.method != "POST":
        return redirect("party")

    ev = get_object_or_404(Event.objects.select_for_update(), id=event_id, household=household)
    is_owner = (mem.role == "owner") or (household.owner_id == request.user.id)
    if ev.created_by_id != request.user.id and not is_owner:
        messages.error(request, "Only the creator or household owner can cancel this event.")
        return redirect("party")

    ev.canceled = True
    ev.save(update_fields=["canceled", "updated_at"])
    messages.success(request, "Event canceled.")
    return redirect("party")


@login_required
@transaction.atomic
def create_household_calendar(request):
    """
    Allow household owners to create a Google Calendar for their existing household
    """
    mem, household = _require_membership(request)
    if not mem or request.method != "POST":
        return redirect("party")
    
    # Only the household owner can create a calendar
    is_owner = (mem.role == "owner") or (household.owner_id == request.user.id)
    if not is_owner:
        messages.error(request, "Only the household owner can create a shared calendar.")
        return redirect("party")
    
    # Check if household already has a calendar
    if household.gcal_id and household.gcal_embed_src:
        messages.info(request, "This household already has a shared calendar.")
        return redirect("party")
    
    # Try to create the calendar
    calendar_id, embed_url, cal_error = _create_household_calendar(request.user, household.name)
    if calendar_id and embed_url:
        household.gcal_id = calendar_id
        household.gcal_embed_src = embed_url
        household.save(update_fields=["gcal_id", "gcal_embed_src"])
        
        # Share calendar with all existing household members
        success, share_error = _share_calendar_with_all_members(request.user, household)
        if success:
            messages.success(request, "Shared calendar created successfully and shared with all members!")
        else:
            messages.warning(request, f"Calendar created but sharing failed: {share_error}")
    else:
        messages.error(request, f"Failed to create calendar: {cal_error or 'Unknown error'}")
    
    return redirect("party")
