# Copyright (c) 2026, Innoblitz and contributors
# For license information, please see license.txt

import hashlib
from datetime import datetime, timedelta
import frappe
from frappe.utils import now_datetime, get_datetime, format_datetime, getdate, cint

from company.company.biometric.smartoffice_client import SmartOfficeClient


def compute_external_hash(employee_code: str, log_datetime, punch_direction: str, serial_number: str) -> str:
    """
    Generate a deterministic SHA-256 hash for deduplicating biometric punches.
    """
    if isinstance(log_datetime, datetime):
        dt_str = log_datetime.strftime("%Y-%m-%d %H:%M:%S")
    else:
        dt_str = str(log_datetime or "").strip()
    raw_key = f"{str(employee_code).strip()}|{dt_str}|{str(punch_direction).strip().upper()}|{str(serial_number or '').strip()}"
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def get_user_display_name(user_id):
    """
    Look up full_name for a given user id.
    """
    if not user_id or str(user_id).strip().lower() == "administrator":
        return "Administrator"
    full_name = frappe.db.get_value("User", user_id, "full_name")
    return full_name or user_id


def find_employee_by_code(employee_code: str):
    """
    Look up Employee directly by Document Name (`name`).
    """
    if not employee_code:
        return None
    code = str(employee_code).strip()
    if not code:
        return None

    return frappe.db.get_value(
        "Employee",
        {"name": code, "status": ["!=", "Left"]},
        ["name", "employee_name", "employee_id"],
        as_dict=True
    ) or frappe.db.get_value(
        "Employee",
        {"name": code},
        ["name", "employee_name", "employee_id"],
        as_dict=True
    )


def find_device_by_serial(serial_number: str):
    """
    Look up Biometric Device by serial_number.
    """
    if not serial_number:
        return None
    return frappe.db.get_value(
        "Biometric Device",
        {"serial_number": str(serial_number).strip(), "enabled": 1},
        "name"
    )


