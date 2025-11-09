from decimal import Decimal
from django.test import TestCase
from django.contrib.auth import get_user_model
from django.urls import reverse
from lodgr.models import Household, Membership, Expense, ExpenseShare, ShareStatus

User = get_user_model()

class ExpenseFlowTests(TestCase):
    def setUp(self):
        self.u1 = User.objects.create_user(username="a", password="pw")
        self.u2 = User.objects.create_user(username="b", password="pw")
        self.client.login(username="a", password="pw")

        self.house = Household.objects.create(name="H", owner=self.u1, join_code="ABC123", password_hash="x")
        Membership.objects.create(user=self.u1, household=self.house, role="owner")
        Membership.objects.create(user=self.u2, household=self.house, role="member")

    def test_create_and_split_expense(self):
        resp = self.client.post(reverse("expense-create"), {
            "title": "Groceries",
            "total": "10.00",
            "paid_by": str(self.u1.id),
            "note": "TJ"
        })
        self.assertEqual(resp.status_code, 302)
        e = Expense.objects.get(title="Groceries")
        shares = list(ExpenseShare.objects.filter(expense=e).order_by("user_id"))
        self.assertEqual(len(shares), 2)
        # payer auto-marked PAID
        self.assertEqual(shares[0].status if shares[0].user_id == self.u1.id else shares[1].status, ShareStatus.PAID)
        # total splits to 1000 cents == 10.00 across 2 members
        self.assertEqual(sum(s.amount_cents for s in shares), 1000)

    def test_toggle_share(self):
        self.client.post(reverse("expense-create"), {"title":"Rent","total":"20.00","paid_by":str(self.u1.id)})
        e = Expense.objects.get(title="Rent")
        s_other = ExpenseShare.objects.get(expense=e, user=self.u2)
        # u2 can toggle their own share
        self.client.logout()
        self.client.login(username="b", password="pw")
        resp = self.client.post(reverse("expense-share-toggle", args=[s_other.id]))
        self.assertEqual(resp.status_code, 302)
        s_other.refresh_from_db()
        self.assertEqual(s_other.status, ShareStatus.PAID)
