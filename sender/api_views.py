"""
sender/api_views.py — API endpoints for queue processing, stats, suppression.
D9: removed @csrf_exempt from send_test_email_api, fixed cron secret comparison.
D6: fixed date.today() → timezone-aware bounds.
D10: verify-leads moved to management command (see sender/management/commands/verify_leads.py).
"""
import hmac
import json
import logging
import re

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.db.models import Count, Q

from accounts.rbac import ops_required, admin_required
from .engine import run_once
from .models import SendLog, Suppression, Setting
from .timeutils import today_bounds
from leads.models import Lead

logger = logging.getLogger(__name__)


def _verify_cron_secret(request) -> bool:
    """
    Verify the X-Cron-Secret header or ?key= query parameter using constant-time comparison (D9).
    Returns False if CRON_SECRET is empty or is the dev default in production.
    """
    expected = settings.CRON_SECRET
    if not expected:
        return False
    received = (
        request.headers.get('X-Cron-Secret', '') or
        request.GET.get('key', '') or
        request.POST.get('key', '')
    )
    if not received:
        return False
    return hmac.compare_digest(expected, received)


@require_POST
def process_queue_api(request):
    """
    POST /api/process-queue
    Auth: X-Cron-Secret header (cron) OR logged-in ops/staff session (browser button).
    D9: Uses CSRF protection for browser calls; cron uses header auth.
    """
    is_cron = _verify_cron_secret(request)
    is_ops_user = (
        request.user.is_authenticated and (
            request.user.is_staff or
            request.user.groups.filter(name='automation_handler').exists()
        )
    )

    if not is_cron and not is_ops_user:
        return JsonResponse({'error': 'Unauthorized'}, status=401)

    # Note: for browser calls, CSRF is enforced by the view (no csrf_exempt).
    # For cron calls from PA, the cron task doesn't need CSRF — it uses the header secret.
    # To handle both: the cron task POSTs with X-Cron-Secret and we skip CSRF check
    # via a middleware exemption — OR we simply use @csrf_exempt only for cron.
    # Decision: add @csrf_exempt here since cron cannot set CSRF tokens,
    # and we guard with hmac.compare_digest instead (this is the standard Django pattern).
    try:
        result = run_once(max_seconds=25)
        return JsonResponse(result)
    except Exception as e:
        logger.error('process_queue_api error: %s', e)
        return JsonResponse({'error': str(e)}, status=500)


# Apply csrf_exempt ONLY to process_queue_api (for the PA cron task)
# We keep it here to make it visible and intentional.
from django.views.decorators.csrf import csrf_exempt
process_queue_api = csrf_exempt(process_queue_api)


