from typing import Dict, List
import csv
import json
from io import BytesIO
import logging
from decimal import Decimal


from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login as auth_login, logout
from django.contrib.auth.models import User
from django.shortcuts import get_object_or_404, redirect, render
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from django.contrib.auth.decorators import login_required
from django.urls import reverse, reverse_lazy
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils import timezone
from django.http import HttpResponse, JsonResponse
from django.db import models, transaction
from django.db.models.functions import Lower
from reportlab.lib.pagesizes import letter, A4, landscape
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.utils import ImageReader
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, PageBreak, HRFlowable, Image
from reportlab.lib.units import inch, cm

from .forms import (
    DetectionRecordForm,
    LeafScanForm,
    YieldPredictionForm,
    YieldPredictionRecordForm,
    RegistrationForm,
    RiceVarietyForm,
    SeasonLogForm,
    CropStatusCheckInForm,
    SiteSettingForm,
    KnowledgeEntryForm,
)
from .models import (
    DetectionRecord,
    YieldPrediction,
    Profile,
    RiceVariety,
    SeasonLog,
    CropStatusCheckIn,
    Field,
    PlantingRecord,
    HarvestRecord,
    SiteSetting,
    SiteSettingAudit,
    KnowledgeBaseEntry,
)
from . import services
from .decorators import admin_only, technician_or_admin, role_required, filter_queryset_by_role


RECENT_ACTIVITY_SESSION_KEY = "polls_recent_activity"
ONBOARDING_MODAL_SESSION_KEY = "polls_onboarding_modal_pending"
logger = logging.getLogger(__name__)


def _get_recent_activity(request) -> List[Dict[str, str]]:
    return request.session.get(RECENT_ACTIVITY_SESSION_KEY, [])


def _push_recent_activity(request, title: str) -> None:
    now = timezone.localtime()
    entry = {
        "title": title,
        "timestamp": now.strftime("%b %d, %Y %I:%M %p"),
    }
    history = _get_recent_activity(request)
    history.insert(0, entry)
    request.session[RECENT_ACTIVITY_SESSION_KEY] = history[:6]
    request.session.modified = True


def _build_query_string(request, remove_keys=('page',)):
    params = request.GET.copy()
    for key in remove_keys:
        params.pop(key, None)
    qs = params.urlencode()
    return f"&{qs}" if qs else ""
    
def _get_export_barangay_filter(request):
    return request.GET.get('barangay', '').strip()

def _apply_barangay_filter(qs, barangay_filter: str, lookup: str):
    if barangay_filter:
        return qs.filter(**{f'{lookup}__icontains': barangay_filter})
    return qs


def api_get_barangays(request):
    """API endpoint to fetch distinct barangays from active fields for autocomplete.
    
    Returns: JSON list of barangay names, sorted and deduplicated.
    """
    barangays = (
        Field.objects.filter(is_active=True)
        .values_list('barangay', flat=True)
        .distinct()
        .filter(barangay__gt='')  # Exclude empty strings
        .order_by('barangay')
    )
    return JsonResponse({'barangays': list(barangays)})


def _redirect_back_or_default(request, fallback_url_name: str):
    """Redirect back to originating page (same host) with a named-url fallback."""
    next_url = (
        request.POST.get('_next')
        or request.GET.get('next')
        or request.META.get('HTTP_REFERER')
    )
    if next_url and url_has_allowed_host_and_scheme(
        url=next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)
    return redirect(fallback_url_name)

# ============================================================================
# ANNOUNCEMENT EMAIL QUEUE HELPERS
# ============================================================================
# Email delivery is centralized in services.py.
# This view helper only schedules the service after a successful DB commit.
# ============================================================================

def _queue_announcement_email_send(announcement_pk: int) -> None:
    """
    Queue announcement email delivery through services.py.

    The service is responsible for:
    - Preventing duplicate queueing within the process
    - Loading the announcement safely
    - Resolving recipients
    - Sending emails in the background
    - Logging delivery errors
    """
    transaction.on_commit(
        lambda: services.queue_announcement_email_send(
            announcement_pk
        )
    )


@login_required(login_url=reverse_lazy('polls:login'))
def dashboard(request):
    from django.db.models import Count
    from datetime import timedelta
    from decimal import Decimal
    
    # Get user profile
    user_profile = getattr(request.user, 'profile', None)
    role = user_profile.role if user_profile else 'farmer'
    
    # Role-based data filtering
    # Admin/Technician: See ALL data (system-wide stats)
    # Farmer: See only OWN data (personal stats)
    
    # Disease distribution for pie chart
    if user_profile:
        disease_qs = DetectionRecord.objects.filter(is_active=True)
        if role == 'farmer':
            disease_qs = disease_qs.filter(user=user_profile)
        # Exclude rejected/unclassified scans so chart only shows real diseases
        disease_stats = (
            disease_qs
            .exclude(disease__isnull=True)
            .exclude(disease__name__icontains='healthy')
            .exclude(disease__name__iexact='Unknown/Not Rice')
            .exclude(disease__name__iexact='Unknown')
            .values('disease__name')
            .annotate(count=Count('id'))
            .order_by('-count')[:5]
        )
    else:
        disease_stats = []
    
    # Detection trends (last 7 days)
    # Single aggregate query with per-day conditional counts. This replaces the
    # previous N+1 loop (7 COUNT queries) and keeps exclusion rules identical to
    # the dashboard KPI counters so the chart and cards cannot disagree.
    # Timezone-aware day boundaries are used instead of __date lookups to avoid
    # MySQL timezone conversion issues.
    today = timezone.localdate()
    trend_days = [today - timedelta(days=offset) for offset in range(6, -1, -1)]
    trend_data = []

    if user_profile:
        trend_qs = DetectionRecord.objects.filter(is_active=True).exclude(
            planting__status__in=['harvested', 'failed', 'cancelled']
        ).exclude(
            models.Q(disease__isnull=True)
            | models.Q(disease__name__iexact='Unknown/Not Rice')
            | models.Q(disease__name__iexact='Unknown')
        )
        if role == 'farmer':
            trend_qs = trend_qs.filter(user=user_profile)

        day_aggregates = {}
        for index, day in enumerate(trend_days):
            start_of_day = timezone.make_aware(
                timezone.datetime.combine(day, timezone.datetime.min.time())
            )
            end_of_day = timezone.make_aware(
                timezone.datetime.combine(day, timezone.datetime.max.time())
            )
            day_aggregates[f'day_{index}'] = Count(
                'id',
                filter=models.Q(created_at__gte=start_of_day, created_at__lte=end_of_day),
            )

        day_counts = trend_qs.aggregate(**day_aggregates)
        trend_data = [
            {
                'date': day.strftime('%b %d'),
                'count': day_counts.get(f'day_{index}', 0) or 0,
            }
            for index, day in enumerate(trend_days)
        ]
    else:
        trend_data = [
            {'date': day.strftime('%b %d'), 'count': 0}
            for day in trend_days
        ]
    
    # Get metrics
    metrics = services.dashboard_metrics(user_profile=user_profile, role=role)
    
    # Convert Decimal to float for JSON serialization
    def convert_decimals(data):
        if isinstance(data, list):
            return [convert_decimals(item) for item in data]
        elif isinstance(data, dict):
            return {key: convert_decimals(value) for key, value in data.items()}
        elif isinstance(data, Decimal):
            return float(data)
        return data
    
    metrics['avg_yield_by_barangay'] = convert_decimals(metrics['avg_yield_by_barangay'])
    metrics['avg_yield_by_field'] = convert_decimals(metrics['avg_yield_by_field'])
    
    context = {
        "recent_activity": _get_recent_activity(request),
        "disease_stats": list(disease_stats),
        "trend_data": trend_data,
        "is_admin": role == 'admin',
        "is_technician": role == 'technician',
        "role": role,
        "show_onboarding_modal": request.session.pop(ONBOARDING_MODAL_SESSION_KEY, False)
        and bool(user_profile)
        and not user_profile.onboarding_guide_dismissed,
        **metrics,
    }

    return render(request, "core/dashboard.html", context)


def login(request):
    if request.user.is_authenticated:
        return redirect("polls:dashboard")

    next_url = request.POST.get("next") or request.GET.get("next")
    if request.method == "GET" and request.GET.get("next"):
        messages.warning(
            request,
            "Your session expired due to inactivity. Please log in again.",
        )
    
    if request.method == "POST":
        username = request.POST.get("username")
        password = request.POST.get("password")
        
        # BEST PRACTICE: Check account status before authentication
        try:
            user_check = User.objects.get(username=username)
            profile, _ = Profile.objects.get_or_create(user=user_check)
            
            # Check if account is deactivated
            if not user_check.is_active:
                messages.error(request, "Your account has been deactivated. Please contact the administrator for assistance.")
                return render(request, "auth/login.html")
            
            # Check if account is pending approval
            if not profile.is_approved:
                messages.warning(request, "Your account is pending approval. An administrator will review your registration soon.")
                return render(request, "auth/login.html")
        except User.DoesNotExist:
            # User doesn't exist, will be caught by authenticate below
            pass
        
        # Now authenticate with password
        user = authenticate(request, username=username, password=password)
        if user is not None:
            auth_login(request, user)
            request.session[ONBOARDING_MODAL_SESSION_KEY] = True
            messages.success(request, f"Welcome, {user.username}!")
            if next_url and url_has_allowed_host_and_scheme(
                url=next_url,
                allowed_hosts={request.get_host()},
                require_https=request.is_secure(),
            ):
                return redirect(next_url)
            return redirect("polls:dashboard")
        else:
            messages.error(request, "Invalid username or password.")
    
    return render(request, "auth/login.html", {"next": next_url})


@login_required(login_url=reverse_lazy('polls:login'))
def dismiss_onboarding_guide(request):
    if request.method != "POST":
        return JsonResponse({"error": "POST required."}, status=405)

    profile = getattr(request.user, "profile", None)
    if profile is None:
        return JsonResponse({"error": "Profile not found."}, status=404)

    if request.POST.get("dont_show_again") == "1":
        profile.onboarding_guide_dismissed = True
        profile.save(update_fields=["onboarding_guide_dismissed", "updated_at"])

    return JsonResponse({"ok": True})


def register(request):
    if request.user.is_authenticated:
        return redirect("polls:dashboard")
    
    form = RegistrationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.save()
        
        # BEST PRACTICE: get_or_create to avoid duplicate errors
        # Signal already creates profile, but this ensures role is "farmer"
        profile, created = Profile.objects.get_or_create(
            user=user,
            defaults={'role': 'farmer', 'is_approved': False}
        )
        
        # If profile already exists (from signal), update it
        if not created:
            profile.role = 'farmer'
            profile.is_approved = False
            profile.save()
        
        messages.success(
            request, 
            f"Welcome to AgriScan+, {user.username}! Your account is pending admin approval."
        )

        # Email all admin accounts: "New farmer pending approval"
        try:
            from django.contrib.auth.models import User as _User
            from . import services as _svc
            # Tagalog: para walang hardcoded localhost, gamitin ang base URL mula .env.
            admin_users_url = _svc._app_url('/manage-users/')
            admin_emails = list(
                _User.objects.filter(profile__role='admin', is_active=True)
                .exclude(email='')
                .values_list('email', flat=True)
            )
            for admin_email in admin_emails:
                _svc.send_plain_email(
                    recipient_email=admin_email,
                    subject='[AgriScan+] New Farmer Registration Pending Approval',
                    body=(
                        f"Hello Admin,\n\n"
                        f"A new farmer account has been registered and is waiting for your approval.\n\n"
                        f"Username : {user.username}\n"
                        f"Full name: {user.get_full_name() or '(not set)'}\n"
                        f"Email    : {user.email or '(not set)'}\n\n"
                        f"Review and approve the account here:\n"
                        f"{admin_users_url}\n\n"
                        f"---\nAgriScan+ System"
                    ),
                )
        except Exception:
            pass  # Never block registration on email failure

        return redirect("polls:login")  # Redirect to login, not dashboard
    
    return render(request, "auth/register.html", {"form": form})


def logout_view(request):
    logout(request)
    messages.info(request, "You have been logged out.")
    return redirect("polls:login")


@login_required(login_url=reverse_lazy('polls:login'))
def profile(request):
    # Get or create Profile for the logged-in user
    profile_obj, _ = Profile.objects.get_or_create(user=request.user)
    form = None
    from .forms import ProfileForm
    if request.method == "POST":
        form = ProfileForm(request.POST, user=request.user, profile=profile_obj)
        if form.is_valid():
            form.save(request.user, profile_obj)
            messages.success(request, "Profile updated.")
            return redirect("polls:profile")
        else:
            messages.error(request, "Please correct the errors below.")
    else:
        form = ProfileForm(user=request.user, profile=profile_obj)

    # BEST PRACTICE: Role-based activity stats
    # Farmers: Show only their own records
    # Admin/Technician: Show system-wide stats
    role = profile_obj.role if profile_obj else 'farmer'
    
    if role == 'farmer':
        # Farmer sees only their own activity
        scans = DetectionRecord.objects.filter(user=profile_obj, is_active=True).count()
        yield_predictions = YieldPrediction.objects.filter(
            planting__field__owner=profile_obj, is_active=True
        ).count()
    else:
        # Admin/Technician sees system-wide stats
        scans = DetectionRecord.objects.filter(is_active=True).count()
        yield_predictions = YieldPrediction.objects.filter(is_active=True).count()
    
    stats = {
        "scans": scans,
        "yield_predictions": yield_predictions,
        "reports": scans + yield_predictions,  # Total activity
    }

    return render(request, "account/profile.html", {"form": form, "profile": profile_obj, "stats": stats})


@login_required(login_url=reverse_lazy('polls:login'))
def change_password(request):
    """
    Change password view for all user roles.
    BEST PRACTICES:
    - Requires authentication (@login_required)
    - Validates old password before allowing change
    - Uses Django's built-in password validators
    - Updates session to prevent logout after password change
    - Provides clear feedback messages
    - Logs password changes for security audit
    """
    from .forms import CustomPasswordChangeForm
    from django.contrib.auth import update_session_auth_hash
    
    if request.method == "POST":
        form = CustomPasswordChangeForm(user=request.user, data=request.POST)
        if form.is_valid():
            user = form.save()
            # Important: Update session hash so user doesn't get logged out
            update_session_auth_hash(request, user)
            
            # Log activity
            _push_recent_activity(request, "Password changed successfully")
            
            messages.success(
                request, 
                "Your password has been changed successfully! Your account is now more secure."
            )
            return redirect("polls:profile")
        else:
            messages.error(
                request, 
                "Please correct the errors below. Make sure your old password is correct."
            )
    else:
        form = CustomPasswordChangeForm(user=request.user)
    
    # Get user role for template context
    user_profile = getattr(request.user, 'profile', None)
    role = user_profile.role if user_profile else 'farmer'
    
    context = {
        'form': form,
        'profile': user_profile,
        'role': role,
    }
    return render(request, "account/change_password.html", context)


@login_required(login_url=reverse_lazy('polls:login'))
def scan(request):
    result = None
    result_image_url = None
    error = None
    detection_record = None
    detailed_treatment = None  # For comprehensive treatment info
    
    # Get user profile for field/planting filtering
    user_profile = getattr(request.user, 'profile', None)
    form = LeafScanForm(request.POST or None, request.FILES or None, user=request.user)

    if request.method == "POST" and form.is_valid():
        try:
            saved_path, rel_path = services.save_detection_image(form.cleaned_data["leaf_image"])
            prediction = services.classify_leaf_image(saved_path)
            result = prediction.to_template_dict()
            result_image_url = f"{settings.MEDIA_URL}{rel_path}"
            
            # Get detailed treatment information
            detailed_treatment = services.get_detailed_treatment(
                prediction.label, 
                prediction.severity_pct
            )
            
            # Get planting from form (field is derived from planting.field)
            planting = form.cleaned_data.get("planting")
            
            # Store detection with planting and user info
            detection_record = services.store_detection_result(
                prediction, 
                rel_path,
                planting=planting,
                user=user_profile
            )
            if detection_record:
                messages.success(request, "Detection saved.")
            _push_recent_activity(
                request,
                f"Leaf scan: {result['disease']} ({result['confidence']}% confidence)",
            )
        except Exception as exc:  # pylint: disable=broad-except
            error = str(exc)
    elif request.method == "POST":
        error = "Please upload a valid image before submitting."

    context = {
        "form": form,
        "result": result,
        "result_image_url": result_image_url,
        "error": error,
        "detection_record": detection_record,
        "detailed_treatment": detailed_treatment,  # Pass detailed treatment to template
    }
    return render(request, "tools/scan.html", context)


@login_required(login_url=reverse_lazy('polls:login'))
def camera_capture(request):
    """Camera capture page for taking photos with device camera."""
    return render(request, "tools/best_camera.html")


@login_required(login_url=reverse_lazy('polls:login'))
def yield_prediction(request):
    variety_choices = services.get_variety_choices()
    yield_result = None
    error = None
    yield_record = None
    detection = None
    planting = None  # Selected planting record
    
    # BEST PRACTICE: Check if detection_id is provided (from scan results)
    detection_id = request.GET.get('detection_id')
    initial_data = {}
    from_detection = False  # Flag to hide planting selector
    historical_source = None
    historical_record_count = None
    historical_yield_tons_per_ha = None
    historical_season_display = None
    
    if detection_id:
        from_detection = True  # Coming from scan - hide planting selector
        try:
            detection = DetectionRecord.objects.select_related(
                'planting', 'planting__field', 'planting__variety'
            ).get(pk=detection_id)
            
            # Pre-fill form with detection data (BEST PRACTICE)
            if detection.planting:
                planting = detection.planting
                if planting.variety:
                    initial_data['variety'] = planting.variety.code
                if planting.field:
                    area_value = planting.area_planted_ha if planting.area_planted_ha is not None else planting.field.area_hectares
                    if area_value is not None:
                        initial_data['area'] = float(area_value)
                if planting.planting_date:
                    initial_data['planting_date'] = planting.planting_date
                    
                    # Calculate growth duration from expected harvest date
                    if planting.expected_harvest_date:
                        days = (planting.expected_harvest_date - planting.planting_date).days
                    else:
                        # Fallback: use variety's average growth days or default 120
                        days = planting.variety.average_growth_days if planting.variety else 120
                    initial_data['average_growth_duration_days'] = days
                
                # Pre-fill historical data using actual harvest records if available.
                # This keeps the prediction tool using real measured yield instead of
                # legacy manual values stored on the PlantingRecord.
                hist = services.get_historical_yield_data(planting)
                hist_record_count = int(hist.get('record_count', 0) or 0)
                hist_yield = float(hist.get('historical_yield') or 0.0)
                hist_prod = float(hist.get('historical_production') or 0.0)
                formatted_hist_yield = f"{hist_yield:.2f}" if hist_yield else ""
                formatted_hist_prod = f"{hist_prod:.2f}" if hist_prod else ""
                has_baseline = hist_record_count > 0 or hist_yield > 0
                if has_baseline:
                    initial_data['historical_production_tons'] = formatted_hist_prod
                    initial_data['historical_yield_tons_per_ha'] = formatted_hist_yield
                else:
                    initial_data['historical_production_tons'] = ''
                    initial_data['historical_yield_tons_per_ha'] = ''

                historical_source = hist.get('source') or 'none'
                historical_record_count = hist_record_count
                historical_yield_tons_per_ha = hist_yield if has_baseline else None
                if planting and planting.season:
                    historical_season_display = (
                        planting.get_season_display()
                        if hasattr(planting, "get_season_display")
                        else planting.season
                    )
            
            # Set health from detection
            initial_data['health'] = str(detection_id)

            # Tagalog: Ipakita ang season at ecosystem type (read-only display lang)
            # mula sa planting record at its associated field.
            if planting:
                initial_data['season'] = planting.get_season_display() if planting.season else planting.season
                # Ecosystem type can be blank; show raw value if no display label.
                if planting.field:
                    initial_data['ecosystem_type'] = (
                        planting.field.get_ecosystem_type_display() 
                        if planting.field.ecosystem_type 
                        else planting.field.ecosystem_type
                    )
        except DetectionRecord.DoesNotExist:
            messages.warning(request, f"Detection #{detection_id} not found.")

    if request.method == "POST":
        # Pass initial_data so display-only fields (season/ecosystem) persist even when the
        # form is re-rendered after validation errors (they are disabled and not posted).
        form = YieldPredictionForm(
            request.POST,
            request.FILES,
            initial=initial_data,
            variety_choices=variety_choices,
            user=request.user,
        )
        if form.is_valid():
            try:
                # BEST PRACTICE: Check if planting record was selected
                planting = form.cleaned_data.get("planting")

                # use_manual_data=1 means user edited some fields manually while a
                # planting was selected.  We still KEEP the planting FK for ownership
                # tracking, but use the form values for the prediction itself.
                use_manual_data = request.POST.get("use_manual_data", "0") == "1"
                selected_model = form.cleaned_data.get("selected_model", "linear_regression")
                canopy_image = form.cleaned_data.get("canopy_image")

                # When arriving from a detection scan, enforce that the planted
                # cycle is the one from the detection (locked fields). This prevents
                # users from tampering with core planting inputs.
                lock_core_fields = from_detection and detection and detection.planting
                if lock_core_fields:
                    planting = detection.planting

                # Use planting data when either the user did not manually override,
                # or when core fields are locked due to coming from a detection scan.
                if planting and (not use_manual_data or lock_core_fields):
                    # ── Pure planting-record path ──────────────────────────────
                    # Core prediction inputs come from the linked PlantingRecord.
                    hist = services.get_historical_yield_data(planting)
                    area_value = planting.area_planted_ha if planting.area_planted_ha is not None else planting.field.area_hectares
                    prediction_data = {
                        "variety": planting.variety.code,
                        "field_area_ha": float(area_value) if area_value is not None else 0.0,
                        "historical_production_tons": float(hist.get('historical_production') or 0.0),
                        "historical_yield_tons_per_ha": float(hist.get('historical_yield') or 0.0),
                        "planting_date": planting.planting_date,
                        "average_growth_duration_days": planting.average_growth_duration_days or 120,
                    }

                    # Allow users to override only the historical production/yield
                    # when core fields are locked (detection flow).
                    if lock_core_fields and use_manual_data:
                        if form.cleaned_data.get('historical_production_tons') is not None:
                            prediction_data['historical_production_tons'] = float(form.cleaned_data['historical_production_tons'])
                        if form.cleaned_data.get('historical_yield_tons_per_ha') is not None:
                            prediction_data['historical_yield_tons_per_ha'] = float(form.cleaned_data['historical_yield_tons_per_ha'])

                    # FIXED: Use health status from FORM (user's selection), not auto-detected
                    health_value = form.cleaned_data.get("health")
                    if health_value:
                        try:
                            det_id = int(health_value)
                            detection = DetectionRecord.objects.select_related(
                                'planting', 'planting__field', 'planting__variety', 'disease'
                            ).get(pk=det_id)
                            # Convert severity to health value (0=healthy, 1=diseased)
                            health_numeric = detection.severity_pct / 100.0 if detection.severity_pct else 0.5
                            health_display = f"{detection.disease.name} ({detection.severity_pct}%)" if detection.disease else "Detected"
                            prediction_data["health_status"] = health_numeric
                        except (ValueError, DetectionRecord.DoesNotExist):
                            # Fallback to numeric value
                            health_numeric = float(health_value) if health_value else 0.0
                            health_display = {"0": "Healthy", "0.5": "Moderate", "1.0": "Diseased"}.get(str(health_value), "Unknown")
                            prediction_data["health_status"] = health_numeric
                    else:
                        # No health selection - default to healthy
                        prediction_data["health_status"] = 0.0
                        health_display = "Healthy (no detection selected)"
                        detection = None

                    variety_display = planting.variety.code
                    area = float(area_value) if area_value is not None else 0.0

                else:
                    # ── Manual entry path (or manual-override with planting linked) ──
                    # Use form values for the prediction.
                    # `planting` is kept as-is for ownership/FK — not cleared.
                    manual_variety = form.cleaned_data.get("variety") or "Rc222"
                    historical_production = form.cleaned_data.get("historical_production_tons")
                    historical_yield = form.cleaned_data.get("historical_yield_tons_per_ha")
                    prediction_data = {
                        "variety": manual_variety,
                        "field_area_ha": float(form.cleaned_data["area"]),
                        "historical_production_tons": float(historical_production) if historical_production is not None else 0.0,
                        "historical_yield_tons_per_ha": float(historical_yield) if historical_yield is not None else 0.0,
                        "planting_date": form.cleaned_data["planting_date"],
                        "average_growth_duration_days": int(form.cleaned_data["average_growth_duration_days"]),
                    }
                    # Handle health status from form (detection ID or numeric value)
                    health_value = form.cleaned_data.get("health")
                    if health_value:
                        try:
                            det_id = int(health_value)
                            detection = DetectionRecord.objects.select_related(
                                'planting', 'planting__field', 'planting__variety'
                            ).get(pk=det_id)
                            # Convert severity to health value (0=healthy, 1=diseased)
                            health_numeric = detection.severity_pct / 100.0 if detection.severity_pct else 0.5
                            health_display = f"{detection.disease.name} ({detection.severity_pct}%)"
                            prediction_data["health_status"] = health_numeric
                            
                            # If detection has planting, link it
                            if detection.planting:
                                planting = detection.planting
                        except (ValueError, DetectionRecord.DoesNotExist):
                            # Fallback to numeric value
                            health_numeric = float(health_value) if health_value else 0.0
                            health_display = {"0": "Healthy", "0.5": "Moderate", "1.0": "Diseased"}.get(str(health_value), "Unknown")
                            prediction_data["health_status"] = health_numeric
                    else:
                        prediction_data["health_status"] = 0.0
                        health_display = "Healthy"
                    
                    variety_display = manual_variety
                    area = float(form.cleaned_data["area"])

                    # Only inherit area from detection.planting when this is a
                    # pure manual-entry session (no planting was selected at all).
                    # When use_manual_data=1, the user intentionally typed their own
                    # area value — respect it.
                    if not use_manual_data and detection and detection.planting and detection.planting.field:
                        det_area = detection.planting.area_planted_ha if detection.planting.area_planted_ha is not None else detection.planting.field.area_hectares
                        area = float(det_area) if det_area is not None else 0.0
                
                # BEST PRACTICE: Pass detection to predict_yield
                # When use_manual_data=1 the user's typed values are already in
                # prediction_data — tell predict_yield NOT to override them with
                # detection.planting data (still uses detection for health_status).
                prediction = services.predict_yield(
                    prediction_data,
                    detection=detection,
                    override_with_detection=(not use_manual_data),
                    selected_model=selected_model,
                    canopy_image=canopy_image,
                )
                yield_result = prediction.to_template_dict()
                yield_result.update(
                    {
                        "area": round(area, 2),
                        "variety": variety_display,
                        "health": health_display,
                        "model": selected_model,
                    }
                )
                yield_record = services.store_yield_prediction(
                    prediction,
                    form.cleaned_data,
                    detection,
                    planting=planting,
                    model_version=selected_model,
                )
                if yield_record:
                    messages.success(request, f"Yield prediction saved: {yield_result['value_display']} ({yield_result['readiness_display']})")
                _push_recent_activity(
                    request,
                    f"Yield prediction: {yield_result['value']} tons/ha ({yield_result['yield_readiness']}) across {area:.2f} ha",
                )
            except Exception as exc:  # pylint: disable=broad-except
                error = str(exc)
        else:
            error = "Please correct the fields highlighted below."
    else:
        form = YieldPredictionForm(initial=initial_data, variety_choices=variety_choices, user=request.user)

    context = {
        "form": form,
        "yield_result": yield_result,
        "error": error,
        "yield_record": yield_record,
        "from_detection": from_detection,  # Hide planting selector if from scan
        "detection": detection,  # Pass detection object for auto-fill info
        "historical_source": historical_source,
        "historical_record_count": historical_record_count,
        "historical_yield_tons_per_ha": historical_yield_tons_per_ha,
        "historical_season_display": historical_season_display,
    }
    return render(request, "tools/yield_prediction.html", context)


