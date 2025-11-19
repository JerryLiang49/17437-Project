# lodgr/views.py
from __future__ import annotations

# --- Django / stdlib ---
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth import logout as auth_logout
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from PIL import Image, UnidentifiedImageError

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
)

# Centralized safety limits (overridable via Django settings for flexibility)
MAX_PROOF_IMAGE_BYTES = getattr(settings, "LODGR_MAX_PROOF_IMAGE_BYTES", 5 * 1024 * 1024)  # 5 MB default
ALLOWED_PROOF_IMAGE_FORMATS = set(
    getattr(settings, "LODGR_ALLOWED_PROOF_IMAGE_FORMATS", ["JPEG", "JPG", "PNG", "GIF", "WEBP"])
)
MAX_EXPENSE_CENTS = getattr(settings, "LODGR_MAX_EXPENSE_CENTS", 100_000_00)  # $100k default cap
MAX_EXPENSE_NOTE_LENGTH = getattr(settings, "LODGR_MAX_EXPENSE_NOTE_LENGTH", 2000)  # soft text limit for notes

# =============================================================================
# Helpers
# =============================================================================

def _require_membership(request):
    """
    Purpose:
      Gate every feature (chores, expenses, party) behind household membership.
      If a user hasn't joined/created a household yet, we block access and guide them.

    Why this design:
      - Keeps permission checks DRY and consistent.
      - Avoids NULL household bugs and accidental data leakage across tenants.

    Returns:
      (membership, household) if the user is in exactly one household (our data model enforces 1).
      (None, None) after flashing a user-facing message if not.

    Security:
      Uses request.user (already authenticated) and ensures subsequent views don't run
      on a missing household.
    """
    # Look up the membership row for the logged-in user. select_related pulls
    # the related Household object in the same SQL query to reduce round-trips.
    mem = (
        Membership.objects.select_related("household")
        .filter(user=request.user)
        .first()
    )
    if not mem:
        # No membership means they haven't joined/created a household yet, so
        # inform them and short-circuit the caller by returning (None, None).
        messages.error(request, "Join or create a household to use this page.")
        return None, None
    # When we do find a membership, return both the row and its household so the
    # calling view has all of the context it needs.
    return mem, mem.household


# ---------------- Google Calendar helper set ----------------

def _get_google_credentials(user):
    """
    Purpose:
      Safely load Google OAuth tokens from python-social-auth and refresh them if needed.
      This lets us call the Google Calendar API on behalf of the user (or owner).

    Why this design:
      - Centralizes token handling, refresh, and error reporting.
      - Keeps API code simpler in call sites.

    Returns:
      (creds, needs_connect, error_msg)
      - creds: a google.oauth2.credentials.Credentials object, or None
      - needs_connect: True if we need the user to reconnect/consent
      - error_msg: user-friendly details to show in UI
    """
    # The python-social-auth library stores OAuth tokens per provider. We try to
    # fetch the Google row for this user; failure means they've never connected.
    try:
        sa = user.social_auth.get(provider="google-oauth2")
    except Exception:
        return None, True, "Please connect your Google account first."

    data = sa.extra_data or {}
    access_token = data.get("access_token")
    refresh_token = data.get("refresh_token")

    if not access_token:
        return None, True, "No Google access token found."

    # Build credentials with full Calendar scope; refresh token may be present if user consented offline access.
    # The Credentials object wraps the raw token strings so googleapiclient can
    # transparently refresh or sign requests.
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

    # Proactively refresh if expired and refresh_token exists to avoid 401s on API calls.
    try:
        if creds.expired and creds.refresh_token:
            # The access token is no longer valid but we have a refresh token, so
            # make a refresh HTTP request to Google to obtain a new token.
            creds.refresh(GoogleRequest())
            # Persist refreshed token & expiry so future requests use the newest token.
            data.update({
                "access_token": creds.token,
                "expires": int(creds.expiry.timestamp()) if creds.expiry else data.get("expires"),
            })
            sa.extra_data = data
            sa.save(update_fields=["extra_data"])
    except Exception as e:
        # Common issues: refresh token missing (first-time no offline consent) or revoked access.
        return None, True, f"Failed to refresh Google token: {e}"

    # If nothing above failed we return the credentials so callers can make API
    # calls, along with flags indicating whether we need the user to reconnect.
    return creds, False, None