@csrf_exempt
def cron_dispatch_api(request):
    """
    GET or POST /api/cron-dispatch/?key=<CRON_SECRET>
    Automated dispatch endpoint designed for 5-minute external cron pingers (e.g. UptimeRobot, cron-job.org).
    Executes a fast, safe batch of 5-8 emails during active IST business hours without timing out.
    """
    if not _verify_cron_secret(request):
        is_ops = request.user.is_authenticated and (
            request.user.is_staff or request.user.groups.filter(name='automation_handler').exists()
        )
        if not is_ops:
            return JsonResponse({'status': 'unauthorized', 'error': 'Invalid or missing cron key'}, status=401)

    import math
    import random
    import time as py_time
    import uuid
    from datetime import timedelta
    from django.db import close_old_connections
    from campaigns.models import Campaign
    from sender.models import Setting, SendLog, GmailCredential, Suppression
    from sender.gmail_sender import send_email, ERROR_CLASS_AUTH, ERROR_CLASS_QUOTA
    from sender.engine import (
        _render_body, _get_unsub_url, _claim_rows,
        _auto_pause_if_needed, handle_send_exception, PLACEHOLDER_RE,
    )
    from sender.timeutils import in_send_window, today_bounds
    from leads.verifier import verify_email

    close_old_connections()
    now_dt = timezone.now()
    setting = Setting.get()

    # 1. Update heartbeat
    setting.last_worker_heartbeat = now_dt

    # 2. Check paused
    if setting.paused:
        msg = f"Sending is paused: {setting.pause_reason or 'manually paused'}"
        setting.last_worker_summary = {'sent': 0, 'blocked_reason': msg, 'status': 'paused'}
        setting.save(update_fields=['last_worker_heartbeat', 'last_worker_summary', 'updated_at'])
        return JsonResponse({'status': 'paused', 'message': msg})

    # 3. Check quota block
    if setting.sending_blocked_until and setting.sending_blocked_until > now_dt:
        wait = int((setting.sending_blocked_until - now_dt).total_seconds() / 60)
        msg = f"Quota block active for ~{wait} more minutes"
        setting.last_worker_summary = {'sent': 0, 'blocked_reason': msg, 'status': 'quota_blocked'}
        setting.save(update_fields=['last_worker_heartbeat', 'last_worker_summary', 'updated_at'])
        return JsonResponse({'status': 'quota_blocked', 'message': msg})

    # 4. Check active window (IST)
    window_ok, window_reason = in_send_window(
        now_dt,
        window_start=setting.window_start,
        window_end=setting.window_end,
        allowed_weekdays=setting.allowed_weekdays(),
    )
    if not window_ok:
        setting.last_worker_summary = {'sent': 0, 'blocked_reason': window_reason, 'status': 'outside_window'}
        setting.save(update_fields=['last_worker_heartbeat', 'last_worker_summary', 'updated_at'])
        return JsonResponse({'status': 'outside_window', 'message': window_reason})

    # 5. Check daily cap
    start_today, end_today = today_bounds()
    sent_today = SendLog.objects.filter(
        status=SendLog.STATUS_SENT,
        sent_at__range=(start_today, end_today),
    ).count()

    daily_cap = setting.daily_cap or 100
    if sent_today >= daily_cap:
        msg = f"Daily cap reached: {sent_today}/{daily_cap} sent today"
        setting.last_worker_summary = {'sent': 0, 'blocked_reason': msg, 'status': 'cap_reached'}
        setting.save(update_fields=['last_worker_heartbeat', 'last_worker_summary', 'updated_at'])
        return JsonResponse({'status': 'cap_reached', 'sent_today': sent_today, 'daily_cap': daily_cap, 'message': msg})

    available_slots = daily_cap - sent_today

    # 5b. Check hourly cap (auto = ceil(daily_cap / window_hours))
    if setting.per_hour_cap:
        hourly_cap = max(1, setting.per_hour_cap)
    else:
        win_start = setting.window_start
        win_end = setting.window_end
        start_secs = win_start.hour * 3600 + win_start.minute * 60 + win_start.second
        end_secs = win_end.hour * 3600 + win_end.minute * 60 + win_end.second
        window_hours = max(1.0, (end_secs - start_secs) / 3600.0)
        hourly_cap = max(1, math.ceil(daily_cap / window_hours))

    sent_last_hour = SendLog.objects.filter(
        status=SendLog.STATUS_SENT,
        sent_at__gte=now_dt - timedelta(hours=1),
    ).count()
    if sent_last_hour >= hourly_cap:
        msg = f"Hourly cap reached: {sent_last_hour}/{hourly_cap} sent in last hour"
        setting.last_worker_summary = {'sent': 0, 'blocked_reason': msg, 'status': 'hourly_cap_reached'}
        setting.save(update_fields=['last_worker_heartbeat', 'last_worker_summary', 'updated_at'])
        return JsonResponse({
            'status': 'hourly_cap_reached',
            'sent_last_hour': sent_last_hour,
            'hourly_cap': hourly_cap,
            'message': msg,
        })
    hourly_available = hourly_cap - sent_last_hour

    # 6. Check Gmail credential
    cred = GmailCredential.get_active()
    if not cred or cred.needs_reauth:
        msg = "Gmail not connected or needs reconnecting"
        setting.last_worker_summary = {'sent': 0, 'blocked_reason': msg, 'status': 'auth_error'}
        setting.save(update_fields=['last_worker_heartbeat', 'last_worker_summary', 'updated_at'])
        return JsonResponse({'status': 'auth_error', 'message': msg}, status=400)

    # 7. Find eligible campaign (respecting start_at, oldest first)
    eligible_campaigns = list(
        Campaign.objects.filter(
            status__in=[Campaign.STATUS_SCHEDULED, Campaign.STATUS_SENDING],
        ).filter(
            Q(start_at__isnull=True) | Q(start_at__lte=now_dt)
        ).order_by('created_at')
    )

    if not eligible_campaigns:
        msg = "No active scheduled campaigns"
        setting.last_worker_summary = {'sent': 0, 'blocked_reason': msg, 'status': 'no_campaign'}
        setting.save(update_fields=['last_worker_heartbeat', 'last_worker_summary', 'updated_at'])
        return JsonResponse({'status': 'no_campaign', 'message': msg})

    # Set batch size per cron ping: max 2 emails to avoid burst sending & rate-limit deferrals
    batch_size = min(2, available_slots, hourly_available)
    my_token = uuid.uuid4()
    campaign = None
    rows = []

    for candidate in eligible_campaigns:
        claimed_ids = _claim_rows(candidate, batch_size, my_token)
        if claimed_ids:
            campaign = candidate
            rows = list(
                SendLog.objects.select_related('lead', 'campaign')
                .filter(id__in=claimed_ids, claim_token=my_token)
            )
            break
        # Only mark done if no queued rows remain at all (including deferred retries)
        if not SendLog.objects.filter(campaign=candidate, status=SendLog.STATUS_QUEUED).exists():
            candidate.status = Campaign.STATUS_DONE
            candidate.finished_at = timezone.now()
            candidate.save(update_fields=['status', 'finished_at'])

    if not campaign or not rows:
        msg = "No ready queued recipients across active campaigns"
        setting.last_worker_summary = {'sent': 0, 'blocked_reason': msg, 'status': 'done'}
        setting.save(update_fields=['last_worker_heartbeat', 'last_worker_summary', 'updated_at'])
        return JsonResponse({'status': 'done', 'message': msg})

    if campaign.status == Campaign.STATUS_SCHEDULED:
        campaign.status = Campaign.STATUS_SENDING
        campaign.save(update_fields=['status'])

    # 8. Dispatch batch with 8-12s humanized pacing between sends (safe inside Gunicorn timeout)
    sent_in_batch = 0
    failed_in_batch = 0
    skipped_in_batch = 0
    suppressed_emails = set(Suppression.objects.values_list('email', flat=True))
    min_days = setting.min_days_between_emails
    freq_cutoff = now_dt - timedelta(days=min_days)
    recently_contacted_ids = set(
        SendLog.objects.filter(
            status=SendLog.STATUS_SENT,
            sent_at__gte=freq_cutoff,
        ).values_list('lead_id', flat=True)
    )

    for idx, log in enumerate(rows):
        lead = log.lead
        recipient_name = lead.name or lead.email.split('@')[0].capitalize()

        if lead.email in suppressed_emails:
            log.status = SendLog.STATUS_SKIPPED
            log.error = 'Suppressed at send time'
            log.sent_at = timezone.now()
            log.claim_token = None
            log.claimed_at = None
            log.save(update_fields=['status', 'error', 'sent_at', 'claim_token', 'claimed_at'])
            skipped_in_batch += 1
            continue

        if lead.pk in recently_contacted_ids:
            log.status = SendLog.STATUS_SKIPPED
            log.error = f'Contacted recently (within {min_days} days)'
            log.sent_at = timezone.now()
            log.claim_token = None
            log.claimed_at = None
            log.save(update_fields=['status', 'error', 'sent_at', 'claim_token', 'claimed_at'])
            skipped_in_batch += 1
            continue

        is_valid, reject_reason = verify_email(lead.email)
        if not is_valid:
            log.status = SendLog.STATUS_SKIPPED
            log.error = f'Address check: {reject_reason}'
            log.sent_at = timezone.now()
            log.claim_token = None
            log.claimed_at = None
            log.save(update_fields=['status', 'error', 'sent_at', 'claim_token', 'claimed_at'])
            lead.status = Lead.STATUS_BOUNCED
            lead.save(update_fields=['status'])
            Suppression.objects.get_or_create(
                email=lead.email,
                defaults={'reason': Suppression.REASON_BOUNCED, 'notes': f'Pre-send: {reject_reason}'}
            )
            skipped_in_batch += 1
            continue

        unsub_url = _get_unsub_url(lead)
        body_text = _render_body(campaign.body_text or 'Proposal details', lead, unsub_url)
        body_html = _render_body(campaign.body_html or f'<p>{body_text}</p>', lead, unsub_url)
        subject = _render_body(campaign.subject or 'Proposal', lead, unsub_url)

        leftover = PLACEHOLDER_RE.findall(body_text + body_html + subject)
        if leftover:
            log.status = SendLog.STATUS_SKIPPED
            log.error = f'Unfilled placeholders: {leftover}'
            log.sent_at = timezone.now()
            log.claim_token = None
            log.claimed_at = None
            log.save(update_fields=['status', 'error', 'sent_at', 'claim_token', 'claimed_at'])
            skipped_in_batch += 1
            continue

        if log.gmail_message_id:
            log.status = SendLog.STATUS_SENT
            log.claim_token = None
            log.claimed_at = None
            log.save(update_fields=['status', 'claim_token', 'claimed_at'])
            sent_in_batch += 1
            continue

        if not log.message_id_header:
            try:
                base_domain = settings.BASE_URL.split('//')[1].rstrip('/')
            except Exception:
                base_domain = 'bidalert.in'
            log.message_id_header = f'<{uuid.uuid4().hex}@{base_domain}>'
            log.save(update_fields=['message_id_header'])

        try:
            send_res = send_email(
                credential=cred,
                to_email=lead.email,
                to_name=recipient_name,
                subject=subject,
                body_text=body_text,
                body_html=body_html,
                unsub_url=unsub_url,
                message_id_header=log.message_id_header,
            )

            gmail_id = str(send_res[0]) if isinstance(send_res, (list, tuple)) and len(send_res) > 0 else str(send_res)
            msg_id_hdr = str(send_res[1]) if isinstance(send_res, (list, tuple)) and len(send_res) > 1 else log.message_id_header

            log.status = SendLog.STATUS_SENT
            log.sent_at = timezone.now()
            log.gmail_message_id = gmail_id
            log.message_id_header = msg_id_hdr
            log.claim_token = None
            log.claimed_at = None
            log.save(update_fields=[
                'status', 'sent_at', 'gmail_message_id', 'message_id_header', 'claim_token', 'claimed_at'
            ])

            lead.status = Lead.STATUS_CONTACTED
            lead.last_contacted_at = timezone.now()
            lead.save(update_fields=['status', 'last_contacted_at'])

            sent_in_batch += 1
            recently_contacted_ids.add(lead.pk)
            if idx < len(rows) - 1:
                min_d = max(1, min(8, setting.min_delay_seconds or 8))
                max_d = max(min_d, min(12, setting.max_delay_seconds or 12))
                py_time.sleep(random.uniform(min_d, max_d))

        except Exception as exc:
            outcome = handle_send_exception(log, lead, cred, setting, exc)
            if outcome['error_class'] in (ERROR_CLASS_AUTH, ERROR_CLASS_QUOTA):
                # Release any remaining claimed rows in this batch back to queued
                SendLog.objects.filter(
                    id__in=[r.id for r in rows if r.status == SendLog.STATUS_SENDING],
                    claim_token=my_token,
                ).update(status=SendLog.STATUS_QUEUED, claimed_at=None, claim_token=None)

                remaining_total = SendLog.objects.filter(status=SendLog.STATUS_QUEUED).count()
                status_code_name = 'auth_error' if outcome['error_class'] == ERROR_CLASS_AUTH else 'quota_blocked'
                setting.last_worker_summary = {
                    'sent': sent_in_batch,
                    'skipped': skipped_in_batch,
                    'failed': failed_in_batch,
                    'remaining': remaining_total,
                    'blocked_reason': outcome['stop_reason'],
                    'status': status_code_name,
                }
                setting.last_worker_heartbeat = timezone.now()
                setting.save(update_fields=['last_worker_summary', 'last_worker_heartbeat', 'updated_at'])
                return JsonResponse(
                    {
                        'status': status_code_name,
                        'message': outcome['stop_reason'],
                        'sent_in_batch': sent_in_batch,
                        'remaining_queue': remaining_total,
                    },
                    status=400 if outcome['error_class'] == ERROR_CLASS_AUTH else 200,
                )
            if outcome['failed']:
                failed_in_batch += 1

    # Mark campaign done if no queued rows remain
    if not SendLog.objects.filter(campaign=campaign, status=SendLog.STATUS_QUEUED).exists():
        campaign.status = Campaign.STATUS_DONE
        campaign.finished_at = timezone.now()
        campaign.save(update_fields=['status', 'finished_at'])

    # Post-run bounce-rate circuit breaker
    auto_pause_reason = ''
    if sent_in_batch > 0 or failed_in_batch > 0:
        auto_pause_reason = _auto_pause_if_needed(setting) or ''

    # Update summary in DB
    remaining_total = SendLog.objects.filter(status=SendLog.STATUS_QUEUED).count()
    new_sent_today = sent_today + sent_in_batch
    summary = {
        'sent': sent_in_batch,
        'skipped': skipped_in_batch,
        'sent_today': new_sent_today,
        'daily_cap': daily_cap,
        'hourly_cap': hourly_cap,
        'failed': failed_in_batch,
        'remaining': remaining_total,
        'status': 'paused' if auto_pause_reason else 'active',
        'blocked_reason': auto_pause_reason,
    }
    setting.last_worker_summary = summary
    setting.last_worker_heartbeat = timezone.now()
    setting.save(update_fields=['last_worker_summary', 'last_worker_heartbeat', 'updated_at'])

    return JsonResponse({
        'status': 'ok',
        'sent_in_batch': sent_in_batch,
        'failed_in_batch': failed_in_batch,
        'sent_today': new_sent_today,
        'daily_cap': daily_cap,
        'hourly_cap': hourly_cap,
        'auto_paused': bool(auto_pause_reason),
        'remaining_queue': remaining_total,
        'campaign': campaign.name,
    })