def sync_smartoffice_logs(from_datetime=None, to_datetime=None, sync_type="Manual"):
    """
    Orchestrate fetching logs from SmartOffice API, deduplicating,
    saving to Biometric Log, and processing into Attendance records.
    """
    settings = frappe.get_single("Biometric Settings")
    if not settings.enabled:
        raise frappe.ValidationError("Biometric Integration is disabled in Biometric Settings.")

    now = now_datetime()
    # Determine sync time window (Full Day: 12:00:00 AM to 11:59:59 PM)
    if not from_datetime:
        # Default to the start of today (12:00:00 AM / 00:00:00) so no punches from earlier in the day are missed
        from_dt = now.replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        from_dt = get_datetime(from_datetime)

    if not to_datetime:
        # Default to the end of today (11:59:59 PM / 23:59:59)
        to_dt = now.replace(hour=23, minute=59, second=59, microsecond=0)
    else:
        to_dt = get_datetime(to_datetime)
        if isinstance(to_datetime, str) and len(to_datetime.strip()) == 10:
            to_dt = to_dt.replace(hour=23, minute=59, second=59, microsecond=0)

    # Initialize Sync Log
    sync_log = frappe.get_doc({
        "doctype": "Attendance Sync Log",
        "started_at": now,
        "from_date": from_dt,
        "to_date": to_dt,
        "sync_type": sync_type,
        "status": "Started",
        "records_received": 0,
        "records_created": 0,
        "duplicates_skipped": 0,
        "processed_count": 0,
        "error_count": 0
    })
    sync_log.insert(ignore_permissions=True)
    frappe.db.commit()

    records_received = 0
    records_created = 0
    duplicates_skipped = 0
    error_count = 0
    affected_employee_dates = set()

    try:
        client = SmartOfficeClient()
        raw_logs = client.get_device_logs(from_dt, to_dt)
        records_received = len(raw_logs)

        # Cache existing device map to avoid repeated queries
        devices = frappe.get_all("Biometric Device", fields=["name", "serial_number"])
        device_map = {d.serial_number.strip(): d.name for d in devices if d.serial_number}

        # Preload active employees into memory to avoid per-punch SQL queries
        emp_rows = frappe.get_all(
            "Employee",
            filters={"status": "Active"},
            fields=["name", "employee_name", "employee_id"],
        )
        emp_by_code = {}
        for emp_row in emp_rows:
            if emp_row.name:
                emp_by_code[emp_row.name.strip().upper()] = emp_row
            if emp_row.employee_id:
                emp_by_code[str(emp_row.employee_id).strip().upper()] = emp_row

        # Pre-check duplicate external hashes in chunks of 500
        existing_hashes = set()
        if raw_logs:
            all_hashes = list({
                compute_external_hash(
                    item["employee_code"],
                    item["log_datetime"],
                    item["punch_direction"],
                    item["serial_number"],
                )
                for item in raw_logs
            })
            for idx in range(0, len(all_hashes), 500):
                chunk = all_hashes[idx:idx + 500]
                if chunk:
                    existing_hashes.update(
                        frappe.get_all(
                            "Biometric Log",
                            filters={"external_hash": ["in", chunk]},
                            pluck="external_hash",
                        )
                    )

        for item in raw_logs:
            emp_code = item["employee_code"]
            log_dt = item["log_datetime"]
            direction = item["punch_direction"]
            serial = item["serial_number"]

            ext_hash = compute_external_hash(emp_code, log_dt, direction, serial)

            # Check deduplication
            if ext_hash in existing_hashes:
                duplicates_skipped += 1
                continue
            existing_hashes.add(ext_hash)

            emp_info = emp_by_code.get(emp_code.strip().upper()) if emp_code else None
            device_name = device_map.get(serial) if serial else None

            log_doc = frappe.new_doc("Biometric Log")
            log_doc.employee_code = emp_code
            log_doc.log_datetime = log_dt
            log_doc.punch_direction = direction
            log_doc.serial_number = serial
            log_doc.device = device_name
            log_doc.temperature = item.get("temperature")
            log_doc.temperature_state = item.get("temperature_state")
            log_doc.external_hash = ext_hash
            log_doc.sync_time = now

            if emp_info:
                log_doc.employee = emp_info.name
                log_doc.employee_name = emp_info.employee_name
                log_doc.processing_status = "Pending"
                log_doc.processed = 0
                affected_employee_dates.add((emp_info.name, log_dt.date()))
            else:
                log_doc.processing_status = "Error"
                log_doc.error_message = f"No active Employee found with ID '{emp_code}'"
                log_doc.processed = 0
                error_count += 1

            log_doc.insert(ignore_permissions=True)
            records_created += 1

        frappe.db.commit()

        # Determine sync user: Administrator for auto/scheduled sync, or session user for manual
        if sync_type in ["Scheduled Interval", "Scheduled Daily Time"]:
            sync_user = "Administrator"
        else:
            sync_user = frappe.session.user or "Administrator"

        # Process punches into Attendance records
        processed_punches = process_punches_for_employee_dates(affected_employee_dates, sync_user=sync_user)

        # Update sync log with success
        sync_log.reload()
        sync_log.completed_at = now_datetime()
        sync_log.records_received = records_received
        sync_log.records_created = records_created
        sync_log.duplicates_skipped = duplicates_skipped
        sync_log.processed_count = processed_punches
        sync_log.error_count = error_count
        sync_log.status = "Completed"
        sync_log.save(ignore_permissions=True)

        # Update Biometric Settings history
        settings.reload()
        settings.last_successful_sync = now_datetime()
        settings.last_sync_from = from_dt
        settings.last_sync_to = to_dt
        settings.last_sync_status = "Success"
        settings.last_error_message = ""
        settings.save(ignore_permissions=True)

        frappe.db.commit()

        return {
            "status": "success",
            "sync_log": sync_log.name,
            "records_received": records_received,
            "records_created": records_created,
            "duplicates_skipped": duplicates_skipped,
            "processed_punches": processed_punches,
            "errors": error_count
        }

    except Exception as e:
        frappe.db.rollback()
        err_msg = str(e)
        frappe.log_error(f"Biometric Sync Error: {err_msg}", "Biometric Sync")

        try:
            sync_log.reload()
            sync_log.completed_at = now_datetime()
            sync_log.status = "Failed"
            sync_log.error_details = err_msg
            sync_log.records_received = records_received
            sync_log.records_created = records_created
            sync_log.duplicates_skipped = duplicates_skipped
            sync_log.error_count = error_count + 1
            sync_log.save(ignore_permissions=True)

            settings.reload()
            settings.last_sync_status = "Failed"
            settings.last_error_message = err_msg
            settings.save(ignore_permissions=True)
            frappe.db.commit()
        except Exception:
            pass

        raise e