def _create_household_calendar(user, household_name):
    """
    Purpose:
      Create a shared Google Calendar per household. We do it as the owner user,
      so ACL changes are authorized.

    UX choice:
      - We also generate an embed URL so users can view the calendar inline.
      - We add a default 'reader' ACL for public visibility (simple demo UX);
        production could restrict to specific emails only.

    Returns:
      (calendar_id, embed_url, error_msg)
    """
    # Calendars can only be created when we have valid OAuth credentials for the
    # owner, so start by fetching/refreshing them.
    creds, needs_connect, error = _get_google_credentials(user)
    if needs_connect or error:
        return None, None, error or "Need to connect Google account"

    try:
        # Build a Google Calendar API client bound to the owner's credentials.
        service = build("calendar", "v3", credentials=creds)

        # Minimal calendar metadata. Timezone defaults to ET; could be made user-configurable.
        calendar = {
            "summary": f"{household_name} - Lodgr Household",
            "description": f"Shared calendar for {household_name} household members",
            "timeZone": "America/New_York",
        }
        # Issue the API call to create the calendar and capture the ID from the response.
        created = service.calendars().insert(body=calendar).execute()
        calendar_id = created["id"]

        # Provide read access without per-member invites (simplifies demo)
        rule = {"scope": {"type": "default"}, "role": "reader"}
        service.acl().insert(calendarId=calendar_id, body=rule).execute()

        # Build a nice embed URL with sane defaults for the iframe.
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
    Purpose:
      Share the household calendar (writer access) with a member by email.

    Why owner_user:
      Calendar ACL mutations must be authorized. We use the household owner's
      Google credentials to manage sharing.

    Returns:
      (success_bool, error_msg)
    """
    # Sharing only makes sense if we already provisioned a calendar.
    if not household.gcal_id:
        return False, "No Google Calendar configured for this household"
    if not member_email:
        return False, "No email address provided for member"

    # ACL changes must be performed with the owner's credentials.
    creds, needs_connect, error = _get_google_credentials(owner_user)
    if needs_connect or error:
        return False, error or "Need to connect Google account"

    try:
        # Build an API client with the owner auth.
        service = build("calendar", "v3", credentials=creds)

        # Avoid duplicate ACL rows; reading ACLs is inexpensive at our scale.
        acl_list = service.acl().list(calendarId=household.gcal_id).execute()
        for rule in acl_list.get("items", []):
            if rule.get("scope", {}).get("type") == "user" and rule["scope"].get("value") == member_email:
                return True, None

        # Writer role so members can add/cancel events as a group.
        rule = {"scope": {"type": "user", "value": member_email}, "role": "writer"}
        service.acl().insert(calendarId=household.gcal_id, body=rule).execute()
        return True, None

    except Exception as e:
        # Some backends report 'already exists' as errors; treat as success for UX smoothness.
        if any(s in str(e).lower() for s in ("already exists", "duplicate")):
            return True, None
        return False, f"Failed to share calendar: {e}"


def _remove_calendar_sharing(owner_user, household, member_email):
    """
    Purpose:
      On member removal/leave, revoke their ACL from calendar to keep access tight.

    Returns:
      (success_bool, error_msg)
    """
    # If no calendar exists there is nothing to revoke, so treat as success.
    if not household.gcal_id:
        return True, None

    # Again, only the owner can mutate ACLs via their Google credentials.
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
        # If not found, it's already removed.
        return True, None
    except Exception as e:
        # Treat 404s as success (already gone).
        if "not found" in str(e).lower() or "404" in str(e):
            return True, None
        return False, f"Failed to remove calendar sharing: {e}"


def _share_calendar_with_all_members(owner_user, household):
    """
    Purpose:
      Bulk-share calendar with all existing members (writer access).

    Why:
      When creating a calendar after some members already joined, we make sure
      everyone gets access without manual effort.

    Returns:
      (success_bool, error_msg) aggregating any per-member failures.
    """
    # Bulk share only applies when a calendar has already been created.
    if not household.gcal_id:
        return False, "No Google Calendar configured for this household"

    # Grab every membership in the household except for the owner (they already
    # have access because the calendar is tied to their Google account).
    members = Membership.objects.filter(household=household).exclude(user=owner_user)
    errors = []
    for m in members:
        if m.user.email:
            # Attempt to share with each email address and collect any failures
            # so we can display a single aggregated message.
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
    """
    Renders the login page with the Google OAuth button.
    Actual OAuth flow is handled by python-social-auth URLs.
    """
    # Render the template directly; python-social-auth handles the heavy OAuth work.
    return render(request, "lodgr/login.html")


def logout(request):
    """
    Ends the session and returns to the login screen.
    """
    auth_logout(request)
    # After ending the session redirect back to login so they can sign in again.
    return redirect("login")

# =============================================================================
# Home / Households
# =============================================================================

@login_required
def home(request):
    """
    Dashboard logic:
      - If user is in a household, show household card + member list.
      - If not, show forms to create or join.

    Why select_related:
      - Cuts down DB queries when fetching household via membership.
    """
    # Check whether the logged-in user already belongs to a household. We eager
    # load the household relationship so we can reuse it immediately below.
    mem = (
        Membership.objects.select_related("household")
        .filter(user=request.user)
        .first()
    )
    # When no membership exists we render the join/create forms; otherwise this
    # will be the Household object used for all of the dashboard data.
    household = mem.household if mem else None

    is_owner = False
    members = []
    member_count = 0

    if household:
        # Owner check: either role recorded as owner or the explicit owner FK matches.
        is_owner = (mem.role == "owner") or (household.owner_id == request.user.id)
        # Efficient single COUNT() for member total.
        member_count = Membership.objects.filter(household=household).count()

        # Preload user info for display, sorted by human-friendly name first.
        qs = (
            Membership.objects.select_related("user")
            .filter(household=household)
            .order_by("user__first_name", "user__username")
        )
        for m in qs:
            # Produce a lightweight dict per member for the template: includes
            # display name, whether this entry represents the logged-in user,
            # and whether that member is the owner.
            members.append(
                {
                    "user_id": m.user_id,
                    "name": (m.user.get_full_name() or m.user.username),
                    "you": (m.user_id == request.user.id),
                    "is_owner": (m.role == "owner") or (household.owner_id == m.user_id),
                }
            )

    # Ship everything needed by templates: household context plus computed
    # member list/count and boolean flags for conditional UI states.
    return render(
        request,
        "lodgr/home.html",
        {"household": household, "is_owner": is_owner, "members": members, "member_count": member_count},
    )


@login_required
@transaction.atomic
def createHousehold(request):
    """
    POST-only:
      - Creates a new household with a join_code + hashed password.
      - Attempts to create a Google Calendar immediately for best UX.
      - Adds current user as owner membership.

    Why @transaction.atomic:
      - Guarantees the household and membership are consistent if anything fails.
      - Either all steps commit, or none do.
    """
    if request.method != "POST":
        # Guard clause: only POST submissions should reach here. Non-POST
        # requests get bounced to the dashboard where the form lives.
        return redirect("home")

    # Serialize household creation per user so double-submits cannot slip past
    # the membership uniqueness constraint.
    get_user_model().objects.select_for_update().get(pk=request.user.id)

    # Enforce single-household membership (also backed by DB constraint).
    if Membership.objects.filter(user=request.user).exists():
        messages.info(request, "You’re already in a household.")
        return redirect("home")

    # Extract and normalize the household name + password from the POST body.
    name = (request.POST.get("name") or "").strip()
    password = request.POST.get("password") or ""
    if not name or not password:
        messages.error(request, "Household name and password are required.")
        return redirect("home")

    name_max = Household._meta.get_field("name").max_length
    if len(name) > name_max:
        messages.error(request, f"Household name must be {name_max} characters or fewer.")
        return redirect("home")

    # Instantiate the Household (without saving yet) and hash the chosen
    # password so only a salted hash makes it to the database.
    h = Household(name=name, owner=request.user)
    h.set_password(password)

    # Bonus UX: auto-provision a shared calendar on creation so members can see
    # it immediately without extra clicks.
    cal_id, embed_url, cal_err = _create_household_calendar(request.user, name)
    if cal_id and embed_url:
        # Only set the calendar fields when the API call succeeded.
        h.gcal_id = cal_id
        h.gcal_embed_src = embed_url

    # Persist the household while handling rare join-code collisions via DB
    # constraints instead of just a manual pre-check.
    saved = False
    max_attempts = 10
    for attempt in range(max_attempts):
        code = Household.generate_join_code()
        if Household.objects.filter(join_code=code).exists():
            continue
        h.join_code = code
        try:
            # Nested atomic block → savepoint so we can retry without rolling
            # back the entire view if a unique constraint trips.
            with transaction.atomic():
                h.save()
        except IntegrityError:
            if attempt == max_attempts - 1:
                messages.error(request, "Couldn’t generate a join code. Try again.")
                return redirect("home")
            continue
        saved = True
        break

    if not saved:
        messages.error(request, "Couldn’t generate a join code. Try again.")
        return redirect("home")

    membership, created = Membership.objects.get_or_create(
        user=request.user, defaults={"household": h, "role": "owner"}
    )
    if not created:
        # Another request finished creating a household for this user first;
        # delete the newly created household to avoid an orphan and bail.
        h.delete()
        messages.info(request, "You’re already in a household.")
        return redirect("home")

    # Tailored messaging depending on calendar provisioning result.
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
    """
    POST-only:
      - Validates join_code + password.
      - Adds membership.
      - If the household has a Google Calendar, shares it with the new member by email.

    Security:
      - Locks the row with select_for_update to avoid race conditions on concurrent joins.
    """
    if request.method != "POST":
        # Join flow should only be invoked via POST submission from the form.
        return redirect("home")

    # Lock the user row so two concurrent join attempts cannot both insert
    # memberships for the same account.
    get_user_model().objects.select_for_update().get(pk=request.user.id)

    if Membership.objects.filter(user=request.user).exists():
        messages.info(request, "You’re already in a household.")
        return redirect("home")

    # Normalize the join code (upper-case for consistent matching) and password.
    join_code = (request.POST.get("join_code") or "").strip().upper()
    password = (request.POST.get("password") or "").strip()
    if not join_code or not password:
        messages.error(request, "Join code and password are required.")
        return redirect("home")

    join_code_max = Household._meta.get_field("join_code").max_length
    if len(join_code) > join_code_max:
        messages.error(request, "Join code is invalid.")
        return redirect("home")

    try:
        # select_for_update locks the target household row so simultaneous join
        # operations cannot interfere with password checks or counts.
        h = Household.objects.select_for_update().get(join_code=join_code)
    except Household.DoesNotExist:
        messages.error(request, "Invalid join code.")
        return redirect("home")

    if not h.check_password(password):
        messages.error(request, "Incorrect household password.")
        return redirect("home")

    # Persist the membership linking this user to the household. Role defaults
    # to "member" for joiners.
    membership, created = Membership.objects.get_or_create(
        user=request.user, defaults={"household": h, "role": "member"}
    )
    if not created:
        messages.info(request, "You’re already in a household.")
        return redirect("home")

    # Calendar sharing: use owner's Google credentials to grant write access.
    if h.gcal_id and request.user.email:
        ok, err = _add_calendar_sharing(h.owner, h, request.user.email)
        if not ok and err:
            messages.warning(request, f'Joined household but calendar sharing failed: {err}')
        else:
            messages.success(request, f'Joined household "{h.name}" and added to shared calendar.')
    else:
        messages.success(request, f'Joined household "{h.name}".')

    # No further data to show on this POST action, so head back to the dashboard.
    return redirect("home")


@login_required
@transaction.atomic
def leave_household(request):
    """
    POST-only:
      - If non-owner leaves, we revoke their calendar ACL (if set).
      - If owner is the last member, deleting their membership deletes the household too.
      - If owner still has other members, we require ownership transfer/removal first.

    Data integrity:
      - Uses select_for_update to prevent interleaving updates while determining counts and roles.
    """
    if request.method != "POST":
        # Leaving is a POST-only action triggered by a form button.
        return redirect("home")

    # Lock the membership row so counts/role checks stay consistent while we
    # decide what to do.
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
        # Owners cannot abandon a household while other members remain, so we
        # direct them to move ownership or prune members first.
        messages.error(request, "You are the owner. Transfer ownership or remove other members first.")
        return redirect("home")

    # Revoke calendar access for non-owner leaving to keep ACL tidy.
    if h.gcal_id and request.user.email and not is_owner:
        ok, err = _remove_calendar_sharing(h.owner, h, request.user.email)
        if not ok and err:
            messages.warning(request, f'Left household but calendar sharing removal failed: {err}')

    # Finally remove the membership now that we handled ACLs and checks.
    mem.delete()
    if is_owner and member_count == 1:
        # Owner was the only member -> delete the empty household to avoid dangling objects.
        h.delete()
        messages.success(request, "You left and the household was deleted (no members remained).")
    else:
        messages.success(request, "You left the household.")
    return redirect("home")


@login_required
@transaction.atomic
def remove_member(request, user_id: int):
    """
    POST-only (owner action):
      - Owner removes a specific member by user_id.
      - We disallow removing the owner via this endpoint to prevent lockouts.
      - If calendar exists, revoke the member's ACL first.

    Why transaction:
      - Ensures ACL revocation and membership delete are consistent.
    """
    if request.method != "POST":
        # Removing someone is a POST-only action from a form/button.
        return redirect("home")

    # Same locking approach as leave_household: hold our membership row while we
    # inspect/modify related data.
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

    # Look up the member the owner is trying to remove within the same household.
    target = Membership.objects.filter(household=h, user_id=user_id).first()
    if not target:
        messages.error(request, "Member not found.")
        return redirect("home")

    if (target.role == "owner") or (h.owner_id == target.user_id):
        messages.error(request, "You cannot remove the household owner.")
        return redirect("home")

    # Keep calendar ACLs in sync with membership.
    if h.gcal_id and target.user.email:
        ok, err = _remove_calendar_sharing(request.user, h, target.user.email)
        if not ok and err:
            messages.warning(request, f"Member removed but calendar sharing removal failed: {err}")

    # All guards passed, so delete the membership row.
    target.delete()
    messages.success(request, "Member removed from the household.")
    return redirect("home")

# =============================================================================
# Chores
# =============================================================================

@login_required
def chores(request):
    """
    Chores dashboard:
      - Shows all chores in this household (grouped/sorted).
      - Builds a per-member 'workload' view with total difficulty remaining.

    Performance:
      - select_related('assigned_to') to avoid N+1 queries on assignee names.
      - Precomputes member workloads in Python for simple display logic.
    """
    mem, household = _require_membership(request)
    if not mem:
        # _require_membership already flashed the correct error message.
        return redirect("home")

    # Pull the full set of chores for this household along with related assignee
    # so we can show names without extra DB hits.
    chores_qs = (
        Chore.objects.select_related("assigned_to")
        .filter(household=household)
        .order_by("status", "due_date", "-created_at")
    )

    # Build a member list (with associated user rows) for selectors and
    # workload calculations.
    members_qs = (
        Membership.objects.select_related("user")
        .filter(household=household)
        .order_by("user__first_name", "user__username")
    )
    members = [
        {"id": m.user_id, "name": (m.user.get_full_name() or m.user.username), "user": m.user}
        for m in members_qs
    ]

    # Build quick per-member list of outstanding chores and accumulated difficulty.
    members_assigned = []
    for m in members:
        # Filter the chores query in memory to ones assigned to this user that
        # are still outstanding.
        mine = [c for c in chores_qs if c.assigned_to_id == m["id"] and c.status != ChoreStatus.DONE]
        members_assigned.append(
            {"id": m["id"], "name": m["name"], "chores": mine, "total_difficulty": sum(c.difficulty for c in mine)}
        )

    # Feed the template all the computed structures so it can render the table
    # of chores plus per-member workload summaries.
    return render(
        request,
        "lodgr/chores.html",
        {"household": household, "chores": chores_qs, "members": members, "members_assigned": members_assigned, "ChoreStatus": ChoreStatus},
    )


@login_required
@transaction.atomic
def chore_create(request):
    """
    POST-only:
      - Validates chore title, difficulty, optional due date.
      - Optional direct assignment to a member in the same household.

    Why difficulty:
      - Enables fair balancing when auto-assigning chores (see chore_assign).
    """
    mem, household = _require_membership(request)
    if not mem or request.method != "POST":
        # Either they lack a household or tried to access via GET—redirect.
        return redirect("chores")

    # Normalize form values so validation is easier.
    title = (request.POST.get("title") or "").strip()
    assigned_to_id = request.POST.get("assigned_to") or ""
    due = (request.POST.get("due_date") or "").strip()
    difficulty_raw = request.POST.get("difficulty", "").strip()

    if not title:
        messages.error(request, "Title is required.")
        return redirect("chores")

    title_max = Chore._meta.get_field("title").max_length
    if len(title) > title_max:
        messages.error(request, f"Title must be {title_max} characters or fewer.")
        return redirect("chores")

    # Difficulty is an int in [1..5]; reject out-of-range values.
    try:
        difficulty = int(difficulty_raw) if difficulty_raw else 1
        if difficulty < 1 or difficulty > 5:
            raise ValueError
    except ValueError:
        messages.error(request, "Difficulty must be an integer between 1 and 5.")
        return redirect("chores")

    # Only allow assigning to a user in the same household.
    assigned_to = None
    if assigned_to_id and Membership.objects.filter(household=household, user_id=assigned_to_id).exists():
        # Only load the user object when the selected ID truly belongs to this
        # household, preventing cross-household assignment.
        assigned_to = get_user_model().objects.filter(id=assigned_to_id).first()

    # Parse due date from HTML <input type="date"> format (YYYY-MM-DD).
    due_date = None
    if due:
        try:
            from datetime import datetime

            due_date = datetime.strptime(due, "%Y-%m-%d").date()
        except ValueError:
            messages.error(request, "Invalid due date.")
            return redirect("chores")

    # With all validation done, persist the new chore row.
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
    POST-only:
      Greedy balancing by difficulty:
        1) Shuffle chores to break ties.
        2) Sort by difficulty desc so harder tasks are placed first.
        3) Always assign the next chore to the member with the lowest current total.

      Why this algorithm:
        - Simple, explainable, and near-optimal for small N.
        - Avoids one person accumulating all hard chores.
    """
    mem, household = _require_membership(request)
    if not mem or request.method != "POST":
        return redirect("chores")

    # Grab the actual User objects for every household member so we can assign
    # chores to them directly.
    members = [m.user for m in Membership.objects.select_related("user").filter(household=household)]
    if not members:
        messages.error(request, "No household members to assign chores to.")
        return redirect("chores")

    # Lock TODO chores while we assign them so concurrent requests do not clobber
    # each other's updates.
    chores_to_assign = list(
        Chore.objects.select_for_update().filter(household=household, status=ChoreStatus.TODO)
    )
    if not chores_to_assign:
        messages.info(request, "No TODO chores to assign.")
        return redirect("chores")

    # Use a secure RNG (SystemRandom) for unbiased randomness in tie situations.
    from random import SystemRandom

    rng = SystemRandom()
    rng.shuffle(chores_to_assign)               # break equal-difficulty ties randomly
    chores_to_assign.sort(key=lambda c: c.difficulty, reverse=True)  # largest first
    rng.shuffle(members)                         # initial tie-breaker among members

    # Track total assigned difficulty per member so we can always choose the
    # person with the lightest load.
    totals = {u.id: 0 for u in members}

    for chore in chores_to_assign:
        # Find every member tied for the lowest current workload.
        min_total = min(totals.values())
        candidates = [uid for uid, t in totals.items() if t == min_total]
        chosen_id = rng.choice(candidates)
        user_obj = next(u for u in members if u.id == chosen_id)

        # Persist the chosen assignment and keep our totals tracker in sync.
        chore.assigned_to = user_obj
        chore.save(update_fields=["assigned_to", "updated_at"])
        totals[chosen_id] += chore.difficulty

    messages.success(request, "Chores assigned randomly and balanced by difficulty.")
    return redirect("chores")