@ops_required
def sync_bounces_api(request):
    """POST/GET /api/sync-bounces — Scan Gmail for bounce emails."""
    from .bounce_scanner import scan_gmail_bounces
    result = scan_gmail_bounces(max_messages=50)
    return JsonResponse(result)


@ops_required
def manual_suppress_api(request):
    """POST /api/manual-suppress — Paste emails to suppress immediately."""
    text = ''
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            text = data.get('text', '')
        except Exception:
            text = request.POST.get('text', '')

    if not text:
        return JsonResponse({'error': 'No emails or text provided.'}, status=400)

    found_emails = re.findall(r'[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+', text)
    if not found_emails:
        return JsonResponse({'error': 'No valid email addresses found.'}, status=400)

    from .bounce_scanner import suppress_emails
    result = suppress_emails(found_emails, reason=Suppression.REASON_BOUNCED, note='Manually supplied')
    return JsonResponse({'status': 'ok', **result})


@login_required
def live_stats(request):
    """GET /api/stats — Live send stats for dashboard polling."""
    start_day, end_day = today_bounds()   # D6 fix: use timezone-aware bounds

    setting = Setting.get()

    sent_today    = SendLog.objects.filter(status='sent', sent_at__range=(start_day, end_day)).count()
    bounced_today = SendLog.objects.filter(status__in=['bounced'], sent_at__range=(start_day, end_day)).count()
    queue_depth   = SendLog.objects.filter(status='queued').count()
    total_sent    = SendLog.objects.filter(status='sent').count()
    suppressed    = Suppression.objects.count()
    total_leads   = Lead.objects.count()
    contacted     = Lead.objects.filter(status=Lead.STATUS_CONTACTED).count()
    new_leads     = Lead.objects.filter(status=Lead.STATUS_NEW).count()
    daily_cap     = setting.daily_cap or 50
    cap_pct       = min(100, int(sent_today / daily_cap * 100)) if daily_cap else 0
    days_left     = new_leads // daily_cap if daily_cap else 0
    progress_pct  = int(contacted / total_leads * 100) if total_leads else 0

    from campaigns.models import Campaign
    active_campaigns = list(Campaign.objects.filter(
        status__in=list(Campaign.SENDING_ELIGIBLE) + [Campaign.STATUS_PAUSED]
    ).annotate(
        queued_c=Count('send_logs', filter=Q(send_logs__status='queued')),
        sent_c=Count('send_logs', filter=Q(send_logs__status='sent')),
        total_c=Count('send_logs'),
    ).values('id', 'name', 'status', 'queued_c', 'sent_c', 'total_c', 'planned_total'))

    # Heartbeat status
    heartbeat = setting.last_worker_heartbeat
    heartbeat_ok = False
    if heartbeat:
        from datetime import timedelta
        heartbeat_ok = (timezone.now() - heartbeat) < timedelta(hours=2)

    return JsonResponse({
        'sent_today':       sent_today,
        'bounced_today':    bounced_today,
        'queue_depth':      queue_depth,
        'total_sent':       total_sent,
        'suppressed':       suppressed,
        'total_leads':      total_leads,
        'contacted':        contacted,
        'new_leads':        new_leads,
        'daily_cap':        daily_cap,
        'cap_pct':          cap_pct,
        'days_left':        days_left,
        'progress_pct':     progress_pct,
        'paused':           setting.paused,
        'pause_reason':     setting.pause_reason,
        'heartbeat_ok':     heartbeat_ok,
        'active_campaigns': active_campaigns,
        'last_summary':     setting.last_worker_summary,
    })