def _to_timedelta(t_val):
    """Convert timedelta, datetime.time, or HH:MM[:SS] string to timedelta."""
    if t_val is None or t_val == "":
        return None
    if isinstance(t_val, timedelta):
        return t_val
    if hasattr(t_val, "hour") and hasattr(t_val, "minute"):
        return timedelta(hours=t_val.hour, minutes=t_val.minute, seconds=getattr(t_val, "second", 0))
    parts = str(t_val).strip().split(":")
    try:
        h = int(parts[0])
        m = int(parts[1]) if len(parts) > 1 else 0
        s = int(float(parts[2])) if len(parts) > 2 else 0
        return timedelta(hours=h, minutes=m, seconds=s)
    except Exception:
        return None


def get_overnight_shift_window(employee, shift_date):
    """
    If employee's applicable shift on shift_date crosses midnight (end_time <= start_time),
    return (window_start_dt, window_end_dt) spanning from shift_date into shift_date + 1.
    Otherwise return None.
    """
    try:
        from company.company.shift_roster_api import get_applicable_shift
        d = getdate(shift_date)
        shift_info = get_applicable_shift(employee, str(d))
        details = (shift_info or {}).get("details") or {}
        start_td = _to_timedelta(details.get("start_time"))
        end_td = _to_timedelta(details.get("end_time"))
        if start_td is None or end_td is None or end_td > start_td:
            return None

        day_start = datetime.combine(d, datetime.min.time())
        next_day_start = day_start + timedelta(days=1)
        shift_start_dt = day_start + start_td
        shift_end_dt = next_day_start + end_td

        win_start = max(day_start, shift_start_dt - timedelta(hours=4))
        win_end = shift_end_dt + timedelta(hours=6)

        next_info = get_applicable_shift(employee, str(d + timedelta(days=1)))
        next_details = (next_info or {}).get("details") or {}
        next_start_td = _to_timedelta(next_details.get("start_time"))
        if next_start_td is not None:
            next_win_start = next_day_start + next_start_td - timedelta(hours=4)
            if next_win_start >= shift_end_dt:
                win_end = min(win_end, next_win_start - timedelta(seconds=1))

        return win_start, win_end
    except Exception:
        return None


