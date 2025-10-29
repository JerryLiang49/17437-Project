
from __future__ import annotations
from django.db import models

# Create your models here.
# lodgr/models.py

import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password, check_password
from django.db import models
from django.utils import timezone

User = get_user_model()


class TimeStampedModel(models.Model):
    """Abstract base with created/updated timestamps."""
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class Profile(TimeStampedModel):
    """Optional user profile; useful for later features (points, avatar, etc.)."""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="profile")
    bio = models.TextField(blank=True)
    image = models.ImageField(upload_to='profile_pics/', blank=True)
    points = models.IntegerField(default=0)

    def __str__(self) -> str:
        return f"Profile({self.user.username})"


class Household(TimeStampedModel):
    """
    A Household that users can join via invite + password.
    We store a hashed password (like a shared secret) per household.
    """
    name = models.CharField(max_length=120)
    owner = models.ForeignKey(
        User, on_delete=models.PROTECT, related_name="owned_households"
    )
    # Short, human-friendly code users can type/share (e.g., ABC123).
    join_code = models.CharField(max_length=12, unique=True, db_index=True)
    # Hashed password for joining (do NOT store plaintext).
    password_hash = models.CharField(max_length=128)

    class Meta:
        indexes = [
            models.Index(fields=["join_code"]),
            models.Index(fields=["owner", "created_at"]),
        ]

    def __str__(self) -> str:
        return f"Household({self.name}, code={self.join_code})"

    # ---- Password helpers ----
    def set_password(self, raw_password: str) -> None:
        self.password_hash = make_password(raw_password)

    def check_password(self, raw_password: str) -> bool:
        return check_password(raw_password, self.password_hash)

    # ---- Membership helpers ----
    @property
    def member_count(self) -> int:
        return self.memberships.count()

    def is_member(self, user: User) -> bool:
        return self.memberships.filter(user=user).exists()

    def is_owner(self, user: User) -> bool:
        return self.owner_id == getattr(user, "id", None)

    def add_member(self, user: User, role: str = "member") -> "Membership":
        membership, _ = Membership.objects.get_or_create(
            user=user, household=self, defaults={"role": role}
        )
        return membership

    # ---- Factory for join_code ----
    @staticmethod
    def generate_join_code(length: int = 6) -> str:
        # Uppercase letters + digits, no ambiguous chars like 0/O, 1/I.
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        return "".join(secrets.choice(alphabet) for _ in range(length))


class Membership(TimeStampedModel):
    """
    User ↔ Household relationship. A user can be in at most one household for MVP.
    If you plan to support multiple households per user later, remove the unique
    constraint on `user`.
    """
    ROLE_CHOICES = (
        ("owner", "Owner"),
        ("member", "Member"),
    )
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
    """
    A household-scoped invite that can expire or have limited uses.
    Users still must know the household password to join (defense-in-depth).
    """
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

    # ---- Token factory ----
    @staticmethod
    def generate_token() -> str:
        # URL-safe token ~16 bytes → ~22 chars; good for share links
        return secrets.token_urlsafe(16)

    # ---- Validity & consumption ----
    def is_valid(self) -> bool:
        if self.revoked:
            return False
        if self.expires_at and timezone.now() >= self.expires_at:
            return False
        if self.used_count >= self.max_uses:
            return False
        return True

    def consume(self, *, increment: int = 1) -> None:
        """
        Mark the invite as used (atomic in view via select_for_update or F()).
        """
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
