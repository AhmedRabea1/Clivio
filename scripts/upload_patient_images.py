"""
Patient Images Upload Script
==============================
- Loops through each folder in 'all patients' directory
- Matches folder name to patient name in DB via API (case insensitive)
- Uploads each image once to the most recent reservation
- Skips if reservation already has attachments
- Auto refreshes token every 50 patients

Run on your Mac:
    pip install requests
    python3 upload_patient_images.py
"""

import os
import sys
import requests
from pathlib import Path

# ─── CONFIG ──────────────────────────────────────────────────────────────────
ALL_PATIENTS_DIR = '/Users/ahmedrabea/Downloads/All patients'
API_BASE_URL     = 'https://reve-online.info/api'
EMAIL            = 'hassan@reve-online.info'
PASSWORD         = 'admin1234'
# ─────────────────────────────────────────────────────────────────────────────

HEADERS = {}

IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp', '.tiff', '.heic', '.heif'}


def get_auth_token():
    """Get fresh JWT token."""
    response = requests.post(f'{API_BASE_URL}/auth/login', json={
        'username': EMAIL,
        'password': PASSWORD,
    })
    if response.status_code == 200:
        token = response.json().get('access')
        HEADERS['Authorization'] = f'Bearer {token}'
        print("  🔑 Token refreshed")
        return token
    print(f"❌ Auth failed: {response.text}")
    sys.exit(1)


def normalize(text):
    """Lowercase and remove extra spaces for comparison."""
    return ' '.join(text.lower().split())


def find_patient_by_name(folder_name):
    """Search patient by name via API — case insensitive."""
    folder_clean = ' '.join(folder_name.split())

    response = requests.get(
        f'{API_BASE_URL}/patients',
        params={'search': folder_clean, 'page_size': 20},
        headers=HEADERS,
    )

    if response.status_code == 401:
        print("  🔄 Token expired — refreshing...")
        get_auth_token()
        response = requests.get(
            f'{API_BASE_URL}/patients',
            params={'search': folder_clean, 'page_size': 20},
            headers=HEADERS,
        )

    if response.status_code != 200:
        print(f"  ⚠️  API error {response.status_code}")
        return None

    data = response.json()
    results = data.get('results', [])

    if not results:
        return None

    folder_normalized = normalize(folder_clean)

    for patient in results:
        first = patient.get('first_name', '')
        last  = patient.get('last_name', '')
        full  = normalize(f"{first} {last}")
        if full == folder_normalized:
            return patient

    return None


def get_patient_reservations(patient_id):
    """Get all reservations for a patient."""
    response = requests.get(
        f'{API_BASE_URL}/reservations',
        params={'patient_id': patient_id, 'page_size': 1000},
        headers=HEADERS,
    )
    if response.status_code != 200:
        return []
    return response.json().get('results', [])


def has_attachments(reservation_id):
    """Check if reservation already has attachments."""
    response = requests.get(
        f'{API_BASE_URL}/reservations/{reservation_id}/attachments',
        headers=HEADERS,
    )
    if response.status_code != 200:
        return False
    data = response.json()
    # Handle both list and paginated response
    if isinstance(data, list):
        return len(data) > 0
    return data.get('count', 0) > 0 or len(data.get('results', [])) > 0


def get_mime_type(image_path):
    ext = image_path.suffix.lower()
    return {
        '.jpg':  'image/jpeg',
        '.jpeg': 'image/jpeg',
        '.png':  'image/png',
        '.gif':  'image/gif',
        '.webp': 'image/webp',
        '.bmp':  'image/bmp',
        '.tiff': 'image/tiff',
        '.heic': 'image/heic',
        '.heif': 'image/heif',
    }.get(ext, 'image/jpeg')


def upload_image(reservation_id, image_path):
    mime_type = get_mime_type(image_path)
    with open(image_path, 'rb') as f:
        response = requests.post(
            f'{API_BASE_URL}/reservations/{reservation_id}/attachments',
            headers=HEADERS,
            files={'file': (image_path.name, f, mime_type)},
        )
    if response.status_code == 401:
        get_auth_token()
        with open(image_path, 'rb') as f:
            response = requests.post(
                f'{API_BASE_URL}/reservations/{reservation_id}/attachments',
                headers=HEADERS,
                files={'file': (image_path.name, f, mime_type)},
            )
    return response.status_code, response.text


def main():
    print(f"\n{'='*60}")
    print(f"Patient Images Upload Script")
    print(f"{'='*60}\n")

    get_auth_token()

    patients_dir = Path(ALL_PATIENTS_DIR)
    if not patients_dir.exists():
        print(f"❌ Directory not found: {ALL_PATIENTS_DIR}")
        sys.exit(1)

    patient_folders = [f for f in patients_dir.iterdir() if f.is_dir()]
    print(f"📁 Found {len(patient_folders)} patient folders\n")

    patients_matched      = 0
    patients_not_found    = 0
    patients_has_attachments = 0
    images_uploaded       = 0
    images_failed         = 0
    images_skipped        = 0

    for i, folder in enumerate(sorted(patient_folders)):
        if i > 0 and i % 50 == 0:
            get_auth_token()

        folder_name = folder.name
        print(f"\n{'─'*50}")
        print(f"📂 Processing: {folder_name}")

        images = [
            f for f in folder.iterdir()
            if f.is_file() and f.suffix.lower() in IMAGE_EXTENSIONS
        ]

        if not images:
            print(f"  ⚠️  No images found — skipping")
            continue

        print(f"  🖼️  Images found: {len(images)}")

        patient = find_patient_by_name(folder_name)

        if not patient:
            print(f"  ❌ Patient not found in DB: {folder_name}")
            patients_not_found += 1
            continue

        patient_id   = patient.get('id')
        patient_name = f"{patient.get('first_name', '')} {patient.get('last_name', '')}".strip()
        print(f"  ✅ Patient matched: {patient_name} (ID: {patient_id})")
        patients_matched += 1

        reservations = get_patient_reservations(patient_id)

        if not reservations:
            print(f"  ⚠️  No reservations found")
            images_skipped += len(images)
            continue

        print(f"  📋 Reservations found: {len(reservations)}")

        # Pick most recent reservation
        latest  = reservations[0]
        res_id   = latest.get('id')
        res_date = latest.get('date_of_visit')

        # Check if already has attachments
        if has_attachments(res_id):
            print(f"  🔄 Reservation {res_id} already has attachments — skipping")
            patients_has_attachments += 1
            images_skipped += len(images)
            continue

        print(f"  📌 Uploading to reservation: {res_id} ({res_date})")

        for image in images:
            status_code, response_text = upload_image(res_id, image)
            if status_code in [200, 201]:
                print(f"    ✅ Uploaded {image.name}")
                images_uploaded += 1
            else:
                print(f"    ❌ Failed {image.name}: {response_text[:100]}")
                images_failed += 1

    print(f"\n{'='*60}")
    print(f"Upload Complete!")
    print(f"{'='*60}")
    print(f"✅ Patients matched:          {patients_matched}")
    print(f"❌ Patients not found:        {patients_not_found}")
    print(f"🔄 Already has attachments:   {patients_has_attachments}")
    print(f"✅ Images uploaded:           {images_uploaded}")
    print(f"❌ Images failed:             {images_failed}")
    print(f"⏭️  Images skipped:            {images_skipped}")
    print(f"{'='*60}\n")


if __name__ == '__main__':
    main()