# lodgr/models.py
from __future__ import annotations

import secrets
from datetime import timedelta, date, datetime
from decimal import Decimal, ROUND_HALF_UP

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password, check_password
from django.core.validators import MinValueValidator, MaxValueValidator
from django.db import models
from django.utils import timezone

User = get_user_model()


# ===== Base =====

class TimeStampedModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    class Meta:
        abstract = True


# ===== Profile (optional) =====

class Profile(TimeStampedModel):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="profile")
    bio = models.TextField(blank=True)
    image = models.ImageField(upload_to='profile_pics/', blank=True)
    points = models.IntegerField(default=0)
    def __str__(self) -> str:
        return f"Profile({self.user.username})"


# ===== Household & Membership =====

class Household(TimeStampedModel):
    name = models.CharField(max_length=120)
    owner = models.ForeignKey(User, on_delete=models.PROTECT, related_name="owned_households")
    join_code = models.CharField(max_length=12, unique=True, db_index=True)
    password_hash = models.CharField(max_length=128)
    
    # Google Calendar integration
    gcal_id = models.CharField(max_length=255, blank=True, null=True, help_text="Google Calendar ID for this household")
    gcal_embed_src = models.URLField(blank=True, null=True, help_text="Google Calendar embed URL")

    class Meta:
        indexes = [
            models.Index(fields=["join_code"]),
            models.Index(fields=["owner", "created_at"]),
        ]

    def __str__(self) -> str:
        return f"Household({self.name}, code={self.join_code})"

    def set_password(self, raw_password: str) -> None:
        self.password_hash = make_password(raw_password)

    def check_password(self, raw_password: str) -> bool:
        return check_password(raw_password, self.password_hash)

    @property
    def member_count(self) -> int:
        return Membership.objects.filter(household=self).count()

    def is_member(self, user: User) -> bool:
        return Membership.objects.filter(household=self, user=user).exists()

    def is_owner(self, user: User) -> bool:
        return self.owner_id == getattr(user, "id", None)

    def add_member(self, user: User, role: str = "member") -> "Membership":
        membership, _ = Membership.objects.get_or_create(
            user=user, household=self, defaults={"role": role}
        )
        return membership

    @staticmethod
    def generate_join_code(length: int = 6) -> str:
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        return "".join(secrets.choice(alphabet) for _ in range(length))


class Membership(TimeStampedModel):
    ROLE_CHOICES = (("owner", "Owner"), ("member", "Member"))
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="memberships")
    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="memberships")
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, default="member")
    points = models.IntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user"], name="unique_user_single_household"),
            models.UniqueConstraint(fields=["user", "household"], name="unique_user_household_pair"),
        ]
        indexes = [
            models.Index(fields=["household", "role"]),
            models.Index(fields=["user"]),
        ]

    def __str__(self) -> str:
        return f"Membership(user={self.user.username}, household={self.household.name}, role={self.role})"


class Invite(TimeStampedModel):
    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="invites")
    token = models.CharField(max_length=22, unique=True, db_index=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    max_uses = models.PositiveIntegerField(default=1)
    used_count = models.PositiveIntegerField(default=0)
    revoked = models.BooleanField(default=False)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="created_invites")

    class Meta:
        indexes = [
            models.Index(fields=["household", "revoked"]),
            models.Index(fields=["expires_at"]),
        ]

    def __str__(self) -> str:
        status = "revoked" if self.revoked else "active"
        return f"Invite({self.household.join_code}, {self.token[:6]}…, {status})"

    @staticmethod
    def generate_token() -> str:
        return secrets.token_urlsafe(16)

    def is_valid(self) -> bool:
        if self.revoked:
            return False
        if self.expires_at and timezone.now() >= self.expires_at:
            return False
        if self.used_count >= self.max_uses:
            return False
        return True

    def consume(self, *, increment: int = 1) -> None:
        if not self.is_valid():
            raise ValueError("Invite is no longer valid.")
        self.used_count += increment
        self.save(update_fields=["used_count", "updated_at"])

    @classmethod
    def create(cls, *, household: Household, created_by: User,
               ttl_hours: int | None = 48, max_uses: int = 1) -> "Invite":
        inv = cls(
            household=household,
            token=cls.generate_token(),
            created_by=created_by,
            max_uses=max_uses,
        )
        if ttl_hours:
            inv.expires_at = timezone.now() + timedelta(hours=ttl_hours)
        inv.save()
        return inv


