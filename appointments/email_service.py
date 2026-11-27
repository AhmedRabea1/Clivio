"""Online-consultation confirmation email — HTML with plain-text fallback."""
import logging

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string

logger = logging.getLogger(__name__)

CLINIC_NAME = 'REVE Dermatology & Aesthetics'


def send_online_consultation_email(patient_email, patient_name, doctor_name,
                                    start_local, end_local, join_url, password):
    """
    start_local / end_local: timezone-aware datetimes already localized to Africa/Cairo.
    Best-effort — returns True/False and never raises, so a mail failure doesn't
    block the API response (the meeting has already been created in Zoom).
    """
    subject = f'Your Online Consultation – {doctor_name}'
    time_range = (
        f"{start_local.strftime('%A, %B %-d')} at "
        f"{start_local.strftime('%I:%M %p').lstrip('0')} – "
        f"{end_local.strftime('%I:%M %p').lstrip('0')}"
    )

    context = {
        'patient_name': patient_name,
        'doctor_name': doctor_name,
        'time_range': time_range,
        'join_url': join_url,
        'password': password,
        'clinic_name': CLINIC_NAME,
    }
    html_body = render_to_string('emails/online_consultation.html', context)
    text_body = (
        f'Hi {patient_name},\n\n'
        f'Your online consultation with {doctor_name} is confirmed for {time_range}.\n\n'
        f'Join the meeting: {join_url}\n'
        f'Meeting password: {password}\n\n'
        f'— {CLINIC_NAME}'
    )

    try:
        email = EmailMultiAlternatives(
            subject=subject,
            body=text_body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[patient_email],
        )
        email.attach_alternative(html_body, 'text/html')
        email.send(fail_silently=False)
        return True
    except Exception:
        logger.exception('Failed to send online consultation email to %s', patient_email)
        return False