def process_punches_for_employee_dates(employee_date_pairs, sync_user="Administrator"):
    """
    Process punches for given (employee, date) pairs into Attendance documents.
    Supports overnight shifts (crossing midnight) by pairing IN on day D with OUT on day D+1.
    Protects manual edits (manual == 1).
    Attribution: Assigns owner/modified_by according to sync_user.
    """
    total_processed = 0
    user_display = get_user_display_name(sync_user)

    expanded_pairs = set()
    for employee, punch_date in employee_date_pairs:
        d = getdate(punch_date)
        expanded_pairs.add((employee, d))
        prev_d = d - timedelta(days=1)
        if get_overnight_shift_window(employee, prev_d):
            expanded_pairs.add((employee, prev_d))

    for employee, punch_date in sorted(expanded_pairs, key=lambda item: (item[0], item[1])):
        # Check if Attendance exists and whether it's marked as manual
        existing_attendance = frappe.db.get_value(
            "Attendance",
            {"employee": employee, "attendance_date": punch_date},
            ["name", "manual", "status"],
            as_dict=True
        )

        date_str = str(punch_date)
        overnight_win = get_overnight_shift_window(employee, punch_date)
        if overnight_win:
            start_dt_obj, end_dt_obj = overnight_win
            start_dt = start_dt_obj.strftime("%Y-%m-%d %H:%M:%S")
            end_dt = end_dt_obj.strftime("%Y-%m-%d %H:%M:%S")
        else:
            prev_win = get_overnight_shift_window(employee, punch_date - timedelta(days=1))
            if prev_win:
                day_start = datetime.combine(punch_date, datetime.min.time())
                effective_start = max(day_start, prev_win[1] + timedelta(seconds=1))
                start_dt = effective_start.strftime("%Y-%m-%d %H:%M:%S")
            else:
                start_dt = f"{date_str} 00:00:00"
            end_dt = f"{date_str} 23:59:59"

        # Fetch all biometric logs for this employee on this date
        logs = frappe.get_all(
            "Biometric Log",
            filters={
                "employee": employee,
                "log_datetime": ["between", [start_dt, end_dt]],
                "processing_status": ["in", ["Pending", "Processed"]]
            },
            fields=["name", "log_datetime", "punch_direction", "serial_number", "device"],
            order_by="log_datetime asc"
        )

        if not logs:
            continue

        if existing_attendance and existing_attendance.manual == 1:
            # DO NOT overwrite manual attendance!
            # Only update Biometric Log status with informative note
            for l in logs:
                frappe.db.set_value(
                    "Biometric Log",
                    l.name,
                    {
                        "processed": 1,
                        "processing_status": "Processed",
                        "error_message": f"Attendance on {punch_date} is protected (manual edit enabled)."
                    },
                    update_modified=False
                )
            total_processed += len(logs)
            continue

        # Determine IN and OUT time from punches
        in_time, out_time, punches_data = pair_punches(logs)

        if existing_attendance:
            att_doc = frappe.get_doc("Attendance", existing_attendance.name)
            att_doc.modified_by = sync_user
            att_doc.modified_by_name = user_display
        else:
            att_doc = frappe.new_doc("Attendance")
            att_doc.employee = employee
            att_doc.attendance_date = punch_date
            att_doc.status = "Present"  # Default, calculate_working_hours recomputes
            att_doc.owner = sync_user
            att_doc.created_by_name = user_display
            att_doc.modified_by = sync_user
            att_doc.modified_by_name = user_display

        att_doc.in_time = in_time
        att_doc.out_time = out_time
        att_doc.attendance_source = "Biometric"
        att_doc.manual = 0
        if not (att_doc.shift or "").strip():
            att_doc.shift = None
            att_doc.populate_shift()

        # Populate child table attendance_punches
        att_doc.set("attendance_punches", [])
        for p in punches_data:
            att_doc.append("attendance_punches", {
                "punch_time": p["punch_time"],
                "punch_type": p["punch_type"],
                "device": p.get("device"),
                "serial_number": p.get("serial_number"),
                "biometric_log": p.get("biometric_log"),
                "source": "Biometric"
            })

        att_doc.save(ignore_permissions=True)
        frappe.db.set_value("Attendance", att_doc.name, {
            "modified_by": sync_user,
            "modified_by_name": user_display,
            "created_by_name": att_doc.created_by_name or user_display
        }, update_modified=False)

        # Mark logs as processed
        for l in logs:
            frappe.db.set_value(
                "Biometric Log",
                l.name,
                {
                    "processed": 1,
                    "processing_status": "Processed",
                    "error_message": None
                },
                update_modified=False
            )

        total_processed += len(logs)

    return total_processed