@login_required
def chore_toggle_done(request, chore_id: int):
    """
    POST-only:
      - Only the current assignee can mark a chore as done (prevents drive-by toggles).
      - Requires an image 'proof' upload (simple accountability signal).
      - Marks completion timestamp and user.

    Why image proof:
      - Demonstrates file handling and simple anti-cheat mechanism for demos.
    """
    mem, household = _require_membership(request)
    if not mem or request.method != "POST":
        return redirect("chores")

    proof = request.FILES.get("proof_image")
    if not proof:
        messages.error(request, "Please attach a photo as proof to complete this chore.")
        return redirect("chores")

    file_size = getattr(proof, "size", None)
    if file_size and file_size > MAX_PROOF_IMAGE_BYTES:
        max_size_mb = round(MAX_PROOF_IMAGE_BYTES / (1024 * 1024), 2)
        messages.error(request, f"Image is too large. Please upload a file under {max_size_mb} MB.")
        return redirect("chores")

    content_type = (getattr(proof, "content_type", "") or "").lower()
    if content_type and not content_type.startswith("image/"):
        messages.error(request, "The uploaded file must be an image.")
        return redirect("chores")

    image_format = ""
    try:
        proof.seek(0)
        with Image.open(proof) as uploaded_image:
            uploaded_image.verify()
            image_format = (uploaded_image.format or "").upper()
    except (UnidentifiedImageError, OSError):
        messages.error(request, "The uploaded file is not a valid image.")
        return redirect("chores")
    finally:
        try:
            proof.seek(0)
        except Exception:
            pass

    if image_format and image_format not in ALLOWED_PROOF_IMAGE_FORMATS:
        messages.error(request, "Unsupported image format. Please upload a JPG, PNG, GIF, or WEBP file.")
        return redirect("chores")

    # Perform the chore status update within a tight transaction so SQLite only
    # holds the write lock during the quick DB work, not while we run image
    # validation above.
    with transaction.atomic():
        chore = get_object_or_404(
            Chore.objects.select_for_update(), id=chore_id, household=household
        )

        if chore.status == ChoreStatus.DONE:
            messages.info(request, "This chore is already marked as done.")
            return redirect("chores")

        if not chore.assigned_to_id or chore.assigned_to_id != request.user.id:
            messages.error(request, "Only the assigned user can complete this chore.")
            return redirect("chores")

        chore.proof_image = proof
        chore.status = ChoreStatus.DONE
        chore.completed_by = request.user
        chore.completed_at = timezone.now()
        chore.save(
            update_fields=[
                "proof_image",
                "status",
                "completed_by",
                "completed_at",
                "updated_at",
            ]
        )

    messages.success(request, "Chore completed with proof. Nice work!")
    return redirect("chores")


