from datetime import datetime, timedelta
from contextvars import ContextVar

from django.db import models as django_models
from django.db.models import Q

_current_request = ContextVar('_current_request', default=None)
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from django.db import transaction

from .models import (
    Reservation, Patient, ReservationAttachment, Invoice, InvoicePayment,
    DermaFaceMapping, DermaFaceMappingZone, DermaFaceMappingZoneService, DermaFaceMappingLine,
    DermaBodyMapping, DermaBodyMappingZone, DermaBodyMappingZoneService, DermaBodyMappingLine,
    ZoneDefinition, BodyZoneDefinition, PatientPulsePackage, PatientAreaPackage,
    ReservationGeneralServicePrice,
)
from .serializers import (
    PublicReservationCreateSerializer, ReservationSerializer, ReservationUpdateSerializer,
    PatientSerializer, PatientCreateSerializer, ReservationCreateSerializer,
    ReservationAttachmentSerializer, DermaFaceMappingSerializer, DermaBodyMappingSerializer,
    OnlineReservationSerializer,
)


def _name_mobile_search_q(search, prefix=''):
    """
    Requires every whitespace-separated word in `search` to match somewhere in
    first_name/last_name/mobile_number (optionally via a related-field lookup prefix,
    e.g. 'patient'), regardless of which field each word falls in. This makes a full-name
    search like "Mohamed Tarek" match even though "Mohamed" is the first_name and "Tarek"
    is the last_name — a plain OR-per-field search would miss it since neither field
    alone contains the full string.
    """
    p = f'{prefix}__' if prefix else ''
    q = Q()
    for word in search.split():
        q &= (
            Q(**{f'{p}first_name__icontains': word}) |
            Q(**{f'{p}last_name__icontains': word}) |
            Q(**{f'{p}mobile_number__icontains': word})
        )
    return q


# ─── Patient helpers ──────────────────────────────────────────────────────────

def _set_patient_packages(patient, packages_data):
    from accounts.models import PulsePackage, AreaPackage
    from decimal import Decimal

    for item in packages_data:
        pkg_type   = item.get('type')
        package_id = item.get('package_id')

        if pkg_type == 1:
            package = PulsePackage.objects.filter(pk=package_id).first()
            if not package:
                continue
            # Skip if already assigned
            if PatientPulsePackage.objects.filter(patient=patient, package=package).exists():
                continue
            PatientPulsePackage.objects.create(
                patient=patient,
                package=package,
                total_pulses=package.pulses,
                remaining_pulses=package.pulses,
            )
            patient.pulse_packages.add(package)
            Invoice.objects.create(
                patient=patient,
                subtotal=package.price,
                total=package.price,
                paid_amount=Decimal('0'),
                status=Invoice.Status.PENDING,
            )

        elif pkg_type == 2:
            package = AreaPackage.objects.filter(pk=package_id).first()
            if not package:
                continue
            if PatientAreaPackage.objects.filter(patient=patient, package=package).exists():
                continue
            PatientAreaPackage.objects.create(
                patient=patient,
                package=package,
            )
            patient.area_packages.add(package)
            Invoice.objects.create(
                patient=patient,
                subtotal=package.price,
                total=package.price,
                paid_amount=Decimal('0'),
                status=Invoice.Status.PENDING,
            )


# ─── Patient endpoints ─────────────────────────────────────────────────────────

