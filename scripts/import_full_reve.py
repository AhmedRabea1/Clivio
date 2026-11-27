"""
REVE Full Import Script — Patients + Reservations + General Services
=====================================================================
- Empty name row = same patient as previous row
- Date carry forward if empty
- Services: only link if found in DB, skip if not found

Upload to: /var/www/reve/backend/
Place Excel file in the same directory.

Run:
    cd /var/www/reve/backend
    source venv/bin/activate
    pip install openpyxl
    python3 import_full_reve.py
"""

import os
import sys
import django
from datetime import datetime, date

# ─── CONFIG ──────────────────────────────────────────────────────────────────
EXCEL_FILE     = 'clients.xlsx'
SHEET_NAME     = 'Sheet2'
BRANCH_ID      = 1
DOCTOR_ID      = 1
MOCK_PHONE     = '01000000000'
DEFAULT_STATUS = 'completed'
# ─────────────────────────────────────────────────────────────────────────────

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
django.setup()

import openpyxl
from accounts.models import GeneralService, Doctor
from appointments.models import Patient, Reservation, ReservationGeneralServicePrice
from branches.models import Branch


def clean_phone(phone):
    if not phone:
        return None
    phone = str(phone).strip().replace(' ', '').replace('-', '').replace('.', '')
    if not phone or phone.lower() == 'nan':
        return None
    digits = ''.join(c for c in phone if c.isdigit())
    if len(digits) < 7:
        return None
    if digits.startswith('01') and len(digits) == 11:
        return digits
    if digits.startswith('2') and len(digits) == 12:
        return '0' + digits[1:]
    return digits if digits else None


def clean_name(name):
    if not name:
        return None, None
    name = str(name).strip()
    if not name or name.lower() == 'nan':
        return None, None
    parts = name.split()
    if len(parts) == 1:
        return parts[0], '-'
    return parts[0], ' '.join(parts[1:])