# ===== Chores =====

class ChoreStatus(models.TextChoices):
    TODO = "todo", "To do"
    DONE = "done", "Done"


class Chore(TimeStampedModel):
    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="chores")
    title = models.CharField(max_length=200)
    assigned_to = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="assigned_chores")
    due_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=12, choices=ChoreStatus.choices, default=ChoreStatus.TODO)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="created_chores")

    proof_image = models.ImageField(upload_to="chore_proofs/", null=True, blank=True)
    completed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="completed_chores")
    completed_at = models.DateTimeField(null=True, blank=True)

    # NEW: difficulty 1–5, 1 easiest, 5 hardest
    difficulty = models.IntegerField(
        default=1,
        validators=[MinValueValidator(1), MaxValueValidator(5)],
        help_text="Difficulty rating 1 (easiest) — 5 (hardest)",
    )

    class Meta:
        ordering = ["status", "due_date", "-created_at"]
        indexes = [
            models.Index(fields=["household", "status"]),
            models.Index(fields=["assigned_to"]),
        ]

    def __str__(self) -> str:
        who = self.assigned_to.get_full_name() or self.assigned_to.username if self.assigned_to else "Unassigned"
        return f"Chore({self.title} → {who})"

    @property
    def is_overdue(self) -> bool:
        return bool(self.due_date and self.status != ChoreStatus.DONE and self.due_date < date.today())


# ===== Expenses =====

class Expense(TimeStampedModel):
    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="expenses")
    title = models.CharField(max_length=200)
    total_cents = models.IntegerField()  # store in cents to avoid float errors
    paid_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="expenses_paid")
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="expenses_created")
    note = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["household", "-created_at"]),
        ]

    def __str__(self) -> str:
        return f"Expense({self.title}, ${self.total_dollars})"

    @property
    def total_dollars(self) -> str:
        return f"{Decimal(self.total_cents) / Decimal(100):.2f}"


class ShareStatus(models.TextChoices):
    UNPAID = "unpaid", "Unpaid"
    PAID = "paid", "Paid"


class ExpenseShare(TimeStampedModel):
    expense = models.ForeignKey(Expense, on_delete=models.CASCADE, related_name="shares")
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="expense_shares")
    amount_cents = models.IntegerField()
    status = models.CharField(max_length=10, choices=ShareStatus.choices, default=ShareStatus.UNPAID)
    paid_at = models.DateTimeField(null=True, blank=True)
    stripe_session_id = models.CharField(max_length=255, blank=True)
    stripe_payment_intent_id = models.CharField(max_length=255, blank=True)
    stripe_payment_status = models.CharField(max_length=50, blank=True)

    class Meta:
        unique_together = (("expense", "user"),)
        indexes = [
            models.Index(fields=["user", "status"]),
        ]

    @property
    def amount_dollars(self) -> str:
        return f"{Decimal(self.amount_cents) / Decimal(100):.2f}"


# ===== Party / Events =====

class RSVPStatus(models.TextChoices):
    GOING = "going", "Going"
    MAYBE = "maybe", "Maybe"
    DECLINED = "declined", "Not going"


class Event(TimeStampedModel):
    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="events")
    title = models.CharField(max_length=200)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField(null=True, blank=True)
    description = models.TextField(blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="events_created")
    canceled = models.BooleanField(default=False)

    class Meta:
        ordering = ["starts_at"]
        indexes = [
            models.Index(fields=["household", "starts_at"]),
        ]

    def __str__(self) -> str:
        return f"Event({self.title} @ {self.starts_at})"


class RSVP(TimeStampedModel):
    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="rsvps")
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="rsvps")
    status = models.CharField(max_length=10, choices=RSVPStatus.choices, default=RSVPStatus.GOING)

    class Meta:
        unique_together = (("event", "user"),)
        indexes = [
            models.Index(fields=["event", "status"]),
        ]

    def __str__(self) -> str:
        return f"RSVP({self.user_id} → {self.event_id}: {self.status})"
