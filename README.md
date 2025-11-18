# f25_team_22
Repository for f25_team_22

Project Name: Lodgr
By Jerry Liang & Clarence Choy

Frameworks:
Django - models, views, templates
social-auth-app-django - Google OAuth login
google-api-python-client - Google Calender API
stripe - Test-mode checkout for expenses
Pillow - Image uploads for chore proof photos
configparser - Local secrets management

External Services/APIs:
Google OAuth 2.0 - Login
Google Calender API - Party Tab
Stripe - Expenses Tab

Resources:
Django docs
Google Calender API docs
Stripe docs

Media:
static/logo.svg

AI Tools Usage:
ChatGPT 
- Generate Django comments
- Help sketch stripe webhook flow
- Help with lodgr/views.py and models.py boilerplate code

Secrets and Configuration:
Never committed: API keys, OAuth client secrets, Stripe webhook secret.
Local config lives in .env or config.ini (git-ignored).
Required keys: STRIPE_SECRET_KEY, STRIPE_WEBHOOK_SECRET, Google OAuth client ID/secret, Django SECRET_KEY.

How to Rebuild the Environment:
python3 -m venv venv
source venv/bin/activate
pip install -U pip
pip install -r requirements.txt

# Run dev server
python manage.py migrate
python manage.py runserver

# Stripe test webhook
stripe listen --forward-to http://localhost:8000/stripe/webhook/

