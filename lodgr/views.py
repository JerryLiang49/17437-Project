from django.http import HttpResponse
from django.shortcuts import redirect, render, resolve_url, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.utils import timezone
from webapps.settings import BASE_DIR
from django.shortcuts import redirect

# from lodgr.models import Entry, load_db, dump_db_to_csv_string
# from lodgr.forms import CreateForm, EditForm

import time    # for adding sleep calls to demonstrate concurrency issues

def login(request):
    return render(request, "lodgr/login.html")

# Create your views here.
def logout(request):
    # logout(request)
    return redirect("login")   

@login_required
def home(request):
    return render(request, "lodgr/home.html")

@login_required
def createHousehold(request):
    

    return render(request, "lodgr/home.html")