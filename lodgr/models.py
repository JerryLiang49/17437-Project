# lodgr/models.py
from __future__ import annotations

import secrets
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password, check_password
from django.core.validators import MinValueValidator, MaxValueValidator
from django.db import models

# We always reference the active AUTH_USER_MODEL (works with custom users).
User = get_user_model()

# ===== Base =====

class TimeStampedModel(models.Model):
    """
    Mixin for created/updated timestamps.
    Why:
      - Nearly every table benefits from "when was this created/changed?"
      - Centralized here to avoid repeating fields in each model.
    """
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)  # indexed for "latest items" queries
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True  # no table for this; fields are injected into subclasses


# ===== Profile (optional) =====

class Profile(TimeStampedModel):
    """
    Optional user profile.
    Why:
      - Keeps app-specific profile data out of the core User model.
      - Easy extension point for avatars, bios, and gamification points.
    """
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="profile")
    bio = models.TextField(blank=True)
    image = models.ImageField(upload_to='profile_pics/', blank=True)  # media/ storage-backed image
    points = models.IntegerField(default=0)  # simple score we can increment for engagement

    def __str__(self) -> str:
        return f"Profile({self.user.username})"


# ===== Household & Membership =====

class Household(TimeStampedModel):
    """
    A shared 'home' that members join.
    Core responsibilities:
      - Auth to join (join_code + password).
      - Knows the owner (who can manage membership).
      - Optionally linked to a Google Calendar (gcal_id + embed URL).
    """
    name = models.CharField(max_length=120)
    owner = models.ForeignKey(User, on_delete=models.PROTECT, related_name="owned_households")
    # Join by human-friendly code (non-guessable alphabet) + shared password
    join_code = models.CharField(max_length=12, unique=True, db_index=True)
    password_hash = models.CharField(max_length=128)

    # Google Calendar integration (created by owner’s Google account)
    gcal_id = models.CharField(
        max_length=500, blank=True, null=True,
        help_text="Google Calendar ID for this household"
    )
    gcal_embed_src = models.URLField(
        max_length=5000,
        blank=True, null=True,
        help_text="Google Calendar embed URL"
    )

    class Meta:
        indexes = [
            models.Index(fields=["join_code"]),          # fast lookup when joining
            models.Index(fields=["owner", "created_at"]),# owner dashboards & recent households
        ]

    def __str__(self) -> str:
        return f"Household({self.name}, code={self.join_code})"

    # --- Auth helpers for joining a household securely ---

    def set_password(self, raw_password: str) -> None:
        """
        Store a hashed password (Django's PBKDF2 by default).
        Why:
          - Never store plaintext passwords.
        """
        self.password_hash = make_password(raw_password)

    def check_password(self, raw_password: str) -> bool:
        """Validate a join attempt using constant-time hash check."""
        return check_password(raw_password, self.password_hash)

    # --- Convenience helpers used by views/templates ---

    @property
    def member_count(self) -> int:
        """Handy computed value for display; avoids extra logic in templates."""
        return Membership.objects.filter(household=self).count()

    def is_member(self, user: User) -> bool:
        """Constant-timeish membership check (delegated to DB)."""
        return Membership.objects.filter(household=self, user=user).exists()

    def is_owner(self, user: User) -> bool:
        """Explicit owner check—used to gate privileged actions."""
        return self.owner_id == getattr(user, "id", None)

    def add_member(self, user: User, role: str = "member") -> "Membership":
        """
        Utility to attach a user to the household.
        get_or_create avoids duplicate rows if called twice in a race.
        """
        membership, _ = Membership.objects.get_or_create(
            user=user, household=self, defaults={"role": role}
        )
        return membership

    @staticmethod
    def generate_join_code(length: int = 6) -> str:
        """
        Generate a short, human-readable join code.
        Alphabet avoids ambiguous characters like I/1 and O/0.
        Uses 'secrets' for cryptographic randomness.
        """
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        return "".join(secrets.choice(alphabet) for _ in range(length))


class Membership(TimeStampedModel):
    """
    A user’s membership in exactly one household.
    Design:
      - We enforce one-household-per-user via DB constraint (see Meta.constraints).
      - Also keep a 'role' for owner vs member UX/permissions.
    """
    ROLE_CHOICES = (("owner", "Owner"), ("member", "Member"))

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="memberships")
    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="memberships")
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, default="member")
    points = models.IntegerField(default=0)  # engagement or reward points

    class Meta:
        constraints = [
            # A user can only be in ONE household in our app model.
            models.UniqueConstraint(fields=["user"], name="unique_user_single_household"),
            # Defensive uniqueness (user, household) as well.
            models.UniqueConstraint(fields=["user", "household"], name="unique_user_household_pair"),
        ]
        indexes = [
            models.Index(fields=["household", "role"]),  # list members by role quickly
            models.Index(fields=["user"]),               # reverse lookups for dashboards
        ]

    def __str__(self) -> str:
        return f"Membership(user={self.user.username}, household={self.household.name}, role={self.role})"