@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def api_patients(request):
    """
    GET  /api/patients?search=name_or_mobile  — list patients
    POST /api/patients                         — create patient
    """
    if request.method == 'GET':
        qs = Patient.objects.all().order_by('-created_at')
        search     = request.query_params.get('search', '').strip()
        doctor_id  = request.query_params.get('doctor_id', '').strip()
        service_id = request.query_params.get('service_id', '').strip()
        if search:
            qs = qs.filter(_name_mobile_search_q(search))
        if doctor_id:
            qs = qs.filter(reservations__doctor__user__pk=doctor_id).distinct()
        if service_id:
            qs = qs.filter(
                Q(reservations__derma_mappings__zones__zone_services__service_id=service_id) |
                Q(reservations__body_mappings__zones__zone_services__service_id=service_id)
            ).distinct()
        paginator = PageNumberPagination()
        paginator.page_size = int(request.query_params.get('page_size', 10))
        page = paginator.paginate_queryset(qs, request)
        return paginator.get_paginated_response(PatientSerializer(page, many=True).data)

    mobile = request.data.get('mobile_number', '').strip()
    is_for_self = str(request.data.get('is_for_self', True)).lower() not in ('false', '0', 'no')

    if is_for_self:
        if Patient.objects.filter(mobile_number=mobile, is_primary=True).exists():
            return Response({'message': 'This number already exists.'}, status=status.HTTP_400_BAD_REQUEST)
        serializer = PatientCreateSerializer(data=request.data)
        if serializer.is_valid():
            patient = serializer.save(is_primary=True, created_by=request.user)
            Patient.objects.filter(
                mobile_number=mobile, is_primary=False, primary_patient__isnull=True
            ).update(primary_patient=patient)
            if 'packages' in request.data:
                _set_patient_packages(patient, request.data['packages'])
            return Response(PatientSerializer(patient).data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    # Family member
    first_name = request.data.get('first_name', '').strip()
    last_name = request.data.get('last_name', '').strip()
    existing = Patient.objects.filter(
        mobile_number=mobile, is_primary=False,
        first_name__iexact=first_name, last_name__iexact=last_name,
    ).first()
    if existing:
        return Response({'message': 'This number already exists.'}, status=status.HTTP_400_BAD_REQUEST)
    primary = Patient.objects.filter(mobile_number=mobile, is_primary=True).first()
    serializer = PatientCreateSerializer(data=request.data)
    if serializer.is_valid():
        patient = serializer.save(is_primary=False, primary_patient=primary, created_by=request.user)
        if 'packages' in request.data:
            _set_patient_packages(patient, request.data['packages'])
        return Response(PatientSerializer(patient).data, status=status.HTTP_201_CREATED)
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['GET', 'PATCH', 'DELETE'])
@permission_classes([IsAuthenticated])
def api_patient_detail(request, pk):
    """
    GET    /api/patients/:id
    PATCH  /api/patients/:id
    DELETE /api/patients/:id
    """
    try:
        patient = Patient.objects.get(pk=pk)
    except Patient.DoesNotExist:
        return Response({'error': 'Patient not found.'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        return Response(PatientSerializer(patient).data)

    if request.method == 'DELETE':
        patient.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    mobile = request.data.get('mobile_number', '').strip()
    if mobile and mobile != patient.mobile_number:
        if Patient.objects.filter(mobile_number=mobile).exclude(pk=pk).exists():
            return Response({'message': 'This number already exists.'}, status=status.HTTP_400_BAD_REQUEST)

    serializer = PatientCreateSerializer(patient, data=request.data, partial=True)
    if serializer.is_valid():
        serializer.save()
        if 'packages' in request.data:
            _set_patient_packages(patient, request.data['packages'])
        return Response(PatientSerializer(patient).data)
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


# ─── Reservation endpoints ────────────────────────────────────────────────────

@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def api_reservations(request):
    """
    GET  /api/reservations  — list all reservations
    POST /api/reservations  — create reservation by patient id
    """
    if request.method == 'GET':
        sort_order   = request.query_params.get('sort', 'asc').strip().lower()
        order_fields = ['date_of_visit', 'slot']
        if sort_order == 'desc':
            order_fields = [f'-{field}' for field in order_fields]

        qs = Reservation.objects.select_related(
            'patient', 'branch', 'doctor__user'
        ).order_by(*order_fields)

        search        = request.query_params.get('search', '').strip()
        branch_name   = request.query_params.get('branch_name', '').strip()
        doctor_name   = request.query_params.get('doctor_name', '').strip()
        doctor_id     = request.query_params.get('doctor_id', '').strip()
        date_of_visit = request.query_params.get('date_of_visit', '').strip()
        res_status    = request.query_params.get('status', '').strip()

        if search:
            qs = qs.filter(_name_mobile_search_q(search, prefix='patient'))
        if branch_name:
            qs = qs.filter(branch__name__icontains=branch_name)
        if doctor_name:
            qs = qs.filter(doctor__user__name__icontains=doctor_name)
        if doctor_id:
            qs = qs.filter(doctor__user__pk=doctor_id)
        patient_id = request.query_params.get('patient_id', '').strip()
        if patient_id:
            qs = qs.filter(patient__pk=patient_id)
        if date_of_visit:
            qs = qs.filter(date_of_visit=date_of_visit)
        is_doctor = hasattr(request.user, 'doctor_profile')
        if res_status:
            qs = qs.filter(status=res_status)
        elif is_doctor:
            qs = qs.exclude(status=Reservation.Status.CANCELED)

        paginator = PageNumberPagination()
        paginator.page_size = 10
        page = paginator.paginate_queryset(qs, request)

        # Appointment number = position of this reservation among all of the doctor's
        # non-canceled reservations that day, ordered by slot. Computed independently of
        # this request's own filters (search/patient_id/etc.) so it reflects the doctor's
        # true daily queue position, not just where it falls within the filtered results.
        doctor_date_pairs = {(r.doctor_id, r.date_of_visit) for r in page if r.doctor_id}
        appointment_numbers = {}
        for doctor_id, visit_date in doctor_date_pairs:
            day_ids = Reservation.objects.filter(
                doctor_id=doctor_id, date_of_visit=visit_date,
            ).exclude(status=Reservation.Status.CANCELED).order_by('slot', 'created_at').values_list('id', flat=True)
            for position, res_id in enumerate(day_ids, start=1):
                appointment_numbers[res_id] = position

        # must_pay = patient has any unpaid (pending/partial) invoice anywhere, whether tied
        # to a reservation or a patient-level package invoice — not just this reservation.
        patient_ids = {r.patient_id for r in page}
        unpaid_patient_ids = set()
        unpaid_pairs = Invoice.objects.filter(
            status__in=[Invoice.Status.PENDING, Invoice.Status.PARTIAL],
        ).filter(
            Q(reservation__patient_id__in=patient_ids) | Q(patient_id__in=patient_ids)
        ).values_list('reservation__patient_id', 'patient_id')
        for res_patient_id, direct_patient_id in unpaid_pairs:
            unpaid_patient_ids.add(res_patient_id or direct_patient_id)

        return paginator.get_paginated_response(
            ReservationSerializer(page, many=True, context={
                'appointment_numbers': appointment_numbers,
                'unpaid_patient_ids':  unpaid_patient_ids,
            }).data
        )

    serializer = ReservationCreateSerializer(data=request.data)
    if serializer.is_valid():
        reservation = serializer.save()
        data = ReservationSerializer(reservation).data
        if reservation.is_online:
            data['online_meeting'] = _create_online_meeting_for_reservation(
                reservation, request.data.get('patient_email', '')
            )
        return Response(data, status=status.HTTP_201_CREATED)
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['GET', 'PATCH', 'DELETE'])
@permission_classes([IsAuthenticated])
def api_reservation_detail(request, pk):
    """
    GET    /api/reservations/:id — get reservation by id
    PATCH  /api/reservations/:id — update reservation fields or status
    DELETE /api/reservations/:id — delete reservation by id
    """
    try:
        reservation = Reservation.objects.select_related('patient', 'branch', 'doctor__user').get(pk=pk)
    except Reservation.DoesNotExist:
        return Response({'error': 'Reservation not found.'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        return Response(ReservationSerializer(reservation).data)

    if request.method == 'DELETE':
        reservation.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    serializer = ReservationUpdateSerializer(data=request.data)
    if serializer.is_valid():
        reservation = serializer.save(reservation)
        return Response(ReservationSerializer(reservation).data)
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def api_book_reservation(request):
    serializer = PublicReservationCreateSerializer(data=request.data)
    if serializer.is_valid():
        reservation = serializer.save()
        data = ReservationSerializer(reservation).data
        if reservation.is_online:
            data['online_meeting'] = _create_online_meeting_for_reservation(
                reservation, request.data.get('patient_email', '')
            )
        return Response(data, status=status.HTTP_201_CREATED)
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


# ─── Slot generation helper ───────────────────────────────────────────────────

PYTHON_TO_MODEL_DAY = {5: 0, 6: 1, 0: 2, 1: 3, 2: 4, 3: 5, 4: 6}


def _get_slots_for_doctor(doctor_id, branch_id, visit_date, interval):
    """Returns list of {time, available} dicts for a doctor on a given date."""
    from branches.models import DoctorSchedule

    model_day = PYTHON_TO_MODEL_DAY[visit_date.weekday()]
    schedules = DoctorSchedule.objects.filter(
        user__pk=doctor_id, branch_id=branch_id, day=model_day,
    )
    if not schedules.exists():
        return []

    all_slots = set()
    for schedule in schedules:
        current = datetime.combine(visit_date, schedule.from_time)
        end     = datetime.combine(visit_date, schedule.to_time)
        while current < end:
            all_slots.add(current.time())
            current += timedelta(minutes=interval)

    booked = set(
        Reservation.objects.filter(
            doctor__user__pk=doctor_id,
            branch_id=branch_id,
            date_of_visit=visit_date,
            slot__isnull=False,
        ).exclude(status=Reservation.Status.CANCELED).values_list('slot', flat=True)
    )

    return [
        {'time': t.strftime('%H:%M'), 'available': t not in booked}
        for t in sorted(all_slots)
    ]


# ─── Public slots endpoint ─────────────────────────────────────────────────────

@api_view(['GET'])
@permission_classes([AllowAny])
def api_public_slots(request):
    """
    GET /api/public/slots?doctor_id=1&branch_id=1&date=2026-04-25
    Returns all slots for the doctor on that day, with availability.
    """
    doctor_id  = request.query_params.get('doctor_id')
    branch_id  = request.query_params.get('branch_id')
    date_str   = request.query_params.get('date')

    if not all([doctor_id, branch_id, date_str]):
        return Response(
            {'error': 'doctor_id, branch_id and date are required.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        visit_date = datetime.strptime(date_str, '%Y-%m-%d').date()
    except ValueError:
        return Response({'error': 'Invalid date format. Use YYYY-MM-DD.'}, status=status.HTTP_400_BAD_REQUEST)

    from branches.models import DoctorSchedule
    from accounts.models import Doctor, Configuration

    # day index: Monday=0 in Python but our model uses 0=Saturday
    # Python weekday(): Mon=0..Sun=6 → map to our scheme: Sat=0,Sun=1,Mon=2,Tue=3,Wed=4,Thu=5,Fri=6
    PYTHON_TO_MODEL_DAY = {5: 0, 6: 1, 0: 2, 1: 3, 2: 4, 3: 5, 4: 6}
    model_day = PYTHON_TO_MODEL_DAY[visit_date.weekday()]

    # Get doctor's schedule for this branch + day
    schedules = DoctorSchedule.objects.filter(
        user__pk=doctor_id,
        branch_id=branch_id,
        day=model_day,
    )

    if not schedules.exists():
        return Response({
            'date': date_str,
            'slot_interval': None,
            'slots': [],
            'message': 'Doctor has no schedule on this day.',
        })

    # Get slot interval from configuration
    config = Configuration.objects.first()
    interval = config.slot_interval if config else 30

    # Generate all possible slots from all schedule entries for this day
    all_slots = set()
    for schedule in schedules:
        current = datetime.combine(visit_date, schedule.from_time)
        end     = datetime.combine(visit_date, schedule.to_time)
        while current < end:
            all_slots.add(current.time())
            current += timedelta(minutes=interval)

    # Get already booked slots
    booked = set(
        Reservation.objects.filter(
            doctor__user__pk=doctor_id,
            branch_id=branch_id,
            date_of_visit=visit_date,
            slot__isnull=False,
        ).exclude(status=Reservation.Status.CANCELED).values_list('slot', flat=True)
    )

    slots = [
        {
            'time': t.strftime('%H:%M'),
            'available': t not in booked,
        }
        for t in sorted(all_slots)
    ]

    return Response({
        'date': date_str,
        'slot_interval': interval,
        'slots': slots,
    })


def _create_online_meeting_for_reservation(reservation, patient_email):
    """
    Best-effort: creates the Zoom meeting and emails the join link for an online
    reservation. Never raises — a Zoom/email failure must not undo the reservation,
    which has already been saved by the time this runs.
    """
    import pytz
    from accounts.models import Configuration
    from .zoom_service import create_meeting, ZoomAPIError
    from .email_service import send_online_consultation_email

    config = Configuration.objects.first()
    duration_minutes = config.slot_interval if config else 30

    start_naive = datetime.combine(reservation.date_of_visit, reservation.slot)
    end_naive   = start_naive + timedelta(minutes=duration_minutes)

    cairo_tz    = pytz.timezone('Africa/Cairo')
    start_local = cairo_tz.localize(start_naive)
    end_local   = cairo_tz.localize(end_naive)

    doctor_name  = reservation.doctor.user.name
    patient_name = reservation.patient.full_name

    try:
        meeting = create_meeting(
            topic=f'Online Consultation – {doctor_name} / {patient_name}',
            start_time=start_naive.strftime('%Y-%m-%dT%H:%M:%S'),
            duration_minutes=duration_minutes,
        )
    except ZoomAPIError as e:
        return {'meeting_created': False, 'error': str(e)}

    result = {
        'meeting_created': True,
        'join_url': meeting.get('join_url'),
        'password': meeting.get('password'),
    }

    reservation.zoom_meeting_id = str(meeting.get('id') or '')
    reservation.zoom_join_url   = result['join_url'] or ''
    reservation.zoom_password   = result['password'] or ''
    reservation.save(update_fields=['zoom_meeting_id', 'zoom_join_url', 'zoom_password'])

    result['email_sent'] = bool(patient_email) and send_online_consultation_email(
        patient_email=patient_email,
        patient_name=patient_name,
        doctor_name=doctor_name,
        start_local=start_local,
        end_local=end_local,
        join_url=result['join_url'],
        password=result['password'],
    )
    return result


@api_view(['POST'])
@permission_classes([AllowAny])
def api_public_book_reservation(request):
    """
    POST /api/public/reservations
    Creates a reservation. Creates patient if mobile_number is new, otherwise reuses existing patient.
    """
    serializer = PublicReservationCreateSerializer(data=request.data)
    if serializer.is_valid():
        reservation = serializer.save()
        data = ReservationSerializer(reservation).data
        if reservation.is_online:
            data['online_meeting'] = _create_online_meeting_for_reservation(
                reservation, request.data.get('patient_email', '')
            )
        return Response(data, status=status.HTTP_201_CREATED)
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
@permission_classes([AllowAny])
def api_online_reservation(request):
    """
    POST /api/reservations/online/
    Creates a Zoom meeting for an online consultation and emails the patient the join link.
    """
    import pytz
    from .zoom_service import create_meeting, ZoomAPIError
    from .email_service import send_online_consultation_email

    serializer = OnlineReservationSerializer(data=request.data)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    data = serializer.validated_data
    cairo_tz = pytz.timezone('Africa/Cairo')
    start_local = cairo_tz.localize(data['start_dt'])
    end_local   = cairo_tz.localize(data['end_dt'])
    duration_minutes = int((end_local - start_local).total_seconds() // 60)

    topic = f"Online Consultation – {data['doctor_name']} / {data['patient_name']}"

    try:
        meeting = create_meeting(
            topic=topic,
            start_time=data['start_datetime'],
            duration_minutes=duration_minutes,
        )
    except ZoomAPIError as e:
        return Response({'error': str(e)}, status=status.HTTP_502_BAD_GATEWAY)

    result = {
        'meeting_id':     str(meeting.get('id')),
        'join_url':       meeting.get('join_url'),
        'password':       meeting.get('password'),
        'start_datetime': data['start_datetime'],
        'end_datetime':   data['end_datetime'],
    }

    email_sent = send_online_consultation_email(
        patient_email=data['patient_email'],
        patient_name=data['patient_name'],
        doctor_name=data['doctor_name'],
        start_local=start_local,
        end_local=end_local,
        join_url=result['join_url'],
        password=result['password'],
    )
    if not email_sent:
        result['warning'] = 'Meeting created, but the confirmation email could not be sent.'

    return Response(result, status=status.HTTP_201_CREATED)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def api_public_availability(request):
    """
    GET /api/public/availability
        ?date=2026-04-25          → all branches with their doctors and slots
        ?date=&branch_id=1        → doctors in that branch with slots
        ?date=&branch_id=1&doctor_id=8 → slots for that doctor on that branch
    date defaults to today.
    """
    from datetime import date as date_cls
    from branches.models import Branch, UserBranchAssignment
    from accounts.models import Doctor, Configuration

    date_str  = request.query_params.get('date', '').strip()
    branch_id = request.query_params.get('branch_id', '').strip()
    doctor_id = request.query_params.get('doctor_id', '').strip()

    if date_str:
        try:
            visit_date = datetime.strptime(date_str, '%Y-%m-%d').date()
        except ValueError:
            return Response({'error': 'Invalid date format. Use YYYY-MM-DD.'}, status=status.HTTP_400_BAD_REQUEST)
    else:
        visit_date = date_cls.today()

    config   = Configuration.objects.first()
    interval = config.slot_interval if config else 30
    date_out = visit_date.strftime('%Y-%m-%d')

    # ── Case 3: date + branch + doctor → just slots ───────────────────────────
    if branch_id and doctor_id:
        slots = _get_slots_for_doctor(doctor_id, branch_id, visit_date, interval)
        return Response({
            'date':         date_out,
            'slot_interval': interval,
            'slots':        slots,
        })

    # ── Case 2: date + branch → doctors with slots ────────────────────────────
    if branch_id:
        try:
            branch = Branch.objects.get(pk=branch_id, is_active=True)
        except Branch.DoesNotExist:
            return Response({'error': 'Branch not found.'}, status=status.HTTP_404_NOT_FOUND)

        doctor_ids = UserBranchAssignment.objects.filter(
            branch=branch, user__is_active=True, user__role='doctor'
        ).values_list('user_id', flat=True)

        doctors_data = []
        for doc in Doctor.objects.filter(user_id__in=doctor_ids).select_related('user'):
            slots = _get_slots_for_doctor(doc.user.pk, branch_id, visit_date, interval)
            if slots:
                doctors_data.append({
                    'id':       doc.user.pk,
                    'name':     doc.user.name,
                    'specialty': doc.specialty,
                    'slots':    slots,
                })

        return Response({
            'date':   date_out,
            'branch': {'id': branch.pk, 'name': branch.name},
            'doctors': doctors_data,
        })

    # ── Case 1: date only → all branches with doctors and slots ──────────────
    branches_data = []
    for branch in Branch.objects.filter(is_active=True):
        doctor_ids = UserBranchAssignment.objects.filter(
            branch=branch, user__is_active=True, user__role='doctor'
        ).values_list('user_id', flat=True)

        doctors_data = []
        for doc in Doctor.objects.filter(user_id__in=doctor_ids).select_related('user'):
            slots = _get_slots_for_doctor(doc.user.pk, branch.pk, visit_date, interval)
            if slots:
                doctors_data.append({
                    'id':        doc.user.pk,
                    'name':      doc.user.name,
                    'specialty': doc.specialty,
                    'slots':     slots,
                })

        branches_data.append({
            'id':      branch.pk,
            'name':    branch.name,
            'doctors': doctors_data,
        })

    return Response({
        'date':     date_out,
        'branches': branches_data,
    })


# ─── Reservation Attachments ──────────────────────────────────────────────────

@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def api_reservation_attachments(request, pk):
    try:
        reservation = Reservation.objects.get(pk=pk)
    except Reservation.DoesNotExist:
        return Response({'error': 'Reservation not found.'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        attachments = reservation.attachments.all()
        return Response(ReservationAttachmentSerializer(attachments, many=True, context={'request': request}).data)

    if 'file' not in request.FILES:
        return Response({'error': 'No file provided.'}, status=status.HTTP_400_BAD_REQUEST)

    files = request.FILES.getlist('file')

    oversized = [f.name for f in files if f.size > 10 * 1024 * 1024]
    if oversized:
        return Response(
            {'error': f'File size must not exceed 10 MB: {", ".join(oversized)}'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    attachments = [
        ReservationAttachment.objects.create(
            reservation=reservation,
            file=f,
            uploaded_by=request.user,
        )
        for f in files
    ]
    return Response(
        ReservationAttachmentSerializer(attachments, many=True, context={'request': request}).data,
        status=status.HTTP_201_CREATED,
    )


@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
def api_reservation_attachment_detail(request, pk):
    try:
        attachment = ReservationAttachment.objects.get(pk=pk)
    except ReservationAttachment.DoesNotExist:
        return Response({'error': 'Attachment not found.'}, status=status.HTTP_404_NOT_FOUND)

    attachment.file.delete(save=False)
    attachment.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


# ─── Prescription PDF ─────────────────────────────────────────────────────────

def _generate_invoice_pdf(doctor_name, patient_name, items, subtotal, discount, total, clinic_name, logo_url, paid_amount=None, remaining=None, previous_invoices=None, payments=None):
    from io import BytesIO
    from datetime import date
    from decimal import Decimal
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import cm
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.colors import HexColor
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, HRFlowable
    from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT

    PRIMARY = HexColor('#2563EB')
    GRAY    = HexColor('#6B7280')
    LIGHT   = HexColor('#F3F4F6')
    BORDER  = HexColor('#E5E7EB')
    GREEN   = HexColor('#16A34A')

    buffer = BytesIO()
    doc    = SimpleDocTemplate(buffer, pagesize=A4,
                               rightMargin=2.5*cm, leftMargin=2.5*cm,
                               topMargin=2*cm, bottomMargin=2*cm)
    styles = getSampleStyleSheet()
    story  = []

    # ── Logo ──────────────────────────────────────────────────────────────────
    if logo_url:
        try:
            import urllib.request
            from reportlab.platypus import Image as RLImage
            img_bytes = BytesIO(urllib.request.urlopen(logo_url, timeout=5).read())
            logo = RLImage(img_bytes, width=5*cm, height=2.5*cm, kind='proportional')
            logo.hAlign = 'CENTER'
            story.append(logo)
            story.append(Spacer(1, 0.3*cm))
        except Exception:
            pass

    # ── Header ─────────────────────────────────────────────────────────────────
    if clinic_name:
        story.append(Paragraph(clinic_name, ParagraphStyle(
            'Clinic', fontSize=15, textColor=GRAY, fontName='Helvetica-Bold',
            alignment=TA_CENTER, spaceAfter=4,
        )))
    story.append(Paragraph('Invoice', ParagraphStyle(
        'Title', fontSize=20, textColor=PRIMARY, fontName='Helvetica-Bold',
        alignment=TA_CENTER, spaceAfter=6,
    )))
    story.append(HRFlowable(width='100%', thickness=2, color=PRIMARY, spaceAfter=12))

    # ── Info ───────────────────────────────────────────────────────────────────
    today = date.today().strftime('%d %B %Y')
    L = ParagraphStyle('L', parent=styles['Normal'], fontSize=11, alignment=TA_LEFT)
    R = ParagraphStyle('R', parent=styles['Normal'], fontSize=11, alignment=TA_RIGHT)
    info = Table([
        [Paragraph(f'<b>Doctor:</b>  {doctor_name}', L),  Paragraph(f'<b>Date:</b>  {today}', R)],
        [Paragraph(f'<b>Patient:</b>  {patient_name}', L), Paragraph('', R)],
    ], colWidths=[9*cm, 8.5*cm])
    info.setStyle(TableStyle([
        ('BACKGROUND',    (0,0), (-1,-1), LIGHT),
        ('BOX',           (0,0), (-1,-1), 0.5, BORDER),
        ('INNERGRID',     (0,0), (-1,-1), 0.25, BORDER),
        ('LEFTPADDING',   (0,0), (-1,-1), 10),
        ('RIGHTPADDING',  (0,0), (-1,-1), 10),
        ('TOPPADDING',    (0,0), (-1,-1), 8),
        ('BOTTOMPADDING', (0,0), (-1,-1), 8),
    ]))
    story.append(info)
    story.append(Spacer(1, 0.6*cm))

    # ── Services table ─────────────────────────────────────────────────────────
    story.append(Paragraph('Services', ParagraphStyle(
        'Sec', fontSize=14, textColor=PRIMARY, fontName='Helvetica-Bold', spaceAfter=8,
    )))

    HDR = ParagraphStyle('HDR', parent=styles['Normal'], fontSize=10, fontName='Helvetica-Bold', textColor=HexColor('#FFFFFF'))
    CEL = ParagraphStyle('CEL', parent=styles['Normal'], fontSize=10)
    RCEL = ParagraphStyle('RCEL', parent=styles['Normal'], fontSize=10, alignment=TA_RIGHT)

    rows = [[
        Paragraph('Service / Item', HDR),
        Paragraph('Detail',         HDR),
        Paragraph('Unit Price',     HDR),
        Paragraph('Total',          HDR),
    ]]
    for item in items:
        rows.append([
            Paragraph(item.get('name', ''), CEL),
            Paragraph(item.get('detail', ''), CEL),
            Paragraph(item.get('unit_price', ''), RCEL),
            Paragraph(item.get('total', ''), RCEL),
        ])

    tbl = Table(rows, colWidths=[7*cm, 3.5*cm, 3*cm, 3*cm])
    tbl.setStyle(TableStyle([
        ('BACKGROUND',    (0,0), (-1,0),  PRIMARY),
        ('BACKGROUND',    (0,1), (-1,-1), HexColor('#FFFFFF')),
        ('ROWBACKGROUNDS',(0,1), (-1,-1), [HexColor('#FFFFFF'), LIGHT]),
        ('BOX',           (0,0), (-1,-1), 0.5, BORDER),
        ('INNERGRID',     (0,0), (-1,-1), 0.25, BORDER),
        ('LEFTPADDING',   (0,0), (-1,-1), 8),
        ('RIGHTPADDING',  (0,0), (-1,-1), 8),
        ('TOPPADDING',    (0,0), (-1,-1), 6),
        ('BOTTOMPADDING', (0,0), (-1,-1), 6),
    ]))
    story.append(tbl)
    story.append(Spacer(1, 0.4*cm))

    # ── Totals ─────────────────────────────────────────────────────────────────
    totals_data = [[Paragraph('<b>Subtotal</b>', L), Paragraph(f'{subtotal}', RCEL)]]
    if discount:
        totals_data.append([Paragraph('<b>Discount</b>', ParagraphStyle('D', parent=styles['Normal'], fontSize=11, textColor=GREEN)), Paragraph(f'- {discount}', ParagraphStyle('DR', parent=styles['Normal'], fontSize=11, alignment=TA_RIGHT, textColor=GREEN))])
    totals_data.append([Paragraph('<b>Total</b>', ParagraphStyle('T', parent=styles['Normal'], fontSize=13, fontName='Helvetica-Bold', textColor=PRIMARY)), Paragraph(f'<b>{total}</b>', ParagraphStyle('TR', parent=styles['Normal'], fontSize=13, fontName='Helvetica-Bold', alignment=TA_RIGHT, textColor=PRIMARY))])
    if payments:
        for p in payments:
            label = f'Paid ({p["payment_type_label"]})'
            totals_data.append([Paragraph(f'<b>{label}</b>', ParagraphStyle('P', parent=styles['Normal'], fontSize=11, textColor=GREEN)), Paragraph(f'{p["amount"]}', ParagraphStyle('PR', parent=styles['Normal'], fontSize=11, alignment=TA_RIGHT, textColor=GREEN))])
    elif paid_amount is not None:
        totals_data.append([Paragraph('<b>Paid</b>', ParagraphStyle('P', parent=styles['Normal'], fontSize=11, textColor=GREEN)), Paragraph(f'{paid_amount}', ParagraphStyle('PR', parent=styles['Normal'], fontSize=11, alignment=TA_RIGHT, textColor=GREEN))])
    if remaining is not None:
        RED = HexColor('#DC2626')
        totals_data.append([Paragraph('<b>Remaining</b>', ParagraphStyle('Rm', parent=styles['Normal'], fontSize=11, textColor=RED)), Paragraph(f'{remaining}', ParagraphStyle('RmR', parent=styles['Normal'], fontSize=11, alignment=TA_RIGHT, textColor=RED))])

    totals_tbl = Table(totals_data, colWidths=[13*cm, 3.5*cm])
    totals_tbl.setStyle(TableStyle([
        ('ALIGN',         (1,0), (1,-1), 'RIGHT'),
        ('LINEABOVE',     (0,-1), (-1,-1), 1, PRIMARY),
        ('TOPPADDING',    (0,0), (-1,-1), 6),
        ('BOTTOMPADDING', (0,0), (-1,-1), 6),
    ]))
    story.append(totals_tbl)

    # ── Previous invoices summary ──────────────────────────────────────────────
    if previous_invoices:
        story.append(Spacer(1, 0.6*cm))
        story.append(Paragraph('Previous Outstanding Invoices', ParagraphStyle(
            'PrevSec', fontSize=12, textColor=PRIMARY, fontName='Helvetica-Bold', spaceAfter=6,
        )))
        prev_rows = [[Paragraph(h, ParagraphStyle('PH', parent=styles['Normal'], fontSize=9, fontName='Helvetica-Bold', textColor=HexColor('#FFFFFF'))) for h in ['Invoice Date', 'Total', 'Paid', 'Remaining']]]
        for p in previous_invoices:
            prev_rows.append([
                Paragraph(p['date'], CEL),
                Paragraph(p['total'], RCEL),
                Paragraph(p['paid'], RCEL),
                Paragraph(p['remaining'], RCEL),
            ])
        prev_tbl = Table(prev_rows, colWidths=[5*cm, 3.5*cm, 3*cm, 3*cm])
        prev_tbl.setStyle(TableStyle([
            ('BACKGROUND',    (0,0), (-1,0),  HexColor('#6B7280')),
            ('ROWBACKGROUNDS',(0,1), (-1,-1), [HexColor('#FFFFFF'), LIGHT]),
            ('BOX',           (0,0), (-1,-1), 0.5, BORDER),
            ('INNERGRID',     (0,0), (-1,-1), 0.25, BORDER),
            ('LEFTPADDING',   (0,0), (-1,-1), 8),
            ('RIGHTPADDING',  (0,0), (-1,-1), 8),
            ('TOPPADDING',    (0,0), (-1,-1), 5),
            ('BOTTOMPADDING', (0,0), (-1,-1), 5),
        ]))
        story.append(prev_tbl)

    doc.build(story)
    buffer.seek(0)
    return buffer.getvalue()


def _generate_prescription_from_template(patient_name, medicines):
    from io import BytesIO
    from datetime import date
    from django.conf import settings
    from reportlab.pdfgen import canvas
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    import arabic_reshaper
    from bidi.algorithm import get_display

    template_path = settings.MEDIA_ROOT / 'attachments' / 'rosheta.png'
    if not template_path.exists():
        return None

    # Register Arabic font
    font_path = settings.MEDIA_ROOT / 'arabic.ttf'
    if font_path.exists():
        pdfmetrics.registerFont(TTFont('Arabic', str(font_path)))
        arabic_font = 'Arabic'
    else:
        arabic_font = 'Helvetica'

    def render_text(text):
        try:
            reshaped = arabic_reshaper.reshape(text)
            return get_display(reshaped)
        except Exception:
            return text

    buffer = BytesIO()
    w, h   = A4
    c      = canvas.Canvas(buffer, pagesize=A4)

    c.drawImage(str(template_path), 0, 0, width=w, height=h)

    c.setFont(arabic_font, 11)
    c.setFillColorRGB(0, 0, 0)

    # Patient name next to الاسم field
    c.drawString(160, 753, render_text(patient_name))

    # Date next to التاريخ field
    c.drawString(160, 733, date.today().strftime('%d/%m/%Y'))

    # Medicines below R/
    y = 618
    for med in medicines:
        text = render_text(med.get('description', ''))
        c.drawString(70, y, text)
        y -= 22
        if y < 100:
            break

    c.save()
    buffer.seek(0)
    return buffer.getvalue()


def _generate_prescription_pdf(doctor_name, patient_name, patient_age, medicines, clinic_name, logo_url):
    """
    Uses the clinic's own prescription letterhead PDF (PRESCRIPTION_TEMPLATE_PATH) as
    the page background when one is configured, filling in its patient name/age/date
    blanks and listing medicines below its RX/ line. Falls back to fully generating
    the PDF from scratch (logo + clinic name drawn in) when no template is set —
    existing behavior, unchanged.
    """
    import os
    from django.conf import settings

    template_path = getattr(settings, 'PRESCRIPTION_TEMPLATE_PATH', '')
    if template_path and os.path.isfile(template_path):
        return _overlay_prescription_onto_template(patient_name, patient_age, medicines, template_path)
    return _generate_prescription_pdf_default(doctor_name, patient_name, medicines, clinic_name, logo_url)


def _overlay_prescription_onto_template(patient_name, patient_age, medicines, template_path):
    """
    Draws directly onto the clinic's real letterhead page (via PyMuPDF) instead of
    generating a separate PDF and merging it in — merging two independently-built
    PDFs (previously via pypdf) corrupted embedded font glyph tables whenever both
    pages used non-Latin1 fonts, causing Arabic text to render as blank boxes.
    Drawing onto the same page object avoids that entirely.

    Coordinates below are measured against this clinic's actual template layout
    (PATIENT NAME / AGE / DATE line, and the RX/ line) — they're specific to this
    one template, not a generic layout.
    """
    import fitz
    from datetime import date
    from django.conf import settings
    import arabic_reshaper
    from bidi.algorithm import get_display

    def has_arabic(text):
        return any('؀' <= ch <= 'ۿ' for ch in text)

    def render_text(text):
        text = str(text)
        if not has_arabic(text):
            return text
        try:
            return get_display(arabic_reshaper.reshape(text))
        except Exception:
            return text

    doc = fitz.open(template_path)
    page = doc[0]

    latin_font_path    = settings.MEDIA_ROOT / 'montserrat.ttf'
    arabic_font_path   = settings.MEDIA_ROOT / 'alexandria.ttf'
    latin_font_name    = 'latinfont'
    arabic_font_name   = 'arabicfont'
    if latin_font_path.exists():
        page.insert_font(fontname=latin_font_name, fontfile=str(latin_font_path))
    else:
        latin_font_name = 'helv'  # PyMuPDF's built-in Helvetica
    if arabic_font_path.exists():
        page.insert_font(fontname=arabic_font_name, fontfile=str(arabic_font_path))
    else:
        arabic_font_name = latin_font_name

    def draw(point, text, fontsize=11):
        text = str(text)
        font = arabic_font_name if has_arabic(text) else latin_font_name
        page.insert_text(point, render_text(text), fontsize=fontsize, fontname=font, color=(0, 0, 0))

    # ── Fill in the PATIENT NAME / AGE / DATE blanks ──────────────────────────
    draw((136, 150), patient_name, fontsize=11)
    if patient_age is not None:
        draw((281, 150), f'{patient_age}', fontsize=11)
    draw((489, 150), date.today().strftime('%d/%m/%Y'), fontsize=11)

    # ── Medicines, listed below the RX/ line ──────────────────────────────────
    y = 235
    line_height = 24
    for i, med in enumerate(medicines, 1):
        draw((70, y), f'{i}. {med.get("description", "")}', fontsize=12)
        y += line_height
        if y > page.rect.height - 100:
            break

    pdf_bytes = doc.write()
    doc.close()
    return pdf_bytes


def _generate_prescription_pdf_default(doctor_name, patient_name, medicines, clinic_name, logo_url):
    from io import BytesIO
    from datetime import date
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import cm
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.colors import HexColor
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, HRFlowable
    from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT

    PRIMARY = HexColor('#2563EB')
    GRAY    = HexColor('#6B7280')
    LIGHT   = HexColor('#F3F4F6')
    BORDER  = HexColor('#E5E7EB')

    buffer = BytesIO()
    doc    = SimpleDocTemplate(
        buffer, pagesize=A4,
        rightMargin=2.5*cm, leftMargin=2.5*cm,
        topMargin=2*cm, bottomMargin=2*cm,
    )
    styles = getSampleStyleSheet()
    story  = []

    # ── Logo ──────────────────────────────────────────────────────────────────
    if logo_url:
        try:
            import urllib.request
            from reportlab.platypus import Image as RLImage
            img_bytes = BytesIO(urllib.request.urlopen(logo_url, timeout=5).read())
            logo = RLImage(img_bytes, width=5*cm, height=2.5*cm, kind='proportional')
            logo.hAlign = 'CENTER'
            story.append(logo)
            story.append(Spacer(1, 0.3*cm))
        except Exception:
            pass

    # ── Brand header ──────────────────────────────────────────────────────────
    if clinic_name:
        story.append(Paragraph(clinic_name, ParagraphStyle(
            'Sub', fontSize=15, textColor=GRAY, fontName='Helvetica-Bold',
            alignment=TA_CENTER, spaceAfter=6,
        )))
    story.append(HRFlowable(width='100%', thickness=2, color=PRIMARY, spaceAfter=14))

    # ── Info table ────────────────────────────────────────────────────────────
    today      = date.today().strftime('%d %B %Y')
    L = ParagraphStyle('L', parent=styles['Normal'], fontSize=11, alignment=TA_LEFT)
    R = ParagraphStyle('R', parent=styles['Normal'], fontSize=11, alignment=TA_RIGHT)
    info = Table([
        [Paragraph(f'<b>Doctor:</b>  {doctor_name}',  L), Paragraph(f'<b>Date:</b>  {today}', R)],
        [Paragraph(f'<b>Patient:</b>  {patient_name}', L), Paragraph('', R)],
    ], colWidths=[9*cm, 8.5*cm])
    info.setStyle(TableStyle([
        ('BACKGROUND',   (0,0), (-1,-1), LIGHT),
        ('BOX',          (0,0), (-1,-1), 0.5, BORDER),
        ('INNERGRID',    (0,0), (-1,-1), 0.25, BORDER),
        ('LEFTPADDING',  (0,0), (-1,-1), 10),
        ('RIGHTPADDING', (0,0), (-1,-1), 10),
        ('TOPPADDING',   (0,0), (-1,-1), 8),
        ('BOTTOMPADDING',(0,0), (-1,-1), 8),
    ]))
    story.append(info)
    story.append(Spacer(1, 0.6*cm))

    # ── Prescription title ────────────────────────────────────────────────────
    story.append(Paragraph('&#8478;  Prescription', ParagraphStyle(
        'Rx', fontSize=17, textColor=PRIMARY,
        fontName='Helvetica-Bold', spaceAfter=12,
    )))

    # ── Medicines ─────────────────────────────────────────────────────────────
    med_style = ParagraphStyle('Med', parent=styles['Normal'], fontSize=12, leftIndent=8, spaceAfter=10)
    for i, med in enumerate(medicines, 1):
        story.append(Paragraph(f'<b>{i}.</b>  {med.get("description", "")}', med_style))

    doc.build(story)
    buffer.seek(0)
    return buffer.getvalue()


def _upload_pdf_to_cloudinary(pdf_bytes, folder, public_id):
    import os
    from django.conf import settings
    save_dir = os.path.join(settings.MEDIA_ROOT, folder)
    os.makedirs(save_dir, exist_ok=True)
    file_path = os.path.join(save_dir, public_id)
    with open(file_path, 'wb') as f:
        f.write(pdf_bytes)
    relative = f'{folder}/{public_id}'
    request = _current_request.get(None)
    if request:
        return request.build_absolute_uri(f'{settings.MEDIA_URL}{relative}')
    return f'{settings.MEDIA_URL}{relative}'


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def api_reservation_prescription(request, pk):
    from accounts.models import Doctor, Configuration, GeneralService
    from datetime import datetime
    from decimal import Decimal

    _current_request.set(request)

    try:
        reservation = Reservation.objects.select_related('patient', 'branch').get(pk=pk)
    except Reservation.DoesNotExist:
        return Response({'error': 'Reservation not found.'}, status=status.HTTP_404_NOT_FOUND)

    doctor_id     = request.data.get('doctor_id')
    patient_id    = request.data.get('patient_id')
    discount      = request.data.get('discount')
    medicines     = request.data.get('medicines', [])
    used_packages = request.data.get('used_packages', [])
    general_service_ids, general_service_price_map = _parse_general_services(request.data)
    general_service_price = sum(general_service_price_map.values()) if general_service_ids else None

    try:
        doctor = Doctor.objects.select_related('user').get(user__pk=doctor_id)
    except Doctor.DoesNotExist:
        return Response({'error': 'Doctor not found.'}, status=status.HTTP_404_NOT_FOUND)

    try:
        patient = Patient.objects.get(pk=patient_id)
    except Patient.DoesNotExist:
        return Response({'error': 'Patient not found.'}, status=status.HTTP_404_NOT_FOUND)

    # ── Set reservation to finished ───────────────────────────────────────────
    if discount is not None:
        reservation.discount = discount
    if general_service_price is not None:
        reservation.general_service_price = general_service_price
    reservation.status = Reservation.Status.FINISHED
    reservation.save(update_fields=['discount', 'status', 'general_service_price'])
    if general_service_ids:
        reservation.general_services.set(general_service_ids)
        ReservationGeneralServicePrice.objects.filter(reservation=reservation).exclude(
            general_service_id__in=general_service_ids
        ).delete()
        clinic_fees_map = dict(
            GeneralService.objects.filter(pk__in=general_service_ids).values_list('id', 'clinic_fees')
        )
        for gs_id in general_service_ids:
            ReservationGeneralServicePrice.objects.update_or_create(
                reservation=reservation, general_service_id=gs_id,
                defaults={
                    'price':       general_service_price_map.get(gs_id, Decimal('0')),
                    'clinic_fees': clinic_fees_map.get(gs_id),
                },
            )

    # ── Apply package usage ───────────────────────────────────────────────────
    for pkg in used_packages:
        record_id = pkg.get('record_id')
        pkg_type  = pkg.get('type')
        if pkg_type == 1:
            used_pulses = pkg.get('used_pulses', 0)
            try:
                record = PatientPulsePackage.objects.get(pk=record_id, patient=patient)
                record.remaining_pulses = max(0, record.remaining_pulses - used_pulses)
                record.save(update_fields=['remaining_pulses'])
            except PatientPulsePackage.DoesNotExist:
                pass
        elif pkg_type == 2:
            try:
                record = PatientAreaPackage.objects.get(pk=record_id, patient=patient)
                record.is_used = True
                record.save(update_fields=['is_used'])
            except PatientAreaPackage.DoesNotExist:
                pass

    # ── Collect pricing items ─────────────────────────────────────────────────
    pricing_items = []
    for mapping in DermaFaceMapping.objects.filter(reservation_id=pk):
        pricing_items.extend(_collect_mapping_items(mapping, 'face_mapping'))
    for mapping in DermaBodyMapping.objects.filter(reservation_id=pk):
        pricing_items.extend(_collect_mapping_items(mapping, 'body_mapping'))
    for gs in GeneralService.objects.filter(pk__in=general_service_ids):
        gs_price = general_service_price_map.get(gs.id, Decimal('0'))
        pricing_items.append({
            'source': 'general_service', 'zone_label': None, 'service_name': None,
            'line_type': 'general_service', 'name': gs.name,
            'detail': '1 service', 'unit_price': str(gs_price), 'total': str(gs_price),
        })

    subtotal = sum(Decimal(i['total']) for i in pricing_items)
    discount_pct = Decimal(str(discount)) if discount else None
    discount_val = (subtotal * discount_pct / Decimal('100')).quantize(Decimal('0.01')) if discount_pct else None
    total = subtotal - discount_val if discount_val else subtotal

    # ── Create or update invoice (one per reservation) ───────────────────────
    invoice_status = Invoice.Status.FREE if total == Decimal('0') else Invoice.Status.PENDING
    previous_status = Invoice.objects.filter(reservation=reservation).values_list('status', flat=True).first()
    invoice, _ = Invoice.objects.update_or_create(
        reservation=reservation,
        defaults={
            'subtotal': subtotal,
            'discount': discount_val,
            'total':    total,
            'status':   invoice_status,
            'paid_amount': Decimal('0'),
        },
    )

    # ── Free invoices never go through api_invoice_pay, so deduct inventory here ──
    # instead, but only the first time this invoice becomes free (re-saving the
    # same finished reservation must not deduct stock twice).
    if invoice_status == Invoice.Status.FREE and previous_status != Invoice.Status.FREE:
        _run_inventory_decrement(reservation.id)

    # ── Fetch clinic config ───────────────────────────────────────────────────
    # ── Generate & upload prescription PDF (only if medicines provided) ───────
    config      = Configuration.objects.first()
    clinic_name = config.clinic_name if config else ''
    logo_url    = None
    if config and config.logo:
        try:
            logo_url = config.logo.url
        except Exception:
            pass

    timestamp    = datetime.now().strftime('%Y-%m-%d')
    doctor_name  = doctor.user.name
    patient_name = patient.full_name
    patient_age  = None
    if patient.date_of_birth:
        today_date = datetime.now().date()
        dob = patient.date_of_birth
        patient_age = today_date.year - dob.year - ((today_date.month, today_date.day) < (dob.month, dob.day))

    prescription_url = None
    if medicines:
        prescription_pdf = _generate_prescription_pdf(
            doctor_name=doctor_name,
            patient_name=patient_name,
            patient_age=patient_age,
            medicines=medicines,
            clinic_name=clinic_name,
            logo_url=logo_url,
        )
        try:
            prescription_url = _upload_pdf_to_cloudinary(
                prescription_pdf, 'prescriptions', f'prescription_{pk}_{timestamp}.pdf'
            )
            ReservationAttachment.objects.filter(
                reservation=reservation, name__startswith='Prescription_'
            ).delete()
            ReservationAttachment.objects.create(
                reservation=reservation, uploaded_by=request.user,
                url=prescription_url, name=f'Prescription_{timestamp}',
            )
        except Exception:
            pass

    return Response({
        'invoice_id':          invoice.id,
        'invoice_status':      invoice.status,
        'subtotal':            str(subtotal),
        'discount_percentage': str(discount_pct) if discount_pct else None,
        'discount_amount':     str(discount_val) if discount_val else None,
        'total':               str(total),
        'prescription_url':    prescription_url,
    }, status=status.HTTP_201_CREATED)


# ─── Invoices ─────────────────────────────────────────────────────────────────

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def api_invoices(request):
    branch_id        = request.query_params.get('branch_id', '').strip()
    status_filter    = request.query_params.get('status', '').strip()
    search           = request.query_params.get('search', '').strip()
    visit_date       = request.query_params.get('visit_date', '').strip()
    doctor_id        = request.query_params.get('doctor_id', '').strip()
    qs = Invoice.objects.select_related('reservation__patient', 'reservation__branch', 'reservation__doctor__user', 'patient').prefetch_related('reservation__attachments', 'payments')
    if branch_id:
        qs = qs.filter(reservation__branch_id=branch_id)
    if doctor_id:
        qs = qs.filter(reservation__doctor__user__pk=doctor_id)
    if status_filter in (Invoice.Status.PENDING, Invoice.Status.PARTIAL, Invoice.Status.PAID):
        qs = qs.filter(status=status_filter)
    if search:
        qs = qs.filter(
            _name_mobile_search_q(search, prefix='reservation__patient') |
            _name_mobile_search_q(search, prefix='patient')
        )
    if visit_date:
        qs = qs.filter(reservation__date_of_visit=visit_date)
    paginator = PageNumberPagination()
    paginator.page_size = int(request.query_params.get('page_size', 20))
    page = paginator.paginate_queryset(qs, request)

    from decimal import Decimal
    from django.db.models import Sum

    def get_patient_id(inv):
        if inv.reservation:
            return inv.reservation.patient_id
        return inv.patient_id

    # Build previous remaining per patient for pending/partial invoices
    patient_ids = [get_patient_id(inv) for inv in page if get_patient_id(inv)]
    prev_remaining_map = {}
    for inv in page:
        p_id = get_patient_id(inv)
        if not p_id:
            continue
        prev = Invoice.objects.filter(
            status__in=[Invoice.Status.PENDING, Invoice.Status.PARTIAL],
        ).filter(
            django_models.Q(reservation__patient_id=p_id) | django_models.Q(patient_id=p_id)
        ).exclude(pk=inv.pk).aggregate(s=Sum('total'), paid=Sum('paid_amount'))
        total_prev  = prev['s'] or Decimal('0')
        paid_prev   = prev['paid'] or Decimal('0')
        prev_remaining_map[inv.pk] = max(Decimal('0'), total_prev - paid_prev)

    data = [
        {
            'id':                 inv.id,
            'status':             inv.status,
            'subtotal':           str(inv.subtotal),
            'discount':           str(inv.discount) if inv.discount else None,
            'total':              str(inv.total),
            'paid_amount':        str(inv.paid_amount),
            'remaining':          str(inv.remaining),
            'previous_remaining': str(prev_remaining_map.get(inv.pk, Decimal('0'))),
            'created_at':         inv.created_at,
            'type':               'reservation' if inv.reservation_id else 'package',
            'reservation_id':     inv.reservation_id,
            'patient_name':       (inv.reservation.patient.full_name if inv.reservation else (inv.patient.full_name if inv.patient else None)),
            'branch_name':        inv.reservation.branch.name if inv.reservation else None,
            'doctor_name':        inv.reservation.doctor.user.name if inv.reservation and inv.reservation.doctor else None,
            'invoice_url':        inv.reservation.attachments.filter(name__startswith='Invoice_').values_list('url', flat=True).first() if inv.reservation else None,
            'visit_date':         inv.reservation.date_of_visit if inv.reservation else None,
            'payments':           [
                {
                    'amount':              str(p.amount),
                    'payment_type':        p.payment_type,
                    'payment_type_label':  p.get_payment_type_display(),
                    'created_at':          p.created_at,
                }
                for p in inv.payments.all()
            ],
        }
        for inv in page
    ]
    return paginator.get_paginated_response(data)


# ─── Invoice Pay ─────────────────────────────────────────────────────────────

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def api_invoice_pay(request, pk):
    from decimal import Decimal
    from accounts.models import Configuration

    _current_request.set(request)

    try:
        invoice = Invoice.objects.select_related('reservation__patient', 'reservation__branch', 'reservation__doctor__user', 'patient').get(pk=pk)
    except Invoice.DoesNotExist:
        return Response({'error': 'Invoice not found.'}, status=status.HTTP_404_NOT_FOUND)

    if invoice.status == Invoice.Status.PAID:
        return Response({'error': 'Invoice is already paid.'}, status=status.HTTP_400_BAD_REQUEST)

    amount_paid  = request.data.get('amount_paid')
    payment_type = request.data.get('payment_type')

    if amount_paid is None:
        return Response({'error': 'amount_paid is required.'}, status=status.HTTP_400_BAD_REQUEST)
    if payment_type is None:
        return Response({'error': 'payment_type is required. 1=Instapay, 2=Cash, 3=Visa'}, status=status.HTTP_400_BAD_REQUEST)
    if int(payment_type) not in InvoicePayment.PaymentType.values:
        return Response({'error': 'Invalid payment_type. 1=Instapay, 2=Cash, 3=Visa'}, status=status.HTTP_400_BAD_REQUEST)

    is_first_payment = invoice.status == Invoice.Status.PENDING

    new_payment = Decimal(str(amount_paid))
    invoice.paid_amount = min(invoice.total, invoice.paid_amount + new_payment)
    invoice.status      = Invoice.Status.PAID if invoice.paid_amount >= invoice.total else Invoice.Status.PARTIAL
    invoice.save(update_fields=['paid_amount', 'status'])

    InvoicePayment.objects.create(
        invoice=invoice,
        amount=new_payment,
        payment_type=int(payment_type),
    )

    # ── Trigger inventory on the first payment (partial or full), not just full payment ──
    if is_first_payment and invoice.reservation_id:
        _run_inventory_decrement(invoice.reservation_id)

    # ── Generate invoice PDF ──────────────────────────────────────────────────
    config      = Configuration.objects.first()
    clinic_name = config.clinic_name if config else ''
    logo_url    = None
    if config and config.logo:
        try:
            logo_url = config.logo.url
        except Exception:
            pass

    patient_name = invoice.reservation.patient.full_name if invoice.reservation else (invoice.patient.full_name if invoice.patient else '')
    doctor_name  = invoice.reservation.doctor.user.name if invoice.reservation and invoice.reservation.doctor else ''
    timestamp    = datetime.now().strftime('%Y-%m-%d')

    # Build pricing items for current invoice
    pricing_items = []
    if invoice.reservation_id:
        for mapping in DermaFaceMapping.objects.filter(reservation_id=invoice.reservation_id):
            pricing_items.extend(_collect_mapping_items(mapping, 'face_mapping'))
        for mapping in DermaBodyMapping.objects.filter(reservation_id=invoice.reservation_id):
            pricing_items.extend(_collect_mapping_items(mapping, 'body_mapping'))
        gs_prices = list(invoice.reservation.general_service_prices.select_related('general_service'))
        if gs_prices:
            for gsp in gs_prices:
                pricing_items.append({
                    'source': 'general_service', 'zone_label': None, 'service_name': None,
                    'line_type': 'general_service', 'name': gsp.general_service.name,
                    'detail': '1 service', 'unit_price': str(gsp.price), 'total': str(gsp.price),
                })
        else:
            gs_list = list(invoice.reservation.general_services.all())
            if gs_list:
                gs_price = invoice.reservation.general_service_price or Decimal('0')
                gs_names = ', '.join(gs.name for gs in gs_list)
                pricing_items.append({
                    'source': 'general_service', 'zone_label': None, 'service_name': None,
                    'line_type': 'general_service', 'name': gs_names,
                    'detail': '1 service', 'unit_price': str(gs_price), 'total': str(gs_price),
                })

    all_payments = [
        {
            'amount': str(p.amount),
            'payment_type_label': p.get_payment_type_display(),
        }
        for p in invoice.payments.all()
    ]

    invoice_pdf = _generate_invoice_pdf(
        doctor_name=doctor_name,
        patient_name=patient_name,
        items=pricing_items,
        subtotal=str(invoice.subtotal),
        discount=str(invoice.discount) if invoice.discount else None,
        total=str(invoice.total),
        paid_amount=str(invoice.paid_amount),
        remaining=str(invoice.remaining),
        clinic_name=clinic_name,
        logo_url=logo_url,
        payments=all_payments,
    )

    invoice_url = None
    try:
        invoice_url = _upload_pdf_to_cloudinary(
            invoice_pdf, 'invoices', f'invoice_{pk}_{timestamp}.pdf'
        )
        if invoice.reservation:
            ReservationAttachment.objects.filter(reservation=invoice.reservation, name__startswith='Invoice_').delete()
            ReservationAttachment.objects.create(
                reservation=invoice.reservation, uploaded_by=request.user,
                url=invoice_url, name=f'Invoice_{timestamp}',
            )
    except Exception:
        pass

    return Response({
        'invoice_id':     invoice.id,
        'invoice_status': invoice.status,
        'paid_amount':    str(invoice.paid_amount),
        'remaining':      str(invoice.remaining),
        'invoice_url':    invoice_url,
    })


# ─── Invoice Bulk Pay ────────────────────────────────────────────────────────

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def api_invoice_bulk_pay(request):
    from decimal import Decimal

    patient_id  = request.data.get('patient_id')
    amount_paid = request.data.get('amount_paid')

    if not patient_id or amount_paid is None:
        return Response({'error': 'patient_id and amount_paid are required.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        patient = Patient.objects.get(pk=patient_id)
    except Patient.DoesNotExist:
        return Response({'error': 'Patient not found.'}, status=status.HTTP_404_NOT_FOUND)

    budget = Decimal(str(amount_paid))

    # Get all unpaid reservation invoices for this patient, oldest first
    invoices = list(
        Invoice.objects.filter(
            status__in=[Invoice.Status.PENDING, Invoice.Status.PARTIAL],
            reservation__patient=patient,
        ).order_by('created_at')
    )

    results = []
    for inv in invoices:
        if budget <= 0:
            break
        is_first_payment = inv.status == Invoice.Status.PENDING
        owed = inv.remaining
        pay  = min(budget, owed)
        inv.paid_amount += pay
        inv.status = Invoice.Status.PAID if inv.paid_amount >= inv.total else Invoice.Status.PARTIAL
        inv.save(update_fields=['paid_amount', 'status'])
        budget -= pay
        if is_first_payment and inv.reservation_id:
            _run_inventory_decrement(inv.reservation_id)
        results.append({
            'invoice_id':  inv.id,
            'status':      inv.status,
            'paid_amount': str(inv.paid_amount),
            'remaining':   str(inv.remaining),
        })

    return Response({
        'payments':        results,
        'amount_applied':  str(Decimal(str(amount_paid)) - budget),
        'leftover':        str(max(Decimal('0'), budget)),
    })


# ─── Reservation Summary ──────────────────────────────────────────────────────

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def api_reservation_summary(request):
    from datetime import date
    patient_id     = request.query_params.get('patient_id', '').strip()
    reservation_id = request.query_params.get('reservation_id', '').strip()

    if not patient_id or not reservation_id:
        return Response({'error': 'patient_id and reservation_id are required.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        patient = Patient.objects.get(pk=patient_id)
    except Patient.DoesNotExist:
        return Response({'error': 'Patient not found.'}, status=status.HTTP_404_NOT_FOUND)

    try:
        reservation = Reservation.objects.select_related('branch', 'doctor__user').get(pk=reservation_id, patient=patient)
    except Reservation.DoesNotExist:
        return Response({'error': 'Reservation not found.'}, status=status.HTTP_404_NOT_FOUND)

    dob = patient.date_of_birth
    age = None
    if dob:
        today = date.today()
        age   = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))

    attachments = reservation.attachments.all()

    return Response({
        'patient': {
            'id':            patient.id,
            'name':          patient.full_name,
            'age':           age,
            'mobile':        patient.mobile_number,
            'medical_notes': patient.medical_notes or None,
        },
        'reservation': {
            'id':                  reservation.id,
            'status':              reservation.status,
            'date_of_visit':       reservation.date_of_visit,
            'slot':                reservation.slot.strftime('%H:%M') if reservation.slot else None,
            'doctor_name':         reservation.doctor.user.name if reservation.doctor else None,
            'branch_name':         reservation.branch.name,
            'discount':            reservation.discount,
            'general_service_ids': list(reservation.general_services.values_list('id', flat=True)),
            'general_services':    [
                {
                    'general_service_id': gsp.general_service_id,
                    'name':               gsp.general_service.name,
                    'price':              str(gsp.price),
                }
                for gsp in reservation.general_service_prices.select_related('general_service')
            ],
            'invoice_status':      reservation.invoices.values_list('status', flat=True).first(),
        },
        'attachments': ReservationAttachmentSerializer(attachments, many=True, context={'request': request}).data,
    })


# ─── Patient Profile ──────────────────────────────────────────────────────────


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def api_patient_profile(request):
    from datetime import date
    patient_id = request.query_params.get('patient_id', '').strip()

    if not patient_id:
        return Response({'error': 'patient_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        patient = Patient.objects.get(pk=patient_id)
    except Patient.DoesNotExist:
        return Response({'error': 'Patient not found.'}, status=status.HTTP_404_NOT_FOUND)

    dob = patient.date_of_birth
    age = None
    if dob:
        today = date.today()
        age   = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))

    # All attachments across all reservations of this patient
    attachments = ReservationAttachment.objects.filter(
        reservation__patient=patient
    ).order_by('-created_at')

    pulse_records = PatientPulsePackage.objects.select_related('package').filter(patient=patient)
    area_records  = PatientAreaPackage.objects.select_related('package').filter(patient=patient)

    packages = []
    for r in pulse_records:
        packages.append({
            'type':              1,
            'record_id':         r.id,
            'package_id':        r.package.id,
            'description':       r.package.description,
            'total_pulses':      r.total_pulses,
            'remaining_pulses':  r.remaining_pulses,
            'used_pulses':       r.total_pulses - r.remaining_pulses,
            'price':             str(r.package.price),
        })
    for r in area_records:
        packages.append({
            'type':        2,
            'record_id':   r.id,
            'package_id':  r.package.id,
            'name':        r.package.name,
            'description': r.package.description,
            'is_used':     r.is_used,
            'price':       str(r.package.price),
        })

    return Response({
        'patient': {
            'id':            patient.id,
            'name':          patient.full_name,
            'age':           age,
            'mobile':        patient.mobile_number,
            'medical_notes': patient.medical_notes or None,
        },
        'packages':    packages,
        'attachments': ReservationAttachmentSerializer(attachments, many=True, context={'request': request}).data,
    })


# ─── Derma Face Mapping ───────────────────────────────────────────────────────

@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def api_derma_face_mappings(request):
    if request.method == 'GET':
        reservation_id = request.query_params.get('reservation_id', '').strip()
        if not reservation_id:
            return Response({'error': 'reservation_id is required.'}, status=status.HTTP_400_BAD_REQUEST)
        mappings = DermaFaceMapping.objects.filter(
            reservation_id=reservation_id
        ).prefetch_related(
            'zones__zone_services__lines__product',
            'zones__zone_services__lines__machine',
            'zones__zone_services__service',
        )
        return Response(DermaFaceMappingSerializer(mappings, many=True).data)

    # POST — one zone per request, multiple services each with lines
    data           = request.data
    reservation_id = data.get('reservation_id')
    patient_id     = data.get('patient_id')
    mapping_type   = data.get('mapping_type', 'face')
    zone_id        = data.get('zone_id')
    zone_label     = data.get('zone_label', '')
    services_data  = data.get('services', [])

    if not reservation_id or not patient_id:
        return Response({'error': 'reservation_id and patient_id are required.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        reservation = Reservation.objects.get(pk=reservation_id)
    except Reservation.DoesNotExist:
        return Response({'error': 'Reservation not found.'}, status=status.HTTP_404_NOT_FOUND)

    try:
        patient = Patient.objects.get(pk=patient_id)
    except Patient.DoesNotExist:
        return Response({'error': 'Patient not found.'}, status=status.HTTP_404_NOT_FOUND)

    from accounts.models import Service

    with transaction.atomic():
        mapping, _ = DermaFaceMapping.objects.get_or_create(
            reservation=reservation,
            patient=patient,
            mapping_type=mapping_type,
        )

        # If zone_id not provided, auto-generate one beyond existing max
        if not zone_id:
            from django.db.models import Max
            max_id = DermaFaceMappingZone.objects.filter(mapping=mapping).aggregate(Max('zone_id'))['zone_id__max'] or 0
            zone_id = max_id + 1

        # Upsert zone — delete existing zone_services (cascades to lines) then recreate
        existing_zone = DermaFaceMappingZone.objects.filter(mapping=mapping, zone_id=zone_id).first()
        if existing_zone:
            existing_zone.zone_services.all().delete()
            existing_zone.zone_label = zone_label
            existing_zone.save()
            zone = existing_zone
        else:
            zone = DermaFaceMappingZone.objects.create(
                mapping=mapping,
                zone_id=zone_id,
                zone_label=zone_label,
            )

        for svc_data in services_data:
            service_id  = svc_data.get('id')
            service     = Service.objects.filter(pk=service_id).first() if service_id else None
            zone_service = DermaFaceMappingZoneService.objects.create(zone=zone, service=service)

            for line_data in svc_data.get('lines', []):
                DermaFaceMappingLine.objects.create(
                    zone_service=zone_service,
                    line_type=line_data.get('line_type', ''),
                    product_id=line_data.get('product_id'),
                    product_type=line_data.get('product_type', ''),
                    quantity=line_data.get('quantity'),
                    volume_ml=line_data.get('volume_ml'),
                    machine_id=line_data.get('machine_id'),
                    machine_type=line_data.get('machine_type', ''),
                    minutes=line_data.get('minutes'),
                    pulses=line_data.get('pulses'),
                )

    result = DermaFaceMapping.objects.prefetch_related(
        'zones__zone_services__lines__product',
        'zones__zone_services__lines__machine',
        'zones__zone_services__service',
    ).get(pk=mapping.pk)
    return Response(DermaFaceMappingSerializer(result).data, status=status.HTTP_201_CREATED)


@api_view(['GET', 'DELETE'])
@permission_classes([IsAuthenticated])
def api_derma_face_mapping_detail(request, pk):
    try:
        mapping = DermaFaceMapping.objects.prefetch_related(
            'zones__zone_services__lines__product',
            'zones__zone_services__lines__machine',
            'zones__zone_services__service',
        ).get(pk=pk)
    except DermaFaceMapping.DoesNotExist:
        return Response({'error': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        return Response(DermaFaceMappingSerializer(mapping).data)

    mapping.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
def api_derma_face_mapping_line_detail(request, pk):
    try:
        line = DermaFaceMappingLine.objects.get(pk=pk)
    except DermaFaceMappingLine.DoesNotExist:
        return Response({'error': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)

    line.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def api_zone_definitions(request):
    zones = ZoneDefinition.objects.all()
    return Response([{'zone_id': z.zone_id, 'zone_label': z.zone_label} for z in zones])


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def api_body_zone_definitions(request):
    zones = BodyZoneDefinition.objects.all()
    return Response([{'zone_id': z.zone_id, 'zone_label': z.zone_label} for z in zones])


# ─── Derma Body Mapping ───────────────────────────────────────────────────────

@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def api_derma_body_mappings(request):
    if request.method == 'GET':
        reservation_id = request.query_params.get('reservation_id', '').strip()
        if not reservation_id:
            return Response({'error': 'reservation_id is required.'}, status=status.HTTP_400_BAD_REQUEST)
        mappings = DermaBodyMapping.objects.filter(
            reservation_id=reservation_id
        ).prefetch_related(
            'zones__zone_services__lines__product',
            'zones__zone_services__lines__machine',
            'zones__zone_services__service',
        )
        return Response(DermaBodyMappingSerializer(mappings, many=True).data)

    # POST — one zone per request, multiple services each with lines
    data           = request.data
    reservation_id = data.get('reservation_id')
    patient_id     = data.get('patient_id')
    mapping_type   = data.get('mapping_type', 'body')
    zone_id        = data.get('zone_id')
    zone_label     = data.get('zone_label', '')
    services_data  = data.get('services', [])

    if not reservation_id or not patient_id:
        return Response({'error': 'reservation_id and patient_id are required.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        reservation = Reservation.objects.get(pk=reservation_id)
    except Reservation.DoesNotExist:
        return Response({'error': 'Reservation not found.'}, status=status.HTTP_404_NOT_FOUND)

    try:
        patient = Patient.objects.get(pk=patient_id)
    except Patient.DoesNotExist:
        return Response({'error': 'Patient not found.'}, status=status.HTTP_404_NOT_FOUND)

    from accounts.models import Service
    from django.db.models import Max

    with transaction.atomic():
        mapping, _ = DermaBodyMapping.objects.get_or_create(
            reservation=reservation,
            patient=patient,
            mapping_type=mapping_type,
        )

        if zone_id is None or (isinstance(zone_id, int) and zone_id < 0):
            max_id = DermaBodyMappingZone.objects.filter(mapping=mapping).aggregate(Max('zone_id'))['zone_id__max'] or 0
            zone_id = max(max_id, 5) + 1  # body has 5 standard zones

        existing_zone = DermaBodyMappingZone.objects.filter(mapping=mapping, zone_id=zone_id).first()
        if existing_zone:
            existing_zone.zone_services.all().delete()
            existing_zone.zone_label = zone_label
            existing_zone.save()
            zone = existing_zone
        else:
            zone = DermaBodyMappingZone.objects.create(
                mapping=mapping,
                zone_id=zone_id,
                zone_label=zone_label,
            )

        for svc_data in services_data:
            service_id   = svc_data.get('id')
            service      = Service.objects.filter(pk=service_id).first() if service_id else None
            zone_service = DermaBodyMappingZoneService.objects.create(zone=zone, service=service)

            for line_data in svc_data.get('lines', []):
                DermaBodyMappingLine.objects.create(
                    zone_service=zone_service,
                    line_type=line_data.get('line_type', ''),
                    product_id=line_data.get('product_id'),
                    product_type=line_data.get('product_type', ''),
                    quantity=line_data.get('quantity'),
                    volume_ml=line_data.get('volume_ml'),
                    machine_id=line_data.get('machine_id'),
                    machine_type=line_data.get('machine_type', ''),
                    minutes=line_data.get('minutes'),
                    pulses=line_data.get('pulses'),
                )

    result = DermaBodyMapping.objects.prefetch_related(
        'zones__zone_services__lines__product',
        'zones__zone_services__lines__machine',
        'zones__zone_services__service',
    ).get(pk=mapping.pk)
    return Response(DermaBodyMappingSerializer(result).data, status=status.HTTP_201_CREATED)


@api_view(['GET', 'DELETE'])
@permission_classes([IsAuthenticated])
def api_derma_body_mapping_detail(request, pk):
    try:
        mapping = DermaBodyMapping.objects.prefetch_related(
            'zones__zone_services__lines__product',
            'zones__zone_services__lines__machine',
            'zones__zone_services__service',
        ).get(pk=pk)
    except DermaBodyMapping.DoesNotExist:
        return Response({'error': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        return Response(DermaBodyMappingSerializer(mapping).data)

    mapping.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
def api_derma_body_mapping_line_detail(request, pk):
    try:
        line = DermaBodyMappingLine.objects.get(pk=pk)
    except DermaBodyMappingLine.DoesNotExist:
        return Response({'error': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)

    line.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


def _run_inventory_decrement(reservation_id):
    for mapping in DermaFaceMapping.objects.filter(reservation_id=reservation_id):
        for zone in mapping.zones.prefetch_related('zone_services__lines__product'):
            for zs in zone.zone_services.all():
                for line in zs.lines.all():
                    if line.line_type == 'product' or (line.line_type == 'machine' and line.machine_type == 'injectables'):
                        _decrement_product(line)
    for mapping in DermaBodyMapping.objects.filter(reservation_id=reservation_id):
        for zone in mapping.zones.prefetch_related('zone_services__lines__product'):
            for zs in zone.zone_services.all():
                for line in zs.lines.all():
                    if line.line_type == 'product' or (line.line_type == 'machine' and line.machine_type == 'injectables'):
                        _decrement_product(line)


# ─── Reservation Pricing ──────────────────────────────────────────────────────

def _decrement_product(line):
    import math
    from decimal import Decimal

    product = line.product
    if not product:
        return

    if line.product_type == 'syringe':
        qty = line.quantity or 1
        product.quantity = max(0, product.quantity - qty)
        product.save(update_fields=['quantity'])

    elif line.product_type == 'veil':
        if not product.volume or product.volume == 0:
            return
        used_ml    = Decimal(str(line.volume_ml or 0))
        remainder  = product.remainder_ml or Decimal('0')
        vol_per_vial = Decimal(str(product.volume))

        if used_ml <= remainder:
            product.remainder_ml = remainder - used_ml
            product.save(update_fields=['remainder_ml'])
        else:
            still_needed  = used_ml - remainder
            vials_needed  = math.ceil(float(still_needed) / float(vol_per_vial))
            new_remainder = Decimal(str(vials_needed)) * vol_per_vial - still_needed
            product.quantity     = max(0, product.quantity - vials_needed)
            product.remainder_ml = new_remainder
            product.save(update_fields=['quantity', 'remainder_ml'])


def _parse_general_services(data):
    """
    Accepts either the per-service format:
      general_services: [{"general_service_id": 1, "price": 200}, ...]
    or the legacy flat format:
      general_service_ids: [1, 2], general_service_price: 200 (same price applied to each id)
    Returns (ids, price_map) where price_map maps id -> Decimal price.
    """
    from decimal import Decimal

    general_services = data.get('general_services')
    if general_services:
        price_map = {
            int(gs['general_service_id']): Decimal(str(gs.get('price') or 0))
            for gs in general_services
        }
        return list(price_map.keys()), price_map

    ids = [int(gs_id) for gs_id in data.get('general_service_ids', [])]
    flat_price = data.get('general_service_price')
    flat_price = Decimal(str(flat_price)) if flat_price else Decimal('0')
    return ids, {gs_id: flat_price for gs_id in ids}


def _price_line(line):
    from decimal import Decimal, ROUND_HALF_UP

    def dec(v):
        return Decimal(str(v or 0))

    if line.line_type == 'product' or (line.line_type == 'machine' and line.machine_type == 'injectables'):
        product = line.product
        if not product:
            return None
        if line.product_type == 'veil':
            vol   = dec(line.volume_ml)
            total = (product.price * vol).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            return {'detail': f'{line.volume_ml} ml', 'unit_price': str(product.price), 'total': str(total)}
        elif line.product_type == 'syringe':
            qty   = dec(line.quantity or 1)
            total = (product.price * qty).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            return {'detail': f'{line.quantity} syringe(s)', 'unit_price': str(product.price), 'total': str(total)}

    elif line.line_type == 'machine':
        machine = line.machine
        if not machine:
            return None
        if line.machine_type == 'pulses':
            pulses = dec(line.pulses)
            total  = (machine.price * pulses).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            return {'detail': f'{line.pulses} pulses', 'unit_price': str(machine.price), 'total': str(total)}
        elif line.machine_type == 'duration':
            mins  = dec(line.minutes)
            total = (machine.price * mins).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            return {'detail': f'{line.minutes} minutes', 'unit_price': str(machine.price), 'total': str(total)}
        elif line.machine_type == 'sessions':
            return {'detail': '1 session', 'unit_price': str(machine.price), 'total': str(machine.price)}

    return None


def _collect_mapping_items(mapping, source):
    from decimal import Decimal, ROUND_HALF_UP

    items = []
    for zone in mapping.zones.prefetch_related(
        'zone_services__lines__product',
        'zone_services__lines__machine',
        'zone_services__service',
    ).all():
        for zone_service in zone.zone_services.all():
            for line in zone_service.lines.all():
                pricing = _price_line(line)
                if not pricing:
                    continue
                name = (
                    line.product.name if line.product_id else
                    line.machine.name if line.machine_id else ''
                )
                service = zone_service.service

                # Clinic/doctor fee split, driven by the service's clinic_fees percentage
                # (e.g. 90 means 90% of this line's total goes to the clinic, the rest to
                # the doctor). Only computed when the service has one configured.
                clinic_fees_percentage = None
                clinic_fees = None
                doctor_fees = None
                if service and service.clinic_fees is not None:
                    line_total = Decimal(pricing['total'])
                    clinic_fees_percentage = service.clinic_fees
                    clinic_fees = (line_total * clinic_fees_percentage / Decimal('100')).quantize(
                        Decimal('0.01'), rounding=ROUND_HALF_UP
                    )
                    doctor_fees = line_total - clinic_fees

                items.append({
                    'source':                 source,
                    'zone_label':             zone.zone_label,
                    'service_name':           service.name if service else None,
                    'line_type':              line.line_type,
                    'name':                   name,
                    'clinic_fees_percentage': str(clinic_fees_percentage) if clinic_fees_percentage is not None else None,
                    'clinic_fees':            str(clinic_fees) if clinic_fees is not None else None,
                    'doctor_fees':            str(doctor_fees) if doctor_fees is not None else None,
                    **pricing,
                })
    return items


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def api_reservation_pricing(request):
    from decimal import Decimal
    from accounts.models import GeneralService

    reservation_id = request.data.get('reservation_id')
    general_service_ids, general_service_price_map = _parse_general_services(request.data)

    if not reservation_id:
        return Response({'error': 'reservation_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

    items = []

    # Face mapping lines
    for mapping in DermaFaceMapping.objects.filter(reservation_id=reservation_id):
        items.extend(_collect_mapping_items(mapping, 'face_mapping'))

    # Body mapping lines
    for mapping in DermaBodyMapping.objects.filter(reservation_id=reservation_id):
        items.extend(_collect_mapping_items(mapping, 'body_mapping'))

    # Selected general services
    for gs in GeneralService.objects.filter(pk__in=general_service_ids):
        gs_price = general_service_price_map.get(gs.id, Decimal('0'))
        items.append({
            'source':       'general_service',
            'zone_label':   None,
            'service_name': None,
            'line_type':    'general_service',
            'name':         gs.name,
            'clinic_fees':  str(gs.clinic_fees) if gs.clinic_fees else None,
            'detail':       '1 service',
            'unit_price':   str(gs_price),
            'total':        str(gs_price),
        })

    grand_total       = sum((Decimal(i['total']) for i in items), Decimal('0'))
    grand_clinic_fees = sum((Decimal(i['clinic_fees']) for i in items if i.get('clinic_fees') is not None), Decimal('0'))
    grand_doctor_fees = sum((Decimal(i['doctor_fees']) for i in items if i.get('doctor_fees') is not None), Decimal('0'))

    return Response({
        'items':             items,
        'grand_total':       str(grand_total.quantize(Decimal('0.01'))),
        'grand_clinic_fees': str(grand_clinic_fees.quantize(Decimal('0.01'))),
        'grand_doctor_fees': str(grand_doctor_fees.quantize(Decimal('0.01'))),
    })


# ─── Analytics ────────────────────────────────────────────────────────────────

def _analytics_filters(request):
    from datetime import date
    branch_id  = request.query_params.get('branch_id', '').strip()
    start_date = request.query_params.get('start_date', '').strip()
    end_date   = request.query_params.get('end_date', '').strip()
    filters    = {}
    if branch_id:
        filters['branch_id'] = branch_id
    if start_date:
        filters['date_of_visit__gte'] = start_date
    if end_date:
        filters['date_of_visit__lte'] = end_date
    return filters


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def api_analytics_overview(request):
    from django.db.models import Sum, Count
    from decimal import Decimal

    f = _analytics_filters(request)
    reservations = Reservation.objects.filter(**f)

    total_reservations = reservations.count()
    finished           = reservations.filter(status=Reservation.Status.FINISHED).count()
    canceled           = reservations.filter(status=Reservation.Status.CANCELED).count()
    pending            = reservations.filter(status=Reservation.Status.PENDING).count()
    confirmed          = reservations.filter(status=Reservation.Status.CONFIRMED).count()
    arrived            = reservations.filter(status=Reservation.Status.ARRIVED).count()

    invoice_f = {
        k.replace('date_of_visit', 'reservation__date_of_visit').replace('branch_id', 'reservation__branch_id'): v
        for k, v in f.items()
    }

    paid_invoices   = Invoice.objects.filter(status=Invoice.Status.PAID, **invoice_f)
    total_revenue   = paid_invoices.aggregate(t=Sum('total'))['t'] or Decimal('0')
    pending_revenue = Invoice.objects.filter(status=Invoice.Status.PENDING, **invoice_f).aggregate(t=Sum('total'))['t'] or Decimal('0')

    new_patients = Patient.objects.count()

    return Response({
        'total_reservations': total_reservations,
        'finished':           finished,
        'canceled':           canceled,
        'pending':            pending,
        'confirmed':          confirmed,
        'arrived':            arrived,
        'total_revenue':      str(total_revenue.quantize(Decimal('0.01'))),
        'pending_revenue':    str(pending_revenue.quantize(Decimal('0.01'))),
        'total_patients':     new_patients,
    })


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def api_analytics_revenue(request):
    from django.db.models import Sum
    from django.db.models.functions import TruncDate
    from decimal import Decimal

    f = {k.replace('date_of_visit', 'reservation__date_of_visit').replace('branch_id', 'reservation__branch_id'): v
         for k, v in _analytics_filters(request).items()}

    daily = (
        Invoice.objects.filter(status=Invoice.Status.PAID, **f)
        .annotate(day=TruncDate('reservation__date_of_visit'))
        .values('day')
        .annotate(revenue=Sum('total'))
        .order_by('day')
    )

    return Response({
        'data': [{'date': str(r['day']), 'revenue': str(r['revenue'].quantize(Decimal('0.01')))} for r in daily]
    })


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def api_analytics_reservations(request):
    from django.db.models import Count
    from django.db.models.functions import TruncDate

    f = _analytics_filters(request)
    reservations = Reservation.objects.filter(**f)

    by_status = (
        reservations.values('status')
        .annotate(count=Count('id'))
        .order_by('status')
    )

    daily = (
        reservations
        .annotate(day=TruncDate('date_of_visit'))
        .values('day')
        .annotate(count=Count('id'))
        .order_by('day')
    )

    return Response({
        'by_status': [{'status': r['status'], 'count': r['count']} for r in by_status],
        'daily':     [{'date': str(r['day']), 'count': r['count']} for r in daily],
    })


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def api_analytics_doctors(request):
    from django.db.models import Count, Sum

    f = _analytics_filters(request)
    reservations = Reservation.objects.filter(**f)

    doctors = (
        reservations.filter(doctor__isnull=False)
        .values('doctor__user__id', 'doctor__user__name')
        .annotate(total_reservations=Count('id'), finished=Count('id', filter=Q(status=Reservation.Status.FINISHED)))
        .order_by('-total_reservations')[:10]
    )

    return Response({
        'doctors': [
            {
                'doctor_id':          d['doctor__user__id'],
                'doctor_name':        d['doctor__user__name'],
                'total_reservations': d['total_reservations'],
                'finished':           d['finished'],
            }
            for d in doctors
        ]
    })


# ─── Send SMS ─────────────────────────────────────────────────────────────────

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def api_send_sms(request):
    patient_ids = request.data.get('patient_ids', [])
    message     = request.data.get('message', '').strip()

    if not patient_ids or not isinstance(patient_ids, list):
        return Response({'error': 'patient_ids must be a non-empty list.'}, status=400)
    if not message:
        return Response({'error': 'message is required.'}, status=400)

    from accounts.utils import send_sms

    patients = Patient.objects.filter(pk__in=patient_ids)
    results  = []

    for patient in patients:
        full_message = f'Dear {patient.full_name},\n{message}'
        try:
            send_sms(to=patient.mobile_number, message=full_message)
            results.append({'patient_id': patient.id, 'status': 'sent'})
        except Exception as e:
            results.append({'patient_id': patient.id, 'status': 'failed', 'error': str(e)})

    return Response({'results': results})


# ─── Daily Payment Summary ────────────────────────────────────────────────────

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def api_daily_payment_summary(request):
    from decimal import Decimal
    from django.db.models import Sum

    date_from = request.query_params.get('date_from', '').strip()
    date_to   = request.query_params.get('date_to', '').strip()
    doctor_id = request.query_params.get('doctor_id', '').strip()

    # ── Payments breakdown ────────────────────────────────────────────────────
    payment_qs = InvoicePayment.objects.all()
    if date_from:
        payment_qs = payment_qs.filter(invoice__reservation__date_of_visit__gte=date_from)
    if date_to:
        payment_qs = payment_qs.filter(invoice__reservation__date_of_visit__lte=date_to)
    if doctor_id:
        payment_qs = payment_qs.filter(invoice__reservation__doctor__user__pk=doctor_id)

    total_overall = payment_qs.aggregate(s=Sum('amount'))['s'] or Decimal('0')

    breakdown = []
    for pt in InvoicePayment.PaymentType:
        total = payment_qs.filter(payment_type=pt.value).aggregate(s=Sum('amount'))['s'] or Decimal('0')
        breakdown.append({
            'payment_type':       pt.value,
            'payment_type_label': pt.label,
            'total':              str(total),
        })

    # ── Clinic fees & doctor fees ─────────────────────────────────────────────
    reservation_qs = Reservation.objects.filter(
        general_services__isnull=False,
        invoices__status=Invoice.Status.PAID,
    ).distinct()
    if date_from:
        reservation_qs = reservation_qs.filter(date_of_visit__gte=date_from)
    if date_to:
        reservation_qs = reservation_qs.filter(date_of_visit__lte=date_to)
    if doctor_id:
        reservation_qs = reservation_qs.filter(doctor__user__pk=doctor_id)

    from accounts.models import GeneralService

    # Clinic fees are snapshotted per-reservation at finish-time (ReservationGeneralServicePrice),
    # so later edits to a service's clinic_fees don't retroactively change past reports.
    # Reservations finished before that snapshot existed have no rows here — fall back to the
    # live GeneralService.clinic_fees for those only.
    snapshot_qs = ReservationGeneralServicePrice.objects.filter(
        reservation__in=reservation_qs, clinic_fees__isnull=False,
    )
    snapshot_clinic_fees = snapshot_qs.aggregate(s=Sum('clinic_fees'))['s'] or Decimal('0')

    reservations_with_snapshot = snapshot_qs.values_list('reservation_id', flat=True).distinct()
    legacy_gs_ids = reservation_qs.exclude(pk__in=reservations_with_snapshot).values_list(
        'general_services', flat=True
    )
    legacy_clinic_fees = GeneralService.objects.filter(pk__in=legacy_gs_ids).aggregate(
        s=Sum('clinic_fees')
    )['s'] or Decimal('0')

    total_clinic_fees = snapshot_clinic_fees + legacy_clinic_fees

    total_gs_price = reservation_qs.aggregate(
        s=Sum('general_service_price')
    )['s'] or Decimal('0')

    total_doctor_fees = total_gs_price - total_clinic_fees

    # ── Clinic fees & doctor fees for machine/product Service lines ──────────
    # These aren't snapshotted (no equivalent to ReservationGeneralServicePrice yet),
    # so they're computed live from each service's current clinic_fees percentage —
    # editing a service's percentage later will retroactively change this report.
    service_reservation_qs = Reservation.objects.filter(
        invoices__status=Invoice.Status.PAID,
    ).distinct()
    if date_from:
        service_reservation_qs = service_reservation_qs.filter(date_of_visit__gte=date_from)
    if date_to:
        service_reservation_qs = service_reservation_qs.filter(date_of_visit__lte=date_to)
    if doctor_id:
        service_reservation_qs = service_reservation_qs.filter(doctor__user__pk=doctor_id)

    service_reservation_ids = list(service_reservation_qs.values_list('id', flat=True))
    for mapping in DermaFaceMapping.objects.filter(reservation_id__in=service_reservation_ids):
        for item in _collect_mapping_items(mapping, 'face_mapping'):
            if item.get('clinic_fees') is not None:
                total_clinic_fees += Decimal(item['clinic_fees'])
                total_doctor_fees += Decimal(item['doctor_fees'])
    for mapping in DermaBodyMapping.objects.filter(reservation_id__in=service_reservation_ids):
        for item in _collect_mapping_items(mapping, 'body_mapping'):
            if item.get('clinic_fees') is not None:
                total_clinic_fees += Decimal(item['clinic_fees'])
                total_doctor_fees += Decimal(item['doctor_fees'])

    return Response({
        'date_from':          date_from,
        'date_to':            date_to,
        'total':              str(total_overall),
        'breakdown':          breakdown,
        'total_clinic_fees':  str(total_clinic_fees),
        'total_doctor_fees':  str(total_doctor_fees),
    })


# ─── Export Paid Invoices ─────────────────────────────────────────────────────

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def api_export_invoices(request):
    import openpyxl
    from decimal import Decimal
    from django.http import HttpResponse

    date_from = request.query_params.get('date_from', '').strip()
    date_to   = request.query_params.get('date_to', '').strip()
    doctor_id = request.query_params.get('doctor_id', '').strip()

    qs = Invoice.objects.filter(status=Invoice.Status.PAID).select_related(
        'reservation__patient', 'reservation__doctor__user', 'reservation__branch', 'patient'
    ).prefetch_related('reservation__general_services', 'reservation__general_service_prices')

    if date_from:
        qs = qs.filter(reservation__date_of_visit__gte=date_from)
    if date_to:
        qs = qs.filter(reservation__date_of_visit__lte=date_to)
    if doctor_id:
        qs = qs.filter(reservation__doctor__user__pk=doctor_id)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Paid Invoices'

    headers = ['Patient', 'General Service', 'Cost', 'Total Clinic Fees', 'Doctor', 'Date of Visit']
    ws.append(headers)

    for inv in qs:
        res = inv.reservation
        patient_name  = res.patient.full_name if res and res.patient else (inv.patient.full_name if inv.patient else '')
        doctor_name   = res.doctor.user.name if res and res.doctor else ''
        date_of_visit = str(res.date_of_visit) if res else ''
        gs_list       = list(res.general_services.all()) if res else []
        gs_names      = ', '.join(gs.name for gs in gs_list)
        gsp_list      = list(res.general_service_prices.all()) if res else []
        if gsp_list:
            total_clinic_fees = sum((gsp.clinic_fees or Decimal('0')) for gsp in gsp_list)
        else:
            total_clinic_fees = sum((gs.clinic_fees or Decimal('0')) for gs in gs_list)

        # Add clinic fees from machine/product Service lines (live, not snapshotted).
        if res:
            for mapping in DermaFaceMapping.objects.filter(reservation_id=res.id):
                for item in _collect_mapping_items(mapping, 'face_mapping'):
                    if item.get('clinic_fees') is not None:
                        total_clinic_fees += Decimal(item['clinic_fees'])
            for mapping in DermaBodyMapping.objects.filter(reservation_id=res.id):
                for item in _collect_mapping_items(mapping, 'body_mapping'):
                    if item.get('clinic_fees') is not None:
                        total_clinic_fees += Decimal(item['clinic_fees'])

        cost          = str(inv.total)
        ws.append([patient_name, gs_names, cost, str(total_clinic_fees), doctor_name, date_of_visit])

    from io import BytesIO
    buffer = BytesIO()
    wb.save(buffer)
    buffer.seek(0)

    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    timestamp = datetime.now().strftime('%Y-%m-%d_%H-%M-%S')
    response['Content-Disposition'] = f'attachment; filename="invoices_{timestamp}.xlsx"'
    return response