@login_required(login_url=reverse_lazy('polls:login'))
def reports(request):
    """
    Reports & Analytics with BEST PRACTICE features:
    - Custom date range filtering
    - Export to PDF/CSV
    - Role-based data access
    - Verified harvest-yield analytics
    """
    from django.db.models import Count, Avg, Q, Sum
    from datetime import timedelta, datetime
    import calendar
    
    # Get user profile
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')
    
    # Get role for filtering
    role = user_profile.role
    barangay_filter = request.GET.get('barangay', '').strip()
    
    # BEST PRACTICE: Custom date range filtering
    today = timezone.now().date()
    start_date_str = request.GET.get('start_date')
    end_date_str = request.GET.get('end_date')
    
    # Default: last 6 months
    if start_date_str and end_date_str:
        try:
            start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
            end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
        except ValueError:
            start_date = today - timedelta(days=180)
            end_date = today
    else:
        start_date = today - timedelta(days=180)
        end_date = today
    
    # BEST PRACTICE: Export functionality
    export_format = request.GET.get('export')
    if export_format in ['pdf', 'csv']:
        # Parse which sections the user selected (default: all)
        all_sections = ['summary', 'monthly', 'diseases', 'varieties', 'barangay', 'detections']
        requested = request.GET.getlist('sections')
        sections = set(requested) if requested else set(all_sections)
        return _export_report(request, export_format, start_date, end_date, role, user_profile, sections)
    
    # Monthly detection stats (dynamic based on date range) - filtered by role
    monthly_data = []
    current_date = start_date.replace(day=1)
    end_month = end_date.replace(day=1)
    
    while current_date <= end_month:
        month_start = current_date
        month_end = (month_start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        
        # BEST PRACTICE: Use timezone-aware date ranges instead of __date lookup
        month_start_dt = timezone.make_aware(
            timezone.datetime.combine(month_start, timezone.datetime.min.time())
        )
        month_end_dt = timezone.make_aware(
            timezone.datetime.combine(month_end, timezone.datetime.max.time())
        )
        
        detection_qs = DetectionRecord.objects.filter(
            is_active=True,
            created_at__gte=month_start_dt,
            created_at__lte=month_end_dt
        )
        # Apply role filtering
        if role == 'farmer':
            detection_qs = detection_qs.filter(user=user_profile)
        detection_qs = _apply_barangay_filter(detection_qs, barangay_filter, 'planting__field__barangay')
        
        healthy = detection_qs.filter(disease__name__iexact='healthy').count()
        diseased = detection_qs.exclude(disease__name__iexact='healthy').count()
        
        monthly_data.append({
            'month': month_start.strftime('%b %Y'),
            'healthy': healthy,
            'diseased': diseased,
            'total': healthy + diseased
        })
        
        # Move to next month
        current_date = (month_start + timedelta(days=32)).replace(day=1)
    
    # BEST PRACTICE: Create timezone-aware date range for filtering
    start_date_dt = timezone.make_aware(
        timezone.datetime.combine(start_date, timezone.datetime.min.time())
    )
    end_date_dt = timezone.make_aware(
        timezone.datetime.combine(end_date, timezone.datetime.max.time())
    )
    
    # Actual harvested yield per variety is the primary production metric.
    harvest_qs = HarvestRecord.objects.filter(
        is_active=True,
        harvest_date__gte=start_date,
        harvest_date__lte=end_date,
    )
    if role == 'farmer':
        harvest_qs = harvest_qs.filter(planting__field__owner=user_profile)
    harvest_qs = _apply_barangay_filter(harvest_qs, barangay_filter, 'planting__field__barangay')

    actual_variety_stats = (
        harvest_qs
        .filter(planting__variety__isnull=False)
        .values('planting__variety__code', 'planting__variety__name')
        .annotate(
            avg_tons=Avg('yield_tons_per_ha'),
            total_area_ha=Sum('area_harvested_ha'),
            total_production_tons=Sum('actual_yield_tons'),
            farmer_count=Count('planting__field__owner', distinct=True),
            record_count=Count('id'),
        )
        .order_by('-avg_tons')
    )
    actual_variety_yields = []
    for stat in actual_variety_stats:
        code = stat['planting__variety__code'] or stat['planting__variety__name'] or 'Unknown'
        avg_tons = float(stat['avg_tons'] or 0)
        avg_sacks = round(avg_tons * 20, 2)
        actual_variety_yields.append({
            'variety': code,
            'avg_sacks': avg_sacks,
            'avg_tons': round(avg_tons, 2),
            'total_area_ha': round(float(stat['total_area_ha'] or 0), 2),
            'total_production_tons': round(float(stat['total_production_tons'] or 0), 2),
            'farmer_count': stat['farmer_count'],
            'count': stat['record_count'],
        })

    unlinked_actual_count = harvest_qs.filter(planting__variety__isnull=True).count()

    barangay_qs, barangay_summary_rows = services.get_barangay_production_summary(
        request=request,
        user_profile=user_profile,
        role=role,
        start_date=start_date,
        end_date=end_date,
        barangay=barangay_filter,
    )

    barangay_summary = []
    barangay_totals = {
        'farmer_count': 0,
        'total_area_ha': 0,
        'total_production_tons': 0,
        'record_count': 0,
    }
    for row in barangay_summary_rows:
        barangay_name = row['planting__field__barangay'] or 'Unknown'
        barangay_summary.append({
            'barangay': barangay_name,
            'farmer_count': row['farmer_count'],
            'total_area_ha': round(float(row['total_area_ha'] or 0), 2),
            'total_production_tons': round(float(row['total_production_tons'] or 0), 2),
            'avg_yield_tons_per_ha': round(float(row['avg_yield_tons_per_ha'] or 0), 2),
            'record_count': row['record_count'],
        })
        barangay_totals['farmer_count'] += row['farmer_count'] or 0
        barangay_totals['total_area_ha'] += float(row['total_area_ha'] or 0)
        barangay_totals['total_production_tons'] += float(row['total_production_tons'] or 0)
        barangay_totals['record_count'] += row['record_count'] or 0

    barangay_totals['total_area_ha'] = round(barangay_totals['total_area_ha'], 2)
    barangay_totals['total_production_tons'] = round(barangay_totals['total_production_tons'], 2)

    harvest_totals = harvest_qs.aggregate(
        record_count=Count('id'),
        total_area_ha=Sum('area_harvested_ha'),
        total_production_tons=Sum('actual_yield_tons'),
        avg_yield_tons_per_ha=Avg('yield_tons_per_ha'),
    )

    detection_total_qs = DetectionRecord.objects.filter(
        is_active=True,
        created_at__gte=start_date_dt,
        created_at__lte=end_date_dt
    )
    if role == 'farmer':
        detection_total_qs = detection_total_qs.filter(user=user_profile)

    total_detections = detection_total_qs.count()
    healthy_count    = detection_total_qs.filter(disease__name__iexact='healthy').count()
    diseased_count   = total_detections - healthy_count

    # Disease frequency ranking (top 10 — exclude healthy, unknown/not-rice, and null disease)
    _EXCLUDE_FROM_DISEASE_FREQ = ['healthy', 'unknown/not rice', 'unknown']
    disease_freq = list(
        detection_total_qs
        .exclude(disease__isnull=True)
        .exclude(disease__name__iexact='healthy')
        .exclude(disease__name__iexact='Unknown/Not Rice')
        .exclude(disease__name__iexact='Unknown')
        .values('disease__name')
        .annotate(count=Count('id'))
        .order_by('-count')[:10]
    )
    # Count the excluded "junk" detections separately for transparency
    unclassified_count = detection_total_qs.filter(
        models.Q(disease__isnull=True) |
        models.Q(disease__name__iexact='Unknown/Not Rice') |
        models.Q(disease__name__iexact='Unknown')
    ).count()
    # Compute pct share of each disease relative to diseased total
    for row in disease_freq:
        row['pct'] = round((row['count'] / diseased_count * 100) if diseased_count else 0, 1)

    # Extra summary counts
    from polls.models import PlantingRecord, Field
    planting_qs = PlantingRecord.objects.filter(
        is_active=True,
        planting_date__gte=start_date,
        planting_date__lte=end_date,
    )
    field_qs = Field.objects.filter(is_active=True)
    if role == 'farmer':
        planting_qs = planting_qs.filter(field__owner=user_profile)
        field_qs    = field_qs.filter(owner=user_profile)
    planting_qs = _apply_barangay_filter(planting_qs, barangay_filter, 'field__barangay')
    field_qs    = _apply_barangay_filter(field_qs, barangay_filter, 'barangay')
    total_plantings = planting_qs.count()
    total_fields    = field_qs.count()

    context = {
        'monthly_data': monthly_data,
        'actual_variety_yields': actual_variety_yields,
        'unlinked_actual_count': unlinked_actual_count,
        'barangay_summary': barangay_summary,
        'barangay_totals': barangay_totals,
        'disease_freq': disease_freq,
        'unclassified_count': unclassified_count,
        'total_harvest_records': harvest_totals['record_count'] or 0,
        'total_harvest_area_ha': round(float(harvest_totals['total_area_ha'] or 0), 2),
        'total_production_tons': round(float(harvest_totals['total_production_tons'] or 0), 2),
        'average_actual_yield_tons_per_ha': round(
            float(harvest_totals['avg_yield_tons_per_ha'] or 0), 2
        ),
        'total_detections': total_detections,
        'healthy_count': healthy_count,
        'diseased_count': diseased_count,
        'total_plantings': total_plantings,
        'total_fields': total_fields,
        'start_date': start_date.strftime('%Y-%m-%d'),
        'end_date': end_date.strftime('%Y-%m-%d'),
        'barangay_filter': barangay_filter,
        'role': role,
    }
    return render(request, 'account/reports.html', context)


@login_required(login_url=reverse_lazy('polls:login'))
def help_guide(request):
    """Help & User Guide with manual Tagalog/English content."""
    language = request.GET.get('lang', 'tl')
    if language not in {'tl', 'en'}:
        language = 'tl'

    user_profile = getattr(request.user, 'profile', None)
    user_role = getattr(user_profile, 'role', 'farmer') if user_profile else 'farmer'

    context = {
        'language': language,
        'user_role': user_role,
    }
    return render(request, 'help/guide.html', context)


def _export_report(request, format_type, start_date, end_date, role, user_profile, sections=None):
    """
    BEST PRACTICE: Export reports to PDF or CSV format.
    Supports role-based data filtering with timezone-aware queries.
    `sections` is a set of section keys to include:
      summary | monthly | diseases | varieties | barangay | detections
    If None, all sections are included.
    """
    from django.db.models import Count, Avg, Sum
    import csv

    ALL_SECTIONS = {'summary', 'monthly', 'diseases', 'varieties', 'barangay', 'detections'}
    if not sections:
        sections = ALL_SECTIONS
    barangay_filter = _get_export_barangay_filter(request)

    # Timezone-aware date range
    start_date_dt = timezone.make_aware(
        timezone.datetime.combine(start_date, timezone.datetime.min.time())
    )
    end_date_dt = timezone.make_aware(
        timezone.datetime.combine(end_date, timezone.datetime.max.time())
    )

    # Base querysets — role filtered, active only
    detection_qs = DetectionRecord.objects.filter(
        is_active=True,
        created_at__gte=start_date_dt,
        created_at__lte=end_date_dt
    ).select_related('disease', 'planting__field')
    if role == 'farmer':
        detection_qs = detection_qs.filter(user=user_profile)
    detection_qs = _apply_barangay_filter(detection_qs, barangay_filter, 'planting__field__barangay')

    # ── Pre-compute shared stats ──────────────────────────────────────────
    total_detections   = detection_qs.count()
    healthy_count      = detection_qs.filter(disease__name__iexact='healthy').count()
    diseased_count     = total_detections - healthy_count

    actual_harvest_qs = HarvestRecord.objects.filter(
        is_active=True,
        harvest_date__gte=start_date,
        harvest_date__lte=end_date,
    ).select_related('planting__variety', 'planting__field')
    if role == 'farmer':
        actual_harvest_qs = actual_harvest_qs.filter(planting__field__owner=user_profile)
    actual_harvest_qs = _apply_barangay_filter(
        actual_harvest_qs, barangay_filter, 'planting__field__barangay'
    )
    actual_variety_stats = (
        actual_harvest_qs
        .filter(planting__variety__isnull=False)
        .values('planting__variety__code', 'planting__variety__name')
        .annotate(
            avg_tons=Avg('yield_tons_per_ha'),
            total_area_ha=Sum('area_harvested_ha'),
            total_production_tons=Sum('actual_yield_tons'),
            farmer_count=Count('planting__field__owner', distinct=True),
            count=Count('id'),
        )
        .order_by('-avg_tons')
    )
    actual_harvest_summary = actual_harvest_qs.aggregate(
        record_count=Count('id'),
        total_area_ha=Sum('area_harvested_ha'),
        total_production_tons=Sum('actual_yield_tons'),
        avg_yield_tons_per_ha=Avg('yield_tons_per_ha'),
    )
    actual_variety_rows = []
    for stat in actual_variety_stats:
        code = stat['planting__variety__code'] or stat['planting__variety__name'] or '—'
        avg_tons = float(stat['avg_tons'] or 0)
        avg_sacks = round(avg_tons * 20, 2)
        actual_variety_rows.append({
            'variety': code,
            'avg_sacks': avg_sacks,
            'avg_tons': round(avg_tons, 2),
            'total_area_ha': round(float(stat['total_area_ha'] or 0), 2),
            'total_production_tons': round(float(stat['total_production_tons'] or 0), 2),
            'farmer_count': stat['farmer_count'],
            'count': stat['count'],
        })
    unlinked_actual_export_count = actual_harvest_qs.filter(
        planting__variety__isnull=True
    ).count()

    # Monthly breakdown
    from datetime import timedelta
    monthly_rows = []
    cur = start_date.replace(day=1)
    end_month = end_date.replace(day=1)
    while cur <= end_month:
        m_start = timezone.make_aware(timezone.datetime.combine(cur, timezone.datetime.min.time()))
        next_month = (cur + timedelta(days=32)).replace(day=1)
        m_end = timezone.make_aware(timezone.datetime.combine(
            next_month - timedelta(days=1), timezone.datetime.max.time()
        ))
        mq = detection_qs.filter(created_at__gte=m_start, created_at__lte=m_end)
        h = mq.filter(disease__name__iexact='healthy').count()
        d = mq.count() - h
        monthly_rows.append({'month': cur.strftime('%b %Y'), 'healthy': h, 'diseased': d, 'total': h + d})
        cur = next_month

    # Disease frequency ranking — exclude healthy, unknown/not-rice, null disease
    disease_freq = (
        detection_qs
        .exclude(disease__isnull=True)
        .exclude(disease__name__iexact='healthy')
        .exclude(disease__name__iexact='Unknown/Not Rice')
        .exclude(disease__name__iexact='Unknown')
        .values('disease__name')
        .annotate(count=Count('id'))
        .order_by('-count')[:10]
    )
    unclassified_export_count = detection_qs.filter(
        models.Q(disease__isnull=True) |
        models.Q(disease__name__iexact='Unknown/Not Rice') |
        models.Q(disease__name__iexact='Unknown')
    ).count()

    _, barangay_rows = services.get_barangay_production_summary(
        request=request,
        user_profile=user_profile,
        role=role,
        start_date=start_date,
        end_date=end_date,
        barangay=barangay_filter,
    )
    barangay_rows = [
        {
            'barangay': row['planting__field__barangay'] or 'Unknown',
            'farmer_count': row['farmer_count'],
            'total_area_ha': round(float(row['total_area_ha'] or 0), 2),
            'total_production_tons': round(float(row['total_production_tons'] or 0), 2),
            'avg_yield_tons_per_ha': round(float(row['avg_yield_tons_per_ha'] or 0), 2),
            'record_count': row['record_count'],
        }
        for row in barangay_rows
    ]

    generated_at = timezone.now().strftime('%Y-%m-%d %H:%M:%S')
    generated_by = request.user.get_full_name() or request.user.username

    # ═══════════════════════════════════════════════════════════════════════
    # CSV EXPORT
    # ═══════════════════════════════════════════════════════════════════════
    if format_type == 'csv':
        response = HttpResponse(
            content_type='text/csv; charset=utf-8-sig'  # UTF-8 BOM — Excel opens correctly
        )
        fname = f'agriscan_report_{start_date}_{end_date}.csv'
        response['Content-Disposition'] = f'attachment; filename="{fname}"'

        w = csv.writer(response)

        # ── Cover ──
        w.writerow(['AgriScan+ Analytics Report'])
        w.writerow(['Date Range', f'{start_date} to {end_date}'])
        if barangay_filter:
            w.writerow(['Barangay', barangay_filter])
        w.writerow(['Generated', generated_at])
        w.writerow(['Generated By', generated_by])
        w.writerow([])

        # ── Section 1: Harvest Summary ──
        if 'summary' in sections:
            w.writerow(['=== HARVEST SUMMARY ==='])
            w.writerow(['Metric', 'Value'])
            w.writerow(['Total Harvest Records', actual_harvest_summary['record_count'] or 0])
            w.writerow(['Total Harvest Area (ha)', round(float(actual_harvest_summary['total_area_ha'] or 0), 2)])
            w.writerow(['Total Production (tons)', round(float(actual_harvest_summary['total_production_tons'] or 0), 2)])
            w.writerow(['Average Actual Yield (tons/ha)', round(float(actual_harvest_summary['avg_yield_tons_per_ha'] or 0), 2)])
            w.writerow([])

        # ── Section 2: Monthly Breakdown ──
        if 'monthly' in sections:
            w.writerow(['=== MONTHLY DETECTION BREAKDOWN ==='])
            w.writerow(['Month', 'Healthy', 'Diseased', 'Total'])
            for row in monthly_rows:
                w.writerow([row['month'], row['healthy'], row['diseased'], row['total']])
            w.writerow([])

        # ── Section 4: Disease Frequency ──
        if 'diseases' in sections:
            w.writerow(['=== TOP DISEASE FREQUENCY (real diseases only) ==='])
            if unclassified_export_count:
                w.writerow([f'Note: {unclassified_export_count} unclassified/rejected scan(s) excluded (Unknown / Unknown/Not Rice)'])
            w.writerow(['Disease', 'Detection Count'])
            for row in disease_freq:
                w.writerow([row['disease__name'], row['count']])
            w.writerow([])

        # ── Section 5: Variety Yield ──
        if 'varieties' in sections:
            w.writerow(['=== AVERAGE ACTUAL YIELD PER VARIETY (active harvest records) ==='])
            if unlinked_actual_export_count:
                w.writerow([f'Note: {unlinked_actual_export_count} harvest record(s) excluded — no variety linked'])
            w.writerow(['Variety', 'Area (ha)', 'Production (tons)', 'Avg Sacks/ha', 'Avg Tons/ha', 'Harvest Records', 'Farmers'])
            for row in actual_variety_rows:
                w.writerow([
                    row['variety'], row['total_area_ha'], row['total_production_tons'],
                    row['avg_sacks'], row['avg_tons'], row['count'], row['farmer_count'],
                ])
            w.writerow([])

        # ── Section 6: Barangay Production Summary ──
        if 'barangay' in sections:
            w.writerow(['=== BARANGAY PRODUCTION SUMMARY ==='])
            if barangay_filter:
                w.writerow([f'Barangay filter: {barangay_filter}'])
            w.writerow(['Barangay', 'Farmers', 'Area (ha)', 'Production (tons)', 'Avg Yield (t/ha)', 'Harvest Records'])
            for row in barangay_rows:
                w.writerow([
                    row['barangay'],
                    row['farmer_count'],
                    row['total_area_ha'],
                    row['total_production_tons'],
                    row['avg_yield_tons_per_ha'],
                    row['record_count'],
                ])
            w.writerow([])

        # ── Section 7: Detection Details (all active rows, no arbitrary cap) ──
        if 'detections' in sections:
            det_total = detection_qs.count()
            w.writerow([f'=== DETECTION DETAILS ({det_total} active records; includes unclassified) ==='])
            w.writerow(['Date', 'Disease', 'Confidence (%)', 'Severity (%)', 'Field', 'Source'])
            for det in detection_qs.order_by('-created_at'):
                field_name = det.planting.field.name if det.planting and det.planting.field else 'N/A'
                w.writerow([
                    det.created_at.strftime('%Y-%m-%d %H:%M'),
                    det.disease.name if det.disease else 'Healthy',
                    round(float(det.confidence_pct or 0), 2),
                    round(float(det.severity_pct or 0), 1) if det.severity_pct else '',
                    field_name,
                    det.source or '',
                ])
            w.writerow([])

        return response

    # ═══════════════════════════════════════════════════════════════════════
    # PDF EXPORT
    # ═══════════════════════════════════════════════════════════════════════
    elif format_type == 'pdf':
        GREEN  = colors.HexColor('#16a34a')
        BLUE   = colors.HexColor('#1e40af')
        LGRAY  = colors.HexColor('#f3f4f6')
        DGRAY  = colors.HexColor('#374151')
        WHITE  = colors.white
        RED    = colors.HexColor('#dc2626')
        YELLOW = colors.HexColor('#d97706')

        buffer = BytesIO()
        doc = SimpleDocTemplate(
            buffer,
            pagesize=landscape(A4),
            rightMargin=1.5*cm, leftMargin=1.5*cm,
            topMargin=1.5*cm, bottomMargin=1.5*cm,
        )

        styles = getSampleStyleSheet()
        H1 = ParagraphStyle('H1', parent=styles['Heading1'],
            fontSize=22, textColor=GREEN, spaceAfter=4, alignment=1)
        H2 = ParagraphStyle('H2', parent=styles['Heading2'],
            fontSize=13, textColor=BLUE, spaceBefore=14, spaceAfter=6)
        SMALL = ParagraphStyle('SMALL', parent=styles['Normal'],
            fontSize=8, textColor=DGRAY)
        META = ParagraphStyle('META', parent=styles['Normal'],
            fontSize=9, textColor=DGRAY, spaceAfter=2)

        def header_style(bg=BLUE):
            return TableStyle([
                ('BACKGROUND',    (0, 0), (-1, 0), bg),
                ('TEXTCOLOR',     (0, 0), (-1, 0), WHITE),
                ('FONTNAME',      (0, 0), (-1, 0), 'Helvetica-Bold'),
                ('FONTSIZE',      (0, 0), (-1, 0), 9),
                ('ALIGN',         (0, 0), (-1, -1), 'LEFT'),
                ('FONTSIZE',      (0, 1), (-1, -1), 8),
                ('ROWBACKGROUNDS',(0, 1), (-1, -1), [WHITE, LGRAY]),
                ('GRID',          (0, 0), (-1, -1), 0.4, colors.HexColor('#d1d5db')),
                ('TOPPADDING',    (0, 0), (-1, -1), 4),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
                ('LEFTPADDING',   (0, 0), (-1, -1), 6),
            ])

        elems = []

        # ── Cover ──
        elems.append(Paragraph('AgriScan+ Analytics Report', H1))
        elems.append(HRFlowable(width='100%', thickness=1, color=GREEN, spaceAfter=8))
        elems.append(Paragraph(f'<b>Date Range:</b> {start_date} to {end_date}', META))
        if barangay_filter:
            elems.append(Paragraph(f'<b>Barangay:</b> {barangay_filter}', META))
        elems.append(Paragraph(f'<b>Generated:</b> {generated_at}', META))
        elems.append(Paragraph(f'<b>Prepared by:</b> {generated_by}', META))
        elems.append(Spacer(1, 10))

        # ── Section 1: Harvest Summary ──
        if 'summary' in sections:
            elems.append(Paragraph('1. Summary Statistics', H2))
            kpi_data = [
                ['Metric', 'Value'],
                ['Total Harvest Records', str(actual_harvest_summary['record_count'] or 0)],
                ['Total Harvest Area (ha)', f"{float(actual_harvest_summary['total_area_ha'] or 0):.2f}"],
                ['Total Production (tons)', f"{float(actual_harvest_summary['total_production_tons'] or 0):.2f}"],
                ['Average Actual Yield (tons/ha)', f"{float(actual_harvest_summary['avg_yield_tons_per_ha'] or 0):.2f}"],
            ]
            kpi_table = Table(kpi_data, colWidths=[4.5*inch, 2*inch])
            kpi_table.setStyle(header_style(BLUE))
            elems.append(kpi_table)
            elems.append(Spacer(1, 10))

        # ── Section 2: Monthly Breakdown ──
        if 'monthly' in sections:
            elems.append(Paragraph('2. Monthly Detection Breakdown', H2))
            month_data = [['Month', 'Healthy', 'Diseased', 'Total']]
            for row in monthly_rows:
                month_data.append([row['month'], str(row['healthy']), str(row['diseased']), str(row['total'])])
            month_table = Table(month_data, colWidths=[2*inch, 1.5*inch, 1.5*inch, 1.5*inch])
            month_table.setStyle(header_style(GREEN))
            elems.append(month_table)
            elems.append(Spacer(1, 10))

        # ── Section 3: Disease Frequency ──
        if 'diseases' in sections:
            suffix = f' ({unclassified_export_count} unclassified excluded)' if unclassified_export_count else ''
            elems.append(Paragraph(f'3. Top Disease Frequency{suffix}', H2))
            dis_data = [['Disease', 'Detection Count']]
            for row in disease_freq:
                dis_data.append([row['disease__name'], str(row['count'])])
            if len(dis_data) == 1:
                dis_data.append(['No disease detections in range', ''])
            dis_table = Table(dis_data, colWidths=[4*inch, 2*inch])
            dis_table.setStyle(header_style(RED))
            elems.append(dis_table)
            elems.append(Spacer(1, 10))

        # ── Section 4: Actual Variety Yield ──
        if 'varieties' in sections:
            suffix = f' ({unlinked_actual_export_count} unlinked harvests excluded)' if unlinked_actual_export_count else ''
            elems.append(Paragraph(f'4. Average Actual Yield per Rice Variety{suffix}', H2))
            actual_var_data = [['Variety', 'Area (ha)', 'Production (t)', 'Avg Sacks/ha', 'Avg Tons/ha', 'Harvests', 'Farmers']]
            for row in actual_variety_rows:
                actual_var_data.append([
                    row['variety'], f"{row['total_area_ha']:.2f}", f"{row['total_production_tons']:.2f}",
                    str(row['avg_sacks']), str(row['avg_tons']), str(row['count']),
                    str(row['farmer_count'])
                ])
            if len(actual_var_data) == 1:
                actual_var_data.append(['No actual harvest data in range', '', '', '', '', '', ''])
            actual_var_table = Table(actual_var_data, colWidths=[1.3*inch, 0.65*inch, 0.85*inch, 0.8*inch, 0.7*inch, 0.6*inch, 0.6*inch])
            actual_var_table.setStyle(header_style(YELLOW))
            elems.append(actual_var_table)
            elems.append(Spacer(1, 8))

        if 'barangay' in sections:
            elems.append(Paragraph('5. Barangay Production Summary', H2))
            bar_data = [['Barangay', 'Farmers', 'Area (ha)', 'Production (tons)', 'Avg Yield', 'Records']]
            for row in barangay_rows:
                bar_data.append([
                    row['barangay'],
                    str(row['farmer_count']),
                    f"{row['total_area_ha']:.2f}",
                    f"{row['total_production_tons']:.2f}",
                    f"{row['avg_yield_tons_per_ha']:.2f}",
                    str(row['record_count']),
                ])
            if len(bar_data) == 1:
                bar_data.append(['No barangay production data in range', '', '', '', '', ''])
            bar_table = Table(bar_data, colWidths=[2.4*inch, 0.8*inch, 1.0*inch, 1.2*inch, 0.9*inch, 0.8*inch])
            bar_table.setStyle(header_style(BLUE))
            elems.append(bar_table)

        # ── Page Break → Detail Tables (only if detail sections selected) ──
        if 'detections' in sections:
            elems.append(PageBreak())

        # ── Section 6: Detection Details ──
        if 'detections' in sections:
            det_total = detection_qs.count()
            elems.append(Paragraph(f'6. Detection Details ({det_total} active records; includes unclassified)', H2))
            det_data = [['Date', 'Disease', 'Confidence', 'Severity', 'Field']]
            for det in detection_qs.order_by('-created_at'):
                field_name = det.planting.field.name if det.planting and det.planting.field else 'N/A'
                det_data.append([
                    det.created_at.strftime('%Y-%m-%d'),
                    (det.disease.name if det.disease else 'Healthy')[:22],
                    f"{round(float(det.confidence_pct or 0), 1)}%",
                    f"{round(float(det.severity_pct or 0), 1)}%" if det.severity_pct else '-',
                    field_name[:24],
                ])
            det_table = Table(det_data, colWidths=[1.4*inch, 2.2*inch, 1.2*inch, 1.2*inch, 2.2*inch])
            det_table.setStyle(header_style(GREEN))
            elems.append(det_table)
            elems.append(Spacer(1, 10))

        doc.build(elems)
        buffer.seek(0)

        fname = f'agriscan_report_{start_date}_{end_date}.pdf'
        response = HttpResponse(buffer, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{fname}"'
        return response

    messages.error(request, "Invalid export format.")
    return redirect('polls:reports')


@login_required(login_url=reverse_lazy('polls:login'))
def detections_list(request):
    from datetime import timedelta
    
    # Get user profile
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')
    
    # Filters
    disease_filter = request.GET.get("disease")
    variety_filter = request.GET.get("variety")
    search = request.GET.get("search", "").strip()
    date_filter = request.GET.get("date_filter")
    sort = request.GET.get("sort", "-created_at")
    page = request.GET.get("page", 1)
    _ALLOWED_PAGE_SIZES = {10, 25, 50, 100}
    try:
        page_size = int(request.GET.get("page_size", 25))
    except (ValueError, TypeError):
        page_size = 25
    if page_size not in _ALLOWED_PAGE_SIZES:
        page_size = 25

    # Filter by role: farmers see only their data, technicians/admins see all
    qs = DetectionRecord.objects.filter(is_active=True).select_related("disease", "model_version", "planting__field", "planting__variety", "planting__field__owner", "planting__field__owner__user")
    qs = filter_queryset_by_role(request, qs)
    
    if disease_filter:
        qs = qs.filter(disease__name__iexact=disease_filter)

    if variety_filter:
        qs = qs.filter(planting__variety__code__iexact=variety_filter)
    
    if search:
        from django.db.models import Q
        pk_q = Q()
        try:
            pk_q = Q(pk=int(search))
        except (ValueError, TypeError):
            pass
        qs = qs.filter(
            pk_q |
            Q(disease__name__icontains=search) |
            Q(planting__variety__code__icontains=search) |
            Q(planting__variety__name__icontains=search) |
            Q(planting__field__name__icontains=search)
        )
    
    if date_filter:
        today = timezone.now().date()
        # BEST PRACTICE: Use timezone-aware date ranges instead of __date lookup
        if date_filter == "today":
            start_dt = timezone.make_aware(timezone.datetime.combine(today, timezone.datetime.min.time()))
            end_dt = timezone.make_aware(timezone.datetime.combine(today, timezone.datetime.max.time()))
            qs = qs.filter(created_at__gte=start_dt, created_at__lte=end_dt)
        elif date_filter == "week":
            start_date = today - timedelta(days=7)
            start_dt = timezone.make_aware(timezone.datetime.combine(start_date, timezone.datetime.min.time()))
            qs = qs.filter(created_at__gte=start_dt)
        elif date_filter == "month":
            start_date = today - timedelta(days=30)
            start_dt = timezone.make_aware(timezone.datetime.combine(start_date, timezone.datetime.min.time()))
            qs = qs.filter(created_at__gte=start_dt)

    # Allowed sorts
    allowed_sorts = {
        "-created_at", "created_at",
        "severity_pct", "-severity_pct",
        "confidence_pct", "-confidence_pct",
        "pk", "-pk",
        "disease__name", "-disease__name",
        "planting__variety__code", "-planting__variety__code",
        "planting__field__name", "-planting__field__name",
        "planting__status", "-planting__status",
    }
    if sort not in allowed_sorts:
        sort = "-created_at"
    qs = qs.order_by(sort)

    paginator = Paginator(qs, page_size)
    try:
        page_obj = paginator.get_page(page)
    except (PageNotAnInteger, EmptyPage):
        page_obj = paginator.get_page(1)

    query_string = _build_query_string(request)
    page_range = page_obj.paginator.get_elided_page_range(page_obj.number, on_each_side=1, on_ends=1)

    detection_classes = services.list_detection_classes()
    varieties = [v[0] for v in services.get_variety_choices()]
    date_filter_labels = {
        "today": "Today",
        "week": "This Week",
        "month": "This Month",
    }
    print_filter_parts = []
    if search:
        print_filter_parts.append(f"Search: {search}")
    if disease_filter:
        print_filter_parts.append(f"Condition: {disease_filter}")
    if variety_filter:
        print_filter_parts.append(f"Variety: {variety_filter}")
    if date_filter:
        print_filter_parts.append(
            f"Date: {date_filter_labels.get(date_filter, date_filter.title())}"
        )
    context = {
        "detections": page_obj.object_list,
        "page_obj": page_obj,
        "is_paginated": page_obj.has_other_pages(),
        "page_range": page_range,
        "query_string": query_string,
        "total_count": paginator.count,
        "media_url": settings.MEDIA_URL,
        "detection_classes": detection_classes,
        "varieties": varieties,
        "sort_by": sort,
        "page_size": page_size,
        "print_filter_summary": " · ".join(print_filter_parts),
    }
    return render(request, "detections/list.html", context)


@login_required(login_url=reverse_lazy('polls:login'))
def detections_detail(request, pk: int):
    """View detailed treatment information for a detection record."""
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')
    
    # Check if detection exists first
    try:
        detection = DetectionRecord.objects.get(pk=pk)
    except DetectionRecord.DoesNotExist:
        messages.error(request, f"Detection #{pk} not found.")
        return redirect('polls:detections_list')
    
    # Check if user owns this detection (or is admin/technician who can view all)
    role = user_profile.role if user_profile else 'farmer'
    if detection.user != user_profile and role not in ('admin', 'technician'):
        messages.error(request, "You don't have permission to view this detection.")
        return redirect('polls:detections_list')
    
    # Get detailed treatment information
    detailed_treatment = None
    treatment_obj      = None
    urgency_levels_json = '[]'
    if detection.disease:
        detailed_treatment = services.get_detailed_treatment(
            detection.disease.name,
            detection.severity_pct or 50
        )
        # Also fetch the live ORM object for priority-aware urgency levels
        treatment_obj = services.get_treatment_object(
            detection.disease.name,
            detection.severity_pct or 50
        )
        if treatment_obj:
            import json
            # Serialize urgency levels to JSON for inline <script> use
            # (index 0 = None placeholder → null in JSON)
            raw_levels = treatment_obj.get_urgency_levels()
            urgency_levels_json = json.dumps(
                [None if lvl is None else lvl for lvl in raw_levels],
                ensure_ascii=False,
            )

    # Build factor→action map JSON for the template script block
    factors_with_actions_json = '[]'
    if detailed_treatment and detailed_treatment.get('factors_with_actions'):
        import json as _json
        factors_with_actions_json = _json.dumps(
            detailed_treatment['factors_with_actions'],
            ensure_ascii=False,
        )

    non_actionable_knowledge_labels = {
        'healthy',
        'healthy flowers',
        'unknown/not rice',
        'unknown',
    }
    disease_name_lc = (detection.disease.name or '').strip().lower() if detection.disease else ''
    show_non_actionable_knowledge_hint = disease_name_lc in non_actionable_knowledge_labels

    context = {
        'detection': detection,
        'detailed_treatment': detailed_treatment,
        'treatment_obj': treatment_obj,
        'urgency_levels_json': urgency_levels_json,
        'factors_with_actions_json': factors_with_actions_json,
        'show_non_actionable_knowledge_hint': show_non_actionable_knowledge_hint,
        'media_url': settings.MEDIA_URL,
    }
    return render(request, "detections/detail.html", context)


@login_required(login_url=reverse_lazy('polls:login'))
def detections_edit(request, pk: int):
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')
    
    # Check if detection exists first
    try:
        detection = DetectionRecord.objects.get(pk=pk)
    except DetectionRecord.DoesNotExist:
        messages.error(request, f"Detection #{pk} not found.")
        return redirect('polls:detections_list')
    
    # Check ownership or admin/technician role
    role = user_profile.role if user_profile else 'farmer'
    if detection.user != user_profile and role not in ('admin', 'technician'):
        messages.error(request, "You don't have permission to edit this detection.")
        return redirect('polls:detections_list')
    
    old_image = detection.image_path
    form = DetectionRecordForm(request.POST or None, request.FILES or None, instance=detection)
    if request.method == "POST" and form.is_valid():
        detection = form.save(commit=False)
        new_image = form.cleaned_data.get("new_image")
        if new_image:
            services.delete_detection_image(old_image)
            _, rel_path = services.save_detection_image(new_image)
            detection.image_path = str(rel_path)
        if not detection.source:
            detection.source = "manual"
        # Farmers can only change source + image — re-lock AI fields from DB
        if role == 'farmer':
            original = DetectionRecord.objects.get(pk=pk)
            detection.disease         = original.disease
            detection.confidence_pct  = original.confidence_pct
            detection.severity_pct    = original.severity_pct
            detection.model_version   = original.model_version
        detection.save()
        messages.success(request, "Detection updated.")
        return redirect("polls:detections_list")
    return render(
        request,
        "detections/form.html",
        {
            "form": form,
            "is_edit": True,
            "record": detection,
            "media_url": settings.MEDIA_URL,
            "role": role,
        },
    )


@login_required(login_url=reverse_lazy('polls:login'))
def detections_bulk_delete(request):
    """Bulk archive (soft-delete) selected detection records."""
    if request.method != "POST":
        return redirect('polls:detections_list')

    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:detections_list')

    role = user_profile.role if user_profile else 'farmer'
    raw_ids = request.POST.getlist('selected_ids')

    # Parse and validate IDs
    try:
        ids = [int(i) for i in raw_ids if str(i).strip().isdigit()]
    except (ValueError, TypeError):
        messages.error(request, "Invalid selection.")
        return redirect('polls:detections_list')

    if not ids:
        messages.warning(request, "No detections selected.")
        return redirect('polls:detections_list')

    qs = DetectionRecord.objects.filter(pk__in=ids, is_active=True)

    # Farmers can only delete their own; admin/technician can delete any
    if role not in ('admin', 'technician'):
        qs = qs.filter(user=user_profile)

    # Tagalog: Gamitin ang SoftDeleteQuerySet.delete() para consistent ang
    # behavior — nagse-set ng PAREHONG is_active=False AT deleted_at=now()
    # sa lahat ng selected records sa iisang query.
    # Ang manual na qs.update(is_active=False) ay hindi nagse-set ng
    # deleted_at kaya may gap sa audit trail kung kailan na-archive.
    count = qs.count()
    qs.delete()
    messages.success(request, f" {count} detection{'s' if count != 1 else ''} archived. Manage from Trash & Archive.")
    return _redirect_back_or_default(request, 'polls:detections_list')


@login_required(login_url=reverse_lazy('polls:login'))
def detections_delete(request, pk: int):
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')
    
    # Check if detection exists first
    try:
        detection = DetectionRecord.objects.get(pk=pk)
    except DetectionRecord.DoesNotExist:
        messages.error(request, f"Detection #{pk} not found.")
        return redirect('polls:detections_list')
    
    # BEST PRACTICE: Role-based access control
    # Farmers: Can only delete their own detections
    # Admin/Technician: Can delete any detection (for moderation)
    role = user_profile.role if user_profile else 'farmer'
    if detection.user != user_profile and role not in ('admin', 'technician'):
        messages.error(request, "You don't have permission to delete this detection.")
        return redirect('polls:detections_list')
    
    if request.method == "POST":
        # Tagalog: Gamitin ang SoftDeleteModel.delete() para consistent ang
        # behavior — nagse-set ng PAREHONG is_active=False AT deleted_at=now().
        # Ang manual na is_active=False ay hindi nagse-set ng deleted_at
        # kaya may gap sa audit trail kung kailan na-archive ang record.
        detection.delete()
        messages.success(request, f" Detection #{pk} archived. Manage from Trash & Archive.")
        return _redirect_back_or_default(request, 'polls:detections_list')
    return _redirect_back_or_default(request, 'polls:detections_list')


@login_required(login_url=reverse_lazy('polls:login'))
def yield_records_list(request):
    from datetime import timedelta
    
    # Get user profile
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')
    
    variety_filter = request.GET.get("variety")
    search = request.GET.get("search", "").strip()
    date_filter = request.GET.get("date_filter")
    sort = request.GET.get("sort", "-created_at")
    page = request.GET.get("page", 1)
    _ALLOWED_PAGE_SIZES = {10, 25, 50, 100}
    try:
        page_size = int(request.GET.get("page_size", 25))
    except (ValueError, TypeError):
        page_size = 25
    if page_size not in _ALLOWED_PAGE_SIZES:
        page_size = 25

    # Filter by role: farmers see only their data, technicians/admins see all.
    # A yield record belongs to a farmer when:
    #   (a) planting__field__owner = farmer profile, OR
    #   (b) planting is NULL but detection__planting__field__owner = farmer profile
    #       (created via detection path without a separate planting FK), OR
    #   (c) planting is NULL AND detection is NULL (pure manual entry) — these
    #       records have no ownership anchor; show them only to admins/technicians.
    qs = YieldPrediction.objects.filter(is_active=True).select_related(
        "detection", "detection__planting__field",
        "planting__variety", "planting__field",
        "planting__field__owner", "planting__field__owner__user",
        "detection__planting__field__owner", "detection__planting__field__owner__user",
    )
    role = user_profile.role if user_profile else 'farmer'
    if role not in ('admin', 'technician'):
        from django.db.models import Q
        qs = qs.filter(
            Q(planting__field__owner=user_profile) |
            Q(planting__isnull=True, detection__planting__field__owner=user_profile)
        )
    
    if variety_filter:
        qs = qs.filter(planting__variety__code__iexact=variety_filter)
    
    if search:
        from django.db.models import Q
        pk_q = Q()
        try:
            pk_q = Q(pk=int(search))
        except (ValueError, TypeError):
            pass
        qs = qs.filter(
            pk_q |
            Q(planting__variety__name__icontains=search) |
            Q(planting__variety__code__icontains=search) |
            Q(planting__field__name__icontains=search)
        )
    
    if date_filter:
        today = timezone.now().date()
        # BEST PRACTICE: Use timezone-aware date ranges instead of __date lookup
        if date_filter == "today":
            start_dt = timezone.make_aware(timezone.datetime.combine(today, timezone.datetime.min.time()))
            end_dt = timezone.make_aware(timezone.datetime.combine(today, timezone.datetime.max.time()))
            qs = qs.filter(created_at__gte=start_dt, created_at__lte=end_dt)
        elif date_filter == "week":
            start_date = today - timedelta(days=7)
            start_dt = timezone.make_aware(timezone.datetime.combine(start_date, timezone.datetime.min.time()))
            qs = qs.filter(created_at__gte=start_dt)
        elif date_filter == "month":
            start_date = today - timedelta(days=30)
            start_dt = timezone.make_aware(timezone.datetime.combine(start_date, timezone.datetime.min.time()))
            qs = qs.filter(created_at__gte=start_dt)

    allowed_sorts = {
        "-created_at", "created_at",
        "predicted_sacks_per_ha", "-predicted_sacks_per_ha",
        "predicted_yield_tons_per_ha", "-predicted_yield_tons_per_ha",
        "predicted_total_production_tons", "-predicted_total_production_tons",
        "estimated_harvest_date", "-estimated_harvest_date",
        "planting__planting_date", "-planting__planting_date",
        "model_version", "-model_version",
        "area_hectares", "-area_hectares",
        "yield_readiness", "-yield_readiness",
        "pk", "-pk",
        "planting__variety__code", "-planting__variety__code",
        "planting__field__name", "-planting__field__name",
    }
    if sort not in allowed_sorts:
        sort = "-created_at"
    qs = qs.order_by(sort)

    paginator = Paginator(qs, page_size)
    try:
        page_obj = paginator.get_page(page)
    except (PageNotAnInteger, EmptyPage):
        page_obj = paginator.get_page(1)

    query_string = _build_query_string(request)
    page_range = page_obj.paginator.get_elided_page_range(page_obj.number, on_each_side=1, on_ends=1)

    varieties = [v[0] for v in services.get_variety_choices()]
    date_filter_labels = {
        "today": "Today",
        "week": "This Week",
        "month": "This Month",
    }
    print_filter_parts = []
    if search:
        print_filter_parts.append(f"Search: {search}")
    if variety_filter:
        print_filter_parts.append(f"Variety: {variety_filter}")
    if date_filter:
        print_filter_parts.append(
            f"Date: {date_filter_labels.get(date_filter, date_filter.title())}"
        )
    context = {
        "records": page_obj.object_list,
        "page_obj": page_obj,
        "is_paginated": page_obj.has_other_pages(),
        "page_range": page_range,
        "query_string": query_string,
        "total_count": paginator.count,
        "varieties": varieties,
        "sort_by": sort,
        "page_size": page_size,
        "print_filter_summary": " · ".join(print_filter_parts),
    }
    return render(request, "yields/list.html", context)


@login_required(login_url=reverse_lazy('polls:login'))
def yield_record_edit(request, pk: int):
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')
    
    # BEST PRACTICE: Role-based access control
    # Farmers: Can only edit their own yield records.
    # A record is "owned" by the farmer if:
    #   (a) planting__field__owner matches, OR
    #   (b) planting is NULL but the record was created from the farmer's
    #       detection (detection__planting__field__owner).
    # Using a broad pk lookup + Python ownership check avoids the 404 that
    # occurs when planting=NULL makes the ORM join return no rows.
    if user_profile.role == 'farmer':
        record = get_object_or_404(YieldPrediction, pk=pk)
        owned = False
        if record.planting and record.planting.field and record.planting.field.owner == user_profile:
            owned = True
        elif record.detection and record.detection.planting and record.detection.planting.field and record.detection.planting.field.owner == user_profile:
            owned = True
        if not owned:
            messages.error(request, "You do not have permission to edit this record.")
            return redirect('polls:yield_records_list')
    else:
        # Admin/Technician can access all records
        record = get_object_or_404(YieldPrediction, pk=pk)
    
    form = YieldPredictionRecordForm(request.POST or None, instance=record)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Yield record updated.")
        return redirect("polls:yield_records_list")
    return render(request, "yields/form.html", {"form": form, "is_edit": True, "record": record})


@login_required(login_url=reverse_lazy('polls:login'))
def yield_records_bulk_delete(request):
    if request.method != "POST":
        return redirect('polls:yield_records_list')
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:yield_records_list')
    role = user_profile.role
    raw_ids = request.POST.getlist('selected_ids')
    try:
        ids = [int(i) for i in raw_ids if str(i).strip().isdigit()]
    except (ValueError, TypeError):
        messages.error(request, "Invalid selection.")
        return redirect('polls:yield_records_list')
    if not ids:
        messages.warning(request, "No records selected.")
        return redirect('polls:yield_records_list')
    from django.db.models import Q
    qs = YieldPrediction.objects.filter(pk__in=ids, is_active=True)
    if role not in ('admin', 'technician'):
        qs = qs.filter(
            Q(planting__field__owner=user_profile) |
            Q(detection__planting__field__owner=user_profile)
        )
    # Tagalog: Parehong dahilan sa detections_bulk_delete —
    # gamitin ang SoftDeleteQuerySet.delete() para consistent
    # ang behavior at mase-set ang deleted_at sa lahat ng records.
    count = qs.count()
    qs.delete()
    messages.success(request, f" {count} yield record{'s' if count != 1 else ''} archived. Manage from Trash & Archive.")
    return _redirect_back_or_default(request, 'polls:yield_records_list')


@login_required(login_url=reverse_lazy('polls:login'))
def yield_record_delete(request, pk: int):
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')
    
    # BEST PRACTICE: Role-based access control
    # Farmers: Can only delete their own yield records.
    # Same ownership logic as yield_record_edit — planting may be NULL.
    if user_profile.role == 'farmer':
        record = get_object_or_404(YieldPrediction, pk=pk)
        owned = False
        if record.planting and record.planting.field and record.planting.field.owner == user_profile:
            owned = True
        elif record.detection and record.detection.planting and record.detection.planting.field and record.detection.planting.field.owner == user_profile:
            owned = True
        if not owned:
            messages.error(request, "You do not have permission to delete this record.")
            return redirect('polls:yield_records_list')
    else:
        # Admin/Technician can access all records
        record = get_object_or_404(YieldPrediction, pk=pk)
    
    if request.method == "POST":
        record.delete()
        messages.success(request, f" Yield record #{pk} archived. Manage from Trash & Archive.")
        return _redirect_back_or_default(request, 'polls:yield_records_list')
    return _redirect_back_or_default(request, 'polls:yield_records_list')


DETECTION_COLUMN_LABELS = {
    'id': 'ID',
    'date': 'Created',
    'disease': 'Condition',
    'confidence': 'Confidence',
    'severity': 'Severity',
    'field': 'Field',
    'model': 'Model Version',
    'owner': 'Owner',
    'variety': 'Variety',
    'status': 'Status',
}

DETECTION_EXPORT_COLS = [
    'id',
    'date',
    'disease',
    'owner',
    'variety',
    'field',
    'status',
    'confidence',
    'severity',
    'model',
]


def _detection_export_cols_for(request):
    profile = getattr(request.user, 'profile', None)
    role = getattr(profile, 'role', None)
    cols = list(DETECTION_EXPORT_COLS)
    if role not in ('admin', 'technician'):
        cols = [c for c in cols if c != 'owner']
    return cols


def _detection_export_row(det):
    planting = det.planting
    field = planting.field if planting and planting.field else None
    owner_profile = field.owner if field and field.owner else None
    owner_user = owner_profile.user if owner_profile and owner_profile.user else None
    owner_name = (owner_user.get_full_name() or owner_user.username) if owner_user else ''
    variety_code = planting.variety.code if planting and planting.variety else ''
    field_name = field.name if field else 'N/A'
    created_at = timezone.localtime(det.created_at).strftime('%b %d, %Y %I:%M %p') if det.created_at else ''
    return {
        'id': det.pk,
        'date': created_at,
        'disease': det.disease.name if det.disease else 'Healthy',
        'confidence': round(float(det.confidence_pct or 0), 2),
        'severity': round(float(det.severity_pct or 0), 1) if det.severity_pct else '',
        'field': field_name,
        'model': det.model_version.version if det.model_version else '',
        'owner': owner_name,
        'variety': variety_code,
        'status': planting.get_status_display() if planting else '',
    }


@login_required(login_url=reverse_lazy('polls:login'))
def export_detections_csv(request):
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')

    from datetime import datetime as _dt
    ALL_COLS = _detection_export_cols_for(request)

    # Optional date range
    start_str = request.GET.get('start_date', '')
    end_str   = request.GET.get('end_date', '')
    barangay_filter = _get_export_barangay_filter(request)
    try:
        start_dt = timezone.make_aware(_dt.strptime(start_str, '%Y-%m-%d'))
        end_dt   = timezone.make_aware(_dt.strptime(end_str, '%Y-%m-%d').replace(hour=23, minute=59, second=59))
    except ValueError:
        start_dt = end_dt = None

    detections_qs = DetectionRecord.objects.filter(is_active=True).select_related(
        'disease', 'model_version', 'planting__field', 'planting__variety',
        'planting__field__owner', 'planting__field__owner__user'
    ).order_by('-created_at')
    detections_qs = filter_queryset_by_role(request, detections_qs)
    detections_qs = _apply_barangay_filter(detections_qs, barangay_filter, 'planting__field__barangay')
    if start_dt and end_dt:
        detections_qs = detections_qs.filter(created_at__gte=start_dt, created_at__lte=end_dt)
    total = detections_qs.count()

    response = HttpResponse(content_type='text/csv; charset=utf-8-sig')
    date_tag = f'{start_str}_to_{end_str}' if start_str and end_str else timezone.now().strftime('%Y%m%d_%H%M%S')
    response['Content-Disposition'] = f'attachment; filename="detections_{date_tag}.csv"'

    writer = csv.writer(response)
    writer.writerow(['AgriScan+ Detection Records'])
    writer.writerow(['Generated',   timezone.now().strftime('%Y-%m-%d %H:%M:%S')])
    writer.writerow(['Exported By', request.user.get_full_name() or request.user.username])
    if start_str and end_str:
        writer.writerow(['Date Range', f'{start_str} to {end_str}'])
    if barangay_filter:
        writer.writerow(['Barangay', barangay_filter])
    writer.writerow(['Total Records', total])
    writer.writerow([])

    COL_LABELS = DETECTION_COLUMN_LABELS
    writer.writerow([COL_LABELS[c] for c in ALL_COLS])

    for det in detections_qs:
        row_map = _detection_export_row(det)
        writer.writerow([row_map[c] for c in ALL_COLS])

    return response


YIELD_COLUMN_LABELS = {
    'id': 'ID',
    'created': 'Created',
    'owner': 'Owner',
    'variety': 'Variety',
    'field': 'Field',
    'model_version': 'Model Version',
    'planted': 'Planted',
    'predicted_tons_per_ha': 'Predicted Tons/ha',
    'production': 'Production',
    'area': 'Area (ha)',
    'readiness': 'Readiness',
    'harvest': 'Harvest',
    'confidence': 'Confidence',
}

YIELD_EXPORT_COLS = [
    'id',
    'created',
    'owner',
    'variety',
    'field',
    'model_version',
    'planted',
    'predicted_tons_per_ha',
    'production',
    'area',
    'readiness',
    'harvest',
    'confidence',
]


def _yield_export_cols_for(request):
    profile = getattr(request.user, 'profile', None)
    role = getattr(profile, 'role', None)
    cols = list(YIELD_EXPORT_COLS)
    if role not in ('admin', 'technician'):
        cols = [c for c in cols if c != 'owner']
    return cols


def _yield_export_row(rec):
    planting = rec.planting
    field = planting.field if planting and planting.field else None
    owner_profile = field.owner if field and field.owner else None
    owner_user = owner_profile.user if owner_profile and owner_profile.user else None
    owner_name = (owner_user.get_full_name() or owner_user.username) if owner_user else ''
    variety_code = planting.variety.code if planting and planting.variety else 'N/A'
    field_name = field.name if field else 'N/A'
    planted = planting.planting_date.strftime('%b %d, %Y') if planting and planting.planting_date else ''
    created = timezone.localtime(rec.created_at).strftime('%b %d, %Y %I:%M %p') if rec.created_at else ''
    harvest_date = rec.estimated_harvest_date or rec.harvest_date
    production = rec.predicted_total_production_tons if rec.predicted_total_production_tons is not None else rec.total_tons
    if planting and planting.status == 'harvested':
        readiness = 'Harvested'
    else:
        readiness = rec.get_yield_readiness_display() if rec.yield_readiness else ''
    return {
        'id': rec.pk,
        'created': created,
        'owner': owner_name,
        'variety': variety_code,
        'field': field_name,
        'model_version': rec.model_version or '',
        'planted': planted,
        'predicted_tons_per_ha': rec.predicted_yield_tons_per_ha if rec.predicted_yield_tons_per_ha is not None else '',
        'production': production if production is not None else '',
        'area': rec.area_hectares if rec.area_hectares is not None else '',
        'readiness': readiness,
        'harvest': harvest_date.strftime('%b %d, %Y') if harvest_date else '',
        'confidence': round(float(rec.confidence_pct or 0), 2) if rec.confidence_pct is not None else '',
    }


@login_required(login_url=reverse_lazy('polls:login'))
def export_yields_csv(request):
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')

    from datetime import datetime as _dt
    ALL_COLS = _yield_export_cols_for(request)

    # Optional date range
    start_str = request.GET.get('start_date', '')
    end_str   = request.GET.get('end_date', '')
    barangay_filter = _get_export_barangay_filter(request)
    try:
        start_dt = timezone.make_aware(_dt.strptime(start_str, '%Y-%m-%d'))
        end_dt   = timezone.make_aware(_dt.strptime(end_str, '%Y-%m-%d').replace(hour=23, minute=59, second=59))
    except ValueError:
        start_dt = end_dt = None

    records_qs = YieldPrediction.objects.filter(is_active=True).select_related(
        'planting__field', 'planting__variety',
        'planting__field__owner', 'planting__field__owner__user'
    ).order_by('-created_at')
    records_qs = filter_queryset_by_role(request, records_qs, user_field="planting__field__owner")
    records_qs = _apply_barangay_filter(records_qs, barangay_filter, 'planting__field__barangay')
    if start_dt and end_dt:
        records_qs = records_qs.filter(created_at__gte=start_dt, created_at__lte=end_dt)
    total = records_qs.count()

    response = HttpResponse(content_type='text/csv; charset=utf-8-sig')
    date_tag = f'{start_str}_to_{end_str}' if start_str and end_str else timezone.now().strftime('%Y%m%d_%H%M%S')
    response['Content-Disposition'] = f'attachment; filename="yield_records_{date_tag}.csv"'

    writer = csv.writer(response)
    writer.writerow(['AgriScan+ Yield Prediction Records'])
    writer.writerow(['Generated',   timezone.now().strftime('%Y-%m-%d %H:%M:%S')])
    writer.writerow(['Exported By', request.user.get_full_name() or request.user.username])
    if start_str and end_str:
        writer.writerow(['Date Range', f'{start_str} to {end_str}'])
    if barangay_filter:
        writer.writerow(['Barangay', barangay_filter])
    writer.writerow(['Total Records', total])
    writer.writerow([])

    COL_LABELS = YIELD_COLUMN_LABELS
    writer.writerow([COL_LABELS[c] for c in ALL_COLS])

    for rec in records_qs:
        row_map = _yield_export_row(rec)
        writer.writerow([row_map[c] for c in ALL_COLS])

    return response


@login_required(login_url=reverse_lazy('polls:login'))
def export_detections_pdf(request):
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')

    from datetime import datetime as _dt
    start_str = request.GET.get('start_date', '')
    end_str   = request.GET.get('end_date', '')
    barangay_filter = _get_export_barangay_filter(request)
    try:
        start_dt = timezone.make_aware(_dt.strptime(start_str, '%Y-%m-%d'))
        end_dt   = timezone.make_aware(_dt.strptime(end_str, '%Y-%m-%d').replace(hour=23, minute=59, second=59))
    except ValueError:
        start_dt = end_dt = None

    detections_qs = DetectionRecord.objects.filter(is_active=True).select_related(
        'disease', 'model_version', 'planting__field', 'planting__variety',
        'planting__field__owner', 'planting__field__owner__user'
    ).order_by('-created_at')
    detections_qs = filter_queryset_by_role(request, detections_qs)
    detections_qs = _apply_barangay_filter(detections_qs, barangay_filter, 'planting__field__barangay')
    if start_dt and end_dt:
        detections_qs = detections_qs.filter(created_at__gte=start_dt, created_at__lte=end_dt)
    detections = list(detections_qs)
    total = len(detections)

    GREEN = colors.HexColor('#16a34a')
    LGRAY = colors.HexColor('#f3f4f6')

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=landscape(A4),
        rightMargin=1.5*cm, leftMargin=1.5*cm,
        topMargin=1.5*cm, bottomMargin=1.5*cm,
    )
    styles = getSampleStyleSheet()
    elems = []

    # Cover
    elems.append(Paragraph('<b>AgriScan+ Detection Records Report</b>', styles['Title']))
    cover_line = (
        f'Generated: {timezone.now().strftime("%B %d, %Y %H:%M")} &nbsp;|&nbsp; '
        f'By: {request.user.get_full_name() or request.user.username} &nbsp;|&nbsp; '
        f'Total: {total} records'
    )
    if start_str and end_str:
        cover_line += f' &nbsp;|&nbsp; Date Range: {start_str} to {end_str}'
    if barangay_filter:
        cover_line += f' &nbsp;|&nbsp; Barangay: {barangay_filter}'
    elems.append(Paragraph(cover_line, styles['Normal']))
    elems.append(Spacer(1, 0.3*inch))

    from xml.sax.saxutils import escape

    export_cols = _detection_export_cols_for(request)
    data = [[DETECTION_COLUMN_LABELS[c] for c in export_cols]]
    for det in detections:
        row_map = _detection_export_row(det)
        data.append([
            Paragraph(escape(str(row_map[c]) if row_map[c] is not None else ''), styles['Normal'])
            for c in export_cols
        ])

    table = Table(data, repeatRows=1, hAlign='LEFT')
    table.setStyle(TableStyle([
        ('BACKGROUND',     (0, 0), (-1, 0), GREEN),
        ('TEXTCOLOR',      (0, 0), (-1, 0), colors.white),
        ('FONTNAME',       (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE',       (0, 0), (-1, 0), 8),
        ('FONTSIZE',       (0, 1), (-1, -1), 7),
        ('ALIGN',          (0, 0), (-1, -1), 'LEFT'),
        ('VALIGN',         (0, 0), (-1, -1), 'TOP'),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, LGRAY]),
        ('GRID',           (0, 0), (-1, -1), 0.4, colors.HexColor('#d1d5db')),
        ('TOPPADDING',     (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING',  (0, 0), (-1, -1), 4),
        ('LEFTPADDING',    (0, 0), (-1, -1), 4),
        ('RIGHTPADDING',   (0, 0), (-1, -1), 4),
    ]))
    elems.append(table)

    doc.build(elems)
    buffer.seek(0)
    date_tag = f'{start_str}_to_{end_str}' if start_str and end_str else timezone.now().strftime('%Y%m%d_%H%M%S')
    fname = f'detections_report_{date_tag}.pdf'
    response = HttpResponse(buffer, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{fname}"'
    return response


@login_required(login_url=reverse_lazy('polls:login'))
def export_yields_pdf(request):
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')

    from datetime import datetime as _dt
    start_str = request.GET.get('start_date', '')
    end_str   = request.GET.get('end_date', '')
    barangay_filter = _get_export_barangay_filter(request)
    try:
        start_dt = timezone.make_aware(_dt.strptime(start_str, '%Y-%m-%d'))
        end_dt   = timezone.make_aware(_dt.strptime(end_str, '%Y-%m-%d').replace(hour=23, minute=59, second=59))
    except ValueError:
        start_dt = end_dt = None

    records_qs = YieldPrediction.objects.filter(is_active=True).select_related(
        'planting__field', 'planting__variety',
        'planting__field__owner', 'planting__field__owner__user'
    ).order_by('-created_at')
    records_qs = filter_queryset_by_role(request, records_qs, user_field="planting__field__owner")
    records_qs = _apply_barangay_filter(records_qs, barangay_filter, 'planting__field__barangay')
    if start_dt and end_dt:
        records_qs = records_qs.filter(created_at__gte=start_dt, created_at__lte=end_dt)
    records = list(records_qs)
    total = len(records)

    BLUE  = colors.HexColor('#1e40af')
    LGRAY = colors.HexColor('#f3f4f6')

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=landscape(A4),
        rightMargin=1.5*cm, leftMargin=1.5*cm,
        topMargin=1.5*cm, bottomMargin=1.5*cm,
    )
    styles = getSampleStyleSheet()
    elems = []

    # Cover
    elems.append(Paragraph('<b>AgriScan+ Yield Prediction Report</b>', styles['Title']))
    cover_line = (
        f'Generated: {timezone.now().strftime("%B %d, %Y %H:%M")} &nbsp;|&nbsp; '
        f'By: {request.user.get_full_name() or request.user.username} &nbsp;|&nbsp; '
        f'Total: {total} records'
    )
    if start_str and end_str:
        cover_line += f' &nbsp;|&nbsp; Date Range: {start_str} to {end_str}'
    if barangay_filter:
        cover_line += f' &nbsp;|&nbsp; Barangay: {barangay_filter}'
    elems.append(Paragraph(cover_line, styles['Normal']))
    elems.append(Spacer(1, 0.3*inch))

    from xml.sax.saxutils import escape

    export_cols = _yield_export_cols_for(request)
    data = [[YIELD_COLUMN_LABELS[c] for c in export_cols]]
    for rec in records:
        row_map = _yield_export_row(rec)
        data.append([
            Paragraph(escape(str(row_map[c]) if row_map[c] is not None else ''), styles['Normal'])
            for c in export_cols
        ])

    table = Table(data, repeatRows=1, hAlign='LEFT')
    table.setStyle(TableStyle([
        ('BACKGROUND',     (0, 0), (-1, 0), BLUE),
        ('TEXTCOLOR',      (0, 0), (-1, 0), colors.white),
        ('FONTNAME',       (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE',       (0, 0), (-1, 0), 8),
        ('FONTSIZE',       (0, 1), (-1, -1), 7),
        ('ALIGN',          (0, 0), (-1, -1), 'LEFT'),
        ('VALIGN',         (0, 0), (-1, -1), 'TOP'),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, LGRAY]),
        ('GRID',           (0, 0), (-1, -1), 0.4, colors.HexColor('#d1d5db')),
        ('TOPPADDING',     (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING',  (0, 0), (-1, -1), 4),
        ('LEFTPADDING',    (0, 0), (-1, -1), 4),
        ('RIGHTPADDING',   (0, 0), (-1, -1), 4),
    ]))
    elems.append(table)

    doc.build(elems)
    buffer.seek(0)
    fname = f'yield_report_{timezone.now().strftime("%Y%m%d_%H%M%S")}.pdf'
    response = HttpResponse(buffer, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{fname}"'
    return response


HARVEST_COLUMN_LABELS = {
    'id': 'ID',
    'created': 'Created',
    'owner': 'Owner',
    'variety': 'Variety',
    'field': 'Field',
    'season': 'Season',
    'harvest_date': 'Harvest Date',
    'actual_yield_tons': 'Actual Yield Tons',
    'area_harvested_ha': 'Area Harvested (ha)',
    'yield_tons_per_ha': 'Yield Tons/ha',
    'grain_quality': 'Grain Quality',
}

HARVEST_EXPORT_COLS = [
    'id',
    'created',
    'owner',
    'variety',
    'field',
    'season',
    'harvest_date',
    'actual_yield_tons',
    'area_harvested_ha',
    'yield_tons_per_ha',
    'grain_quality',
]


def _harvest_export_cols_for(request):
    profile = getattr(request.user, 'profile', None)
    role = getattr(profile, 'role', None)
    cols = list(HARVEST_EXPORT_COLS)
    if role not in ('admin', 'technician'):
        cols = [c for c in cols if c != 'owner']
    return cols


def _harvest_export_row(rec):
    planting = rec.planting
    field = planting.field if planting and planting.field else None
    owner_profile = field.owner if field and field.owner else None
    owner_user = owner_profile.user if owner_profile and owner_profile.user else None
    owner_name = (owner_user.get_full_name() or owner_user.username) if owner_user else ''
    variety_code = planting.variety.code if planting and planting.variety else 'N/A'
    field_name = field.name if field else 'N/A'
    created = timezone.localtime(rec.created_at).strftime('%b %d, %Y %I:%M %p') if rec.created_at else ''
    return {
        'id': rec.pk,
        'created': created,
        'owner': owner_name,
        'variety': variety_code,
        'field': field_name,
        'season': planting.get_season_display() if planting else '',
        'harvest_date': rec.harvest_date.strftime('%b %d, %Y') if rec.harvest_date else '',
        'actual_yield_tons': rec.actual_yield_tons if rec.actual_yield_tons is not None else '',
        'area_harvested_ha': rec.area_harvested_ha if rec.area_harvested_ha is not None else '',
        'yield_tons_per_ha': rec.yield_tons_per_ha if rec.yield_tons_per_ha is not None else '',
        'grain_quality': rec.grain_quality or '',
    }


@login_required(login_url=reverse_lazy('polls:login'))
def export_harvests_csv(request):
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')

    from datetime import datetime as _dt
    ALL_COLS = _harvest_export_cols_for(request)

    # Optional date range
    start_str = request.GET.get('start_date', '')
    end_str   = request.GET.get('end_date', '')
    barangay_filter = _get_export_barangay_filter(request)
    try:
        start_dt = timezone.make_aware(_dt.strptime(start_str, '%Y-%m-%d'))
        end_dt   = timezone.make_aware(_dt.strptime(end_str, '%Y-%m-%d').replace(hour=23, minute=59, second=59))
    except Exception:
        start_dt = end_dt = None

    records_qs = HarvestRecord.objects.filter(is_active=True).select_related(
        'planting__field', 'planting__variety',
        'planting__field__owner', 'planting__field__owner__user'
    ).order_by('-harvest_date')
    records_qs = filter_queryset_by_role(request, records_qs, user_field='planting__field__owner')
    records_qs = _apply_barangay_filter(records_qs, barangay_filter, 'planting__field__barangay')
    if start_dt and end_dt:
        records_qs = records_qs.filter(harvest_date__gte=start_dt, harvest_date__lte=end_dt)
    total = records_qs.count()

    response = HttpResponse(content_type='text/csv; charset=utf-8-sig')
    date_tag = f'{start_str}_to_{end_str}' if start_str and end_str else timezone.now().strftime('%Y%m%d_%H%M%S')
    response['Content-Disposition'] = f'attachment; filename="harvest_records_{date_tag}.csv"'

    writer = csv.writer(response)
    writer.writerow(['AgriScan+ Harvest Records Report'])
    writer.writerow(['Generated',   timezone.now().strftime('%Y-%m-%d %H:%M:%S')])
    writer.writerow(['Exported By', request.user.get_full_name() or request.user.username])
    if start_str and end_str:
        writer.writerow(['Date Range', f'{start_str} to {end_str}'])
    if barangay_filter:
        writer.writerow(['Barangay', barangay_filter])
    writer.writerow(['Total Records', total])
    writer.writerow([])

    COL_LABELS = HARVEST_COLUMN_LABELS
    writer.writerow([COL_LABELS[c] for c in ALL_COLS])

    for rec in records_qs:
        row_map = _harvest_export_row(rec)
        writer.writerow([row_map[c] for c in ALL_COLS])

    return response


@login_required(login_url=reverse_lazy('polls:login'))
def export_harvests_pdf(request):
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')

    from datetime import datetime as _dt
    start_str = request.GET.get('start_date', '')
    end_str   = request.GET.get('end_date', '')
    barangay_filter = _get_export_barangay_filter(request)
    try:
        start_dt = timezone.make_aware(_dt.strptime(start_str, '%Y-%m-%d'))
        end_dt   = timezone.make_aware(_dt.strptime(end_str, '%Y-%m-%d').replace(hour=23, minute=59, second=59))
    except Exception:
        start_dt = end_dt = None

    records_qs = HarvestRecord.objects.filter(is_active=True).select_related(
        'planting__field', 'planting__variety',
        'planting__field__owner', 'planting__field__owner__user'
    ).order_by('-harvest_date')
    records_qs = filter_queryset_by_role(request, records_qs, user_field='planting__field__owner')
    records_qs = _apply_barangay_filter(records_qs, barangay_filter, 'planting__field__barangay')
    if start_dt and end_dt:
        records_qs = records_qs.filter(harvest_date__gte=start_dt, harvest_date__lte=end_dt)
    records = list(records_qs)
    total = len(records)

    BLUE  = colors.HexColor('#1e40af')
    LGRAY = colors.HexColor('#f3f4f6')

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), rightMargin=1.5*cm, leftMargin=1.5*cm, topMargin=1.5*cm, bottomMargin=1.5*cm)
    styles = getSampleStyleSheet()
    elems = []

    elems.append(Paragraph('<b>AgriScan+ Harvest Records Report</b>', styles['Title']))
    cover_line = (
        f'Generated: {timezone.now().strftime("%B %d, %Y %I:%M %p")} &nbsp;|&nbsp; '
        f'By: {request.user.get_full_name() or request.user.username} &nbsp;|&nbsp; '
        f'Total: {total} records'
    )
    if start_str and end_str:
        cover_line += f' &nbsp;|&nbsp; Date Range: {start_str} to {end_str}'
    if barangay_filter:
        cover_line += f' &nbsp;|&nbsp; Barangay: {barangay_filter}'
    elems.append(Paragraph(cover_line, styles['Normal']))
    elems.append(Spacer(1, 0.3*inch))

    from xml.sax.saxutils import escape

    export_cols = _harvest_export_cols_for(request)
    cell_style = ParagraphStyle(
        'harvestCell',
        parent=styles['Normal'],
        fontSize=7,
        leading=9,
        spaceBefore=0,
        spaceAfter=0,
        wordWrap='CJK',
    )
    data = [[HARVEST_COLUMN_LABELS[c] for c in export_cols]]
    for rec in records:
        row_map = _harvest_export_row(rec)
        data.append([
            Paragraph(escape(str(row_map[c]) if row_map[c] is not None else ''), cell_style)
            for c in export_cols
        ])

    grain_quality_index = export_cols.index('grain_quality') if 'grain_quality' in export_cols else None
    col_widths = [None] * len(export_cols)
    if grain_quality_index is not None:
        col_widths[grain_quality_index] = 2.2*inch

    table = Table(data, repeatRows=1, hAlign='LEFT', colWidths=col_widths)
    table.setStyle(TableStyle([
        ('BACKGROUND',     (0, 0), (-1, 0), BLUE),
        ('TEXTCOLOR',      (0, 0), (-1, 0), colors.white),
        ('FONTNAME',       (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE',       (0, 0), (-1, 0), 8),
        ('FONTSIZE',       (0, 1), (-1, -1), 7),
        ('ALIGN',          (0, 0), (-1, -1), 'LEFT'),
        ('VALIGN',         (0, 0), (-1, -1), 'TOP'),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, LGRAY]),
        ('GRID',           (0, 0), (-1, -1), 0.4, colors.HexColor('#d1d5db')),
        ('TOPPADDING',     (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING',  (0, 0), (-1, -1), 4),
        ('LEFTPADDING',    (0, 0), (-1, -1), 4),
        ('RIGHTPADDING',   (0, 0), (-1, -1), 4),
    ]))
    elems.append(table)

    doc.build(elems)
    buffer.seek(0)
    fname = f'harvest_report_{timezone.now().strftime("%Y%m%d_%H%M%S")}.pdf'
    response = HttpResponse(buffer, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{fname}"'
    return response


# ============================================================================
# FIELD MANAGEMENT VIEWS
# ============================================================================

@login_required(login_url=reverse_lazy('polls:login'))
def fields_list(request):
    """
    List fields based on user role:
    - Farmers: See only their own fields
    - Technicians/Admins: See ALL fields (to help manage farmers)
    """
    from .models import Field
    from django.utils import timezone
    from django.db.models import Q, Exists, OuterRef
    
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')
    
    role = user_profile.role
    today = timezone.now().date()
    
    # Annotate fields with whether they have active plantings
    from .models import PlantingRecord

    # Tagalog: Ang field ay may active planting kung
    # ang status ay planned o ongoing pa —
    # hindi na kailangang tingnan ang expected_harvest_date.
    # Kapag harvested, failed, o cancelled na,
    # hindi na considered na active.
    active_plantings = PlantingRecord.objects.filter(
        field=OuterRef('pk'),
        status__in=['planned', 'ongoing'],
        is_active=True,
    )
    
    # Role-based filtering
    if role in ['admin', 'technician']:
        # Admin and Technician can see ALL fields
        fields = Field.objects.filter(is_active=True)
    else:
        # Farmers see only their own fields
        fields = Field.objects.filter(owner=user_profile, is_active=True)
    
    # Note: 'barangay' is now CharField, not ForeignKey - removed from select_related
    fields = fields.select_related('owner', 'owner__user').annotate(
        has_active_planting=Exists(active_plantings)
    ).order_by('-created_at')
    
    # Search functionality
    search = request.GET.get('search', '').strip()
    if search:
        pk_q = Q()
        try:
            pk_q = Q(pk=int(search))
        except (ValueError, TypeError):
            pass
        fields = fields.filter(
            pk_q |
            Q(name__icontains=search) |
            Q(barangay__icontains=search) |
            Q(municipality__icontains=search) |
            Q(owner__user__username__icontains=search) |
            Q(owner__user__first_name__icontains=search) |
            Q(owner__user__last_name__icontains=search)
        )

    # Filter by location
    barangay_filter = request.GET.get('barangay', '').strip()
    if barangay_filter:
        fields = fields.filter(barangay__icontains=barangay_filter)

    municipality_filter = request.GET.get('municipality', '').strip()
    if municipality_filter:
        fields = fields.filter(municipality__icontains=municipality_filter)

    # Sort functionality
    sort_by = request.GET.get('sort', '-created_at')
    allowed_sorts = {
        '-created_at', 'created_at',
        'name', '-name',
        'barangay', '-barangay',
        'area_hectares', '-area_hectares',
        'pk', '-pk',
    }
    if sort_by not in allowed_sorts:
        sort_by = '-created_at'
    fields = fields.order_by(sort_by)

    # Pagination
    from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
    allowed_page_sizes = [10, 20, 50, 100]
    try:
        page_size = int(request.GET.get('page_size', 20))
    except (TypeError, ValueError):
        page_size = 20
    if page_size not in allowed_page_sizes:
        page_size = 20

    page = request.GET.get('page', 1)
    total_count = fields.count()

    paginator = Paginator(fields, page_size)
    fields_page = paginator.get_page(page)
    query_string = _build_query_string(request)

    context = {
        'fields': fields_page,
        'page_obj': fields_page,
        'paginator': paginator,
        'is_paginated': fields_page.has_other_pages(),
        'page_range': fields_page.paginator.get_elided_page_range(fields_page.number, on_each_side=1, on_ends=1),
        'total_count': total_count,
        'total_area': sum(f.area_hectares for f in fields if f.area_hectares),
        'today': today,
        'role': role,
        'search': search,
        'barangay_filter': barangay_filter,
        'municipality_filter': municipality_filter,
        'sort_by': sort_by,
        'page_size': page_size,
        'allowed_page_sizes': allowed_page_sizes,
        'query_string': query_string,
    }
    return render(request, 'fields/list.html', context)


@login_required(login_url=reverse_lazy('polls:login'))
def field_create(request):
    """
    Create a new field.
    BEST PRACTICE: Admin/Technician can select owner, Farmer creates for themselves.
    """
    from .forms import FieldForm
    from django.db import IntegrityError
    
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')
    
    role = user_profile.role
    
    if request.method == 'POST':
        form = FieldForm(request.POST, user=request.user)
        if form.is_valid():
            field = form.save(commit=False)
            
            # Set owner based on role
            if role in ['admin', 'technician']:
                # Admin/Technician: Use selected owner from form
                field.owner = form.cleaned_data['owner']
            else:
                # Farmer: Always use their own profile
                field.owner = user_profile
            
            try:
                field.save()
            except IntegrityError:
                form.add_error('name', 'A field with this name already exists for the selected owner.')
                context = {
                    'form': form,
                    'is_edit': False,
                    'role': role,
                }
                return render(request, 'fields/form.html', context)
            
            # Success message with owner info for admin/technician
            if role in ['admin', 'technician']:
                owner_name = field.owner.user.get_full_name() or field.owner.user.username
                messages.success(request, f"Field '{field.name}' created for {owner_name}!")
            else:
                messages.success(request, f"Field '{field.name}' created successfully!")
            
            return redirect('polls:fields_list')
    else:
        form = FieldForm(user=request.user)
    
    context = {
        'form': form,
        'is_edit': False,
        'role': role,
    }
    return render(request, 'fields/form.html', context)


@login_required(login_url=reverse_lazy('polls:login'))
def field_edit(request, pk: int):
    """
    Edit an existing field.
    - Farmers: Can only edit their own fields
    - Technicians/Admins: Can edit ANY field (to help farmers)
    """
    from .forms import FieldForm
    from .models import Field
    
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')
    
    role = user_profile.role
    
    # Role-based access control
    if role in ['admin', 'technician']:
        # Admin/Technician can edit any field
        field = get_object_or_404(Field, pk=pk)
    else:
        # Farmers can only edit their own fields
        field = get_object_or_404(Field, pk=pk, owner=user_profile)
    
    if request.method == 'POST':
        form = FieldForm(request.POST, instance=field, user=request.user)
        if form.is_valid():
            updated_field = form.save(commit=False)
            
            # Handle owner change for admin/technician
            if role in ['admin', 'technician'] and 'owner' in form.cleaned_data:
                updated_field.owner = form.cleaned_data['owner']
            
            updated_field.save()
            
            # Success message with owner info
            if role in ['admin', 'technician']:
                owner_name = updated_field.owner.user.get_full_name() or updated_field.owner.user.username
                messages.success(request, f"Field '{updated_field.name}' updated! (Owner: {owner_name})")
            else:
                messages.success(request, f"Field '{updated_field.name}' updated successfully!")
            
            return redirect('polls:fields_list')
    else:
        form = FieldForm(instance=field, user=request.user)
    
    context = {
        'form': form,
        'is_edit': True,
        'field': field,
        'role': role,
    }
    return render(request, 'fields/form.html', context)


@login_required(login_url=reverse_lazy('polls:login'))
def field_delete(request, pk: int):
    """
    Delete a field.
    - Farmers: Can only delete their own fields
    - Technicians/Admins: Can delete ANY field (to help manage system)
    """
    from .models import Field
    
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')
    
    role = user_profile.role
    
    # Role-based access control
    if role in ['admin', 'technician']:
        # Admin/Technician can delete any field
        field = get_object_or_404(Field, pk=pk)
    else:
        # Farmers can only delete their own fields
        field = get_object_or_404(Field, pk=pk, owner=user_profile)
    
    if request.method == 'POST':
        field_name = field.name
        field.delete()
        messages.success(request, f" Field '{field_name}' archived. Manage from Trash & Archive.")
        return _redirect_back_or_default(request, 'polls:fields_list')
    return _redirect_back_or_default(request, 'polls:fields_list')


# ============================================================================
# PLANTING RECORD MANAGEMENT VIEWS
# ============================================================================

@login_required(login_url=reverse_lazy('polls:login'))
def plantings_list(request):
    """
    List planting records based on user role:
    - Farmers: See only their own plantings
    - Technicians/Admins: See ALL plantings (to monitor all farms)
    """
    from .models import PlantingRecord
    from django.utils import timezone
    
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')
    
    role = user_profile.role
    
    # Role-based filtering
    if role in ['admin', 'technician']:
        # Admin and Technician can see ALL plantings
        plantings = PlantingRecord.objects.filter(is_active=True)
    else:
        # Farmers see only their own plantings
        plantings = PlantingRecord.objects.filter(field__owner=user_profile, is_active=True)

    # Keep lifecycle statuses current without requiring a manual status field.
    PlantingRecord.sync_lifecycle_statuses(plantings)

    plantings = plantings.select_related(
        'field', 'field__owner', 'field__owner__user', 'variety'
    ).order_by('-planting_date')
    
    # Search functionality
    search = request.GET.get('search', '').strip()
    variety_filter = request.GET.get('variety', '').strip()
    season_filter = request.GET.get('season', '').strip()
    status_filter = request.GET.get('status', '').strip()
    field_filter = request.GET.get('field', '').strip()

    if variety_filter:
        plantings = plantings.filter(variety__code__iexact=variety_filter)

    if season_filter:
        plantings = plantings.filter(season__iexact=season_filter)

    if status_filter:
        plantings = plantings.filter(status__iexact=status_filter)

    if field_filter:
        # allow searching by field id or name
        try:
            field_pk = int(field_filter)
            plantings = plantings.filter(field__pk=field_pk)
        except (ValueError, TypeError):
            plantings = plantings.filter(field__name__icontains=field_filter)

    if search:
        from django.db.models import Q
        pk_q = Q()
        try:
            pk_q = Q(pk=int(search))
        except (ValueError, TypeError):
            pass
        plantings = plantings.filter(
            pk_q |
            Q(field__name__icontains=search) |
            Q(field__barangay__icontains=search) |
            Q(field__municipality__icontains=search) |
            Q(season__icontains=search) |
            Q(status__icontains=search) |
            Q(variety__name__icontains=search) |
            Q(variety__code__icontains=search) |
            Q(field__owner__user__username__icontains=search) |
            Q(field__owner__user__first_name__icontains=search) |
            Q(field__owner__user__last_name__icontains=search)
        )

    # Sort functionality
    sort_by = request.GET.get('sort', '-planting_date')
    allowed_sorts = {
        '-planting_date', 'planting_date',
        'field__name', '-field__name',
        'variety__code', '-variety__code',
        'expected_harvest_date', '-expected_harvest_date',
        'pk', '-pk',
    }
    if sort_by not in allowed_sorts:
        sort_by = '-planting_date'
    plantings = plantings.order_by(sort_by)

    # Pagination with configurable page size
    allowed_page_sizes = [10, 20, 50, 100]
    try:
        page_size = int(request.GET.get('page_size', 20))
    except (TypeError, ValueError):
        page_size = 20
    if page_size not in allowed_page_sizes:
        page_size = 20

    page = request.GET.get('page', 1)
    total_count = plantings.count()

    paginator = Paginator(plantings, page_size)
    plantings_page = paginator.get_page(page)

    query_string = _build_query_string(request)
    varieties = [v[0] for v in services.get_variety_choices()]
    context = {
        'plantings': plantings_page,
        'page_obj': plantings_page,
        'paginator': paginator,
        'is_paginated': plantings_page.has_other_pages(),
        'page_range': plantings_page.paginator.get_elided_page_range(plantings_page.number, on_each_side=1, on_ends=1),
        'total_count': total_count,
        'page_size': page_size,
        'allowed_page_sizes': allowed_page_sizes,
        'query_string': query_string,
        'today': timezone.now().date(),
        'role': role,
        'search': search,
        'variety_filter': variety_filter,
        'season_filter': season_filter,
        'status_filter': status_filter,
        'field_filter': field_filter,
        'varieties': varieties,
        'sort_by': sort_by,
    }
    return render(request, 'plantings/list.html', context)


@login_required(login_url=reverse_lazy('polls:login'))
def planting_create(request):
    """Create a new planting record."""
    from .forms import PlantingRecordForm

    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')

    role = user_profile.role
    is_staff = role in ('admin', 'technician')

    # Admin/Tech: support owner filter (change_owner pattern)
    if is_staff:
        from .models import Profile as ProfileModel
        profile_id = request.POST.get('profile_id') or request.GET.get('profile_id')
        try:
            target_profile = ProfileModel.objects.get(pk=profile_id) if profile_id else None
        except ProfileModel.DoesNotExist:
            target_profile = None
    else:
        target_profile = None

    if request.method == 'POST':
        # If admin changed the owner dropdown, reload with filtered fields — don't save yet
        if is_staff and request.POST.get('change_owner') == '1':
            form = PlantingRecordForm(user=request.user, target_profile=target_profile)

            context = {
                'form': form,
                'is_edit': False,
                'is_staff': is_staff,
                'target_profile': target_profile,
                'allowed_past_days_planting': services.get_allowed_past_days_for_planting(),
                'today': timezone.now().date(),
            }
            return render(request, 'plantings/form.html', context)

        form = PlantingRecordForm(request.POST, user=request.user, target_profile=target_profile)
        if form.is_valid():
            from django.core.exceptions import ValidationError
            try:
                planting = form.save()
                messages.success(request, f"Planting record for '{planting.field.name}' created successfully!")
                return redirect('polls:plantings_list')
            except ValidationError as e:
                # Surface model validation errors (e.g., max 3 cycles per year) on the form
                if hasattr(e, 'message_dict'):
                    for field, msgs in e.message_dict.items():
                        for msg in msgs:
                            form.add_error(field, msg)
                else:
                    form.add_error(None, e.messages)
    else:
        form = PlantingRecordForm(user=request.user, target_profile=target_profile)

    context = {
        'form': form,
        'is_edit': False,
        'is_staff': is_staff,
        'target_profile': target_profile,
        'allowed_past_days_planting': services.get_allowed_past_days_for_planting(),
        'detection_confidence_threshold': services.get_detection_confidence_threshold(),
        'today': timezone.now().date(),
    }
    return render(request, 'plantings/form.html', context)


@login_required(login_url=reverse_lazy('polls:login'))
def planting_edit(request, pk: int):
    """
    Edit an existing planting record.
    - Farmers: Can only edit their own plantings
    - Technicians/Admins: Can edit ANY planting (to correct data)
    """
    from .forms import PlantingRecordForm
    from .models import PlantingRecord
    
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')
    
    role = user_profile.role
    
    # Role-based access control
    if role in ['admin', 'technician']:
        # Admin/Technician can edit any planting
        planting = get_object_or_404(PlantingRecord, pk=pk)
    else:
        # Farmers can only edit their own plantings
        planting = get_object_or_404(PlantingRecord, pk=pk, field__owner=user_profile)

    # Refresh the stored lifecycle status before binding the form.
    PlantingRecord.sync_lifecycle_statuses(PlantingRecord.objects.filter(pk=planting.pk))
    planting.refresh_from_db()

    if request.method == 'POST':
        form = PlantingRecordForm(request.POST, instance=planting, user=request.user)
        if form.is_valid():
            from django.db import IntegrityError, transaction
            try:
                with transaction.atomic():
                    planting = form.save()
                    _sync_linked_season_log(planting)
            except IntegrityError:
                form.add_error(
                    None,
                    "These planting details would create a duplicate Season Log.",
                )
            else:
                messages.success(request, f"Planting record for '{planting.field.name}' updated successfully!")
                return redirect('polls:plantings_list')
    else:
        form = PlantingRecordForm(instance=planting, user=request.user)
    
    context = {
        'form': form,
        'is_edit': True,
        'planting': planting,
        'allowed_past_days_planting': services.get_allowed_past_days_for_planting(),
        'detection_confidence_threshold': services.get_detection_confidence_threshold(),
        'today': timezone.now().date(),
    }
    return render(request, 'plantings/form.html', context)


def _sync_linked_season_log(planting):
    """Keep the linked Season Log's planting-owned fields current."""
    season_log = getattr(planting, 'season_log', None)
    if not season_log:
        return

    actual_harvest_date = planting.actual_harvest_date
    if actual_harvest_date is None:
        active_harvest = HarvestRecord.all_objects.filter(
            planting_id=planting.pk,
            is_active=True,
        ).order_by('-harvest_date', '-pk').first()
        if active_harvest:
            actual_harvest_date = active_harvest.harvest_date
            PlantingRecord.objects.filter(pk=planting.pk).update(
                status='harvested',
                actual_harvest_date=actual_harvest_date,
            )
            planting.status = 'harvested'
            planting.actual_harvest_date = actual_harvest_date

    season_log.field = planting.field
    season_log.variety = planting.variety
    season_log.season_year = planting.planting_date.year
    season_log.season_type = planting.season
    season_log.date_started = planting.planting_date
    season_log.date_planted = planting.planting_date
    season_log.date_harvested = planting.expected_harvest_date
    active_harvest = HarvestRecord.all_objects.filter(
        planting_id=planting.pk,
        is_active=True,
    ).order_by('-harvest_date', '-pk').first()
    season_log.actual_yield_sacks = (
        active_harvest.actual_yield_tons * Decimal('20')
        if active_harvest else None
    )
    season_log.save(update_fields=[
        'field',
        'variety',
        'season_year',
        'season_type',
        'date_started',
        'date_planted',
        'date_harvested',
        'actual_yield_sacks',
    ])


def _link_matching_planting(season_log):
    """Link an unlinked Season Log only when its planting match is unambiguous."""
    if season_log.planting_id:
        return season_log.planting

    matches = PlantingRecord.objects.filter(
        field_id=season_log.field_id,
        planting_date__year=season_log.season_year,
        season=season_log.season_type,
        is_active=True,
        season_log__isnull=True,
    )
    if season_log.variety_id:
        matches = matches.filter(variety_id=season_log.variety_id)

    planting = matches.order_by('-planting_date', '-pk').first()
    if not planting or matches.count() != 1:
        return None

    season_log.planting = planting
    season_log.save(update_fields=['planting'])
    return planting


@login_required(login_url=reverse_lazy('polls:login'))
def planting_delete(request, pk: int):
    """
    Delete a planting record.
    - Farmers: Can only delete their own plantings
    - Technicians/Admins: Can delete ANY planting (to clean up data)
    """
    from .models import PlantingRecord
    
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')
    
    role = user_profile.role
    
    # Role-based access control
    if role in ['admin', 'technician']:
        # Admin/Technician can delete any planting
        planting = get_object_or_404(PlantingRecord, pk=pk)
    else:
        # Farmers can only delete their own plantings
        planting = get_object_or_404(PlantingRecord, pk=pk, field__owner=user_profile)
    
    if request.method == 'POST':
        field_name = planting.field.name
        planting.delete()
        messages.success(request, f" Planting record for field '{field_name}' archived. Manage from Trash & Archive.")
        return _redirect_back_or_default(request, 'polls:plantings_list')
    return _redirect_back_or_default(request, 'polls:plantings_list')


# ============================================================================
# HARVEST RECORD MANAGEMENT VIEWS
# ============================================================================

@login_required(login_url=reverse_lazy('polls:login'))
def harvests_list(request):
    """List harvest records with filtering and role-based access."""
    from datetime import date

    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')

    role = user_profile.role
    qs = HarvestRecord.objects.select_related(
        'planting', 'planting__field', 'planting__variety',
        'planting__field__owner', 'planting__field__owner__user'
    ).filter(is_active=True).order_by('-harvest_date')

    if role not in ['admin', 'technician']:
        qs = qs.filter(planting__field__owner=user_profile)

    # Filters
    search = request.GET.get('search', '').strip()
    field_filter = request.GET.get('field', '').strip()
    variety_filter = request.GET.get('variety', '').strip()
    season_filter = request.GET.get('season', '').strip()
    year_filter = request.GET.get('year', '').strip()

    if field_filter:
        try:
            field_pk = int(field_filter)
            qs = qs.filter(planting__field__pk=field_pk)
        except (ValueError, TypeError):
            qs = qs.filter(planting__field__name__icontains=field_filter)

    if variety_filter:
        qs = qs.filter(planting__variety__code__iexact=variety_filter)

    if season_filter:
        qs = qs.filter(planting__season__iexact=season_filter)

    if year_filter:
        try:
            year = int(year_filter)
            qs = qs.filter(harvest_date__year=year)
        except (ValueError, TypeError):
            pass

    if search:
        from django.db.models import Q
        pk_q = Q()
        year_q = Q()
        try:
            pk_q = Q(pk=int(search))
            # If the user types a year (e.g. 2024), match harvest_date year
            year_q = Q(harvest_date__year=int(search))
        except (ValueError, TypeError):
            pass
        qs = qs.filter(
            pk_q |
            year_q |
            Q(planting__field__name__icontains=search) |
            Q(planting__variety__code__icontains=search) |
            Q(planting__variety__name__icontains=search) |
            Q(planting__season__icontains=search)
        )

    # Sorting
    sort = request.GET.get('sort', '-harvest_date')
    allowed_sorts = {
        '-harvest_date', 'harvest_date',
        '-yield_tons_per_ha', 'yield_tons_per_ha',
        'planting__field__name', '-planting__field__name',
        'planting__variety__code', '-planting__variety__code',
        'pk', '-pk',
    }
    if sort not in allowed_sorts:
        sort = '-harvest_date'
    qs = qs.order_by(sort)

    # Pagination
    _ALLOWED_PAGE_SIZES = {10, 25, 50, 100}
    try:
        page_size = int(request.GET.get('page_size', 25))
    except (ValueError, TypeError):
        page_size = 25
    if page_size not in _ALLOWED_PAGE_SIZES:
        page_size = 25

    page = request.GET.get('page', 1)
    paginator = Paginator(qs, page_size)
    try:
        page_obj = paginator.get_page(page)
    except (PageNotAnInteger, EmptyPage):
        page_obj = paginator.get_page(1)

    query_string = _build_query_string(request)
    page_range = page_obj.paginator.get_elided_page_range(page_obj.number, on_each_side=1, on_ends=1)

    # Year options for filter dropdown
    years = sorted({d.year for d in HarvestRecord.objects.dates('harvest_date', 'year')}, reverse=True)

    # Field options for filter dropdown
    if role in ['admin', 'technician']:
        fields = Field.objects.filter(is_active=True).order_by('name')
    else:
        fields = Field.objects.filter(owner=user_profile, is_active=True).order_by('name')

    # Varieties list for filter dropdown
    varieties = [v[0] for v in services.get_variety_choices()]

    context = {
        'records': page_obj.object_list,
        'page_obj': page_obj,
        'is_paginated': page_obj.has_other_pages(),
        'page_range': page_range,
        'query_string': query_string,
        'total_count': paginator.count,
        'search': search,
        'field_filter': field_filter,
        'variety_filter': variety_filter,
        'season_filter': season_filter,
        'year_filter': year_filter,
        'years': years,
        'fields': fields,
        'varieties': varieties,
        'sort_by': sort,
        'page_size': page_size,
    }
    print_filter_parts = []
    if search:
        print_filter_parts.append(f"Search: {search}")
    if field_filter:
        print_filter_parts.append(f"Field: {field_filter}")
    if variety_filter:
        print_filter_parts.append(f"Variety: {variety_filter}")
    if season_filter:
        print_filter_parts.append(f"Season: {season_filter.capfirst()}")
    if year_filter:
        print_filter_parts.append(f"Year: {year_filter}")
    context['print_filter_summary'] = " · ".join(print_filter_parts)
    return render(request, 'harvests/list.html', context)


@login_required(login_url=reverse_lazy('polls:login'))
def harvest_create(request):
    from .forms import HarvestRecordForm

    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')

    if request.method == 'POST':
        form = HarvestRecordForm(request.POST, user=request.user)
        if form.is_valid():
            record = form.save()
            messages.success(request, f"Harvest record for '{record.planting.field.name}' saved successfully.")
            return redirect('polls:harvests_list')
    else:
        form = HarvestRecordForm(user=request.user)

    return render(request, 'harvests/form.html', {
        'form': form,
        'is_edit': False,
    })


@login_required(login_url=reverse_lazy('polls:login'))
def harvest_edit(request, pk: int):
    from .forms import HarvestRecordForm

    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')

    # Role-based access control
    if user_profile.role in ['admin', 'technician']:
        record = get_object_or_404(HarvestRecord, pk=pk)
    else:
        record = get_object_or_404(HarvestRecord, pk=pk, planting__field__owner=user_profile)

    if request.method == 'POST':
        form = HarvestRecordForm(request.POST, instance=record, user=request.user)
        if form.is_valid():
            form.save()
            messages.success(request, "Harvest record updated successfully.")
            return redirect('polls:harvests_list')
    else:
        form = HarvestRecordForm(instance=record, user=request.user)

    return render(request, 'harvests/form.html', {
        'form': form,
        'is_edit': True,
        'record': record,
    })


@login_required(login_url=reverse_lazy('polls:login'))
def harvest_archive(request, pk: int):
    """Soft-delete (archive) a harvest record."""
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')

    if user_profile.role in ['admin', 'technician']:
        record = get_object_or_404(HarvestRecord, pk=pk)
    else:
        record = get_object_or_404(HarvestRecord, pk=pk, planting__field__owner=user_profile)

    if request.method == 'POST':
        record.delete()
        messages.success(request, " Harvest record archived. Manage from Trash & Archive.")
        return _redirect_back_or_default(request, 'polls:harvests_list')

    return _redirect_back_or_default(request, 'polls:harvests_list')


@login_required(login_url=reverse_lazy('polls:login'))
def harvests_bulk_archive(request):
    """Bulk archive selected harvest records."""
    if request.method != 'POST':
        return redirect('polls:harvests_list')

    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:harvests_list')

    raw_ids = request.POST.getlist('selected_ids')
    try:
        ids = [int(value) for value in raw_ids if str(value).strip().isdigit()]
    except (ValueError, TypeError):
        messages.error(request, "Invalid selection.")
        return _redirect_back_or_default(request, 'polls:harvests_list')

    if not ids:
        messages.warning(request, "No harvest records selected.")
        return _redirect_back_or_default(request, 'polls:harvests_list')

    qs = HarvestRecord.objects.filter(pk__in=ids, is_active=True)
    if user_profile.role not in ['admin', 'technician']:
        qs = qs.filter(planting__field__owner=user_profile)

    count = qs.count()
    qs.delete()
    messages.success(request, f" {count} harvest record{'s' if count != 1 else ''} archived. Manage from Trash & Archive.")
    return _redirect_back_or_default(request, 'polls:harvests_list')


@login_required(login_url=reverse_lazy('polls:login'))
@admin_only
def harvest_hard_delete(request, pk: int):
    """Hard delete a harvest record (admin only)."""
    record = get_object_or_404(HarvestRecord, pk=pk)
    if request.method == 'POST':
        if hasattr(record, 'purge'):
            record.purge()
        else:
            record.delete()
        messages.success(request, "Harvest record permanently deleted.")
        return redirect('polls:harvests_list')
    return redirect('polls:harvests_list')


# ============================================================================
# ADMIN USER MANAGEMENT VIEWS
# ============================================================================
from .decorators import admin_only

@login_required(login_url=reverse_lazy('polls:login'))
@admin_only
def admin_users_list(request):
    """List all users - Admin only with search, filter, and sort (BEST PRACTICE)."""
    from django.contrib.auth.models import User
    from django.db.models import Count, Q, Case, When, IntegerField
    
    # Search and filter parameters
    search_query = request.GET.get('q', '')
    role_filter = request.GET.get('role', '')
    status_filter = request.GET.get('status', '')  # active, inactive, pending
    sort_by = request.GET.get('sort', '-date_joined')  # Default: newest first
    
    users = User.objects.select_related('profile')
    
    # Apply search
    if search_query:
        users = users.filter(
            Q(username__icontains=search_query) |
            Q(first_name__icontains=search_query) |
            Q(last_name__icontains=search_query) |
            Q(email__icontains=search_query)
        )
    
    # Apply role filter
    if role_filter:
        users = users.filter(profile__role=role_filter)
    
    # Apply status filter
    if status_filter == 'active':
        users = users.filter(is_active=True, profile__is_approved=True)
    elif status_filter == 'inactive':
        users = users.filter(is_active=False)
    elif status_filter == 'pending':
        users = users.filter(profile__is_approved=False)
    
    # Apply sorting (BEST PRACTICE: Multiple sort options)
    if sort_by == 'role' or sort_by == '-role':
        # Custom sort: admin → technician → farmer
        role_order = Case(
            When(profile__role='admin', then=1),
            When(profile__role='technician', then=2),
            When(profile__role='farmer', then=3),
            default=4,
            output_field=IntegerField()
        )
        if sort_by == 'role':
            users = users.annotate(role_order=role_order).order_by('role_order', 'username')
        else:  # -role (reverse)
            users = users.annotate(role_order=role_order).order_by('-role_order', 'username')
    elif sort_by == 'status' or sort_by == '-status':
        # Sort by status: active → pending → inactive
        status_order = Case(
            When(is_active=True, profile__is_approved=True, then=1),
            When(profile__is_approved=False, then=2),
            When(is_active=False, then=3),
            default=4,
            output_field=IntegerField()
        )
        if sort_by == 'status':
            users = users.annotate(status_order=status_order).order_by('status_order', 'username')
        else:
            users = users.annotate(status_order=status_order).order_by('-status_order', 'username')
    elif sort_by == 'name':
        users = users.order_by('first_name', 'last_name', 'username')
    elif sort_by == '-name':
        users = users.order_by('-first_name', '-last_name', '-username')
    elif sort_by == 'username':
        users = users.order_by('username')
    elif sort_by == '-username':
        users = users.order_by('-username')
    elif sort_by == 'date_joined':
        users = users.order_by('date_joined')  # Oldest first
    elif sort_by == '-date_joined':
        users = users.order_by('-date_joined')  # Newest first (default)
    elif sort_by == 'last_login':
        users = users.order_by('last_login')  # Oldest activity first
    elif sort_by == '-last_login':
        users = users.order_by('-last_login')  # Recent activity first
    else:
        users = users.order_by('-date_joined')  # Default fallback
    
    # Count users by role and status
    admin_count = User.objects.filter(profile__role='admin').count()
    technician_count = User.objects.filter(profile__role='technician').count()
    farmer_count = User.objects.filter(profile__role='farmer').count()
    pending_count = User.objects.filter(profile__is_approved=False).count()
    inactive_count = User.objects.filter(is_active=False).count()
    
    # Pagination
    allowed_page_sizes = [10, 20, 50, 100]
    try:
        page_size = int(request.GET.get('page_size', 20))
    except (TypeError, ValueError):
        page_size = 20
    if page_size not in allowed_page_sizes:
        page_size = 20

    paginator = Paginator(users, page_size)
    page = request.GET.get('page', 1)

    users_page = paginator.get_page(page)
    query_string = _build_query_string(request)

    context = {
        'users': users_page,
        'page_obj': users_page,
        'paginator': paginator,
        'is_paginated': users_page.has_other_pages(),
        'page_range': users_page.paginator.get_elided_page_range(users_page.number, on_each_side=1, on_ends=1),
        'total_users': User.objects.count(),
        'page_size': page_size,
        'allowed_page_sizes': allowed_page_sizes,
        'query_string': query_string,
        'admin_count': admin_count,
        'technician_count': technician_count,
        'farmer_count': farmer_count,
        'pending_count': pending_count,
        'inactive_count': inactive_count,
        'search_query': search_query,
        'role_filter': role_filter,
        'status_filter': status_filter,
        'sort_by': sort_by,  # Pass current sort to template
    }
    return render(request, 'admin/users_list.html', context)



@login_required(login_url=reverse_lazy('polls:login'))
@admin_only
def admin_user_create(request):
    """Create technician or admin user - Admin only."""
    from .forms import AdminUserCreationForm
    
    if request.method == 'POST':
        form = AdminUserCreationForm(request.POST)
        if form.is_valid():
            user = form.save()
            messages.success(request, f"User '{user.username}' created successfully with role: {user.profile.role}")
            return redirect('polls:admin_users_list')
    else:
        form = AdminUserCreationForm()
    
    context = {
        'form': form,
    }
    return render(request, 'admin/user_create.html', context)


@login_required(login_url=reverse_lazy('polls:login'))
@admin_only
def system_settings(request):
    """Web UI page para sa global system settings (Admin only).

    Tagalog:
    - Dito puwedeng itakda ng admin kung ilang araw pabalik ang pinapayagan
      na `planting_date` sa buong system.
    - Ginagamit ang `SiteSettingForm` para sa simple at safe na configuration.
    """
    setting = SiteSetting.objects.first()
    if not setting:
        # Gumawa ng default in-memory instance; mase-save lang kapag valid ang form.
        setting = SiteSetting()

    audits = []

    if request.method == "POST":
        # Capture the current values before binding form data, because ModelForm
        # may mutate the instance as it binds input values.
        prev_values = {
            "allowed_past_days_planting": setting.allowed_past_days_planting,
            "detection_confidence_threshold": setting.detection_confidence_threshold,
            "yield_cnn_enabled": setting.yield_cnn_enabled,
            "email_enabled": setting.email_enabled,
        }

        form = SiteSettingForm(request.POST, instance=setting)
        is_new = setting.pk is None

        if form.is_valid():
            setting = form.save()

            # Audit log (who/when/what changed).
            # Only record fields that actually changed to avoid confusing "30 → 30" entries.
            changes = {}
            for field, prev in prev_values.items():
                new = getattr(setting, field)
                if prev != new:
                    changes[field] = {"from": prev, "to": new}

            from .models import SiteSettingAudit

            audit_details = {
                "current": {
                    "allowed_past_days_planting": setting.allowed_past_days_planting,
                    "detection_confidence_threshold": setting.detection_confidence_threshold,
                    "yield_cnn_enabled": setting.yield_cnn_enabled,
                    "email_enabled": setting.email_enabled,
                },
                "changes": changes,
            }

            # If there were no actual changes, keep a trace so we still log the save action.
            if not changes:
                audit_details["note"] = "Saved without changes."

            SiteSettingAudit.objects.create(
                site_setting=setting,
                changed_by=request.user,
                details=audit_details,
            )

            messages.success(
                request,
                "System settings have been updated successfully.",
            )
            return redirect("polls:system_settings")
    else:
        form = SiteSettingForm(instance=setting)

    audits = list(setting.audits.filter(is_active=True).select_related("changed_by").all()[:10])

    current_allowed_days = services.get_allowed_past_days_for_planting()
    current_confidence_threshold = services.get_detection_confidence_threshold()
    current_yield_cnn_enabled = services.get_yield_cnn_enabled()
    current_email_enabled = services.get_email_enabled()
    email_configuration = services.get_email_configuration_status()

    recommended_defaults = getattr(settings, "SYSTEM_SETTING_DEFAULTS", {})

    context = {
        "form": form,
        "current_allowed_days": current_allowed_days,
        "current_confidence_threshold": current_confidence_threshold,
        "recommended_allowed_past_days": recommended_defaults.get("allowed_past_days_planting", 30),
        "recommended_confidence_threshold": recommended_defaults.get("detection_confidence_threshold", 75),
        "recommended_yield_cnn_enabled": recommended_defaults.get("yield_cnn_enabled", False),
        "recommended_email_enabled": recommended_defaults.get("email_enabled", False),
        "current_yield_cnn_enabled": current_yield_cnn_enabled,
        "current_email_enabled": current_email_enabled,
        "email_configuration": email_configuration,
        "audits": audits,
    }
    return render(request, "admin/system_settings.html", context)


@login_required(login_url=reverse_lazy('polls:login'))
@admin_only
def system_settings_audit_list(request):
    """List all SiteSetting audit entries (admin only)."""
    from django.core.paginator import Paginator

    audits_qs = SiteSettingAudit.objects.select_related("changed_by")

    # Search + filters
    search = request.GET.get("search", "").strip()
    user_id = request.GET.get("user")
    field = request.GET.get("field")
    date_from = request.GET.get("date_from")
    date_to = request.GET.get("date_to")

    if search:
        search_filter = (
            models.Q(changed_by__username__icontains=search)
            | models.Q(changed_by__first_name__icontains=search)
            | models.Q(changed_by__last_name__icontains=search)
            | models.Q(details__icontains=search)
        )
        try:
            search_filter |= models.Q(pk=int(search))
        except (TypeError, ValueError):
            pass
        audits_qs = audits_qs.filter(search_filter)

    if user_id:
        audits_qs = audits_qs.filter(changed_by__id=user_id)
    if field:
        audits_qs = audits_qs.filter(details__has_key=field)
    if date_from:
        try:
            from django.utils.dateparse import parse_date

            dt = parse_date(date_from)
            if dt:
                audits_qs = audits_qs.filter(changed_at__date__gte=dt)
        except Exception:
            pass
    if date_to:
        try:
            from django.utils.dateparse import parse_date

            dt = parse_date(date_to)
            if dt:
                audits_qs = audits_qs.filter(changed_at__date__lte=dt)
        except Exception:
            pass

    # Sorting
    sort = request.GET.get("sort", "newest")
    if sort == "oldest":
        audits_qs = audits_qs.order_by("changed_at")
    elif sort == "user":
        audits_qs = audits_qs.order_by("changed_by__username")
    elif sort == "-user":
        audits_qs = audits_qs.order_by("-changed_by__username")
    else:
        audits_qs = audits_qs.order_by("-changed_at")

    # Pagination
    try:
        page_size = int(request.GET.get("page_size", 25))
    except (TypeError, ValueError):
        page_size = 25

    page_size = max(1, min(page_size, 100))

    total_count = audits_qs.count()

    paginator = Paginator(audits_qs, page_size)
    page = request.GET.get("page", 1)
    audits = paginator.get_page(page)

    context = {
        "audits": audits,
        "total_count": total_count,
        "search_query": search,
        "sort": sort,
        "page_size": page_size,
        "filter_user": user_id or "",
        "filter_field": field or "",
        "filter_date_from": date_from or "",
        "filter_date_to": date_to or "",
        "filters_active": bool(search or user_id or field or date_from or date_to),
    }
    return render(request, "admin/system_settings_audit_list.html", context)


@login_required(login_url=reverse_lazy('polls:login'))
@admin_only
def system_settings_audit_revert(request, pk: int):
    """Revert SiteSetting values to the values stored in a specific audit entry."""
    audit = get_object_or_404(SiteSettingAudit, pk=pk)
    setting = audit.site_setting

    if request.method == "POST":
        details = audit.details or {}

        # `details` has evolved over time:
        # - Older entries may store {"field": value} or {"field": {"from":..., "to":...}}
        # - Newer entries store {"current": {...}, "changes": {...}}
        # Prefer the explicit `current` snapshot, then fall back to `changes`/values.
        if isinstance(details, dict) and isinstance(details.get("current"), dict):
            target_values = details["current"]
        elif isinstance(details, dict) and isinstance(details.get("changes"), dict):
            target_values = {f: diff.get("from") for f, diff in details["changes"].items() if isinstance(diff, dict)}
        elif isinstance(details, dict):
            target_values = details
        else:
            target_values = {}

        # Apply revert values and record what actually changed.
        changed = {}
        for field, new_value in target_values.items():
            if not hasattr(setting, field):
                continue

            old_value = getattr(setting, field)
            if old_value != new_value:
                setattr(setting, field, new_value)
                changed[field] = {"from": old_value, "to": new_value}

        if changed:
            setting.save()

            # Log the revert action
            SiteSettingAudit.objects.create(
                site_setting=setting,
                changed_by=request.user,
                details={
                    "reverted_from_audit": pk,
                    "changes": changed,
                },
            )

            messages.success(request, "System setting values have been reverted.")
        else:
            messages.info(request, "No revertable settings found in this audit entry.")

        return redirect("polls:system_settings_audit_list")

    # GET request: confirm
    return render(request, "admin/system_settings_audit_revert.html", {"audit": audit})


@login_required(login_url=reverse_lazy('polls:login'))
@admin_only
def system_settings_audit_bulk_archive(request):
    """Bulk-archive SiteSettingAudit entries via global Trash."""
    if request.method != 'POST':
        return redirect('polls:system_settings_audit_list')

    selected_ids = request.POST.getlist('selected_ids')
    if not selected_ids:
        messages.warning(request, "No audit entries were selected.")
        return redirect('polls:system_settings_audit_list')

    qs = SiteSettingAudit.objects.filter(pk__in=selected_ids, is_active=True)
    # Tagalog: Gamitin ang SoftDeleteQuerySet.delete() para consistent ang
    # behavior — nagse-set ng PAREHONG is_active=False AT deleted_at=now()
    # sa lahat ng selected records sa iisang query.
    # Ang SoftDeleteManager queryset ay may custom delete() method na
    # gumagamit ng .update(is_active=False, deleted_at=timezone.now()).
    updated = qs.delete()

    if updated:
        messages.success(request, f" {updated} audit entr{'y' if updated == 1 else 'ies'} archived. Manage from Trash & Archive.")
    else:
        messages.info(request, "No audit entries were archived.")

    return _redirect_back_or_default(request, 'polls:system_settings_audit_list')


@login_required(login_url=reverse_lazy('polls:login'))
@admin_only
def system_settings_audit_archive(request, pk: int):
    """Archive a SiteSettingAudit entry (soft-delete) via global Trash."""
    audit = get_object_or_404(SiteSettingAudit, pk=pk)

    if request.method == 'POST':
        # Tagalog: Gamitin ang SoftDeleteModel.delete() para consistent ang
        # behavior — nagse-set ng PAREHONG is_active=False AT deleted_at=now().
        audit.delete()
        messages.success(request, " Audit entry archived. Manage from Trash & Archive.")
        return _redirect_back_or_default(request, 'polls:system_settings_audit_list')

    return _redirect_back_or_default(request, 'polls:system_settings_audit_list')


# -----------------------------------------------------------------------------
# Knowledge Base (Pests/Diseases/Nutrient Deficiencies)
# -----------------------------------------------------------------------------


@login_required(login_url=reverse_lazy('polls:login'))
def knowledge_list(request):
    """Farmer-facing knowledge base listing (published entries only)."""
    search = request.GET.get('search', '').strip()
    category = request.GET.get('category', '')
    sort = request.GET.get('sort', 'name')

    # Allow user to control page size (bounded to prevent abuse)
    try:
        page_size = int(request.GET.get('page_size', 12))
    except (ValueError, TypeError):
        page_size = 12
    page_size = max(5, min(page_size, 100))

    qs = KnowledgeBaseEntry.objects.filter(is_active=True, is_published=True)

    if search:
        qs = qs.filter(
            models.Q(name__icontains=search)
            | models.Q(description__icontains=search)
            | models.Q(symptoms__icontains=search)
            | models.Q(causes__icontains=search)
        )

    if category in (
        'disease', 'pest', 'crop_nutrition',
        'irrigation', 'soil', 'post_harvest'
    ):
        qs = qs.filter(category=category)

    # Sorting
    if sort == 'updated_at':
        qs = qs.order_by('-updated_at')
    elif sort == 'name':
        qs = qs.order_by('name')
    elif sort == '-name':
        qs = qs.order_by('-name')
    else:
        qs = qs.order_by('name')

    total_count = qs.count()
    paginator = Paginator(qs, page_size)
    page = request.GET.get('page', 1)
    entries = paginator.get_page(page)
    query_string = _build_query_string(request)
    page_range = entries.paginator.get_elided_page_range(entries.number, on_each_side=1, on_ends=1)

    is_admin_or_technician = False
    if hasattr(request.user, 'profile'):
        is_admin_or_technician = request.user.profile.role in ('admin', 'technician')

    context = {
        'entries': entries,
        'page_obj': entries,
        'is_paginated': entries.has_other_pages(),
        'page_range': page_range,
        'query_string': query_string,
        'search_query': search,
        'category_filter': category,
        'sort': sort,
        'page_size': page_size,
        'total_count': total_count,
        'is_admin_or_technician': is_admin_or_technician,
    }
    return render(request, 'knowledge/knowledge_list.html', context)


@login_required(login_url=reverse_lazy('polls:login'))
def knowledge_detail(request, pk: int):
    """Knowledge entry detail. Farmers only see published entries."""
    entry = get_object_or_404(KnowledgeBaseEntry, pk=pk, is_active=True)

    if not entry.is_published:
        # Only admin/tech can see unpublished entries
        if not request.user.is_authenticated or not hasattr(request.user, 'profile'):
            return redirect('polls:dashboard')
        if request.user.profile.role not in ('admin', 'technician'):
            return redirect('polls:dashboard')

    # Track view counts for knowledge trend analytics
    try:
        from django.db.models import F
        entry.view_count = F('view_count') + 1
        entry.save(update_fields=['view_count'])
        entry.refresh_from_db(fields=['view_count'])
    except Exception:
        pass

    return render(request, 'knowledge/knowledge_detail.html', {'entry': entry})


KNOWLEDGE_COLUMN_LABELS = {
    'id': 'ID',
    'created': 'Created',
    'updated': 'Last Updated',
    'name': 'Name',
    'category': 'Category',
    'description': 'Description',
    'symptoms': 'Symptoms',
    'causes': 'Causes',
    'prevention': 'Prevention',
}

KNOWLEDGE_EXPORT_COLS = [
    'id',
    'created',
    'updated',
    'name',
    'category',
    'description',
    'symptoms',
    'causes',
    'prevention',
]


def _knowledge_export_cols_for(request):
    cols = list(KNOWLEDGE_EXPORT_COLS)
    return cols


def _knowledge_export_row(entry):
    return {
        'id': entry.pk,
        'created': timezone.localtime(entry.created_at).strftime('%b %d, %Y %I:%M %p') if entry.created_at else '',
        'updated': timezone.localtime(entry.updated_at).strftime('%b %d, %Y %I:%M %p') if entry.updated_at else '',
        'name': entry.name or '',
        'category': entry.get_category_display() if entry.category else '',
        'description': entry.description or '',
        'symptoms': entry.symptoms or '',
        'causes': entry.causes or '',
        'prevention': entry.prevention or '',
    }


@login_required(login_url=reverse_lazy('polls:login'))
def knowledge_export_pdf(request, pk: int):
    """Export a knowledge entry as a professional PDF report."""
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')

    entry = get_object_or_404(KnowledgeBaseEntry, pk=pk, is_active=True)

    if not entry.is_published and (not hasattr(request.user, 'profile') or request.user.profile.role not in ('admin', 'technician')):
        return redirect('polls:dashboard')

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, rightMargin=1.5*cm, leftMargin=1.5*cm, topMargin=1.5*cm, bottomMargin=1.5*cm)
    styles = getSampleStyleSheet()
    elems = []

    section_style = ParagraphStyle(
        'knowledgeSection',
        parent=styles['Heading3'],
        fontName='Helvetica-Bold',
        fontSize=11,
        leading=14,
        spaceBefore=0,
        spaceAfter=6,
        textColor=colors.HexColor('#1e40af'),
    )
    body_style = ParagraphStyle(
        'knowledgeBody',
        parent=styles['BodyText'],
        fontSize=10,
        leading=14,
        spaceBefore=0,
        spaceAfter=0,
    )

    elems.append(Paragraph('<b>AgriScan+ Knowledge Entry Report</b>', styles['Title']))
    cover_line = (
        f'Generated: {timezone.now().strftime("%B %d, %Y %I:%M %p")} &nbsp;|&nbsp; '
        f'By: {request.user.get_full_name() or request.user.username} &nbsp;|&nbsp; '
        f'Entry: {entry.pk} - {entry.name} &nbsp;|&nbsp; '
        f'Category: {entry.get_category_display()}'
    )
    elems.append(Paragraph(cover_line, styles['Normal']))
    elems.append(Spacer(1, 0.3*inch))

    # Include the image if available
    if getattr(entry, 'image', None):
        try:
            img_path = entry.image.path
            reader = ImageReader(img_path)
            iw, ih = reader.getSize()
            max_width = doc.width
            max_height = doc.height / 3
            scale = min(1, max_width / iw, max_height / ih)
            elems.append(Image(img_path, width=iw * scale, height=ih * scale))
            elems.append(Spacer(1, 12))
        except Exception:
            pass

    def add_section(title, text):
        elems.append(Paragraph(f'<b>{title}</b>', section_style))
        elems.append(Paragraph(text.replace('\n', '<br/>'), body_style))
        elems.append(Spacer(1, 10))

    add_section('Overview', entry.description or 'No description available.')
    add_section('Symptoms', entry.symptoms or 'No symptoms provided.')
    add_section('Causes', entry.causes or 'No causes documented.')
    add_section('Prevention & Guidance', entry.prevention or 'No prevention guidance specified.')

    doc.build(elems)
    buffer.seek(0)

    date_tag = f'{timezone.now().strftime("%Y%m%d_%H%M%S")}'
    fname = f'knowledge_entry_{entry.pk}_{date_tag}.pdf'
    response = HttpResponse(buffer, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{fname}"'
    return response


@login_required(login_url=reverse_lazy('polls:login'))
def knowledge_export_csv(request, pk: int):
    """Export a knowledge entry as a clean CSV."""
    user_profile = getattr(request.user, 'profile', None)
    if not user_profile:
        messages.error(request, "Profile not found.")
        return redirect('polls:dashboard')

    entry = get_object_or_404(KnowledgeBaseEntry, pk=pk, is_active=True)

    if not entry.is_published and (not hasattr(request.user, 'profile') or request.user.profile.role not in ('admin', 'technician')):
        return redirect('polls:dashboard')

    ALL_COLS = _knowledge_export_cols_for(request)

    response = HttpResponse(content_type='text/csv; charset=utf-8-sig')
    date_tag = timezone.now().strftime('%Y%m%d_%H%M%S')
    response['Content-Disposition'] = f'attachment; filename="knowledge_entry_{entry.pk}_{date_tag}.csv"'

    writer = csv.writer(response)
    writer.writerow(['AgriScan+ Knowledge Entry'])
    writer.writerow(['Generated',   timezone.now().strftime('%Y-%m-%d %I:%M %p')])
    writer.writerow(['Exported By', request.user.get_full_name() or request.user.username])
    writer.writerow(['Entry',       f'#{entry.pk} - {entry.name}'])
    writer.writerow([])
    COL_LABELS = KNOWLEDGE_COLUMN_LABELS
    writer.writerow([COL_LABELS[c] for c in ALL_COLS])

    row_map = _knowledge_export_row(entry)
    writer.writerow([row_map[c] for c in ALL_COLS])

    return response


@login_required(login_url=reverse_lazy('polls:login'))
@technician_or_admin
def knowledge_admin_list(request):
    """Admin/technician list view for managing knowledge base."""
    search = request.GET.get('search', '').strip()
    category = request.GET.get('category', '')
    status = request.GET.get('status', '')

    qs = KnowledgeBaseEntry.objects.filter(is_active=True)

    if search:
        qs = qs.filter(
            models.Q(name__icontains=search)
            | models.Q(description__icontains=search)
            | models.Q(symptoms__icontains=search)
            | models.Q(causes__icontains=search)
        )

    if category in (
        'disease', 'pest', 'crop_nutrition',
        'irrigation', 'soil', 'post_harvest'
    ):
        qs = qs.filter(category=category)

    if status == 'published':
        qs = qs.filter(is_published=True)
    elif status == 'draft':
        qs = qs.filter(is_published=False)

    total_count = qs.count()

    allowed_page_sizes = [10, 20, 50, 100]
    try:
        page_size = int(request.GET.get('page_size', 20))
    except (ValueError, TypeError):
        page_size = 20
    if page_size not in allowed_page_sizes:
        page_size = 20

    paginator = Paginator(qs.order_by('-updated_at'), page_size)
    page = request.GET.get('page', 1)
    entries = paginator.get_page(page)

    query_string = _build_query_string(request)
    page_range = entries.paginator.get_elided_page_range(entries.number, on_each_side=1, on_ends=1)

    context = {
        'entries': entries,
        'page_obj': entries,
        'is_paginated': entries.has_other_pages(),
        'page_range': page_range,
        'query_string': query_string,
        'total_count': total_count,
        'search_query': search,
        'category_filter': category,
        'status_filter': status,
        'page_size': page_size,
        'allowed_page_sizes': allowed_page_sizes,
    }
    return render(request, 'knowledge/knowledge_admin_list.html', context)


@login_required(login_url=reverse_lazy('polls:login'))
@technician_or_admin
def knowledge_create(request):
    """Create a new knowledge base entry."""
    form = KnowledgeEntryForm(request.POST or None, request.FILES or None)
    if request.method == 'POST' and form.is_valid():
        entry = form.save(commit=False)
        entry.created_by = request.user
        entry.save()
        messages.success(request, 'Knowledge entry created successfully.')
        return redirect('polls:knowledge_admin_list')

    return render(request, 'knowledge/knowledge_form.html', {'form': form, 'is_edit': False})


@login_required(login_url=reverse_lazy('polls:login'))
@technician_or_admin
def knowledge_edit(request, pk: int):
    """Edit an existing knowledge base entry."""
    entry = get_object_or_404(KnowledgeBaseEntry, pk=pk)
    form = KnowledgeEntryForm(request.POST or None, request.FILES or None, instance=entry)
    if request.method == 'POST' and form.is_valid():
        entry = form.save(commit=False)
        entry.save()
        messages.success(request, 'Knowledge entry saved successfully.')
        return redirect('polls:knowledge_admin_list')

    return render(request, 'knowledge/knowledge_form.html', {'form': form, 'entry': entry, 'is_edit': True})


@login_required(login_url=reverse_lazy('polls:login'))
@technician_or_admin
def knowledge_archive(request, pk: int):
    """Archive (soft-delete) a knowledge base entry via global Trash & Archive."""
    entry = get_object_or_404(KnowledgeBaseEntry, pk=pk, is_active=True)
    if request.method == 'POST':
        entry.is_published = False
        entry.save(update_fields=['is_published'])
        entry.delete()
        messages.success(request, ' Knowledge entry archived. Manage from Trash & Archive.')
    return _redirect_back_or_default(request, 'polls:knowledge_admin_list')

@login_required(login_url=reverse_lazy('polls:login'))
@technician_or_admin
def knowledge_bulk_archive(request):
    """Bulk-archive selected knowledge entries."""
    if request.method != 'POST':
        return redirect('polls:knowledge_admin_list')

    selected_ids = request.POST.getlist('selected_ids')
    if not selected_ids:
        messages.warning(request, 'No knowledge entries were selected.')
        return _redirect_back_or_default(request, 'polls:knowledge_admin_list')

    qs = KnowledgeBaseEntry.objects.filter(pk__in=selected_ids, is_active=True)
    updated = qs.delete()

    if updated:
        messages.success(request, f" {updated} knowledge entr{'y' if updated == 1 else 'ies'} archived. Manage from Trash & Archive.")
    else:
        messages.info(request, 'No knowledge entries were archived.')

    return _redirect_back_or_default(request, 'polls:knowledge_admin_list')


@login_required(login_url=reverse_lazy('polls:login'))
@admin_only
def admin_user_edit(request, pk: int):
    """Edit user account - Admin only."""
    from django.contrib.auth.models import User
    from .forms import AdminUserEditForm

    user = get_object_or_404(User, pk=pk)
    admin_count = User.objects.filter(profile__role='admin').count()
    is_last_admin = (hasattr(user, 'profile') and user.profile.role == 'admin' and admin_count <= 1)

    if request.method == 'POST':
        form = AdminUserEditForm(request.POST, user=user)
        if form.is_valid():
            # Guard: prevent demoting the last admin
            new_role = form.cleaned_data.get('role')
            if is_last_admin and new_role != 'admin':
                messages.error(request, "Cannot change role — this is the only admin account. Promote another user to admin first.")
                context = {
                    'form': form,
                    'edit_user': user,
                    'admin_count': admin_count,
                    'is_last_admin': is_last_admin,
                }
                return render(request, 'admin/user_edit.html', context)

            form.save()

            if form.cleaned_data.get('reset_password'):
                messages.success(request, f"User '{user.username}' updated and password reset successfully!")
            else:
                messages.success(request, f"User '{user.username}' updated successfully!")

            return redirect('polls:admin_users_list')
    else:
        form = AdminUserEditForm(user=user)

    context = {
        'form': form,
        'edit_user': user,
        'admin_count': admin_count,
        'is_last_admin': is_last_admin,
    }
    return render(request, 'admin/user_edit.html', context)


@login_required(login_url=reverse_lazy('polls:login'))
@admin_only
def admin_user_toggle_active(request, pk: int):
    """Toggle user active status (activate/deactivate) - Admin only."""
    from django.contrib.auth.models import User
    
    user = get_object_or_404(User, pk=pk)
    
    # Prevent self-deactivation
    if user == request.user:
        messages.error(request, "You cannot deactivate your own account.")
        return redirect('polls:admin_users_list')
    
    if request.method == 'POST':
        user.is_active = not user.is_active
        user.save()
        
        status = "activated" if user.is_active else "deactivated"
        messages.success(request, f"User '{user.username}' has been {status}.")
        return redirect('polls:admin_users_list')
    
    context = {
        'user_to_toggle': user,
        'action': 'deactivate' if user.is_active else 'activate',
        'cancel_url': reverse('polls:admin_users_list'),
    }
    return render(request, 'admin/user_toggle_confirm.html', context)


@login_required(login_url=reverse_lazy('polls:login'))
@admin_only
def admin_user_approve(request, pk: int):
    """Approve pending farmer registration - Admin only."""
    from django.contrib.auth.models import User
    
    user = get_object_or_404(User, pk=pk)
    
    if not hasattr(user, 'profile'):
        messages.error(request, "User has no profile.")
        return redirect('polls:admin_users_list')
    
    # Approve user
    user.profile.is_approved = True
    user.profile.save()

    # Email the farmer: "Your account has been approved"
    try:
        from . import services as _svc
        # Tagalog: dynamic login URL para tugma sa dev/prod domain.
        login_url = _svc._app_url('/login/')
        _svc.send_plain_email(
            recipient_email=user.email,
            subject='[AgriScan+] Your Account Has Been Approved',
            body=(
                f"Hello {user.get_full_name() or user.username},\n\n"
                f"Great news! Your AgriScan+ farmer account has been approved by an administrator.\n"
                f"You can now log in and start using the system.\n\n"
                f"Log in here: {login_url}\n\n"
                f"---\nAgriScan+ System"
            ),
        )
    except Exception:
        pass  # Never block approval on email failure

    messages.success(request, f"User '{user.username}' has been approved and can now login.")
    return redirect('polls:admin_users_list')


@login_required(login_url=reverse_lazy('polls:login'))
@admin_only
def admin_user_delete(request, pk: int):
    """Delete a user - Admin only."""
    from django.contrib.auth.models import User
    
    user = get_object_or_404(User, pk=pk)
    
    # Prevent self-deletion
    if user == request.user:
        messages.error(request, "You cannot delete your own account.")
        return redirect('polls:admin_users_list')
    
    if request.method == 'POST':
        username = user.username
        user.delete()
        messages.success(request, f"User '{username}' deleted successfully.")
        return redirect('polls:admin_users_list')
    return redirect('polls:admin_users_list')

from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth import get_user_model
from .forms import AdminDeleteUserForm

User = get_user_model()

def is_admin(user):
    return user.is_authenticated and hasattr(user, 'profile') and user.profile.role == 'admin'

@login_required
@user_passes_test(is_admin)
def user_delete_perm(request, user_id):
    """
    Permanently deletes a user after verifying the current admin's password.
    """
    target_user = get_object_or_404(User, pk=user_id)

    # Iniiwasan ang accidental self-deletion ng Admin
    if target_user.pk == request.user.pk:
        messages.error(request, "You cannot permanently delete your own administrator account.")
        return redirect('polls:admin_users_list')

    if request.method == 'POST':
        form = AdminDeleteUserForm(request.POST, admin_user=request.user)
        if form.is_valid():
            username = target_user.username
            target_user.delete()  # Permanent Hard Delete
            messages.success(request, f"The user account '{username}' has been permanently deleted from the system.")
            return redirect('polls:admin_users_list')
        else:
            for error in form.non_field_errors():
                messages.error(request, error)
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f"{error}")

    return redirect('polls:admin_users_list')
    


# API Endpoints

@login_required(login_url=reverse_lazy('polls:login'))
def api_planting_data(request, pk):
    """
    API endpoint to get planting record data for auto-filling yield prediction form.
    Returns JSON with variety, area, planting_date, growth_duration_days.
    """
    from django.http import JsonResponse
    from .models import PlantingRecord
    
    try:
        planting = PlantingRecord.objects.select_related(
            'field', 'variety', 'field__owner'
        ).get(pk=pk)
        
        # Check access: farmers can only see their own plantings
        if hasattr(request.user, 'profile'):
            profile = request.user.profile
            if profile.role == 'farmer' and planting.field.owner != profile:
                return JsonResponse({'error': 'Permission denied'}, status=403)
        
        # Calculate growth duration
        if planting.expected_harvest_date:
            growth_days = (planting.expected_harvest_date - planting.planting_date).days
        elif planting.variety:
            growth_days = planting.variety.average_growth_days
        else:
            growth_days = 120
        
        hist = services.get_historical_yield_data(planting)
        record_count = int(hist.get('record_count', 0) or 0)
        area_value = planting.area_planted_ha if planting.area_planted_ha is not None else planting.field.area_hectares
        data = {
            'variety': planting.variety.code if planting.variety else '',
            'area': float(area_value) if area_value is not None else 0.0,
            'planting_date': planting.planting_date.strftime('%Y-%m-%d'),
            'growth_duration_days': growth_days,
            'field_name': planting.field.name,
            'expected_harvest': planting.expected_harvest_date.strftime('%Y-%m-%d') if planting.expected_harvest_date else None,
            # Historical data from HarvestRecord history (2-year average)
            'historical_production_tons': f"{float(hist.get('historical_production') or 0.0):.2f}",
            'historical_yield_tons_per_ha': f"{float(hist.get('historical_yield') or 0.0):.2f}",
            'historical_source': hist.get('source') or 'variety_default',
            'historical_record_count': record_count,
            # Include season/ecosystem for display in the front-end (read-only)
            'season': planting.season if planting and planting.season else None,
            'season_display': (planting.get_season_display() if planting and planting.season else planting.season) if planting else None,
            'ecosystem_type': planting.field.ecosystem_type if planting and planting.field else None,
            'ecosystem_type_display': (planting.field.get_ecosystem_type_display() if planting and planting.field and planting.field.ecosystem_type else planting.field.ecosystem_type) if planting and planting.field else None,
        }
        
        return JsonResponse(data)
        
    except PlantingRecord.DoesNotExist:
        return JsonResponse({'error': 'Planting record not found'}, status=404)


# ============================================================================
# TREATMENT MANAGEMENT VIEWS (Admin & Technician Only)
# ============================================================================

@login_required
@technician_or_admin
def treatments_list(request):
    """List all treatment recommendations with filtering, search, and sort."""
    from .models import TreatmentRecommendation
    
    # Get query parameters
    disease_filter = request.GET.get('disease', '')
    search_query = request.GET.get('q', '')
    status_filter = request.GET.get('status', 'all')
    sort_by = request.GET.get('sort', '-priority')
    
    # Base queryset: include inactive, exclude archived (deleted_at set).
    treatments = TreatmentRecommendation.all_objects.select_related('disease').filter(deleted_at__isnull=True)
    
    # Apply filters
    if disease_filter:
        treatments = treatments.filter(disease_id=disease_filter)
    
    if search_query:
        from django.db.models import Q
        pk_q = Q()
        try:
            pk_q = Q(pk=int(search_query))
        except (ValueError, TypeError):
            pass
        treatments = treatments.filter(
            pk_q |
            Q(disease__name__icontains=search_query) |
            Q(short_text__icontains=search_query) |
            Q(detailed_text__icontains=search_query) |
            Q(symptoms__icontains=search_query)
        )
    
    if status_filter == 'active':
        treatments = treatments.filter(is_active=True)
    elif status_filter == 'inactive':
        treatments = treatments.filter(is_active=False)

    # Sort functionality
    allowed_sorts = {
        'disease__name', '-disease__name',
        'priority', '-priority',
        'severity_min', '-severity_min',
        'pk', '-pk',
    }
    if sort_by not in allowed_sorts:
        sort_by = '-priority'
    treatments = treatments.order_by(sort_by)
    
    # Pagination
    allowed_page_sizes = [10, 20, 50, 100]
    try:
        page_size = int(request.GET.get('page_size', 20))
    except (TypeError, ValueError):
        page_size = 20
    if page_size not in allowed_page_sizes:
        page_size = 20

    paginator = Paginator(treatments, page_size)
    page = request.GET.get('page', 1)
    treatments_page = paginator.get_page(page)
    query_string = _build_query_string(request)

    # Use canonical class_names.json labels for the disease dropdown so
    # legacy/test disease names (e.g. Diseased, Test Leaf Blast, Tungros) do
    # not appear as treatment targets.
    from .models import DiseaseType
    allowed_label_lc = services.classification_disease_labels()
    if allowed_label_lc:
        diseases = (
            DiseaseType.objects
            .annotate(name_lc=Lower('name'))
            .filter(name_lc__in=allowed_label_lc)
            .order_by('name')
        )
    else:
        diseases = DiseaseType.objects.all().order_by('name')
    
    context = {
        'treatments': treatments_page,
        'page_obj': treatments_page,
        'paginator': paginator,
        'is_paginated': treatments_page.has_other_pages(),
        'page_range': treatments_page.paginator.get_elided_page_range(treatments_page.number, on_each_side=1, on_ends=1),
        'query_string': query_string,
        'diseases': diseases,
        'disease_filter': disease_filter,
        'search_query': search_query,
        'status_filter': status_filter,
        'sort_by': sort_by,
        'total_count': treatments.count(),
        'page_size': page_size,
        'allowed_page_sizes': allowed_page_sizes,
    }
    
    return render(request, 'treatments/list.html', context)


@login_required
@technician_or_admin
def treatments_create(request):
    """Create a new treatment recommendation."""
    from .forms import TreatmentRecommendationForm
    
    if request.method == 'POST':
        form = TreatmentRecommendationForm(request.POST)
        if form.is_valid():
            treatment = form.save()
            messages.success(request, f'Treatment for "{treatment.disease.name}" created successfully!')
            return redirect('polls:treatments_list')
    else:
        form = TreatmentRecommendationForm()
    
    context = {
        'form': form,
        'title': 'Create Treatment Recommendation',
        'action': 'Create',
    }
    
    return render(request, 'treatments/form.html', context)


@login_required
@technician_or_admin
def treatments_edit(request, pk):
    """Edit an existing treatment recommendation."""
    from .models import TreatmentRecommendation
    from .forms import TreatmentRecommendationForm
    
    treatment = get_object_or_404(TreatmentRecommendation.all_objects, pk=pk)
    
    if request.method == 'POST':
        form = TreatmentRecommendationForm(request.POST, instance=treatment)
        if form.is_valid():
            treatment = form.save()
            messages.success(request, f'Treatment for "{treatment.disease.name}" updated successfully!')
            return redirect('polls:treatments_list')
    else:
        form = TreatmentRecommendationForm(instance=treatment)
    
    context = {
        'form': form,
        'treatment': treatment,
        'title': f'Edit Treatment: {treatment.disease.name}',
        'action': 'Update',
    }
    
    return render(request, 'treatments/form.html', context)


@login_required
@admin_only
def treatments_delete(request, pk):
    """Archive a treatment recommendation (Admin only)."""
    from .models import TreatmentRecommendation
    
    treatment = get_object_or_404(TreatmentRecommendation.all_objects, pk=pk)
    
    if request.method == 'POST':
        disease_name = treatment.disease.name
        treatment.delete()
        messages.success(request, f' Treatment for "{disease_name}" archived. Manage from Trash & Archive.')
        return _redirect_back_or_default(request, 'polls:treatments_list')
    return _redirect_back_or_default(request, 'polls:treatments_list')


# ============================================================================
# ANNOUNCEMENT SYSTEM VIEWS
# ============================================================================

@login_required
def announcements_list(request):
    """
    Display announcements for the current user.

    Default display order:
        1. Unread
        2. Urgent
        3. Warning
        4. Advisory / Announcement
        5. Information

    Within the same unread/read + priority group:
        Newest published announcement first.

    Filters:
        - role and targeting
        - read status
        - category
        - active/draft status for staff
        - search
        - pagination

    Handles:
        - mark_all_read POST action
    """
    from django.http import JsonResponse
    from django.db.models import (
        Case,
        When,
        Value,
        IntegerField,
        Exists,
        OuterRef,
        F,
    )

    from .models import Announcement, UserNotification

    profile = request.user.profile

    # ------------------------------------------------------------------
    # Handle mark_all_read POST action
    # ------------------------------------------------------------------
    if (
        request.method == 'POST'
        and request.POST.get('action') == 'mark_all_read'
    ):
        all_unread = services.get_user_announcements(
            profile,
            unread_only=True
        )

        for ann in all_unread:
            services.mark_announcement_as_read(
                ann,
                profile
            )

        messages.success(
            request,
            "All announcements marked as read."
        )

        return redirect('polls:announcements_list')

    # ------------------------------------------------------------------
    # Read current filters
    # ------------------------------------------------------------------
    status_filter = request.GET.get('status')

    category = request.GET.get('category')

    search = request.GET.get(
        'search',
        ''
    ).strip()

    sort = request.GET.get(
        'sort',
        ''
    ).strip()

    # ------------------------------------------------------------------
    # Role
    # ------------------------------------------------------------------
    is_staff = profile.role in (
        'admin',
        'technician',
    )

    # ------------------------------------------------------------------
    # Get announcements
    # ------------------------------------------------------------------
    if status_filter == 'unread':

        announcements = services.get_user_announcements(
            profile,
            unread_only=True
        )

    elif status_filter in ('active', 'draft') and is_staff:

        # Staff can inspect active/draft announcements.
        # Deleted announcements remain excluded.
        all_ann = Announcement.objects.filter(
            is_deleted=False
        )

        announcements = all_ann.filter(
            is_active=(status_filter == 'active')
        )

    else:

        announcements = services.get_user_announcements(
            profile
        )

    # ------------------------------------------------------------------
    # IMPORTANT:
    # is_read belongs to UserNotification, not Announcement.
    #
    # Annotate every announcement with the current user's read state.
    #
    # False = unread
    # True  = read
    #
    # Exists() is efficient because the database only needs to determine
    # whether a matching read notification exists for this user.
    # ------------------------------------------------------------------
    user_read_notification = UserNotification.objects.filter(
        user=profile,
        announcement=OuterRef('pk'),
        is_read=True,
    )

    announcements = announcements.annotate(
        is_read=Exists(user_read_notification)
    )

    # ------------------------------------------------------------------
    # Filter by category
    # ------------------------------------------------------------------
    if category:
        announcements = announcements.filter(
            category=category
        )

    # ------------------------------------------------------------------
    # Filter by read status
    # ------------------------------------------------------------------
    if status_filter == 'read':
        announcements = announcements.filter(
            is_read=True
        )

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------
    if search:
        from django.db.models import Q

        announcements = announcements.filter(
            Q(title__icontains=search)
            | Q(content__icontains=search)
            | Q(
                created_by__user__username__icontains=search
            )
            | Q(
                created_by__user__first_name__icontains=search
            )
            | Q(
                created_by__user__last_name__icontains=search
            )
        )

    # ------------------------------------------------------------------
    # Default ordering
    #
    # Only apply this when no explicit sort parameter is supplied.
    #
    # Group 1:
    #   Unread
    #
    # Group 2:
    #   Read
    #
    # Inside each group:
    #   Urgent
    #   Warning
    #   Advisory / Announcement
    #   Information
    #
    # Then:
    #   Newest published announcement first.
    #
    # created_at and pk are deterministic tie-breakers.
    # ------------------------------------------------------------------
    if not sort:

        unread_order = Case(
            When(
                is_read=False,
                then=Value(0)
            ),
            default=Value(1),
            output_field=IntegerField(),
        )

        priority_order = Case(
            When(
                priority='urgent',
                then=Value(0)
            ),
            When(
                priority='warning',
                then=Value(1)
            ),
            When(
                priority='advisory',
                then=Value(2)
            ),
            When(
                priority='info',
                then=Value(3)
            ),
            default=Value(4),
            output_field=IntegerField(),
        )

        announcements = announcements.order_by(
            unread_order,
            priority_order,
            F('published_at').desc(nulls_last=True),
            F('created_at').desc(),
            F('pk').desc(),
        )

    # ------------------------------------------------------------------
    # Pagination
    # ------------------------------------------------------------------
    allowed_page_sizes = [
        10,
        20,
        50,
        100,
    ]

    try:
        page_size = int(
            request.GET.get(
                'page_size',
                20
            )
        )

    except (TypeError, ValueError):
        page_size = 20

    if page_size not in allowed_page_sizes:
        page_size = 20

    paginator = Paginator(
        announcements,
        page_size
    )

    page = request.GET.get(
        'page',
        1
    )

    announcements_page = paginator.get_page(
        page
    )

    query_string = _build_query_string(
        request
    )

    # ------------------------------------------------------------------
    # Unread count
    # ------------------------------------------------------------------
    unread_count = services.get_unread_announcements_count(
        profile
    )

    # ------------------------------------------------------------------
    # Staff active/draft counts
    # ------------------------------------------------------------------
    if is_staff:

        draft_count = Announcement.objects.filter(
            is_active=False,
            is_deleted=False
        ).count()

        active_count = Announcement.objects.filter(
            is_active=True,
            is_deleted=False
        ).count()

    else:

        draft_count = 0
        active_count = 0

    # ------------------------------------------------------------------
    # Categories
    # ------------------------------------------------------------------
    categories = Announcement.CATEGORY_CHOICES

    # ------------------------------------------------------------------
    # Context
    # ------------------------------------------------------------------
    context = {
        'announcements': announcements_page,
        'page_obj': announcements_page,
        'paginator': paginator,
        'is_paginated': announcements_page.has_other_pages(),

        'page_range': (
            announcements_page.paginator
            .get_elided_page_range(
                announcements_page.number,
                on_each_side=1,
                on_ends=1
            )
        ),

        'query_string': query_string,

        'unread_count': unread_count,

        'categories': categories,
        'current_category': category,
        'current_status': status_filter,
        'current_search': search,

        'draft_count': draft_count,
        'active_count': active_count,

        'is_staff': is_staff,

        'page_size': page_size,
        'allowed_page_sizes': allowed_page_sizes,
    }

    return render(
        request,
        'announcements/list.html',
        context
    )


@login_required
def announcement_detail(request, pk):
    """
    Display an announcement and mark it as read.

    Access rules:
    - Admin/Technician: Can view active announcements and drafts.
    - Farmer/Regular user: Can view active announcements only if targeted.
    - Deleted announcements are never accessible.
    """

    from .models import Announcement, UserNotification

    profile = request.user.profile

    is_staff_user = profile.role in {
        'admin',
        'technician',
    }

    # ------------------------------------------------------------------
    # Base query
    # ------------------------------------------------------------------
    announcement_qs = Announcement.objects.filter(
        pk=pk,
        is_deleted=False,
    )

    # ------------------------------------------------------------------
    # Regular users can only access active announcements.
    # Staff can inspect drafts.
    # ------------------------------------------------------------------
    if not is_staff_user:
        announcement_qs = announcement_qs.filter(
            is_active=True
        )

    announcement = get_object_or_404(
        announcement_qs
    )

    # ------------------------------------------------------------------
    # Regular users must be included in the announcement's target users.
    # ------------------------------------------------------------------
    if not is_staff_user:

        user_announcements = services.get_user_announcements(
            profile
        )

        if not user_announcements.filter(
            pk=announcement.pk
        ).exists():

            messages.error(
                request,
                "You don't have permission to view this announcement."
            )

            return redirect(
                'polls:announcements_list'
            )

    # ------------------------------------------------------------------
    # Read state
    # ------------------------------------------------------------------
    is_read = False
    read_at = None

    # Drafts are visible to staff but should not create read records.
    if announcement.is_active:

        services.mark_announcement_as_read(
            announcement,
            profile
        )

        try:

            user_notif = UserNotification.objects.get(
                user=profile,
                announcement=announcement,
            )

            is_read = user_notif.is_read
            read_at = user_notif.read_at

        except UserNotification.DoesNotExist:

            is_read = False
            read_at = None

    # ------------------------------------------------------------------
    # Context
    # ------------------------------------------------------------------
    context = {
        'announcement': announcement,
        'is_read': is_read,
        'read_at': read_at,
        'is_staff_user': is_staff_user,
    }

    return render(
        request,
        'announcements/detail.html',
        context
    )


@login_required
def announcement_mark_read(request, pk):
    """
    AJAX endpoint to mark an announcement as read.

    Only POST requests are accepted.

    Deleted announcements cannot be accessed.

    Inactive announcements are ignored safely because
    drafts should not be marked as read.
    """
    from django.http import JsonResponse
    from .models import Announcement

    # ------------------------------------------------------------------
    # Only POST is allowed.
    # ------------------------------------------------------------------
    if request.method != 'POST':

        return JsonResponse(
            {
                'success': False,
                'error': 'POST required',
            },
            status=405
        )

    profile = request.user.profile

    # ------------------------------------------------------------------
    # Retrieve announcement.
    #
    # Do not require is_active=True here.
    # This allows the endpoint to safely handle an inactive announcement
    # without returning an unnecessary 404.
    # ------------------------------------------------------------------
    announcement = get_object_or_404(
        Announcement,
        pk=pk,
        is_deleted=False
    )

    # ------------------------------------------------------------------
    # Draft/inactive announcements do not need read tracking.
    # ------------------------------------------------------------------
    if not announcement.is_active:

        unread_count = (
            services.get_unread_announcements_count(
                profile
            )
        )

        return JsonResponse(
            {
                'success': True,
                'unread_count': unread_count,
                'skipped': True,
            }
        )

    # ------------------------------------------------------------------
    # Mark active announcement as read.
    # ------------------------------------------------------------------
    services.mark_announcement_as_read(
        announcement,
        profile
    )

    unread_count = (
        services.get_unread_announcements_count(
            profile
        )
    )

    return JsonResponse(
        {
            'success': True,
            'unread_count': unread_count,
        }
    )


@login_required
@role_required(['admin', 'technician'])
def announcement_create(request):
    """
    Create a new announcement.

    Publishing behavior:
    - Immediate + Active:
        Publish immediately using timezone.now().
    - Immediate + Draft:
        Keep unpublished with published_at=None.
    - Scheduled + Active:
        Preserve the future published_at value validated by the form.
    - Scheduled + Draft:
        Keep the announcement as a draft.

    Bell notifications are handled by the existing announcement signal.
    Immediate email delivery is queued in the background.
    """
    from .forms import AnnouncementForm
    from .models import Announcement

    if request.method == 'POST':

        form = AnnouncementForm(
            request.POST
        )

        if form.is_valid():

            announcement = form.save(
                commit=False
            )

            announcement.created_by = (
                request.user.profile
            )

            publish_timing = (
                form.cleaned_data.get(
                    'publish_timing',
                    'immediate'
                )
            )

            # ----------------------------------------------------------
            # Immediate publishing
            # ----------------------------------------------------------
            if publish_timing == 'immediate':

                if announcement.is_active:
                    announcement.published_at = (
                        timezone.now()
                    )

                else:
                    announcement.published_at = None

            # ----------------------------------------------------------
            # Scheduled mode preserves the validated future timestamp.
            # ----------------------------------------------------------
            announcement.save()

            # ----------------------------------------------------------
            # Post-save publishing behavior
            # ----------------------------------------------------------
            if announcement.is_active:

                if publish_timing == 'immediate':

                    _queue_announcement_email_send(
                        announcement.pk
                    )

                    messages.success(
                        request,
                        f'Announcement "{announcement.title}" '
                        'published. Email and notifications are '
                        'being sent in the background.'
                    )

                else:

                    messages.success(
                        request,
                        f'Announcement "{announcement.title}" '
                        'scheduled. Recipients will get '
                        'notifications at publish time.'
                    )

            else:

                messages.success(
                    request,
                    f'Announcement "{announcement.title}" '
                    'saved as draft. Activate it later to '
                    'notify users.'
                )

            return redirect(
                'polls:announcements_list'
            )

    else:

        form = AnnouncementForm()

    # ------------------------------------------------------------------
    # Context
    # ------------------------------------------------------------------
    context = {
        'form': form,
        'title': 'Create New Announcement',
        'submit_text': 'Save Announcement',
        'is_create': True,
        'is_admin': request.user.profile.role == 'admin',
    }

    return render(
        request,
        'announcements/form.html',
        context
    )


@login_required
@role_required(['admin', 'technician'])
def announcement_edit(request, pk):
    """
    Edit an existing announcement.

    Publishing behavior:
    - Existing active announcements retain their original
      published_at timestamp.
    - Draft → Immediate + Active:
        Publish immediately using timezone.now().
    - Draft → Scheduled + Active:
        Preserve the future published_at value.
    - Draft → Draft:
        Keep published_at=None for immediate mode.
    - Existing active announcements cannot change their
      original publication timestamp.

    Bell notifications are handled by the existing signal.
    Immediate draft-to-active email delivery is queued
    in the background.
    """
    from .forms import AnnouncementForm
    from .models import Announcement

    announcement = get_object_or_404(
        Announcement,
        pk=pk
    )

    # ------------------------------------------------------------------
    # Capture original state before processing form.
    # ------------------------------------------------------------------
    was_active = announcement.is_active
    original_published_at = announcement.published_at

    # Publication controls become locked after activation.
    publish_locked = was_active

    # ------------------------------------------------------------------
    # POST
    # ------------------------------------------------------------------
    if request.method == 'POST':

        form = AnnouncementForm(
            request.POST,
            instance=announcement
        )

        if form.is_valid():

            updated = form.save(
                commit=False
            )

            publish_timing = (
                form.cleaned_data.get(
                    'publish_timing',
                    'immediate'
                )
            )

            # ----------------------------------------------------------
            # Existing active announcement
            # ----------------------------------------------------------
            if publish_locked:

                # Never change original publication timestamp.
                updated.published_at = (
                    original_published_at
                )

            # ----------------------------------------------------------
            # Existing draft
            # ----------------------------------------------------------
            elif not was_active:

                if publish_timing == 'immediate':

                    if updated.is_active:
                        updated.published_at = (
                            timezone.now()
                        )

                    else:
                        updated.published_at = None

                # Scheduled mode preserves the future
                # published_at validated by AnnouncementForm.

            updated.save()

            # ----------------------------------------------------------
            # Draft → Active transition
            # ----------------------------------------------------------
            if not was_active and updated.is_active:

                if publish_timing == 'immediate':

                    _queue_announcement_email_send(
                        updated.pk
                    )

                    messages.success(
                        request,
                        f'Announcement "{updated.title}" '
                        'published. Email and notifications are '
                        'being sent in the background.'
                    )

                else:

                    messages.success(
                        request,
                        f'Announcement "{updated.title}" '
                        'scheduled. Recipients will get '
                        'notifications at publish time.'
                    )

            else:

                messages.success(
                    request,
                    f'Announcement "{updated.title}" '
                    'updated successfully!'
                )

            return redirect(
                'polls:announcements_list'
            )

    # ------------------------------------------------------------------
    # GET
    # ------------------------------------------------------------------
    else:

        form = AnnouncementForm(
            instance=announcement
        )

    # ------------------------------------------------------------------
    # Context
    # ------------------------------------------------------------------
    context = {
        'form': form,
        'announcement': announcement,
        'title': 'Edit Announcement',
        'submit_text': 'Save Changes',
        'is_create': False,
        'is_admin': request.user.profile.role == 'admin',
        'publish_locked': publish_locked,
    }

    return render(
        request,
        'announcements/form.html',
        context
    )


@login_required
@role_required(['admin'])
def announcement_delete(request, pk):
    """
    Archive announcement.

    Admin only.
    """
    from .models import Announcement

    announcement = get_object_or_404(
        Announcement,
        pk=pk,
        is_deleted=False
    )

    if request.method == 'POST':

        title = announcement.title

        announcement.archive()

        messages.success(
            request,
            f' Announcement "{title}" archived. '
            'Manage from Trash & Archive.'
        )

        return redirect(
            'polls:announcements_list'
        )

    return redirect(
        'polls:announcements_list'
    )


# ============================================================================
# SYSTEM NOTIFICATIONS (Disease / Yield Drop / Announcement Alerts)
# Auto-generated by signals — not manually created by users.
# ============================================================================

@login_required
def notifications_list(request):
    """
    Display all system notifications for the current user.

    System notifications are auto-created when:
    - A disease is detected on a scan
    - A yield drop is predicted vs historical baseline
    - A new Announcement is published (bell alert)
    - A knowledge entry or treatment recommendation is published
    - System settings are updated

    Supports:
    - Filter by type (role-aware)
    - Filter by read status (all / unread / read)
    - Mark all as read (POST)
    - Pagination (20 per page)
    """
    from .models import Notification

    profile = request.user.profile

    # Mark all as read (AJAX or form POST)
    if request.method == 'POST' and request.POST.get('action') == 'mark_all_read':
        Notification.objects.filter(recipient=profile, is_read=False).update(is_read=True)
        messages.success(request, 'All notifications marked as read.')
        return redirect('polls:notifications_list')

    notifications_qs = Notification.objects.filter(recipient=profile).select_related(
        'related_detection__disease',
        'related_yield__planting__field',
        'related_announcement',
        'related_knowledge',
        'related_site_setting_audit',
    )

    # Role-aware type visibility.
    # Knowledge alerts are farmer-facing only; treatment alerts are staff-facing only.
    role_allowed_types = {
        'farmer': {'disease', 'yield_drop', 'advisory', 'knowledge', 'system'},
        'technician': {'disease', 'yield_drop', 'advisory', 'treatment', 'system'},
        'admin': {'disease', 'yield_drop', 'advisory', 'treatment', 'system'},
    }
    allowed_types = role_allowed_types.get(profile.role, {choice[0] for choice in Notification.TYPE_CHOICES})
    notifications_qs = notifications_qs.filter(type__in=allowed_types)

    type_choices = [choice for choice in Notification.TYPE_CHOICES if choice[0] in allowed_types]

    # Filter by type (backend-driven from Notification.TYPE_CHOICES)
    type_filter = request.GET.get('type', '')
    valid_types = {choice[0] for choice in type_choices}
    if type_filter in valid_types:
        notifications_qs = notifications_qs.filter(type=type_filter)

    # Filter by read status
    status_filter = request.GET.get('status', '')
    if status_filter == 'unread':
        notifications_qs = notifications_qs.filter(is_read=False)
    elif status_filter == 'read':
        notifications_qs = notifications_qs.filter(is_read=True)

    unread_count = Notification.objects.filter(
        recipient=profile,
        is_read=False,
        type__in=allowed_types,
    ).count()

    # Pagination
    allowed_page_sizes = [10, 20, 50, 100]
    try:
        page_size = int(request.GET.get('page_size', 20))
    except (TypeError, ValueError):
        page_size = 20
    if page_size not in allowed_page_sizes:
        page_size = 20

    paginator = Paginator(notifications_qs, page_size)
    page = request.GET.get('page', 1)
    notifications_page = paginator.get_page(page)
    query_string = _build_query_string(request)

    context = {
        'notifications': notifications_page,
        'page_obj': notifications_page,
        'paginator': paginator,
        'is_paginated': notifications_page.has_other_pages(),
        'page_range': notifications_page.paginator.get_elided_page_range(notifications_page.number, on_each_side=1, on_ends=1),
        'unread_count': unread_count,
        'type_filter': type_filter,
        'type_choices': type_choices,
        'status_filter': status_filter,
        'total_count': paginator.count,
        'page_size': page_size,
        'allowed_page_sizes': allowed_page_sizes,
        'query_string': query_string,
    }
    return render(request, 'notifications/list.html', context)


@login_required
def notification_mark_read(request, pk):
    """
    AJAX endpoint to mark a single system notification as read.
    Returns JSON with updated unread_count.
    """
    from django.http import JsonResponse
    from .models import Notification

    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST required'}, status=405)

    profile = request.user.profile
    notification = get_object_or_404(Notification, pk=pk, recipient=profile)
    notification.is_read = True
    notification.save(update_fields=['is_read'])

    unread_count = Notification.objects.filter(recipient=profile, is_read=False).count()
    return JsonResponse({'success': True, 'unread_count': unread_count})


@login_required
def notification_mark_all_read(request):
    """
    AJAX/POST endpoint to mark ALL system notifications as read for current user.
    """
    from django.http import JsonResponse
    from .models import Notification

    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST required'}, status=405)

    profile = request.user.profile
    updated = Notification.objects.filter(recipient=profile, is_read=False).update(is_read=True)
    return JsonResponse({'success': True, 'marked': updated, 'unread_count': 0})


# ============================================================================
# RICE VARIETY MANAGEMENT (Best Practice - No Admin Panel)
# ============================================================================

@login_required
def varieties_list(request):
    """
    Display active rice varieties with search, sort, pagination, and bulk archive.
    Archived varieties are managed centrally via the Trash & Archive page.
    """
    profile = request.user.profile
    can_manage = profile.role in ['admin', 'technician']

    # ── Bulk archive (POST) ───────────────────────────────────────────────
    if request.method == 'POST' and can_manage:
        action = request.POST.get('bulk_action')
        pks    = request.POST.getlist('selected_ids')
        if action == 'archive' and pks:
            qs = RiceVariety.objects.filter(pk__in=pks, is_active=True)
            updated = qs.count()
            qs.delete()
            messages.success(request, f' {updated} variet{"y" if updated == 1 else "ies"} archived. Manage from Trash & Archive.')
        return redirect(request.get_full_path())

    # Base queryset — active only, annotate planting count for sort + display
    qs = RiceVariety.objects.filter(is_active=True).annotate(
        planting_count=models.Count('plantings', filter=models.Q(plantings__is_active=True))
    )

    # ── Search — ID, code, name, developer, grain type ────────────────────
    search_query = request.GET.get('search', '').strip()
    if search_query:
        pk_q = models.Q()
        year_q = models.Q()
        try:
            num = int(search_query)
            pk_q   = models.Q(pk=num)
            year_q = models.Q(release_year=num)
        except (ValueError, TypeError):
            pass
        qs = qs.filter(
            pk_q | year_q |
            models.Q(code__icontains=search_query) |
            models.Q(name__icontains=search_query) |
            models.Q(developer__icontains=search_query) |
            models.Q(grain_type__icontains=search_query)
        )

    # ── Filters — variety_type, climate_type ──────────────────────────────
    filter_type    = request.GET.get('type', '').strip()
    filter_climate = request.GET.get('climate', '').strip()
    _VALID_TYPES    = {v for v, _ in RiceVariety.VarietyType.choices}
    _VALID_CLIMATES = {v for v, _ in RiceVariety.ClimateType.choices}
    if filter_type and filter_type in _VALID_TYPES:
        qs = qs.filter(variety_type=filter_type)
    else:
        filter_type = ''
    if filter_climate and filter_climate in _VALID_CLIMATES:
        qs = qs.filter(climate_type=filter_climate)
    else:
        filter_climate = ''

    # ── Sort ──────────────────────────────────────────────────────────────
    sort = request.GET.get('sort', 'code')
    _ALLOWED_SORTS = {
        'code', '-code',
        'name', '-name',
        'average_growth_days', '-average_growth_days',
        'average_yield_t_ha', '-average_yield_t_ha',
        'release_year', '-release_year',
        'pk', '-pk',
        'planting_count', '-planting_count',
    }
    if sort not in _ALLOWED_SORTS:
        sort = 'code'
    qs = qs.order_by(sort)

    # ── Page size ─────────────────────────────────────────────────────────
    _ALLOWED_PAGE_SIZES = {10, 25, 50, 100}
    try:
        page_size = int(request.GET.get('page_size', 25))
        if page_size not in _ALLOWED_PAGE_SIZES:
            page_size = 25
    except (ValueError, TypeError):
        page_size = 25

    # ── Pagination ────────────────────────────────────────────────────────
    paginator = Paginator(qs, page_size)
    page_num = request.GET.get('page')
    try:
        varieties_page = paginator.get_page(page_num)
    except (PageNotAnInteger, EmptyPage):
        varieties_page = paginator.get_page(1)

    query_string = _build_query_string(request)
    page_range = varieties_page.paginator.get_elided_page_range(varieties_page.number, on_each_side=1, on_ends=1)

    context = {
        'varieties': varieties_page,
        'page_obj': varieties_page,
        'is_paginated': varieties_page.has_other_pages(),
        'page_range': page_range,
        'query_string': query_string,
        'search_query': search_query,
        'sort': sort,
        'sort_by': sort,
        'total_count': paginator.count,
        'page_size': page_size,
        'can_manage': can_manage,
        # Filter state
        'filter_type': filter_type,
        'filter_climate': filter_climate,
        'variety_type_choices': RiceVariety.VarietyType.choices,
        'climate_type_choices': RiceVariety.ClimateType.choices,
        'filters_active': bool(search_query or filter_type or filter_climate),
        # Choice labels for display
        'resistance_labels': dict(RiceVariety.ResistanceLevel.choices),
    }

    return render(request, 'varieties/list.html', context)


@login_required
@role_required(['admin', 'technician'])
def variety_create(request):
    """
    Create a new rice variety.
    BEST PRACTICE: Custom form interface, restricted to admin/technician.
    """
    if request.method == 'POST':
        form = RiceVarietyForm(request.POST)
        if form.is_valid():
            variety = form.save()
            messages.success(
                request,
                f' Rice variety "{variety.code}" created successfully!'
            )
            return redirect('polls:varieties_list')
    else:
        form = RiceVarietyForm()
    
    context = {
        'form': form,
        'title': 'Create Rice Variety',
        'submit_text': 'Create Variety',
        'cancel_url': reverse('polls:varieties_list'),
    }
    
    return render(request, 'varieties/form.html', context)


@login_required
@role_required(['admin', 'technician'])
def variety_edit(request, pk):
    """
    Edit an existing rice variety.
    BEST PRACTICE: Custom edit form with pre-filled data.
    """
    variety = get_object_or_404(RiceVariety, pk=pk)
    
    if request.method == 'POST':
        form = RiceVarietyForm(request.POST, instance=variety)
        if form.is_valid():
            variety = form.save()
            messages.success(
                request,
                f' Rice variety "{variety.code}" updated successfully!'
            )
            return redirect('polls:varieties_list')
    else:
        form = RiceVarietyForm(instance=variety)
    
    context = {
        'form': form,
        'variety': variety,
        'title': f'Edit Rice Variety: {variety.code}',
        'submit_text': 'Save Changes',
        'cancel_url': reverse('polls:varieties_list'),
    }
    
    return render(request, 'varieties/form.html', context)


@login_required
@role_required(['admin', 'technician'])
def variety_delete(request, pk):
    """
    Archive (soft-delete) a rice variety.
    Permanent delete is handled exclusively from the Trash & Archive page.
    """
    variety = get_object_or_404(RiceVariety, pk=pk)

    if request.method == 'POST':
        variety.delete()
        messages.success(
            request,
            f' Variety "{variety.code}" archived. '
            f'Existing plantings are preserved. Manage from Trash & Archive.'
        )
        return _redirect_back_or_default(request, 'polls:varieties_list')
    return _redirect_back_or_default(request, 'polls:varieties_list')


@login_required
@role_required(['admin', 'technician'])
def variety_restore(request, pk):
    """Restore a soft-deleted (archived) rice variety back to active."""
    variety = get_object_or_404(RiceVariety, pk=pk)

    if request.method == 'POST':
        variety.restore()
        messages.success(
            request,
            f' Variety "{variety.code}" restored and is now active again.'
        )
    return redirect('polls:varieties_list')


# ============================================================================
# TRASH / ARCHIVE MANAGEMENT
# Central soft-delete management for admin & technician.
# ============================================================================

@login_required
@role_required(['admin', 'technician'])
def trash_management(request):
    """
    Central Trash & Archive page.
    - GET: supports ?section=<model>&search=<q>&sort=<field>&order=asc|desc
    - POST: action=restore|purge, model=<name>, pk=<id>
    """
    from django.db.models.deletion import ProtectedError
    from .models import Field, PlantingRecord, DetectionRecord, YieldPrediction, HarvestRecord, RiceVariety, Announcement, SiteSettingAudit, KnowledgeBaseEntry, TreatmentRecommendation

    # ── POST: restore or purge ────────────────────────────────────────────────
    if request.method == 'POST':
        action     = request.POST.get('action')
        model_name = request.POST.get('model')
        obj_pk     = request.POST.get('pk')
        selected_ids = [pk for pk in request.POST.getlist('selected_ids') if pk]

        if selected_ids and model_name:
            if model_name == 'announcement':
                qs = Announcement.objects.filter(pk__in=selected_ids, is_deleted=True)
                if action == 'restore':
                    restored = 0
                    for obj in qs:
                        obj.restore()
                        restored += 1
                    messages.success(request, f' {restored} announcement{"" if restored == 1 else "s"} restored successfully.')
                elif action == 'purge':
                    deleted = 0
                    failed = 0
                    for obj in qs:
                        try:
                            obj.hard_delete()
                            deleted += 1
                        except ProtectedError:
                            failed += 1
                    if deleted:
                        messages.warning(request, f' {deleted} announcement{"" if deleted == 1 else "s"} permanently deleted.')
                    if failed:
                        messages.error(request, f'{failed} announcement{"" if failed == 1 else "s"} could not be deleted due to protected related records.')
            else:
                model_map  = {
                    'field': Field, 'planting': PlantingRecord, 'detection': DetectionRecord,
                    'yield': YieldPrediction, 'harvest': HarvestRecord, 'variety': RiceVariety,
                    'season_log': SeasonLog, 'audit': SiteSettingAudit,
                    'knowledge': KnowledgeBaseEntry, 'treatment': TreatmentRecommendation,
                }
                model_cls = model_map.get(model_name)
                if model_cls:
                    if model_name == 'treatment':
                        qs = model_cls.all_objects.filter(pk__in=selected_ids, deleted_at__isnull=False)
                    else:
                        qs = model_cls.all_objects.filter(pk__in=selected_ids, is_active=False)
                    if action == 'restore':
                        restored = 0
                        for obj in qs:
                            obj.restore()
                            restored += 1
                        messages.success(request, f' {restored} {model_name.replace("_", " ")}{"" if restored == 1 else "s"} restored successfully.')
                    elif action == 'purge':
                        deleted = 0
                        failed = 0
                        for obj in qs:
                            try:
                                if hasattr(obj, 'purge'):
                                    obj.purge()
                                elif hasattr(obj, 'hard_delete'):
                                    obj.hard_delete()
                                else:
                                    obj.delete()
                                deleted += 1
                            except ProtectedError:
                                failed += 1
                        if deleted:
                            messages.warning(request, f' {deleted} {model_name.replace("_", " ")}{"" if deleted == 1 else "s"} permanently deleted.')
                        if failed:
                            messages.error(request, f'{failed} {model_name.replace("_", " ")}{"" if failed == 1 else "s"} could not be deleted due to protected related records.')

            qs_str = request.POST.get('qs', '')
            return redirect(f"{reverse('polls:trash_management')}{'?' + qs_str if qs_str else ''}")

        # Announcement uses is_deleted flag (not is_active) — handle separately
        if model_name == 'announcement':
            try:
                obj = Announcement.objects.get(pk=obj_pk, is_deleted=True)
                if action == 'restore':
                    obj.restore()
                    messages.success(request, f' Announcement #{obj_pk} restored successfully.')
                elif action == 'purge':
                    obj.hard_delete()
                    messages.warning(request, f' Announcement #{obj_pk} permanently deleted.')
            except Announcement.DoesNotExist:
                messages.error(request, 'Announcement not found or not in trash.')
        else:
            model_map  = {
                'field': Field, 'planting': PlantingRecord, 'detection': DetectionRecord,
                'yield': YieldPrediction, 'harvest': HarvestRecord, 'variety': RiceVariety,
                'season_log': SeasonLog, 'audit': SiteSettingAudit,
                'knowledge': KnowledgeBaseEntry, 'treatment': TreatmentRecommendation,
            }
            model_cls = model_map.get(model_name)
            if model_cls and obj_pk:
                try:
                    if model_name == 'treatment':
                        obj = model_cls.all_objects.get(pk=obj_pk, deleted_at__isnull=False)
                    else:
                        obj = model_cls.all_objects.get(pk=obj_pk, is_active=False)
                    if action == 'restore':
                        obj.restore()
                        messages.success(request, f' {model_name.capitalize()} #{obj_pk} restored successfully.')
                    elif action == 'purge':
                        try:
                            if hasattr(obj, 'purge'):
                                obj.purge()
                            elif hasattr(obj, 'hard_delete'):
                                obj.hard_delete()
                            else:
                                obj.delete()
                            messages.warning(request, f' {model_name.capitalize()} #{obj_pk} permanently deleted.')
                        except ProtectedError:
                            messages.error(request, f'Error: {model_name.capitalize()} #{obj_pk} cannot be deleted due to protected related records.')
                except model_cls.DoesNotExist:
                    messages.error(request, 'Record not found or already active.')
        # Preserve section/search/sort/order on redirect
        qs_str = request.POST.get('qs', '')
        return redirect(f"{reverse('polls:trash_management')}{'?' + qs_str if qs_str else ''}")

    # ── GET params ────────────────────────────────────────────────────────────
    section = request.GET.get('section', 'all')   # all | variety | field | planting | detection | yield | season_log | announcement
    search  = request.GET.get('search', '').strip()
    sort    = request.GET.get('sort', 'newest')    # newest | oldest | name | id
    order   = request.GET.get('order', 'desc')     # asc | desc  (for name/id)

    VALID_SECTIONS = {'all', 'variety', 'field', 'planting', 'detection', 'yield', 'harvest', 'season_log', 'announcement', 'audit', 'knowledge', 'treatment'}
    VALID_SORTS    = {'newest', 'oldest', 'name', 'id'}
    if section not in VALID_SECTIONS: section = 'all'
    if sort    not in VALID_SORTS:    sort    = 'newest'
    if order   not in {'asc', 'desc'}: order  = 'desc'

    def _sort_qs(qs, name_field='name'):
        field_names = {f.name for f in qs.model._meta.get_fields()}

        if sort == 'newest':
            if 'deleted_at' in field_names:
                return qs.order_by('-deleted_at')
            if 'updated_at' in field_names:
                return qs.order_by('-updated_at')
            if 'changed_at' in field_names:
                return qs.order_by('-changed_at')
            if 'created_at' in field_names:
                return qs.order_by('-created_at')
            return qs.order_by('-pk')
        if sort == 'oldest':
            if 'deleted_at' in field_names:
                return qs.order_by('deleted_at')
            if 'updated_at' in field_names:
                return qs.order_by('updated_at')
            if 'changed_at' in field_names:
                return qs.order_by('changed_at')
            if 'created_at' in field_names:
                return qs.order_by('created_at')
            return qs.order_by('pk')
        if sort == 'name':
            return qs.order_by(name_field if order == 'asc' else f'-{name_field}')
        if sort == 'id':
            return qs.order_by('pk' if order == 'asc' else '-pk')
        return qs

    # ── Build querysets ───────────────────────────────────────────────────────
    varieties_qs      = RiceVariety.all_objects.filter(is_active=False)
    fields_qs         = Field.all_objects.filter(is_active=False).select_related('owner__user')
    plantings_qs      = PlantingRecord.all_objects.filter(is_active=False).select_related('field', 'variety')
    detections_qs     = DetectionRecord.all_objects.filter(is_active=False).select_related('disease', 'planting__field', 'user__user')
    yields_qs         = YieldPrediction.all_objects.filter(is_active=False).select_related('planting__field', 'planting__variety')
    harvests_qs       = HarvestRecord.all_objects.filter(is_active=False).select_related('planting__field', 'planting__variety')
    season_logs_qs    = SeasonLog.all_objects.filter(is_active=False).select_related('farmer__user', 'field', 'variety')
    announcements_qs  = Announcement.objects.filter(is_deleted=True).select_related('created_by__user')
    audit_qs          = SiteSettingAudit.all_objects.filter(is_active=False).select_related('changed_by')
    knowledge_qs      = KnowledgeBaseEntry.all_objects.filter(is_active=False).select_related('created_by')
    treatments_qs     = TreatmentRecommendation.all_objects.filter(deleted_at__isnull=False).select_related('disease')

    # ── Apply search ──────────────────────────────────────────────────────────
    if search:
        # Varieties: code or name (already good)
        varieties_qs  = varieties_qs.filter(models.Q(code__icontains=search) | models.Q(name__icontains=search))

        # Fields: name, barangay, owner username/first/last
        fields_qs     = fields_qs.filter(
            models.Q(name__icontains=search)
            | models.Q(barangay__icontains=search)
            | models.Q(owner__user__username__icontains=search)
            | models.Q(owner__user__first_name__icontains=search)
            | models.Q(owner__user__last_name__icontains=search)
        )

        # Plantings: field name, field barangay, variety code/name, notes
        plantings_qs  = plantings_qs.filter(
            models.Q(field__name__icontains=search)
            | models.Q(field__barangay__icontains=search)
            | models.Q(variety__code__icontains=search)
            | models.Q(variety__name__icontains=search)
            | models.Q(notes__icontains=search)
        )

        # Detections: disease, field name, variety code/name, reporting user, treatment text
        detections_qs = detections_qs.filter(
            models.Q(disease__name__icontains=search)
            | models.Q(planting__field__name__icontains=search)
            | models.Q(planting__variety__code__icontains=search)
            | models.Q(planting__variety__name__icontains=search)
            | models.Q(user__user__username__icontains=search)
            | models.Q(treatment_text__icontains=search)
        )

        # Yields: field name, field barangay, variety code/name, model_version
        yields_qs     = yields_qs.filter(
            models.Q(planting__field__name__icontains=search)
            | models.Q(planting__field__barangay__icontains=search)
            | models.Q(planting__variety__code__icontains=search)
            | models.Q(planting__variety__name__icontains=search)
            | models.Q(model_version__icontains=search)
        )

        # Season Logs: field name, variety, farmer name, season year
        season_logs_qs = season_logs_qs.filter(
            models.Q(field__name__icontains=search)
            | models.Q(field__barangay__icontains=search)
            | models.Q(variety__code__icontains=search)
            | models.Q(variety__name__icontains=search)
            | models.Q(farmer__user__username__icontains=search)
            | models.Q(farmer__user__first_name__icontains=search)
            | models.Q(farmer__user__last_name__icontains=search)
            | models.Q(season_year__icontains=search)
        )

        # Announcements: title, content, created_by username
        announcements_qs = announcements_qs.filter(
            models.Q(title__icontains=search)
            | models.Q(content__icontains=search)
            | models.Q(created_by__user__username__icontains=search)
            | models.Q(created_by__user__first_name__icontains=search)
            | models.Q(created_by__user__last_name__icontains=search)
        )

        # System settings audit: user, or any text in details JSON
        audit_qs = audit_qs.filter(
            models.Q(changed_by__username__icontains=search)
            | models.Q(changed_by__first_name__icontains=search)
            | models.Q(changed_by__last_name__icontains=search)
            | models.Q(details__icontains=search)
        )

        # Knowledge base: name, description, symptoms, causes, author
        knowledge_qs = knowledge_qs.filter(
            models.Q(name__icontains=search)
            | models.Q(description__icontains=search)
            | models.Q(symptoms__icontains=search)
            | models.Q(causes__icontains=search)
            | models.Q(created_by__username__icontains=search)
            | models.Q(created_by__first_name__icontains=search)
            | models.Q(created_by__last_name__icontains=search)
        )

        # Treatments: disease name, short/detailed text
        treatments_qs = treatments_qs.filter(
            models.Q(disease__name__icontains=search)
            | models.Q(short_text__icontains=search)
            | models.Q(detailed_text__icontains=search)
        )

    # ── Apply sort ────────────────────────────────────────────────────────────
    varieties_qs      = _sort_qs(varieties_qs,      'code')
    fields_qs         = _sort_qs(fields_qs,         'name')
    plantings_qs      = _sort_qs(plantings_qs,      'field__name')
    detections_qs     = _sort_qs(detections_qs,     'disease__name')
    yields_qs         = _sort_qs(yields_qs,         'planting__field__name')
    harvests_qs       = _sort_qs(harvests_qs,       'planting__field__name')
    season_logs_qs    = _sort_qs(season_logs_qs,    'field__name')
    announcements_qs  = _sort_qs(announcements_qs,  'title')
    audit_qs          = _sort_qs(audit_qs,          'changed_at')
    knowledge_qs      = _sort_qs(knowledge_qs,      'name')
    treatments_qs     = _sort_qs(treatments_qs,     'disease__name')

    # ── Section filter ────────────────────────────────────────────────────────
    trash = {
        'varieties':      varieties_qs      if section in ('all', 'variety')      else RiceVariety.objects.none(),
        'fields':         fields_qs         if section in ('all', 'field')         else Field.objects.none(),
        'plantings':      plantings_qs      if section in ('all', 'planting')      else PlantingRecord.objects.none(),
        'detections':     detections_qs     if section in ('all', 'detection')     else DetectionRecord.objects.none(),
        'yields':         yields_qs         if section in ('all', 'yield')         else YieldPrediction.objects.none(),
        'harvests':       harvests_qs       if section in ('all', 'harvest')       else HarvestRecord.objects.none(),
        'season_logs':    season_logs_qs    if section in ('all', 'season_log')    else SeasonLog.objects.none(),
        'announcements':  announcements_qs  if section in ('all', 'announcement')  else Announcement.objects.none(),
        'audits':         audit_qs         if section in ('all', 'audit')        else SiteSettingAudit.objects.none(),
        'knowledge':      knowledge_qs      if section in ('all', 'knowledge')     else KnowledgeBaseEntry.objects.none(),
        'treatments':     treatments_qs     if section in ('all', 'treatment')     else TreatmentRecommendation.objects.none(),
    }

    # Raw counts per section (unfiltered, for sidebar badges)
    counts = {
        'variety':      RiceVariety.all_objects.filter(is_active=False).count(),
        'field':        Field.all_objects.filter(is_active=False).count(),
        'planting':     PlantingRecord.all_objects.filter(is_active=False).count(),
        'detection':    DetectionRecord.all_objects.filter(is_active=False).count(),
        'yield':        YieldPrediction.all_objects.filter(is_active=False).count(),
        'harvest':      HarvestRecord.all_objects.filter(is_active=False).count(),
        'season_log':   SeasonLog.all_objects.filter(is_active=False).count(),
        'announcement': Announcement.objects.filter(is_deleted=True).count(),
        'audit':        SiteSettingAudit.all_objects.filter(is_active=False).count(),
        'knowledge':    KnowledgeBaseEntry.all_objects.filter(is_active=False).count(),
        'treatment':    TreatmentRecommendation.all_objects.filter(deleted_at__isnull=False).count(),
    }
    total_archived  = sum(counts.values())
    total_displayed = sum(qs.count() for qs in trash.values())

    context = {
        'trash': trash,
        'counts': counts,
        'total_archived': total_archived,
        'total_displayed': total_displayed,
        'is_admin': request.user.profile.role == 'admin',
        # filter state
        'section': section,
        'search': search,
        'sort': sort,
        'order': order,
        # querystring for POST redirect preservation
        'qs': request.GET.urlencode(),
    }
    return render(request, 'trash/management.html', context)


# ============================================================================
# SEASON FARM LOG — Farmer Activity Journal / History
# ============================================================================

@login_required(login_url=reverse_lazy('polls:login'))
def season_log_list(request):
    """List all season logs.
    - Farmers see only their own logs.
    - Admin/Technician see all with barangay/variety stats.
    """
    from django.db.models import Count, Sum, Avg, Q

    profile = request.user.profile
    role    = profile.role

    qs = SeasonLog.objects.filter(is_active=True).select_related(
        'farmer__user', 'field', 'variety', 'planting'
    )

    if role == 'farmer':
        qs = qs.filter(farmer=profile)

    # ── Filters ──────────────────────────────────────────────────────────
    search     = request.GET.get('search', '').strip()
    year_f     = request.GET.get('year', '')
    season_f   = request.GET.get('season', '')
    variety_f  = request.GET.get('variety', '')

    if search:
        qs = qs.filter(
            Q(field__name__icontains=search) |
            Q(variety__name__icontains=search) |
            Q(variety__code__icontains=search) |
            Q(farmer__user__first_name__icontains=search) |
            Q(farmer__user__last_name__icontains=search) |
            Q(field__barangay__icontains=search) |
            Q(summary_notes__icontains=search)
        )
    if year_f:
        qs = qs.filter(season_year=year_f)
    if season_f:
        qs = qs.filter(season_type=season_f)
    if variety_f:
        qs = qs.filter(variety__pk=variety_f)

    # ── Stats (for header cards) ─────────────────────────────────────────
    total_count    = qs.count()
    harvested_qs   = qs.filter(
        planting__status='harvested',
        actual_yield_sacks__isnull=False,
    )
    avg_yield      = harvested_qs.aggregate(avg=Avg('actual_yield_sacks'))['avg']
    total_income   = harvested_qs.aggregate(s=Sum('gross_income'))['s']

    # Variety adoption: how many farmers used each variety this year
    current_year   = timezone.now().year
    variety_stats  = (
        SeasonLog.objects.filter(is_active=True, season_year=current_year)
        .exclude(variety__isnull=True)
        .values('variety__name', 'variety__code', 'field__barangay')
        .annotate(farmer_count=Count('farmer', distinct=True))
        .order_by('-farmer_count')[:10]
    )

    # ── Pagination ───────────────────────────────────────────────────────
    allowed_page_sizes = [10, 20, 50, 100]
    try:
        page_size = int(request.GET.get('page_size', 20))
    except (TypeError, ValueError):
        page_size = 20
    if page_size not in allowed_page_sizes:
        page_size = 20

    paginator = Paginator(qs, page_size)
    page = request.GET.get('page', 1)
    logs = paginator.get_page(page)
    query_string = _build_query_string(request)

    # ── Filter option lists ──────────────────────────────────────────────
    years    = SeasonLog.objects.filter(is_active=True).values_list(
        'season_year', flat=True).distinct().order_by('-season_year')
    varieties = RiceVariety.objects.filter(is_active=True).order_by('name')

    return render(request, 'season_log/list.html', {
        'logs':          logs,
        'page_obj':      logs,
        'paginator':     paginator,
        'is_paginated':  logs.has_other_pages(),
        'page_range':    logs.paginator.get_elided_page_range(logs.number, on_each_side=1, on_ends=1),
        'total_count':   total_count,
        'avg_yield':     round(avg_yield, 1) if avg_yield else None,
        'total_income':  total_income,
        'variety_stats': variety_stats,
        'role':          role,
        'page_size':     page_size,
        'allowed_page_sizes': allowed_page_sizes,
        'query_string': query_string,
        # filters
        'search':     search,
        'year_f':     year_f,
        'season_f':   season_f,
        'variety_f':  variety_f,
        'years':      years,
        'varieties':  varieties,
        'season_choices': SeasonLog.SEASON_CHOICES,
    })


@login_required(login_url=reverse_lazy('polls:login'))
def season_log_detail(request, pk):
    """Show the season summary and crop-status check-in history."""

    profile = request.user.profile
    log     = get_object_or_404(SeasonLog, pk=pk, is_active=True)

    # Permission: farmer can only see own logs
    if profile.role == 'farmer' and log.farmer != profile:
        messages.error(request, "You don't have permission to view this log.")
        return redirect('polls:season_log_list')

    checkins = log.checkins.all()
    latest_checkin = checkins.first()
    problems = checkins.filter(pk=latest_checkin.pk) if (
        latest_checkin and (latest_checkin.issues or latest_checkin.issue != 'none')
    ) else checkins.none()

    # Barangay-level variety adoption
    if log.variety:
        same_variety_count = SeasonLog.objects.filter(
            is_active=True,
            variety=log.variety,
            season_year=log.season_year,
            field__barangay=log.field.barangay,
        ).count()
    else:
        same_variety_count = None

    return render(request, 'season_log/detail.html', {
        'log':               log,
        'checkins':          checkins,
        'latest_checkin':    latest_checkin,
        'problems':          problems,
        'same_variety_count': same_variety_count,
        'role':              profile.role,
    })


def _build_plantings_json(farmer):
    """Return a JSON-serializable dict of PlantingRecord data keyed by pk,
    used by the season log create form to auto-fill fields on planting selection."""
    import json
    if not farmer:
        return json.dumps({})
    qs = PlantingRecord.objects.filter(
        field__owner=farmer,
        is_active=True,
        season_log__isnull=True,
    ).exclude(
        status__in=['harvested', 'failed', 'cancelled']
    ).select_related('field', 'variety').order_by('-planting_date')
    data = {}
    for p in qs:
        data[str(p.pk)] = {
            'field_id':      p.field_id,
            'field_display':  str(p.field),
            'variety_id':    p.variety_id,
            'variety_display': str(p.variety) if p.variety_id else '',
            'planting_year': p.planting_date.year if p.planting_date else '',
            'season':        p.season,
            'season_display': p.get_season_display() if hasattr(p, 'get_season_display') else p.season,
            'status':        p.status,
            'status_display': p.get_status_display() if hasattr(p, 'get_status_display') else p.status,
            'date_started':  p.planting_date.isoformat() if p.planting_date else '',
            'date_planted':  p.planting_date.isoformat() if p.planting_date else '',
            'expected_harvest_date': p.expected_harvest_date.isoformat()
                                     if p.expected_harvest_date else '',
            'actual_harvest_date': p.actual_harvest_date.isoformat()
                                   if p.actual_harvest_date else '',
        }
    return json.dumps(data)


@login_required(login_url=reverse_lazy('polls:login'))
def season_log_create(request):
    """Create a new season log."""
    from django.db import IntegrityError
    profile  = request.user.profile
    is_staff = profile.role in ('admin', 'technician')

    # Admin/tech: can log for ANY active user/profile
    if is_staff:
        from .models import Field as FieldModel
        profiles_with_fields = Profile.objects.filter(
            user__is_active=True
        ).select_related('user').order_by(
            'role', 'user__last_name', 'user__first_name'
        )
        profile_id = request.POST.get('profile_id') or request.GET.get('profile_id')
        try:
            target_profile = Profile.objects.get(pk=profile_id) if profile_id else None
        except Profile.DoesNotExist:
            target_profile = None
        # Check if the selected profile actually has fields
        target_has_fields = (
            FieldModel.objects.filter(owner=target_profile, is_active=True).exists()
            if target_profile else False
        )
    else:
        profiles_with_fields = None
        target_profile       = profile
        target_has_fields    = True

    if request.method == 'POST':
        # If admin changed the profile dropdown, reload with new profile's fields
        if is_staff and request.POST.get('change_owner') == '1':
            from django.utils import timezone as tz
            form = SeasonLogForm(owner_profile=target_profile, initial={'season_year': tz.now().year})
            return render(request, 'season_log/form.html', {
                'form': form, 'form_title': 'New Season Log',
                'subtitle': 'Start a new crop season journal', 'is_create': True,
                'role': profile.role, 'is_staff': is_staff,
                'profiles': profiles_with_fields, 'target_profile': target_profile,
                'target_has_fields': target_has_fields,
                'plantings_json': _build_plantings_json(target_profile),
            })
        form = SeasonLogForm(request.POST, owner_profile=target_profile)
        if form.is_valid():
            log        = form.save(commit=False)
            log.farmer = target_profile if target_profile else profile

            # Link the chosen PlantingRecord.
            chosen_planting = form.cleaned_data.get('planting')
            if chosen_planting:
                log.planting = chosen_planting

            # Field/year/season uniqueness is enforced only for unlinked logs.
            if log.planting_id is None and SeasonLog.objects.filter(
                farmer=log.farmer,
                field=log.field,
                season_year=log.season_year,
                season_type=log.season_type,
                is_active=True,
            ).exists():
                form.add_error(
                    None,
                    "A season log for this field, year, and season type already exists.",
                )
                return render(request, 'season_log/form.html', {
                    'form': form, 'form_title': 'New Season Log',
                    'subtitle': 'Start a new crop season journal', 'is_create': True,
                    'role': profile.role, 'is_staff': is_staff,
                    'profiles': profiles_with_fields, 'target_profile': target_profile,
                    'target_has_fields': target_has_fields,
                    'plantings_json': _build_plantings_json(target_profile),
                })

            try:
                log.save()
                if chosen_planting:
                    _sync_linked_season_log(chosen_planting)
                _push_recent_activity(request, f"Created season log: {log.season_label} @ {log.field}")
                messages.success(request, f"Season log created: {log.season_label} @ {log.field.name}")
                return redirect('polls:season_log_detail', pk=log.pk)
            except IntegrityError:
                form.add_error(None, "A season log already exists for the selected planting.")
    else:
        from django.utils import timezone as tz
        form = SeasonLogForm(
            owner_profile=target_profile,
            initial={'season_year': tz.now().year}
        )

    return render(request, 'season_log/form.html', {
        'form':              form,
        'form_title':        'New Season Log',
        'subtitle':          'Start a new crop season journal',
        'is_create':         True,
        'role':              profile.role,
        'is_staff':          is_staff,
        'profiles':          profiles_with_fields,
        'target_profile':    target_profile,
        'target_has_fields': target_has_fields,
        'plantings_json':    _build_plantings_json(target_profile),
    })


@login_required(login_url=reverse_lazy('polls:login'))
def season_log_edit(request, pk):
    """Edit an existing season log."""
    from django.db import IntegrityError
    profile  = request.user.profile
    log      = get_object_or_404(SeasonLog, pk=pk, is_active=True)
    is_staff = profile.role in ('admin', 'technician')

    if profile.role == 'farmer' and log.farmer != profile:
        messages.error(request, "You don't have permission to edit this log.")
        return redirect('polls:season_log_list')

    # For admin/tech: the log already has a farmer; pass their profile
    target_profile = log.farmer

    matching_planting = _link_matching_planting(log)
    if matching_planting:
        _sync_linked_season_log(matching_planting)
        log.refresh_from_db()

    if log.planting_id:
        _sync_linked_season_log(
            PlantingRecord.objects.get(pk=log.planting_id)
        )
        log.refresh_from_db()

    if request.method == 'POST':
        form = SeasonLogForm(request.POST, instance=log, owner_profile=target_profile)
        if form.is_valid():
            log = form.save(commit=False)

            # Field/year/season uniqueness is enforced only for unlinked logs.
            duplicate_unlinked = (
                log.planting_id is None
                and SeasonLog.objects.filter(
                    farmer=log.farmer,
                    field=log.field,
                    season_year=log.season_year,
                    season_type=log.season_type,
                    is_active=True,
                ).exclude(pk=log.pk).exists()
            )
            if duplicate_unlinked:
                form.add_error(
                    None,
                    "A season log for this field, year, and season type already exists.",
                )
            else:
                try:
                    log.save()
                    matching_planting = _link_matching_planting(log)
                    if matching_planting:
                        _sync_linked_season_log(matching_planting)
                    if log.planting_id:
                        _sync_linked_season_log(
                            PlantingRecord.objects.get(pk=log.planting_id)
                        )
                        log.refresh_from_db()
                    messages.success(request, "Season log updated.")
                    return redirect('polls:season_log_detail', pk=log.pk)
                except IntegrityError:
                    form.add_error(None, "A season log already exists for the selected planting.")
    else:
        form = SeasonLogForm(instance=log, owner_profile=target_profile)

    return render(request, 'season_log/form.html', {
        'form':          form,
        'log':           log,
        'form_title':    f'Edit: {log.season_label}',
        'subtitle':      f'{log.field.name}',
        'is_create':     False,
        'role':          profile.role,
        'is_staff':      is_staff,
        'target_profile': target_profile,
    })


@login_required(login_url=reverse_lazy('polls:login'))
def season_log_delete(request, pk):
    """Soft-delete a season log."""
    profile = request.user.profile
    log     = get_object_or_404(SeasonLog, pk=pk, is_active=True)

    if profile.role == 'farmer' and log.farmer != profile:
        messages.error(request, "You don't have permission to delete this log.")
        return redirect('polls:season_log_list')

    if request.method == 'POST':
        # Tagalog: Gamitin ang SoftDeleteModel.delete() para consistent ang
        # behavior — nagse-set ng PAREHONG is_active=False AT deleted_at=now().
        log.delete()
        messages.success(request, f"Season log '{log.season_label}' deleted.")
        return redirect('polls:season_log_list')
    return redirect('polls:season_log_list')


@login_required(login_url=reverse_lazy('polls:login'))
def crop_checkin_create(request, season_pk):
    """Record a short crop-status check-in for a season."""
    profile    = request.user.profile
    season_log = get_object_or_404(SeasonLog, pk=season_pk, is_active=True)

    if profile.role == 'farmer' and season_log.farmer != profile:
        messages.error(request, "You don't have permission.")
        return redirect('polls:season_log_list')

    if request.method == 'POST':
        form = CropStatusCheckInForm(request.POST)
        if form.is_valid():
            checkin = form.save(commit=False)
            checkin.season_log = season_log
            checkin.planting = season_log.planting
            checkin.save()
            messages.success(request, "Crop status updated.")
            return redirect('polls:season_log_detail', pk=season_pk)
    else:
        form = CropStatusCheckInForm()

    return render(request, 'season_log/checkin_form.html', {
        'form':       form,
        'season_log': season_log,
        'form_title': 'Update Crop Status',
        'role':       profile.role,
    })


@login_required(login_url=reverse_lazy('polls:login'))
def crop_checkin_edit(request, pk):
    """Edit a crop-status check-in owned by the current farmer or staff."""
    profile = request.user.profile
    checkin = get_object_or_404(
        CropStatusCheckIn.objects.select_related('season_log'),
        pk=pk,
    )
    if profile.role == 'farmer' and checkin.season_log.farmer != profile:
        messages.error(request, "You don't have permission.")
        return redirect('polls:season_log_list')

    if request.method == 'POST':
        form = CropStatusCheckInForm(request.POST, instance=checkin)
        if form.is_valid():
            form.save()
            messages.success(request, "Crop status updated.")
            return redirect('polls:season_log_detail', pk=checkin.season_log_id)
    else:
        form = CropStatusCheckInForm(instance=checkin)

    return render(request, 'season_log/checkin_form.html', {
        'form': form,
        'season_log': checkin.season_log,
        'form_title': 'Edit Crop Status',
        'role': profile.role,
    })


@login_required(login_url=reverse_lazy('polls:login'))
def crop_checkin_delete(request, pk):
    """Permanently delete a crop-status check-in after global confirmation."""
    profile = request.user.profile
    checkin = get_object_or_404(
        CropStatusCheckIn.objects.select_related('season_log'),
        pk=pk,
    )
    if profile.role == 'farmer' and checkin.season_log.farmer != profile:
        messages.error(request, "You don't have permission.")
        return redirect('polls:season_log_list')
    if request.method == 'POST':
        season_log = checkin.season_log
        checkin.delete()
        messages.success(request, "Crop status update permanently deleted.")
    return redirect('polls:season_log_detail', pk=checkin.season_log_id)


@login_required(login_url=reverse_lazy('polls:login'))
def season_log_barangay_stats(request):
    """DA/Admin view: variety adoption + yield stats grouped by barangay.
    
    Supports export as CSV or PDF with optional barangay filtering.
    """
    from django.db.models import Count, Sum, Avg
    import csv
    from datetime import datetime

    profile = request.user.profile
    if profile.role == 'farmer':
        messages.error(request, "Access restricted to DA officers and technicians.")
        return redirect('polls:season_log_list')

    year_f   = request.GET.get('year', str(timezone.now().year))
    season_f = request.GET.get('season', '')
    barangay_f = request.GET.get('barangay', '').strip()
    export_fmt = request.GET.get('export', '')

    qs = SeasonLog.objects.filter(is_active=True)
    if year_f:
        qs = qs.filter(season_year=year_f)
    if season_f:
        qs = qs.filter(season_type=season_f)
    if barangay_f:
        qs = qs.filter(field__barangay__icontains=barangay_f)

    # Barangay × Variety adoption
    barangay_stats = (
        qs.exclude(variety__isnull=True)
        .values('field__barangay', 'variety__name', 'variety__code')
        .annotate(
            farmer_count   = Count('farmer', distinct=True),
            total_area_ha  = Sum('field__area_hectares'),
            avg_yield_sacks = Avg('actual_yield_sacks'),
            total_yield     = Sum('actual_yield_sacks'),
        )
        .order_by('field__barangay', '-farmer_count')
    )

    # Handle export
    if export_fmt == 'csv':
        response = HttpResponse(content_type='text/csv')
        filename = 'barangay-variety-stats-{}.csv'.format(datetime.now().strftime('%Y%m%d_%H%M%S'))
        response['Content-Disposition'] = 'attachment; filename="{}"'.format(filename)
        
        writer = csv.writer(response)
        writer.writerow(['Barangay Variety Adoption Report'])
        writer.writerow(['Exported:', datetime.now().strftime('%Y-%m-%d %H:%M:%S')])
        if year_f:
            writer.writerow(['Year:', year_f])
        if season_f:
            writer.writerow(['Season:', dict(SeasonLog.SEASON_CHOICES).get(season_f, season_f)])
        if barangay_f:
            writer.writerow(['Barangay Filter:', barangay_f])
        writer.writerow([])
        
        writer.writerow(['Barangay', 'Variety Code', 'Variety Name', 'Farmer Count', 'Total Area (ha)', 'Avg Yield (sacks)', 'Total Yield (sacks)'])
        for row in barangay_stats:
            writer.writerow([
                row.get('field__barangay', ''),
                row.get('variety__code', ''),
                row.get('variety__name', ''),
                row.get('farmer_count', 0),
                row.get('total_area_ha', 0) or 0,
                row.get('avg_yield_sacks', 0) or 0,
                row.get('total_yield', 0) or 0,
            ])
        
        return response
    
    elif export_fmt == 'pdf':
        from reportlab.lib.pagesizes import letter, A4
        from reportlab.lib import colors
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, PageBreak
        from reportlab.lib.units import inch
        
        pdf_buffer = BytesIO()
        pdf = SimpleDocTemplate(pdf_buffer, pagesize=letter)
        elements = []
        
        styles = getSampleStyleSheet()
        title_style = ParagraphStyle(
            'CustomTitle',
            parent=styles['Heading1'],
            fontSize=16,
            textColor=colors.HexColor('#1F2937'),
            spaceAfter=6,
        )
        
        elements.append(Paragraph('Barangay Variety Adoption Report', title_style))
        elements.append(Spacer(1, 0.2*inch))
        
        # Report metadata
        metadata = []
        metadata.append(['Exported:', datetime.now().strftime('%Y-%m-%d %H:%M:%S')])
        if year_f:
            metadata.append(['Year:', year_f])
        if season_f:
            metadata.append(['Season:', dict(SeasonLog.SEASON_CHOICES).get(season_f, season_f)])
        if barangay_f:
            metadata.append(['Barangay Filter:', barangay_f])
        
        if metadata:
            meta_table = Table(metadata)
            meta_table.setStyle(TableStyle([
                ('FONTNAME', (0, 0), (-1, -1), 'Helvetica'),
                ('FONTSIZE', (0, 0), (-1, -1), 9),
                ('TEXTCOLOR', (0, 0), (0, -1), colors.HexColor('#4B5563')),
                ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                ('ROWBACKGROUND', (0, 0), (-1, -1), colors.white),
            ]))
            elements.append(meta_table)
            elements.append(Spacer(1, 0.2*inch))
        
        # Data table
        table_data = [['Barangay', 'Variety', 'Farmers', 'Area (ha)', 'Avg Yield', 'Total Yield']]
        for row in barangay_stats:
            table_data.append([
                row.get('field__barangay', '')[:20],
                row.get('variety__code', ''),
                str(row.get('farmer_count', 0)),
                '{:.2f}'.format(row.get('total_area_ha', 0) or 0),
                '{:.0f}'.format(row.get('avg_yield_sacks', 0) or 0),
                '{:.0f}'.format(row.get('total_yield', 0) or 0),
            ])
        
        data_table = Table(table_data, colWidths=[1.3*inch, 1*inch, 0.8*inch, 1*inch, 1*inch, 1.2*inch])
        data_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#10B981')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, 0), 9),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
            ('BACKGROUND', (0, 1), (-1, -1), colors.beige),
            ('GRID', (0, 0), (-1, -1), 1, colors.HexColor('#E5E7EB')),
            ('FONTSIZE', (0, 1), (-1, -1), 8),
            ('ROWBACKGROUND', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F3F4F6')]),
        ]))
        elements.append(data_table)
        
        pdf.build(elements)
        pdf_buffer.seek(0)
        
        response = HttpResponse(pdf_buffer.read(), content_type='application/pdf')
        filename = 'barangay-variety-stats-{}.pdf'.format(datetime.now().strftime('%Y%m%d_%H%M%S'))
        response['Content-Disposition'] = 'attachment; filename="{}"'.format(filename)
        return response

    # Top varieties overall
    top_varieties = (
        qs.exclude(variety__isnull=True)
        .values('variety__name', 'variety__code')
        .annotate(farmer_count=Count('farmer', distinct=True))
        .order_by('-farmer_count')[:8]
    )

    years    = SeasonLog.objects.values_list(
        'season_year', flat=True).distinct().order_by('-season_year')

    return render(request, 'season_log/barangay_stats.html', {
        'barangay_stats': barangay_stats,
        'top_varieties':  top_varieties,
        'years':          years,
        'year_f':         year_f,
        'season_f':       season_f,
        'barangay_f':     barangay_f,
        'season_choices': SeasonLog.SEASON_CHOICES,
        'role':           profile.role,
    })
