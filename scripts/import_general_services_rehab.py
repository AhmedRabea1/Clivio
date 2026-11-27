"""
REVE General Services Import Script
=====================================
Reads the 'Service' column (E) from the Excel file,
splits by comma, deduplicates, and adds each as a
GeneralService for a specific doctor with clinic_fees=0.

Upload to: /var/www/reve/backend/
Place Excel file in the same directory.

Run:
    cd /var/www/reve/backend
    source venv/bin/activate
    pip install openpyxl
    python3 import_general_services.py
"""

import os
import sys
import django

# ─── CONFIG ──────────────────────────────────────────────────────────────────
EXCEL_FILE = 'Dr_rehabs_clients.xlsx'
SHEET_NAME = 'Sheet2'
DOCTOR_ID  = 1       # ← update this to the correct doctor ID
# ─────────────────────────────────────────────────────────────────────────────

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
django.setup()

import openpyxl
from accounts.models import GeneralService, Doctor


def import_services():
    print(f"\n{'='*60}")
    print(f"REVE General Services Import")
    print(f"{'='*60}\n")

    # Show available doctors
    print("Available doctors:")
    for d in Doctor.objects.all():
        print(f"  ID: {d.id} - {d}")

    # Get doctor
    try:
        doctor = Doctor.objects.get(id=DOCTOR_ID)
        print(f"\n✅ Doctor: {doctor}\n")
    except Doctor.DoesNotExist:
        print(f"\n❌ Doctor ID {DOCTOR_ID} not found!")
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
        sys.exit(1)

    # Collect all unique services from column E (index 4)
    raw_services = set()

    for row in ws.iter_rows(min_row=2, values_only=True):
        service_val = row[4] if len(row) > 4 else None
        if not service_val:
            continue
        service_str = str(service_val).strip()
        if not service_str or service_str.lower() == 'nan':
            continue

        # Split by comma
        parts = [s.strip() for s in service_str.split(',')]
        for part in parts:
            if part:
                raw_services.add(part.lower())  # lowercase for dedup

    print(f"📋 Unique services found: {len(raw_services)}")
    print(f"Services: {sorted(raw_services)}\n")

    # Insert services
    inserted = 0
    skipped  = 0
    errors   = 0

    for service_name in sorted(raw_services):
        # Capitalize properly
        service_name_clean = service_name.strip().title()

        try:
            # Check if already exists for this doctor
            exists = GeneralService.objects.filter(
                doctor=doctor,
                name__iexact=service_name_clean,
            ).exists()

            if exists:
                print(f"  🔄 Skipped (exists): {service_name_clean}")
                skipped += 1
            else:
                GeneralService.objects.create(
                    doctor=doctor,
                    name=service_name_clean,
                    general_service_price=None,
                    clinic_fees=0,
                )
                print(f"  ✅ Created: {service_name_clean}")
                inserted += 1

        except Exception as e:
            print(f"  ❌ Error creating '{service_name_clean}': {e}")
            errors += 1

    print(f"\n{'='*60}")
    print(f"Import Complete!")
    print(f"{'='*60}")
    print(f"✅ Services inserted: {inserted}")
    print(f"🔄 Services skipped:  {skipped}")
    print(f"❌ Errors:            {errors}")
    print(f"{'='*60}\n")


if __name__ == '__main__':
    import_services()