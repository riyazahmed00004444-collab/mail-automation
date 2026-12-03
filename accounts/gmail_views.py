"""
accounts/gmail_views.py — Gmail OAuth connect flow.
"""
import os
import logging
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.shortcuts import redirect
from django.urls import reverse
from django.conf import settings
from google_auth_oauthlib.flow import Flow

logger = logging.getLogger(__name__)

# Allow OAuth over plain HTTP on local dev (never set this in production)
if settings.DEBUG:
    os.environ['OAUTHLIB_INSECURE_TRANSPORT'] = '1'
    os.environ['OAUTHLIB_RELAX_TOKEN_SCOPE'] = '1'


SCOPES = [
    'https://www.googleapis.com/auth/gmail.send',
    'https://www.googleapis.com/auth/gmail.readonly',
    'openid',
    'https://www.googleapis.com/auth/userinfo.email',
]


def _get_redirect_uri(request=None) -> str:
    """Resolve the exact OAuth callback URI for the active host."""
    if request is not None:
        uri = request.build_absolute_uri(reverse('gmail_callback'))
        if not settings.DEBUG and uri.startswith('http://'):
            uri = 'https://' + uri[len('http://'):]
        return uri
    return settings.GOOGLE_OAUTH_REDIRECT_URI


def _build_flow(redirect_uri: str | None = None):
    callback_uri = redirect_uri or settings.GOOGLE_OAUTH_REDIRECT_URI
    return Flow.from_client_config(
        {
            'web': {
                'client_id': settings.GOOGLE_CLIENT_ID,
                'client_secret': settings.GOOGLE_CLIENT_SECRET,
                'auth_uri': 'https://accounts.google.com/o/oauth2/auth',
                'token_uri': 'https://oauth2.googleapis.com/token',
                'redirect_uris': [callback_uri],
            }
        },
        scopes=SCOPES,
        redirect_uri=callback_uri,
    )


@login_required
def gmail_connect(request):
    if not request.user.is_staff:
        messages.error(request, 'Staff access required.')
        return redirect('dashboard')

    redirect_uri = _get_redirect_uri(request)
    flow = _build_flow(redirect_uri=redirect_uri)
    auth_url, state = flow.authorization_url(
        access_type='offline',
        prompt='consent',
        include_granted_scopes='true',
    )
    request.session['gmail_oauth_state'] = state
    request.session['gmail_oauth_redirect_uri'] = redirect_uri
    return redirect(auth_url)


@login_required
def gmail_callback(request):
    if not request.user.is_staff:
        messages.error(request, 'Staff access required.')
        return redirect('dashboard')

    if request.GET.get('error'):
        messages.error(request, f"Gmail authorization cancelled/failed: {request.GET.get('error')}")
        return redirect('settings')

    state = request.session.get('gmail_oauth_state')
    if not state:
        messages.error(request, 'OAuth state missing. Please try again.')
        return redirect('settings')

    redirect_uri = request.session.pop('gmail_oauth_redirect_uri', None) or _get_redirect_uri(request)
    auth_response = request.build_absolute_uri()
    if not settings.DEBUG and auth_response.startswith('http://'):
        auth_response = 'https://' + auth_response[len('http://'):]

    try:
        flow = _build_flow(redirect_uri=redirect_uri)
        flow.fetch_token(
            authorization_response=auth_response,
            state=state,
        )
    except Exception as exc:
        logger.error('Gmail OAuth token exchange failed (redirect_uri=%s): %s', redirect_uri, exc)
        messages.error(request, f'Gmail authorization failed: {exc}')
        return redirect('settings')

    credentials = flow.credentials

    # Get email from the ID token (avoids extra API call & scope issues)
    import requests as http_requests
    token_info = http_requests.get(
        'https://www.googleapis.com/oauth2/v3/userinfo',
        headers={'Authorization': f'Bearer {credentials.token}'}
    ).json()
    email = token_info.get('email', '')

    from sender.models import GmailCredential
    from datetime import timezone as dt_tz

    existing = GmailCredential.objects.filter(email=email).first()
    refresh_token = credentials.refresh_token or (existing.refresh_token if existing else '')

    GmailCredential.objects.update_or_create(
        email=email,
        defaults={
            'access_token': credentials.token,
            'refresh_token': refresh_token,
            'token_expiry': credentials.expiry.replace(tzinfo=dt_tz.utc) if credentials.expiry else None,
            'scopes': ' '.join(credentials.scopes or SCOPES),
            'needs_reauth': False,
        }
    )
    # Ensure get_active() (.first()) always selects the newly connected account
    GmailCredential.objects.exclude(email=email).delete()

    messages.success(request, f'Gmail connected: {email}')
    return redirect('settings')


@login_required
def gmail_disconnect(request):
    if not request.user.is_staff:
        messages.error(request, 'Staff access required.')
        return redirect('dashboard')

    from sender.models import GmailCredential
    GmailCredential.objects.all().delete()
    messages.success(request, 'Gmail disconnected.')
    return redirect('settings')