def parse_date(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    value = str(value).strip()
    if not value or value.lower() == 'nan':
        return None
    for fmt in ['%Y-%m-%d', '%d/%m/%Y', '%m/%d/%Y', '%d-%m-%Y', '%Y-%m-%d %H:%M:%S']:
        try:
            return datetime.strptime(value, fmt).date()
        except:
            continue
    return None


def find_service(service_name, doctor):
    """Find existing GeneralService — return None if not found."""
    return GeneralService.objects.filter(
        doctor=doctor,
        name__iexact=service_name.strip(),
    ).first()


def parse_services(service_val):
    """Parse services from cell — split by comma, clean, deduplicate."""
    if not service_val:
        return []
    service_str = str(service_val).strip()
    if not service_str or service_str.lower() == 'nan':
        return []
    parts = [s.strip() for s in service_str.split(',')]
    seen = set()
    unique = []
    for p in parts:
        if p and p.lower() not in seen:
            seen.add(p.lower())
            unique.append(p)
    return unique


def link_services(reservation, service_names, doctor):
    """Link services to reservation. Skip if not found in DB."""
    linked = 0
    not_found = 0
    for service_name in service_names:
        try:
            general_service = find_service(service_name, doctor)
            if not general_service:
                print(f"      ⏭️  Service not found (skipped): {service_name}")
                not_found += 1
                continue

            already_linked = ReservationGeneralServicePrice.objects.filter(
                reservation=reservation,
                general_service=general_service,
            ).exists()

            if not already_linked:
                ReservationGeneralServicePrice.objects.create(
                    reservation=reservation,
                    general_service=general_service,
                    price=0,
                    clinic_fees=0,
                )
                print(f"      ✅ Service linked: {general_service.name}")
                linked += 1
            else:
                print(f"      🔄 Service already linked: {general_service.name}")

        except Exception as e:
            print(f"      ❌ Error linking service '{service_name}': {e}")

    return linked, not_found


def import_data():
    print(f"\n{'='*60}")
    print(f"REVE Full Import — Patients + Reservations + Services")
    print(f"{'='*60}\n")

    # Get branch
    try:
        branch = Branch.objects.get(id=BRANCH_ID)
        print(f"✅ Branch: {branch.name}")
    except Branch.DoesNotExist:
        print(f"❌ Branch ID {BRANCH_ID} not found!")
        sys.exit(1)

    # Get doctor
    try:
        doctor = Doctor.objects.get(id=DOCTOR_ID)
        print(f"✅ Doctor: {doctor}\n")
    except Doctor.DoesNotExist:
        print(f"❌ Doctor ID {DOCTOR_ID} not found!")
        sys.exit(1)

    # Load Excel
    try:
        wb = openpyxl.load_workbook(EXCEL_FILE)
        if SHEET_NAME in wb.sheetnames:
            ws = wb[SHEET_NAME]
        else:
            ws = wb.active
            print(f"⚠️  Sheet '{SHEET_NAME}' not found, using: {ws.title}")
        print(f"✅ Sheet: {ws.title}")
        print(f"📊 Total rows: {ws.max_row}\n")
    except FileNotFoundError:
        print(f"❌ File not found: {EXCEL_FILE}")
        print(f"Place it in: {os.getcwd()}")
        sys.exit(1)

    # Counters
    patients_inserted     = 0
    patients_skipped      = 0
    reservations_inserted = 0
    reservations_skipped  = 0
    services_linked       = 0
    services_not_found    = 0
    errors                = 0

    # State tracking
    last_date        = None
    last_patient     = None
    last_reservation = None

    rows = list(ws.iter_rows(min_row=2, values_only=True))

    for i, row in enumerate(rows, start=2):
        date_val    = row[1] if len(row) > 1 else None
        name        = row[2] if len(row) > 2 else None
        phone       = row[3] if len(row) > 3 else None
        service_val = row[4] if len(row) > 4 else None

        # Parse services first
        service_names = parse_services(service_val)

        # Check if this is a continuation row (no name)
        first_name, last_name = clean_name(name)
        is_continuation = not first_name

        if is_continuation:
            # Same patient as previous row — just link services
            if last_patient and last_reservation and service_names:
                print(f"\n  Row {i}: (continuation of {last_patient.first_name} {last_patient.last_name}) | services: {service_names}")
                linked, not_found = link_services(last_reservation, service_names, doctor)
                services_linked    += linked
                services_not_found += not_found
            else:
                print(f"\n  Row {i}: (empty row — skipped)")
            continue

        # New patient row
        # Date carry forward
        parsed_date = parse_date(date_val)
        if parsed_date:
            last_date = parsed_date
        else:
            parsed_date = last_date

        # Phone
        clean_phone_val = clean_phone(phone)
        if not clean_phone_val:
            clean_phone_val = MOCK_PHONE

        print(f"\n  Row {i}: {first_name} {last_name} | {clean_phone_val} | {parsed_date} | services: {service_names}")

        # ── Insert/Get Patient ──────────────────────────────────────
        try:
            existing_patient = Patient.objects.filter(
                first_name=first_name,
                last_name=last_name,
                mobile_number=clean_phone_val,
            ).first()

            if existing_patient:
                last_patient = existing_patient
                print(f"    🔄 Patient exists: {first_name} {last_name}")
                patients_skipped += 1
            else:
                last_patient = Patient.objects.create(
                    first_name=first_name,
                    last_name=last_name,
                    mobile_number=clean_phone_val,
                    is_primary=True,
                )
                print(f"    ✅ Patient created: {first_name} {last_name}")
                patients_inserted += 1

        except Exception as e:
            print(f"    ❌ Error creating patient: {e}")
            errors += 1
            last_patient = None
            last_reservation = None
            continue

        # ── Insert Reservation ──────────────────────────────────────
        last_reservation = None
        try:
            if parsed_date:
                existing_res = Reservation.objects.filter(
                    patient=last_patient,
                    branch=branch,
                    date_of_visit=parsed_date,
                ).first()

                if existing_res:
                    last_reservation = existing_res
                    print(f"    🔄 Reservation exists: {parsed_date}")
                    reservations_skipped += 1
                else:
                    last_reservation = Reservation.objects.create(
                        patient=last_patient,
                        branch=branch,
                        doctor=doctor,
                        date_of_visit=parsed_date,
                        status=DEFAULT_STATUS,
                        is_examination=False,
                    )
                    print(f"    ✅ Reservation created: {parsed_date}")
                    reservations_inserted += 1
            else:
                print(f"    ⚠️  No date — skipping reservation")

        except Exception as e:
            print(f"    ❌ Error creating reservation: {e}")
            errors += 1

        # ── Link Services ───────────────────────────────────────────
        if last_reservation and service_names:
            linked, not_found = link_services(last_reservation, service_names, doctor)
            services_linked    += linked
            services_not_found += not_found

    print(f"\n{'='*60}")
    print(f"Import Complete!")
    print(f"{'='*60}")
    print(f"✅ Patients inserted:       {patients_inserted}")
    print(f"🔄 Patients skipped:        {patients_skipped}")
    print(f"✅ Reservations inserted:   {reservations_inserted}")
    print(f"🔄 Reservations skipped:    {reservations_skipped}")
    print(f"✅ Services linked:         {services_linked}")
    print(f"⏭️  Services not found:      {services_not_found}")
    print(f"❌ Errors:                  {errors}")
    print(f"{'='*60}\n")


if __name__ == '__main__':
    import_data()