# ===== Chores =====

class ChoreStatus(models.TextChoices):
    """
    Simple finite state for chores.
    We only support TODO/DONE to keep the UX tight.
    """
    TODO = "todo", "To do"
    DONE = "done", "Done"


class Chore(TimeStampedModel):
    """
    A task in a household.
    Key points:
      - Optional assignment to a specific user.
      - Optional due date and difficulty (1..5) for fair balancing and prioritization.
      - Proof-of-completion fields support “photo evidence” UX in views.
    """
    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="chores")
    title = models.CharField(max_length=200)
    assigned_to = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="assigned_chores"
    )
    due_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=12, choices=ChoreStatus.choices, default=ChoreStatus.TODO)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="created_chores")

    # Done-proofing (used by the "must upload an image to complete" rule)
    proof_image = models.ImageField(upload_to="chore_proofs/", null=True, blank=True)
    completed_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="completed_chores"
    )
    completed_at = models.DateTimeField(null=True, blank=True)

    # Difficulty drives the greedy balancer in views (chore_assign)
    difficulty = models.IntegerField(
        default=1,
        validators=[MinValueValidator(1), MaxValueValidator(5)],
        help_text="Difficulty rating 1 (easiest) — 5 (hardest)",
    )

    class Meta:
        ordering = ["status", "due_date", "-created_at"]  # sensible default order: status → soonest due → newest
        indexes = [
            models.Index(fields=["household", "status"]),  # common filters (household board, status lanes)
            models.Index(fields=["assigned_to"]),           # "my chores" queries
        ]

    def __str__(self) -> str:
        who = self.assigned_to.get_full_name() or self.assigned_to.username if self.assigned_to else "Unassigned"
        return f"Chore({self.title} → {who})"

    @property
    def is_overdue(self) -> bool:
        """Convenience for red badges in the UI."""
        return bool(self.due_date and self.status != ChoreStatus.DONE and self.due_date < date.today())


# ===== Expenses =====

class Expense(TimeStampedModel):
    """
    A bill paid by one member and split among all members.
    Money handling:
      - Store amounts as integer cents (no float rounding issues).
      - Separate shares are in ExpenseShare.
    """
    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="expenses")
    title = models.CharField(max_length=200)
    total_cents = models.IntegerField()  # cents to avoid floating-point errors
    paid_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="expenses_paid")
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="expenses_created")
    note = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]  # newest expenses first for dashboards
        indexes = [
            models.Index(fields=["household", "-created_at"]),  # recent expenses per household
        ]

    def __str__(self) -> str:
        return f"Expense({self.title}, ${self.total_dollars})"

    @property
    def total_dollars(self) -> str:
        """Display helper for templates (format cents → '12.34')."""
        return f"{Decimal(self.total_cents) / Decimal(100):.2f}"


class ShareStatus(models.TextChoices):
    """
    Minimal state machine for a share:
      - UNPAID: default for non-payer shares
      - PAID: once marked by webhook or manual toggle (see views)
    """
    UNPAID = "unpaid", "Unpaid"
    PAID = "paid", "Paid"


class ExpenseShare(TimeStampedModel):
    """
    A member’s portion of an Expense.
    Design:
      - (expense, user) is unique: one share per person per expense.
      - status/paid_at track settlement.
      - Stripe fields allow us to reconcile webhooks and client flows.
    """
    expense = models.ForeignKey(Expense, on_delete=models.CASCADE, related_name="shares")
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="expense_shares")
    amount_cents = models.IntegerField()
    status = models.CharField(max_length=10, choices=ShareStatus.choices, default=ShareStatus.UNPAID)
    paid_at = models.DateTimeField(null=True, blank=True)

    # Stripe identifiers (test mode in our app)
    stripe_session_id = models.CharField(max_length=255, blank=True)
    stripe_payment_intent_id = models.CharField(max_length=255, blank=True)
    stripe_payment_status = models.CharField(max_length=50, blank=True)

    class Meta:
        unique_together = (("expense", "user"),)  # at most one share per member per expense
        indexes = [
            models.Index(fields=["user", "status"]),  # "what do I still owe?" fast path
        ]

    @property
    def amount_dollars(self) -> str:
        """Display helper (cents → '12.34')."""
        return f"{Decimal(self.amount_cents) / Decimal(100):.2f}"
