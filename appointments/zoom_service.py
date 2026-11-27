"""Zoom Server-to-Server OAuth integration — token fetch + meeting creation."""
import requests
from django.conf import settings


class ZoomAPIError(Exception):
    pass


def _get_access_token():
    response = requests.post(
        'https://zoom.us/oauth/token',
        params={'grant_type': 'account_credentials', 'account_id': settings.ZOOM_ACCOUNT_ID},
        auth=(settings.ZOOM_CLIENT_ID, settings.ZOOM_CLIENT_SECRET),
        timeout=10,
    )
    if response.status_code != 200:
        raise ZoomAPIError(f'Failed to obtain Zoom access token: {response.text}')
    return response.json()['access_token']


def create_meeting(topic, start_time, duration_minutes, timezone='Africa/Cairo'):
    """
    start_time: local wall-clock string 'YYYY-MM-DDTHH:MM:SS' with no UTC offset —
    Zoom interprets it as local time in `timezone` rather than converting it.
    """
    access_token = _get_access_token()
    response = requests.post(
        'https://api.zoom.us/v2/users/me/meetings',
        headers={'Authorization': f'Bearer {access_token}'},
        json={
            'topic': topic,
            'type': 2,  # scheduled meeting
            'start_time': start_time,
            'duration': duration_minutes,
            'timezone': timezone,
            'settings': {
                'join_before_host': True,
                'waiting_room': False,
            },
        },
        timeout=10,
    )
    if response.status_code not in (200, 201):
        raise ZoomAPIError(f'Failed to create Zoom meeting: {response.text}')
    return response.json()