@login_required
@transaction.atomic
def chore_delete(request, chore_id: int):
    """
    POST-only:
      - Only allows deleting chores that are already DONE.
      - Keeps the "proof of completion" process meaningful and avoids accidental loss.

    Why not allow deleting TODO:
      - Preserves accountability and history; DONE chores are effectively archived artifacts.
    """
    mem, household = _require_membership(request)
    if not mem or request.method != "POST":
        return redirect("chores")

    chore = get_object_or_404(Chore.objects.select_for_update(), id=chore_id, household=household)
    if chore.status != ChoreStatus.DONE:
        messages.error(request, "You can only delete chores that are already completed.")
        return redirect("chores")

    # Safe to delete since it's already marked DONE.
    chore.delete()
    messages.success(request, "Completed chore deleted.")
    return redirect("chores")

# =============================================================================
# Expenses (with Stripe test flow)
# =============================================================================

@login_required
def expenses(request):
    """
    Expenses dashboard:
      - Lists household expenses with prefetch of share records to avoid N+1.
      - Provides member list for "paid by" selector.

    Performance:
      - select_related(paid_by) and prefetch_related(shares__user) reduce query count significantly.
    """
    mem, household = _require_membership(request)
    if not mem:
        return redirect("home")

    # Pull expenses along with payer and share data so the template has
    # everything it needs without hitting the database repeatedly.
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
    """
    POST-only:
      - Creates an expense, then splits evenly across all current members (by cents).
      - Payer is auto-marked as PAID; everyone else is UNPAID.

    Money handling:
      - Store all amounts as integer cents (no floats) to avoid rounding errors.
      - Remainder cents are distributed to the first N members for exact totals.
    """
    mem, household = _require_membership(request)
    if not mem or request.method != "POST":
        return redirect("expenses")

    # Normalize each input so validation logic doesn't have to deal with None.
    title = (request.POST.get("title") or "").strip()
    amount_str = (request.POST.get("total") or "").strip()
    paid_by_id = (request.POST.get("paid_by") or "").strip()
    note = (request.POST.get("note") or "").strip()

    if not title or not amount_str or not paid_by_id:
        messages.error(request, "Title, amount, and payer are required.")
        return redirect("expenses")

    title_max = Expense._meta.get_field("title").max_length
    if len(title) > title_max:
        messages.error(request, f"Title must be {title_max} characters or fewer.")
        return redirect("expenses")

    if note and len(note) > MAX_EXPENSE_NOTE_LENGTH:
        messages.error(request, f"Note must be {MAX_EXPENSE_NOTE_LENGTH} characters or fewer.")
        return redirect("expenses")

    try:
        paid_by_int = int(paid_by_id)
    except (TypeError, ValueError):
        messages.error(request, "Invalid payer selection.")
        return redirect("expenses")

    if not Membership.objects.filter(household=household, user_id=paid_by_int).exists():
        messages.error(request, "Payer must be a household member.")
        return redirect("expenses")

    # Parse to cents using Decimal quantize for precision and predictable rounding.
    try:
        amt = Decimal(amount_str).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        total_cents = int(amt * 100)
    except Exception:
        messages.error(request, "Invalid amount.")
        return redirect("expenses")

    if total_cents <= 0:
        messages.error(request, "Amount must be greater than zero.")
        return redirect("expenses")
    if total_cents > MAX_EXPENSE_CENTS:
        messages.error(request, "Amount exceeds the maximum allowed for a single expense.")
        return redirect("expenses")

    # Create the core Expense row before generating share records.
    expense = Expense.objects.create(
        household=household,
        title=title,
        total_cents=total_cents,
        paid_by_id=paid_by_int,
        created_by=request.user,
        note=note,
    )

    # Snapshot current membership for equal split.
    member_ids = list(
        Membership.objects.filter(household=household).values_list("user_id", flat=True)
    )
    if not member_ids:
        messages.warning(request, "No members to split with; expense created without shares.")
        return redirect("expenses")

    # Split evenly by cents so we avoid floating point issues. Any remainder gets
    # distributed to the first few members so totals still add up exactly.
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
    POST-only (manual path):
      - One-way mark UNPAID -> PAID for cases where people settle cash/Venmo outside the app.
      - Allowed actors: share owner, expense payer, or household owner.

    Guardrails:
      - If already PAID, we don't allow toggling back to UNPAID (reduces disputes).
    """
    mem, household = _require_membership(request)
    if not mem or request.method != "POST":
        return redirect("expenses")

    # Lock the specific share row (and load the parent expense for permission
    # checks) so that toggling cannot race with the webhook.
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
    # Note: this field is also used by webhook; here we annotate the manual nature.
    share.stripe_payment_status = share.stripe_payment_status or "manually_marked_paid"
    share.save(update_fields=["status", "paid_at", "stripe_payment_status", "updated_at"])
    messages.success(request, "Marked as paid.")
    return redirect("expenses")


@login_required
@transaction.atomic
def expense_delete(request, expense_id: int):
    """
    POST-only:
      - Delete an expense (and its shares) if the requester is the creator or household owner.

    Why restricted:
      - Prevents arbitrary deletion by non-owners which could cause disputes.
    """
    mem, household = _require_membership(request)
    if not mem or request.method != "POST":
        return redirect("expenses")

    exp = get_object_or_404(Expense.objects.select_for_update(), id=expense_id, household=household)
    is_owner = (mem.role == "owner") or (household.owner_id == request.user.id)
    if exp.created_by_id != request.user.id and not is_owner:
        messages.error(request, "Only the creator or household owner can delete this expense.")
        return redirect("expenses")

    # All checks passed: remove the expense and its cascaded shares.
    exp.delete()
    messages.success(request, "Expense deleted.")
    return redirect("expenses")


@login_required
@transaction.atomic
def expense_share_checkout(request, share_id: int):
    """
    POST-only (Stripe test mode):
      - Creates a Stripe Checkout Session for a single unpaid share.
      - Redirects the user to Stripe-hosted payment page, then back to success/cancel endpoints.

    Why Stripe Checkout:
      - We avoid storing card data; Stripe hosts the payment UI.
      - Metadata carries share_id so the webhook can mark it paid.

    Security:
      - Uses server-side secret key.
      - Webhook will verify signatures before trusting events.
    """
    if request.method != "POST":
        return redirect("expenses")

    mem, household = _require_membership(request)
    if not mem:
        return redirect("home")

    # Lock the share row and load the related expense + user so we can enforce
    # permissions and update the row with Stripe IDs atomically.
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
        # Don't create duplicate checkout sessions once the share is settled.
        messages.info(request, "This share is already paid.")
        return redirect("expenses")

    # Configure the Stripe library with our server-side secret key before making
    # any API calls.
    stripe.api_key = settings.STRIPE_SECRET_KEY

    # One line item = this share's exact cents value.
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

    # Send the user back to our app regardless of payment outcome so we can
    # display friendly messaging.
    success_url = request.build_absolute_uri(reverse("stripe-success")) + f"?share_id={share.id}"
    cancel_url = request.build_absolute_uri(reverse("stripe-cancel")) + f"?share_id={share.id}"

    session = stripe.checkout.Session.create(
        mode="payment",
        payment_method_types=["card"],
        line_items=line_items,
        customer_email=(request.user.email or None),
        success_url=success_url,
        cancel_url=cancel_url,
        # Duplicate metadata on Session and PaymentIntent so either event type can find the share.
        metadata={"share_id": str(share.id), "expense_id": str(share.expense_id), "user_id": str(share.user_id)},
        payment_intent_data={
            "metadata": {"share_id": str(share.id), "expense_id": str(share.expense_id), "user_id": str(share.user_id)}
        },
    )

    # Persist Stripe identifiers; webhook will also update status later.
    share.stripe_session_id = session.id
    share.stripe_payment_intent_id = session.payment_intent or ""
    share.stripe_payment_status = "created"
    # Save Stripe IDs/status so the webhook can match the eventual success event
    # to this database row.
    share.save(update_fields=["stripe_session_id", "stripe_payment_intent_id", "stripe_payment_status", "updated_at"])

    # Redirect the browser to Stripe's hosted checkout page.
    return redirect(session.url, permanent=False)


@login_required
def stripe_success(request):
    """
    Landing page after Stripe payment success. We don't mark paid here
    to avoid trusting the client; we wait for the signed webhook to confirm.
    """
    # The webhook is the source of truth, so simply let the user know status
    # will change once Stripe notifies us.
    messages.success(request, "If your payment succeeded, it’ll show as paid shortly.")
    return redirect("expenses")


@login_required
def stripe_cancel(request):
    """Landing page if the user aborts payment on Stripe."""
    messages.info(request, "Payment canceled.")
    return redirect("expenses")


@csrf_exempt
@transaction.atomic
def stripe_webhook(request):
    """
    Stripe webhook:
      - Validates the event signature.
      - On success events, locate the ExpenseShare via metadata/session id.
      - Marks the share PAID with a server-side timestamp.

    Why webhook instead of client redirect:
      - Prevents spoofing; only Stripe-signed events update our DB.
    """
    payload = request.body
    sig_header = request.META.get("HTTP_STRIPE_SIGNATURE", "")

    try:
        # Verify that the request truly originated from Stripe using the shared secret.
        event = stripe.Webhook.construct_event(
            payload=payload, sig_header=sig_header, secret=settings.STRIPE_WEBHOOK_SECRET
        )
    except Exception:
        return HttpResponse(status=400)

    if event["type"] in ("checkout.session.completed", "payment_intent.succeeded"):
        data = event["data"]["object"]
        meta = data.get("metadata", {}) if isinstance(data, dict) else {}
        share_id = meta.get("share_id")

        # Fallback for some flows where we only have the session id.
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
                # Update the share atomically so manual toggles or double webhooks
                # cannot create inconsistent states.
                share.status = ShareStatus.PAID
                share.paid_at = timezone.now()
                # Capture Stripe’s terminal status for audit/debug.
                share.stripe_payment_status = data.get("payment_status") or data.get("status") or "succeeded"
                share.save(update_fields=["status", "paid_at", "stripe_payment_status", "updated_at"])

    # Stripe expects a 2xx response when we successfully handled the webhook.
    return HttpResponse(status=200)

# =============================================================================
# Party (events & RSVPs + Google Calendar read)
# =============================================================================

def _google_calendar_fetch(request, *, max_results=10, days_ahead=14):
    """
    Lightweight reader for the current user's primary Google Calendar.
    We show upcoming events as a convenience next to the embedded household calendar.

    Flow:
      - Load creds from social-auth, refresh if needed.
      - Query events between now and now+N days.
      - Return a normalized list for rendering.
    """
    try:
        sa = request.user.social_auth.get(provider="google-oauth2")
    except Exception:
        # Without a stored OAuth connection we cannot talk to Google.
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
    """
    Party tab (Google Calendar only):
      - If a household calendar exists, we render it via iframe (embed URL stored on Household).
      - We ALSO show the current user's upcoming Google events as a sidebar list.
      - If Google auth is missing/expired, we show a friendly message to reconnect.

    Rationale:
      - Keeps all event data in Google Calendar (single source of truth).
      - Avoids building/maintaining our own event models and sync logic.
    """
    mem, household = _require_membership(request)
    if not mem:
        return redirect("home")

    # Pull user's upcoming events for context next to the embedded household calendar.
    gcal_events, needs_connect, gcal_error = _google_calendar_fetch(request, max_results=10, days_ahead=14)

    return render(request, "lodgr/party.html", {
        "household": household,
        "now": timezone.now(),
        "gcal_events": gcal_events,
        "gcal_needs_connect": needs_connect,
        "gcal_error": gcal_error,
    })

@login_required
@transaction.atomic
def create_household_calendar(request):
    """
    POST-only (owner action):
      - Creates a new Google Calendar tied to this household and stores its ID + embed URL.
      - Shares writer access with all existing members.

    Why owner-only:
      - Simplifies permissions; a single authority manages calendar ACLs.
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
