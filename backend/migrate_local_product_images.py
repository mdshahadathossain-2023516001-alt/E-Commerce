#!/usr/bin/env python3
"""
Migrate Local Product Images to Supabase Storage & Database
============================================================
Uploads local product images from `backend/static/products/` to Supabase Storage
bucket (`product-images`) and updates database URLs so images are accessible globally.

Usage:
  python migrate_local_product_images.py --verbose          (Check status & legacy paths)
  python migrate_local_product_images.py --apply            (Upload images to Supabase & update DB)
  python migrate_local_product_images.py --apply --verbose  (Apply with detailed logs)
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path
import requests

# Add backend directory to sys.path
BACKEND_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import settings
from app.database import engine
from sqlalchemy import text

ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
BUCKET_NAME = getattr(settings, "SUPABASE_STORAGE_BUCKET", "product-images")


def ensure_bucket_exists():
    """Ensure product-images bucket exists in Supabase Storage."""
    if not settings.SUPABASE_URL or not settings.SUPABASE_SERVICE_ROLE_KEY:
        print("[WARNING] Supabase credentials missing in .env")
        return False

    headers = {
        "Authorization": f"Bearer {settings.SUPABASE_SERVICE_ROLE_KEY}",
        "apiKey": settings.SUPABASE_SERVICE_ROLE_KEY,
        "Content-Type": "application/json",
    }
    payload = {"id": BUCKET_NAME, "name": BUCKET_NAME, "public": True}
    try:
        res = requests.post(f"{settings.SUPABASE_URL}/storage/v1/bucket", headers=headers, json=payload, timeout=10)
        if res.status_code in (200, 400, 409):
            return True
        else:
            print(f"[WARNING] Bucket creation returned status {res.status_code}: {res.text}")
            return True
    except Exception as e:
        print(f"[WARNING] Failed to connect to Supabase Storage API: {e}")
        return False


def upload_file_to_supabase(file_path: Path, filename: str) -> str | None:
    """Upload a local file to Supabase Storage and return its public URL."""
    if not settings.SUPABASE_URL or not settings.SUPABASE_SERVICE_ROLE_KEY:
        return None

    headers = {
        "Authorization": f"Bearer {settings.SUPABASE_SERVICE_ROLE_KEY}",
        "apiKey": settings.SUPABASE_SERVICE_ROLE_KEY,
        "x-upsert": "true",
    }
    upload_url = f"{settings.SUPABASE_URL}/storage/v1/object/{BUCKET_NAME}/{filename}"
    public_url = f"{settings.SUPABASE_URL}/storage/v1/object/public/{BUCKET_NAME}/{filename}"

    try:
        with open(file_path, "rb") as f:
            data = f.read()
        res = requests.post(upload_url, headers=headers, data=data, timeout=15)
        if res.status_code == 200:
            return public_url
        else:
            print(f"[ERROR] Failed uploading {filename}: HTTP {res.status_code} - {res.text}")
            return None
    except Exception as e:
        print(f"[ERROR] Exception uploading {filename}: {e}")
        return None


def extract_product_id(filename: str) -> int | None:
    """Extract product_id from filename like 11_abc123.jpg or 11.jpg."""
    stem = Path(filename).stem
    match = re.match(r"^(\d+)_", stem)
    if match:
        return int(match.group(1))
    if stem.isdigit():
        return int(stem)
    return None


def ensure_table_exists(conn):
    """Ensure product_images table exists."""
    create_sql = """
    CREATE TABLE IF NOT EXISTS product_images (
        id SERIAL PRIMARY KEY,
        product_id INTEGER NOT NULL,
        image_url TEXT NOT NULL,
        alt_text TEXT,
        is_primary BOOLEAN DEFAULT FALSE,
        sort_order INTEGER DEFAULT 0
    );
    """
    try:
        conn.execute(text(create_sql))
        conn.commit()
    except Exception:
        sqlite_sql = """
        CREATE TABLE IF NOT EXISTS product_images (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,
            image_url TEXT NOT NULL,
            alt_text TEXT,
            is_primary BOOLEAN DEFAULT FALSE,
            sort_order INTEGER DEFAULT 0
        );
        """
        conn.execute(text(sqlite_sql))
        conn.commit()


def run_migration(dir_path: Path, verbose: bool, apply: bool):
    print("=" * 65)
    print("        MIGRATE LOCAL PRODUCT IMAGES TO SUPABASE")
    print("=" * 65)
    print(f" Target Directory : {dir_path}")
    print(f" Mode               : {'[APPLY]' if apply else '[DRY-RUN/VERIFY] (Use --apply to migrate)'}")
    print(f" Verbose Output     : {'Yes' if verbose else 'No'}")
    print("=" * 65)

    # 1. Scan local image files
    local_files = {}
    if dir_path.is_dir():
        for file in sorted(os.listdir(dir_path)):
            if Path(file).suffix.lower() in ALLOWED_EXTENSIONS:
                local_files[file] = dir_path / file

    with engine.connect() as conn:
        ensure_table_exists(conn)

        # Query legacy database paths
        try:
            legacy_rows = conn.execute(
                text("SELECT id, product_id, image_url FROM product_images WHERE image_url LIKE '/static/%' OR image_url LIKE '%static/products%'")
            ).fetchall()
        except Exception:
            legacy_rows = []

        legacy_count = len(legacy_rows)
        files_found = 0
        files_missing = 0

        for row in legacy_rows:
            img_url = row[2]
            filename = os.path.basename(img_url)
            if filename in local_files:
                files_found += 1
            else:
                files_missing += 1

        print(f"\nLegacy database paths: {legacy_count}")
        print(f"Files found on this computer: {len(local_files)}")
        print(f"Files missing on this computer: {files_missing}")

        if not apply:
            if verbose:
                print(f"\n[INFO] Local files ready for migration:")
                for fname in local_files:
                    pid = extract_product_id(fname)
                    print(f"  - {fname} -> Product #{pid}")
            print("\nDry-run complete. Run with --apply to upload images to Supabase Storage and update database URLs.")
            return

        # 2. Applying Migration: Upload to Supabase & Update Database
        print("\n[STEP 1/2] Ensuring Supabase Storage bucket 'product-images' exists...")
        bucket_ok = ensure_bucket_exists()
        if not bucket_ok:
            print("[ERROR] Cannot proceed without Supabase Storage bucket.")
            return

        print("\n[STEP 2/2] Uploading images to Supabase Storage and updating database...")
        
        db_products = {row[0]: row[1] for row in conn.execute(text("SELECT id, name FROM products")).fetchall()}

        uploaded_count = 0
        updated_db_count = 0

        for filename, file_path in local_files.items():
            pid = extract_product_id(filename)
            if pid is None or pid not in db_products:
                if verbose:
                    print(f"  [SKIP] {filename} (No matching product #{pid})")
                continue

            # Upload to Supabase Storage
            public_url = upload_file_to_supabase(file_path, filename)
            if not public_url:
                continue

            uploaded_count += 1
            legacy_path = f"/static/products/{filename}"
            pname = db_products.get(pid, f"Product #{pid}")

            # Check if record exists in product_images
            existing = conn.execute(
                text("SELECT id FROM product_images WHERE product_id = :pid AND (image_url = :legacy OR image_url = :pub)"),
                {"pid": pid, "legacy": legacy_path, "pub": public_url},
            ).fetchone()

            if existing:
                conn.execute(
                    text("UPDATE product_images SET image_url = :pub_url WHERE id = :id"),
                    {"pub_url": public_url, "id": existing[0]},
                )
            else:
                has_primary = conn.execute(
                    text("SELECT id FROM product_images WHERE product_id = :pid AND is_primary = true"),
                    {"pid": pid},
                ).fetchone()
                conn.execute(
                    text("""
                        INSERT INTO product_images (product_id, image_url, alt_text, is_primary, sort_order)
                        VALUES (:pid, :pub_url, :alt, :primary, 0)
                    """),
                    {"pid": pid, "pub_url": public_url, "alt": f"{pname} image", "primary": not has_primary},
                )

            updated_db_count += 1
            if verbose:
                print(f"  [OK] Product #{pid} ({pname}): Uploaded & updated -> {public_url}")

        conn.commit()

        # Check remaining legacy paths
        remaining_legacy = conn.execute(
            text("SELECT COUNT(*) FROM product_images WHERE image_url LIKE '/static/%' OR image_url LIKE '%static/products%'")
        ).scalar()

        print("\n" + "=" * 65)
        print("                      SUMMARY REPORT")
        print("=" * 65)
        print(f" Total Local Files Uploaded : {uploaded_count}")
        print(f" Database Records Updated  : {updated_db_count}")
        print(f" Remaining Legacy Paths    : {remaining_legacy}")
        print(" Status                    : Migration applied successfully! [OK]")
        print("=" * 65 + "\n")


def main():
    parser = argparse.ArgumentParser(description="Migrate local product images into Supabase Storage & DB.")
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable detailed logging of migration steps")
    parser.add_argument("--apply", "-a", action="store_true", help="Apply changes (upload to Supabase & update DB)")
    parser.add_argument("--dir", default=str(BACKEND_DIR / "static" / "products"), help="Path to static product images directory")

    args = parser.parse_args()
    run_migration(Path(args.dir), verbose=args.verbose, apply=args.apply)


if __name__ == "__main__":
    main()