def pair_punches(logs):
    """
    Analyze sorted biometric logs and determine in_time, out_time,
    and structured punches for child table.
    """
    punches_data = []

    # Dedup logs within 60 seconds from same device
    filtered_logs = []
    last_dt = None
    for l in logs:
        curr_dt = get_datetime(l.log_datetime)
        if last_dt and (curr_dt - last_dt).total_seconds() < 60:
            continue
        filtered_logs.append(l)
        last_dt = curr_dt

    if not filtered_logs:
        filtered_logs = logs

    # Check if we have explicit IN and OUT directions
    has_explicit_in = any(l.punch_direction == "IN" for l in filtered_logs)
    has_explicit_out = any(l.punch_direction == "OUT" for l in filtered_logs)

    in_time = None
    out_time = None
    in_dt = None
    out_dt = None

    if has_explicit_in or has_explicit_out:
        # User/device has explicit direction
        in_logs = [l for l in filtered_logs if l.punch_direction == "IN"]
        out_logs = [l for l in filtered_logs if l.punch_direction == "OUT"]

        if in_logs:
            in_dt = get_datetime(in_logs[0].log_datetime)
            in_time = in_dt.strftime("%H:%M:%S")
        elif filtered_logs:
            in_dt = get_datetime(filtered_logs[0].log_datetime)
            in_time = in_dt.strftime("%H:%M:%S")

        if out_logs:
            out_dt = get_datetime(out_logs[-1].log_datetime)
            out_time = out_dt.strftime("%H:%M:%S")
        elif len(filtered_logs) > 1:
            out_dt = get_datetime(filtered_logs[-1].log_datetime)
            out_time = out_dt.strftime("%H:%M:%S")

        for l in filtered_logs:
            ptype = l.punch_direction if l.punch_direction in ["IN", "OUT"] else "IN"
            punches_data.append({
                "punch_time": l.log_datetime,
                "punch_type": ptype,
                "device": l.device,
                "serial_number": l.serial_number,
                "biometric_log": l.name
            })

    else:
        # All directions are AUTO or unspecified
        count = len(filtered_logs)
        in_dt = get_datetime(filtered_logs[0].log_datetime)
        in_time = in_dt.strftime("%H:%M:%S")

        if count > 1:
            out_dt = get_datetime(filtered_logs[-1].log_datetime)
            out_time = out_dt.strftime("%H:%M:%S")

        for idx, l in enumerate(filtered_logs):
            ptype = "IN" if idx == 0 else "OUT"
            punches_data.append({
                "punch_time": l.log_datetime,
                "punch_type": ptype,
                "device": l.device,
                "serial_number": l.serial_number,
                "biometric_log": l.name
            })

    # Ignore Out Time if within 1 hour (3600s) of In Time (Biometric only)
    if in_dt and out_dt and (out_dt - in_dt).total_seconds() < 3600:
        out_time = None

    return in_time, out_time, punches_data


def evaluate_and_run_scheduled_sync():
    """
    Invoked by Frappe scheduler (e.g. all / 5min interval).
    CRITICAL: Respects user-defined sync schedule and auto_sync_enabled flag.
    Exits immediately if auto sync is disabled or manual only.
    """
    try:
        settings = frappe.get_single("Biometric Settings")
    except Exception:
        return

    # Auto sync guard: must be master enabled, auto_sync_enabled checked, and not Manual Only
    if not settings.enabled:
        return
    if not getattr(settings, "auto_sync_enabled", 0):
        return
    if getattr(settings, "sync_mode", "Manual Only") == "Manual Only":
        return

    frappe.set_user("Administrator")
    now = now_datetime()
    sync_mode = settings.sync_mode

    if sync_mode == "Interval in Minutes":
        interval = max(1, cint(getattr(settings, "sync_interval_minutes", 15) or 15))
        if settings.last_successful_sync:
            last_sync = get_datetime(settings.last_successful_sync)
            diff_seconds = (now - last_sync).total_seconds()
            # Leeway of 5 seconds to prevent minute skips caused by clock jitter
            min_required_seconds = (interval * 60) - 5
            if diff_seconds < min_required_seconds:
                return

        # Concurrency lock to prevent overlapping executions
        lock_key = "smartoffice_biometric_sync_lock"
        if frappe.cache().get_value(lock_key):
            frappe.logger("biometric").info("Biometric sync already in progress, skipping overlapping run.")
            return

        frappe.cache().set_value(lock_key, 1, expires_in_sec=120)
        try:
            # Trigger interval sync
            sync_smartoffice_logs(sync_type="Scheduled Interval")
        finally:
            frappe.cache().delete_value(lock_key)

    elif sync_mode == "Specific Times Daily":
        times_raw = settings.daily_sync_times or ""
        scheduled_times = [t.strip() for t in times_raw.split(",") if t.strip()]
        if not scheduled_times:
            return

        current_time_str = now.strftime("%H:%M")
        current_minute = now.hour * 60 + now.minute

        for t_str in scheduled_times:
            try:
                parts = t_str.split(":")
                target_minute = int(parts[0]) * 60 + int(parts[1])
                # Window of 4 minutes to trigger
                if 0 <= (current_minute - target_minute) < 5:
                    # Check if already synced today within this slot
                    if settings.last_successful_sync:
                        last_sync = get_datetime(settings.last_successful_sync)
                        if last_sync.date() == now.date():
                            last_minute = last_sync.hour * 60 + last_sync.minute
                            if abs(last_minute - target_minute) < 10:
                                # Already ran for this time slot today
                                continue

                    # Trigger daily scheduled sync for today
                    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
                    sync_smartoffice_logs(from_datetime=today_start, to_datetime=now, sync_type="Scheduled Daily Time")
                    break
            except Exception:
                continue


