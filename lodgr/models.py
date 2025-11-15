# lodgr/models.py
from __future__ import annotations

import secrets
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password, check_password
from django.core.validators import MinValueValidator, MaxValueValidator
from django.db import models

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
