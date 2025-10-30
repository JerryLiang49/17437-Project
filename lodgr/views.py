from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import redirect, render
from django.contrib.auth import logout as auth_logout

from lodgr.models import Household, Membership


def login(request):
    return render(request, "lodgr/login.html")


def logout(request):
    auth_logout(request)
    return redirect("login")


@login_required
def home(request):
    membership = (
        Membership.objects.select_related("household")
        .filter(user=request.user)
        .first()
    )
    household = membership.household if membership else None
    return render(request, "lodgr/home.html", {"household": household})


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

    # Generate a unique join_code
    for _ in range(10):
        code = Household.generate_join_code()
        if not Household.objects.filter(join_code=code).exists():
            break
    else:
        messages.error(request, "Couldn’t generate a join code. Please try again.")
        return redirect("home")

    h = Household(name=name, owner=request.user, join_code=code)
    h.set_password(password)
    h.save()
    Membership.objects.create(user=request.user, household=h, role="owner")

    messages.success(
        request, f'Household "{h.name}" created. Share this join code: {h.join_code}'
    )
    return redirect("home")


@login_required
@transaction.atomic
def join_household(request):
    """
    POST: join an existing household using join_code and password.
    """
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
    messages.success(request, f'Joined household "{h.name}".')
    return redirect("home")


@login_required
@transaction.atomic
def leave_household(request):
    """
    POST: leave the current household.
    - If user is owner and there are other members: block (must transfer ownership).
    - If user is owner and last member: delete the household.
    - Otherwise: just remove membership.
    """
    if request.method != "POST":
        return redirect("home")

    membership = (
        Membership.objects.select_for_update()
        .select_related("household")
        .filter(user=request.user)
        .first()
    )
    if not membership:
        messages.info(request, "You’re not in a household.")
        return redirect("home")

    household = membership.household

    # Count members (including self)
    member_count = Membership.objects.filter(household=household).count()
    is_owner = membership.role == "owner" or household.owner_id == request.user.id

    if is_owner and member_count > 1:
        messages.error(
            request,
            "You are the household owner. Transfer ownership or remove other members before leaving.",
        )
        return redirect("home")

    # Remove this membership (may cascade to delete the household next)
    membership.delete()

    if is_owner and member_count == 1:
        # That was the last member; delete the household
        household.delete()
        messages.success(request, "You left and the household was deleted (no members remained).")
    else:
        messages.success(request, "You left the household.")

    return redirect("home")