# -------------------------------------------------------------
# Whitelisted API Endpoints for Frontend / Client Call
# -------------------------------------------------------------

@frappe.whitelist()
def trigger_manual_sync(from_date=None, to_date=None):
    """
    Manual trigger from frontend Biometric Settings or Attendance dashboard.
    """
    frappe.only_for(["System Manager", "HR"])
    return sync_smartoffice_logs(from_datetime=from_date, to_datetime=to_date, sync_type="Manual")


@frappe.whitelist()
def test_connection():
    """
    Test SmartOffice WebAPI connectivity using current or stored credentials.
    """
    frappe.only_for(["System Manager", "HR"])
    try:
        client = SmartOfficeClient()
        # Query 1 minute window just to verify authentication & endpoint responsiveness
        now = now_datetime()
        one_min_ago = now - timedelta(minutes=1)
        client.get_device_logs(one_min_ago, now)
        return {
            "status": "success",
            "message": "Connected to SmartOffice WebAPI successfully!"
        }
    except Exception as e:
        return {
            "status": "error",
            "message": str(e)
        }


@frappe.whitelist()
def reprocess_unmapped_logs():
    """
    Reprocess biometric logs that had error status due to unmapped employee_id.
    """
    frappe.only_for(["System Manager", "HR"])
    unmapped_logs = frappe.get_all(
        "Biometric Log",
        filters={"processing_status": "Error"},
        or_filters=[{"employee": ["is", "not set"]}, {"employee": ""}],
        fields=["name", "employee_code", "log_datetime"]
    )

    resolved_count = 0
    affected_pairs = set()

    for item in unmapped_logs:
        emp = find_employee_by_code(item.employee_code)
        if emp:
            frappe.db.set_value(
                "Biometric Log",
                item.name,
                {
                    "employee": emp.name,
                    "employee_name": emp.employee_name,
                    "processing_status": "Pending",
                    "error_message": None
                }
            )
            log_dt = get_datetime(item.log_datetime)
            affected_pairs.add((emp.name, log_dt.date()))
            resolved_count += 1

    frappe.db.commit()

    processed_punches = 0
    if affected_pairs:
        sync_user = frappe.session.user or "Administrator"
        processed_punches = process_punches_for_employee_dates(affected_pairs, sync_user=sync_user)
        frappe.db.commit()

    return {
        "status": "success",
        "resolved_logs": resolved_count,
        "processed_punches": processed_punches
    }


@frappe.whitelist()
def get_biometric_status():
    """
    Returns high-level statistics for the Biometric integration dashboard/settings.
    """
    frappe.only_for(["System Manager", "HR"])
    settings = frappe.get_single("Biometric Settings")
    
    total_logs = frappe.db.count("Biometric Log")
    pending_logs = frappe.db.count("Biometric Log", {"processing_status": "Pending"})
    error_logs = frappe.db.count("Biometric Log", {"processing_status": "Error"})
    devices_count = frappe.db.count("Biometric Device", {"enabled": 1})

    recent_syncs = frappe.get_all(
        "Attendance Sync Log",
        fields=["name", "started_at", "completed_at", "sync_type", "records_received", "records_created", "status"],
        order_by="started_at desc",
        limit=5
    )

    return {
        "enabled": settings.enabled,
        "auto_sync_enabled": getattr(settings, "auto_sync_enabled", 0),
        "sync_mode": getattr(settings, "sync_mode", "Manual Only"),
        "sync_interval_minutes": getattr(settings, "sync_interval_minutes", 15),
        "daily_sync_times": getattr(settings, "daily_sync_times", ""),
        "last_successful_sync": settings.last_successful_sync,
        "last_sync_status": settings.last_sync_status,
        "last_error_message": settings.last_error_message,
        "total_logs": total_logs,
        "pending_logs": pending_logs,
        "error_logs": error_logs,
        "devices_count": devices_count,
        "recent_syncs": recent_syncs
    }