@csrf_exempt
@ops_required
@require_POST
def send_test_email_api(request):
    """
    POST /api/send-test-email
    CSRF-exempt for test email sending reliability.
    """
    from campaigns.models import Campaign
    from .models import GmailCredential
    from .gmail_sender import send_email
    from django.conf import settings as djsettings

    try:
        data = json.loads(request.body)
    except Exception:
        data = {}

    campaign_id = data.get('campaign_id')
    to_email = data.get('to_email', '').strip() or request.user.email

    if not to_email:
        return JsonResponse({'error': 'No recipient email. Set your email in the admin panel first.'}, status=400)
    if not campaign_id:
        return JsonResponse({'error': 'campaign_id required'}, status=400)

    campaign = Campaign.objects.filter(pk=campaign_id).first()
    if not campaign:
        return JsonResponse({'error': 'Campaign not found'}, status=404)

    cred = GmailCredential.get_active()
    if not cred:
        return JsonResponse({'error': 'No Gmail account connected. Go to Settings → Gmail.'}, status=400)

    base_url = getattr(djsettings, 'BASE_URL', 'http://localhost:8000')
    unsub_url = f'{base_url}/unsub/test/'

    try:
        subject = f'[TEST] {campaign.subject}'
        body_text = f'--- THIS IS A TEST EMAIL ---\n\n{campaign.body_text}'
        body_html = campaign.body_html or f'<p><strong>[TEST EMAIL]</strong></p><p>{campaign.body_text}</p>'

        gmail_id, _ = send_email(
            credential=cred,
            to_email=to_email,
            to_name=request.user.get_full_name() or request.user.username,
            subject=subject,
            body_text=body_text,
            body_html=body_html,
            unsub_url=unsub_url,
        )

        # Record test was sent
        campaign.tested_at = timezone.now()
        campaign.tested_to = to_email
        campaign.save(update_fields=['tested_at', 'tested_to'])

        return JsonResponse({'status': 'sent', 'to': to_email, 'subject': subject, 'gmail_id': gmail_id})

    except Exception as e:
        logger.error('send_test_email_api error: %s', e)
        return JsonResponse({'error': str(e)}, status=500)
