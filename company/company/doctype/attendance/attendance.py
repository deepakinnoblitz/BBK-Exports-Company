import hashlib
from datetime import datetime, timedelta
import frappe
from frappe.model.document import Document
class Attendance(Document):
    def before_insert(self):
        user = frappe.session.user or "Administrator"
        if not self.created_by_name:
            self.created_by_name = self.get_user_display_name(self.owner or user)
        if not self.modified_by_name:
            self.modified_by_name = self.get_user_display_name(user)

    def before_save(self):
        user = frappe.session.user or "Administrator"
        if not self.created_by_name:
            self.created_by_name = self.get_user_display_name(self.owner or user)
        self.modified_by_name = self.get_user_display_name(user)

    @staticmethod
    def get_user_display_name(user_id):
        if not user_id:
            return "Administrator"
        if user_id.lower() == "administrator":
            return "Administrator"
        full_name = frappe.db.get_value("User", user_id, "full_name")
        return full_name or user_id

    def validate(self):
        self.docstatus = 0
        self.check_duplicate_attendance()
        self.populate_shift()
        self.sync_punches_data()
        self.calculate_working_hours()

    def on_trash(self):
        self.clear_biometric_logs_on_delete()
        self.revert_permission_allocation()

    def revert_permission_allocation(self):
        """Revert deducted permission minutes from Leave Allocation when Attendance is deleted or unchecked."""
        alloc_ref = getattr(self, "permission_allocation_ref", None)
        deducted = frappe.utils.cint(getattr(self, "permission_minutes_deducted", 0))
        if alloc_ref and deducted > 0 and frappe.db.exists("Leave Allocation", alloc_ref):
            current_taken = frappe.utils.flt(
                frappe.db.get_value("Leave Allocation", alloc_ref, "total_leaves_taken") or 0
            )
            new_taken = max(0.0, current_taken - deducted)
            frappe.db.set_value("Leave Allocation", alloc_ref, "total_leaves_taken", new_taken)

    def clear_biometric_logs_on_delete(self):
        """Clear Biometric Log rows when biometric-generated Attendance is deleted so re-syncing can recreate it."""
        punch_log_names = [
            p.biometric_log
            for p in (self.get("punches") or [])
            if getattr(p, "biometric_log", None)
        ]

        if self.manual and not punch_log_names:
            return

        if punch_log_names:
            frappe.db.delete("Biometric Log", {"name": ["in", punch_log_names]})

        if not self.manual and self.employee and self.attendance_date:
            date_str = str(self.attendance_date)[:10]
            frappe.db.sql(
                """
                DELETE FROM `tabBiometric Log`
                WHERE employee = %s
                  AND log_datetime >= %s
                  AND log_datetime <= %s
                """,
                (self.employee, f"{date_str} 00:00:00", f"{date_str} 23:59:59"),
            )

    def check_duplicate_attendance(self):
        existing_attendance = frappe.db.exists("Attendance", {
            "employee": self.employee,
            "attendance_date": self.attendance_date,
            "name": ["!=", self.name]
        })
        if existing_attendance:
            frappe.throw(f"Attendance record already exists for Employee {self.employee} on {self.attendance_date}")

    def populate_shift(self):
        self.shift = (self.shift or "").strip() or None
        if (
            not self.is_new()
            and (self.has_value_changed("employee") or self.has_value_changed("attendance_date"))
            and not self.has_value_changed("shift")
        ):
            self.shift = None

        if not self.shift and self.employee:
            from company.company.shift_roster_api import get_applicable_shift
            res = get_applicable_shift(self.employee, self.attendance_date)
            if res and res.get("shift"):
                self.shift = res["shift"]
            else:
                self.shift = frappe.db.get_value("Employee", self.employee, "shift") or None

    def sync_punches_data(self):
        if not self.get("attendance_punches"):
            return

        valid_punches = [p for p in self.attendance_punches if p.punch_time]
        if not valid_punches:
            return

        # Sort chronologically by punch_time
        valid_punches.sort(key=lambda p: str(p.punch_time))

        def _extract_time_str(dt_val):
            if not dt_val:
                return None
            if isinstance(dt_val, str):
                parts = dt_val.strip().split(" ")
                t = parts[-1]
                if len(t) == 5:
                    return f"{t}:00"
                return t
            if hasattr(dt_val, "strftime"):
                return dt_val.strftime("%H:%M:%S")
            return str(dt_val)

        in_punches = [p for p in valid_punches if p.punch_type == "IN"]
        out_punches = [p for p in valid_punches if p.punch_type == "OUT"]

        first_in = in_punches[0] if in_punches else valid_punches[0]
        last_out = out_punches[-1] if out_punches else (valid_punches[-1] if len(valid_punches) > 1 else None)

        def _is_empty_or_zero(val):
            if not val or val in ["00:00", "00:00:00"]:
                return True
            if isinstance(val, timedelta) and val.total_seconds() == 0:
                return True
            return False

        if not self.attendance_source:
            sources = [p.source for p in valid_punches if p.source]
            if sources and all(s == "Biometric" for s in sources):
                self.attendance_source = "Biometric"
            else:
                self.attendance_source = "Manual"

        ignore_biometric_out = False
        if not self.manual and self.attendance_source == "Biometric" and first_in and last_out:
            try:
                first_in_dt = frappe.utils.get_datetime(first_in.punch_time)
                last_out_dt = frappe.utils.get_datetime(last_out.punch_time)
                if 0 <= (last_out_dt - first_in_dt).total_seconds() < 3600:
                    ignore_biometric_out = True
            except Exception:
                pass

        # If not manually overridden or times are blank/00:00:00, sync from punches
        if not self.manual or _is_empty_or_zero(self.in_time):
            if first_in:
                self.in_time = _extract_time_str(first_in.punch_time)

        if ignore_biometric_out:
            self.out_time = None
        elif not self.manual or _is_empty_or_zero(self.out_time):
            if last_out:
                self.out_time = _extract_time_str(last_out.punch_time)

    def calculate_working_hours(self):

        # ------------------------------
        # 1️⃣ LEAVE TYPE LOGIC
        # ------------------------------
        # If leave type exists AND no in/out time => full leave
        if self.leave_type and (not self.in_time and not self.out_time):
            self.status = "On Leave"
            self.punching_status = "No Punches"
            self.working_hours_display = "0:00"
            self.working_hours_decimal = 0
            self.official_overtime = "0:00"
            self.unofficial_overtime = "0:00"
            return

        # DO NOT force "On Leave" when Half Day + Leave Type
        # allow working hours to be calculated normally

        # ------------------------------
        # 2️⃣ TIME NORMALIZATION
        #-------------------------------
        def _to_time_str(val):
            if not val or val in ["00:00", "00:00:00"]:
                return None
            if isinstance(val, timedelta):
                total_sec = int(val.total_seconds())
                return f"{total_sec // 3600:02d}:{(total_sec % 3600) // 60:02d}:{total_sec % 60:02d}"
            if hasattr(val, "strftime"):
                return val.strftime("%H:%M:%S")
            return str(val)

        in_time = _to_time_str(self.in_time)
        out_time = _to_time_str(self.out_time)

        # No time → Absent (unless Holiday or Compensatory Off)
        if not in_time and not out_time:
            self.punching_status = "No Punches"
            if self.leave_type:
                self.status = "On Leave"
            elif self.status in ["Holiday", "Compensatory Off"]:
                pass
            else:
                self.status = "Absent"

            self.working_hours_display = "0:00"
            self.working_hours_decimal = 0
            self.official_overtime = "0:00"
            self.unofficial_overtime = "0:00"
            return


        # ------------------------------
        # 3️⃣ FETCH SHIFT & EARLY CHECK-IN ADJUSTMENT
        # ------------------------------
        self.populate_shift()

        shift_doc = None
        if self.shift:
            shift_doc = frappe.db.get_value(
                "Shift",
                self.shift,
                [
                    "start_time",
                    "end_time",
                    "lunch_hours",
                    "break_hours",
                    "allow_overtime",
                    "overtime_hours",
                    "min_overtime_minutes",
                    "half_day_threshold_type",
                    "min_hours_for_half_day",
                    "half_day_working_hours",
                    "present_grace_minutes",
                    "half_day_cutoff_time",
                    "include_lunch_for_half_day",
                    "include_break_for_half_day",
                    "enable_early_in_adjustment",
                    "early_in_employee_types",
                    "early_in_target_time",
                    "enable_early_in_variation",
                    "early_in_variation_minutes",
                    "count_working_hours_from_adjusted_in",
                ],
                as_dict=True
            )

        fmt = "%H:%M:%S"
        if in_time and shift_doc:
            if frappe.utils.cint(shift_doc.get("enable_early_in_adjustment")):
                emp_type = frappe.db.get_value("Employee", self.employee, "employee_type") if self.employee else ""
                allowed_raw = shift_doc.get("early_in_employee_types") or ""
                allowed_types = {
                    t.strip().lower()
                    for t in allowed_raw.replace("\n", ",").split(",")
                    if t.strip()
                }
                if (emp_type or "").strip().lower() in allowed_types:
                    target_str = _to_time_str(shift_doc.get("early_in_target_time")) or "08:15:00"
                    target_dt = datetime.strptime(target_str, fmt)
                    in_dt = datetime.strptime(in_time, fmt)
                    if in_dt < target_dt:
                        use_var = bool(frappe.utils.cint(shift_doc.get("enable_early_in_variation")))
                        var_mins = max(0, int(shift_doc.get("early_in_variation_minutes") or 0)) if use_var else 0
                        if var_mins > 0:
                            seed = f"{self.employee or ''}:{self.attendance_date or ''}"
                            digest = int(hashlib.md5(seed.encode("utf-8")).hexdigest()[:8], 16)
                            offset_secs = digest % (var_mins * 60 + 1)
                            adj_dt = target_dt + timedelta(seconds=offset_secs)
                        else:
                            adj_dt = target_dt
                        adj_str = adj_dt.strftime(fmt)
                        self.in_time = adj_str
                        if frappe.utils.cint(shift_doc.get("count_working_hours_from_adjusted_in", 1)):
                            in_time = adj_str
            elif shift_doc.get("start_time"):
                s_start_str = _to_time_str(shift_doc.start_time)
                if s_start_str:
                    s_start_dt = datetime.strptime(s_start_str, fmt)
                    in_dt = datetime.strptime(in_time, fmt)
                    s_end_str = _to_time_str(shift_doc.get("end_time")) if shift_doc.get("end_time") else None
                    if s_end_str:
                        s_end_dt = datetime.strptime(s_end_str, fmt)
                        is_overnight = s_end_dt < s_start_dt
                        if not is_overnight:
                            out_dt = datetime.strptime(out_time, fmt) if out_time else None
                            if in_dt < s_start_dt and (not out_dt or out_dt > s_start_dt or out_dt < in_dt):
                                in_time = s_start_str
                                self.in_time = s_start_str
                        else:
                            if s_end_dt < in_dt < s_start_dt:
                                in_time = s_start_str
                                self.in_time = s_start_str
                    elif in_dt < s_start_dt:
                        in_time = s_start_str
                        self.in_time = s_start_str

        # Only one time → Present (OUT/IN Punch Pending) + Punching Status Missing OUT / Missing IN
        if (in_time and not out_time) or (not in_time and out_time):
            self.punching_status = "Missing OUT" if (in_time and not out_time) else "Missing IN"
            if self.leave_type:
                self.status = "On Leave"
            elif self.status in ["Holiday", "Compensatory Off"]:
                pass
            else:
                self.status = "Present"
            self.working_hours_display = "0:00"
            self.working_hours_decimal = 0
            self.official_overtime = "0:00"
            self.unofficial_overtime = "0:00"
            return

        def _parse_duration_minutes(time_val):
            time_str = _to_time_str(time_val)
            if not time_str:
                return 0
            try:
                parts = time_str.split(":")
                h = int(parts[0])
                m = int(parts[1]) if len(parts) > 1 else 0
                return h * 60 + m
            except Exception:
                return 0

        lunch_minutes = _parse_duration_minutes(shift_doc.get("lunch_hours")) if shift_doc else 0
        break_minutes = _parse_duration_minutes(shift_doc.get("break_hours")) if shift_doc else 0
        total_break_minutes = lunch_minutes + break_minutes

        # ------------------------------
        # 4️⃣ CALCULATE WORKING HOURS
        #------------------------------
        start = datetime.strptime(in_time, fmt)
        end = datetime.strptime(out_time, fmt)

        # Overnight shift support
        if end < start:
            end += timedelta(days=1)

        elapsed_seconds = (end - start).total_seconds()
        total_minutes = int(elapsed_seconds / 60)

        # Guard: for non-manual Biometric attendance without longer raw punches, ignore out_time if < 1 hour
        ignore_short_biometric = False
        if not self.manual and self.attendance_source == "Biometric" and 0 <= elapsed_seconds < 3600:
            raw_punches = [p for p in (self.get("attendance_punches") or []) if p.punch_time]
            if not raw_punches:
                ignore_short_biometric = True
            else:
                raw_punches.sort(key=lambda p: str(p.punch_time))
                try:
                    raw_in = frappe.utils.get_datetime(raw_punches[0].punch_time)
                    raw_out = frappe.utils.get_datetime(raw_punches[-1].punch_time)
                    if 0 <= (raw_out - raw_in).total_seconds() < 3600:
                        ignore_short_biometric = True
                except Exception:
                    ignore_short_biometric = True

        if total_minutes <= 0 or ignore_short_biometric:
            self.out_time = None
            self.punching_status = "Missing OUT"
            if self.leave_type:
                self.status = "On Leave"
            elif self.status in ["Holiday", "Compensatory Off"]:
                pass
            else:
                self.status = "Present"
            self.working_hours_display = "0:00"
            self.working_hours_decimal = 0
            self.official_overtime = "0:00"
            self.unofficial_overtime = "0:00"
            return

        self.punching_status = "Complete"

        # Deduct lunch & break hours from elapsed time
        if total_minutes > total_break_minutes:
            net_working_minutes = total_minutes - total_break_minutes
        else:
            net_working_minutes = total_minutes

        incl_lunch_hd = bool(shift_doc and frappe.utils.cint(shift_doc.get("include_lunch_for_half_day")))
        incl_break_hd = bool(shift_doc and frappe.utils.cint(shift_doc.get("include_break_for_half_day")))
        hd_break_minutes = (lunch_minutes if incl_lunch_hd else 0) + (break_minutes if incl_break_hd else 0)
        if total_minutes > hd_break_minutes:
            hd_net_minutes = total_minutes - hd_break_minutes
        else:
            hd_net_minutes = total_minutes

        # ------------------------------
        # 5️⃣ AUTO STATUS BASED ON HALF DAY THRESHOLD
        # ------------------------------
        display_minutes = net_working_minutes
        # Only auto-set if user did NOT pick a leave type
        if not self.leave_type:
            is_perm = bool(frappe.utils.cint(getattr(self, "is_permission", 0)))
            min_hd_hours = float(shift_doc.get("min_hours_for_half_day") or 0) if shift_doc else 0.0
            min_hd_minutes = int(min_hd_hours * 60)
            hd_type = (shift_doc.get("half_day_threshold_type") or "By Working Hours") if shift_doc else "By Working Hours"

            if hd_type == "By Timing" and shift_doc and shift_doc.get("half_day_cutoff_time"):
                cutoff_str = _to_time_str(shift_doc.half_day_cutoff_time)
                cutoff_dt = datetime.strptime(cutoff_str, fmt)
                s_start_tmp = datetime.strptime(_to_time_str(shift_doc.start_time), fmt) if shift_doc.get("start_time") else start
                s_end_tmp = datetime.strptime(_to_time_str(shift_doc.end_time), fmt) if shift_doc.get("end_time") else end
                if cutoff_dt < s_start_tmp:
                    cutoff_dt += timedelta(days=1)
                if s_end_tmp < s_start_tmp:
                    s_end_tmp += timedelta(days=1)

                grace_minutes = max(0, int(shift_doc.get("present_grace_minutes") or 0))
                max_hd_hours = float(shift_doc.get("half_day_working_hours") or 8.0)
                effective_present_minutes = max(min_hd_minutes, int(max_hd_hours * 60) - grace_minutes) if max_hd_hours > 0 else 0

                if start <= s_start_tmp and end >= s_end_tmp:
                    self.status = "Present"
                    display_minutes = net_working_minutes
                elif start <= s_start_tmp and cutoff_dt <= end < s_end_tmp:
                    if is_perm or (grace_minutes > 0 and (end >= s_end_tmp - timedelta(minutes=grace_minutes) or (effective_present_minutes > 0 and net_working_minutes >= effective_present_minutes))):
                        self.status = "Present"
                        display_minutes = net_working_minutes
                    else:
                        self.status = "Half Day"
                        display_minutes = hd_net_minutes
                elif start <= s_start_tmp and end < cutoff_dt:
                    self.status = "Absent"
                    display_minutes = hd_net_minutes
                elif s_start_tmp < start <= cutoff_dt and end >= s_end_tmp:
                    if is_perm or (grace_minutes > 0 and (start <= s_start_tmp + timedelta(minutes=grace_minutes) or (effective_present_minutes > 0 and net_working_minutes >= effective_present_minutes))):
                        self.status = "Present"
                        display_minutes = net_working_minutes
                    else:
                        self.status = "Half Day"
                        display_minutes = hd_net_minutes
                elif start > s_start_tmp and cutoff_dt <= end < s_end_tmp:
                    display_minutes = hd_net_minutes
                    self.status = "Absent" if (min_hd_minutes > 0 and hd_net_minutes < min_hd_minutes) else "Half Day"
                elif start > cutoff_dt and end >= s_end_tmp:
                    display_minutes = hd_net_minutes
                    self.status = "Absent" if (min_hd_minutes > 0 and hd_net_minutes < min_hd_minutes) else "Half Day"
                else:
                    self.status = "Absent"
                    display_minutes = hd_net_minutes
            else:
                max_hd_hours = float(shift_doc.get("half_day_working_hours") or 4.0) if shift_doc else 4.0
                if max_hd_hours <= 0:
                    max_hd_hours = 4.0
                max_hd_minutes = int(max_hd_hours * 60)
                grace_minutes = max(0, int(shift_doc.get("present_grace_minutes") or 0)) if shift_doc else 0
                effective_present_minutes = max(min_hd_minutes, max_hd_minutes - grace_minutes)
                if net_working_minutes >= effective_present_minutes or is_perm:
                    display_minutes = net_working_minutes
                    if min_hd_minutes > 0 and net_working_minutes < min_hd_minutes:
                        self.status = "Absent"
                    else:
                        self.status = "Present"
                else:
                    display_minutes = net_working_minutes if hd_net_minutes >= max_hd_minutes else hd_net_minutes
                    if min_hd_minutes > 0 and display_minutes < min_hd_minutes:
                        self.status = "Absent"
                    else:
                        self.status = "Half Day"
        elif self.status == "Half Day":
            max_hd_hours = float(shift_doc.get("half_day_working_hours") or 4.0) if shift_doc else 4.0
            if max_hd_hours <= 0:
                max_hd_hours = 4.0
            max_hd_minutes = int(max_hd_hours * 60)
            display_minutes = net_working_minutes if hd_net_minutes >= max_hd_minutes else hd_net_minutes

        reg_hours = display_minutes // 60
        reg_minutes = display_minutes % 60
        self.working_hours_display = f"{reg_hours}:{reg_minutes:02d}"
        self.working_hours_decimal = round(display_minutes / 60, 2)

        # ------------------------------
        # 6️⃣ OVERTIME CALCULATION (OFFICIAL & UNOFFICIAL)
        #------------------------------
        if shift_doc and shift_doc.get("end_time"):
            s_end_str = _to_time_str(shift_doc.end_time)
            s_end = datetime.strptime(s_end_str, fmt)

            # Adjust shift end for overnight if start_time > end_time
            if shift_doc.get("start_time"):
                s_start_str = _to_time_str(shift_doc.start_time)
                s_start = datetime.strptime(s_start_str, fmt)
                if s_end < s_start:
                    s_end += timedelta(days=1)
                shift_duration_minutes = int((s_end - s_start).total_seconds() / 60)
                shift_standard_minutes = max(0, shift_duration_minutes - total_break_minutes)
            else:
                shift_standard_minutes = max(0, 9 * 60 - total_break_minutes)

            # Extra time worked after shift end
            extra_seconds = (end - s_end).total_seconds()
            post_shift_minutes = max(0, int(extra_seconds / 60))
            excess_worked_minutes = max(0, net_working_minutes - shift_standard_minutes)

            if post_shift_minutes > 0:
                extra_minutes = min(post_shift_minutes, excess_worked_minutes)
            else:
                extra_minutes = 0

            min_threshold = int(shift_doc.get("min_overtime_minutes") or 0)
            if extra_minutes < min_threshold:
                extra_minutes = 0

            # Unofficial Overtime: All overtime in log past shift end
            unoff_h = extra_minutes // 60
            unoff_m = extra_minutes % 60
            self.unofficial_overtime = f"{unoff_h}:{unoff_m:02d}"

            # Official Overtime: Capped by shift overtime_hours if allowed
            if shift_doc.get("allow_overtime"):
                max_official_hours = float(shift_doc.get("overtime_hours") or 0)
                max_official_minutes = int(max_official_hours * 60)
                official_minutes = min(extra_minutes, max_official_minutes)
            else:
                official_minutes = 0

            off_h = official_minutes // 60
            off_m = official_minutes % 60
            self.official_overtime = f"{off_h}:{off_m:02d}"

        else:
            # Fallback when no shift is assigned: standard 9 hours threshold
            overtime_minutes = max(0, net_working_minutes - 9 * 60)
            ot_hours = overtime_minutes // 60
            ot_minutes = overtime_minutes % 60

            self.official_overtime = f"{ot_hours}:{ot_minutes:02d}"
            self.unofficial_overtime = f"{ot_hours}:{ot_minutes:02d}"


@frappe.whitelist()
def save_attendance_record(doc):
    frappe.only_for(["System Manager", "HR Manager", "HR", "Administrator"])

    import json
    if isinstance(doc, str):
        doc = json.loads(doc)

    name = doc.get("name")
    punches_data = doc.get("attendance_punches") or []
    current_user = frappe.session.user or "Administrator"
    user_display_name = Attendance.get_user_display_name(current_user)

    deduct_perm = bool(frappe.utils.cint(doc.get("deduct_permission_allocation")))
    deduct_mins = frappe.utils.cint(doc.get("permission_deduct_minutes") or 60)

    ignored_fields = [
        "name", "doctype", "attendance_punches", "creation", "modified", "modified_by",
        "owner", "docstatus", "created_by_name", "modified_by_name",
        "deduct_permission_allocation", "permission_deduct_minutes",
        "permission_allocation_ref", "permission_minutes_deducted",
    ]

    if name and frappe.db.exists("Attendance", name):
        att_doc = frappe.get_doc("Attendance", name)
        att_doc.update({k: v for k, v in doc.items() if k not in ignored_fields})
        att_doc.docstatus = 0
        att_doc.manual = 1
        att_doc.attendance_source = "Manual"
        att_doc.modified_by = current_user
        att_doc.modified_by_name = user_display_name

        if not frappe.utils.cint(att_doc.is_permission) and getattr(att_doc, "permission_allocation_ref", None):
            att_doc.revert_permission_allocation()
            att_doc.permission_allocation_ref = None
            att_doc.permission_minutes_deducted = 0

        # Cleanly rebuild attendance punches
        att_doc.set("attendance_punches", [])
        for p in punches_data:
            if p.get("punch_time"):
                att_doc.append("attendance_punches", {
                    "punch_time": p.get("punch_time"),
                    "punch_type": p.get("punch_type") or "IN",
                    "device": p.get("device") or None,
                    "serial_number": p.get("serial_number") or None,
                    "source": p.get("source") or "Manual",
                    "biometric_log": p.get("biometric_log") or None
                })
        att_doc.save(ignore_permissions=True)
    else:
        att_doc = frappe.get_doc({
            "doctype": "Attendance",
            **{k: v for k, v in doc.items() if k not in ignored_fields},
            "manual": 1,
            "attendance_source": "Manual",
            "owner": current_user,
            "created_by_name": user_display_name,
            "modified_by": current_user,
            "modified_by_name": user_display_name,
            "docstatus": 0
        })
        for p in punches_data:
            if p.get("punch_time"):
                att_doc.append("attendance_punches", {
                    "punch_time": p.get("punch_time"),
                    "punch_type": p.get("punch_type") or "IN",
                    "device": p.get("device") or None,
                    "serial_number": p.get("serial_number") or None,
                    "source": p.get("source") or "Manual",
                    "biometric_log": p.get("biometric_log") or None
                })
        att_doc.insert(ignore_permissions=True)

    if frappe.utils.cint(att_doc.is_permission) == 1 and deduct_perm and not getattr(att_doc, "permission_allocation_ref", None):
        perm_types = frappe.get_all("Leave Type", filters={"is_permission": 1}, pluck="name")
        if not perm_types:
            frappe.throw("No Permission Leave Type (Is Permission) is configured.")
        allocs = frappe.get_all(
            "Leave Allocation",
            filters={
                "employee": att_doc.employee,
                "leave_type": ["in", perm_types],
                "status": "Approved",
                "docstatus": ["<", 2],
                "from_date": ["<=", att_doc.attendance_date],
                "to_date": [">=", att_doc.attendance_date],
            },
            fields=["name", "total_leaves_taken"],
            order_by="creation asc",
            limit=1,
        )
        if not allocs:
            frappe.throw(f"No approved Permission Leave Allocation found for {att_doc.employee} on {att_doc.attendance_date}.")

        alloc = allocs[0]
        new_taken = frappe.utils.flt(alloc.get("total_leaves_taken") or 0) + deduct_mins
        frappe.db.set_value("Leave Allocation", alloc["name"], "total_leaves_taken", new_taken)
        frappe.db.set_value(
            "Attendance",
            att_doc.name,
            {
                "permission_allocation_ref": alloc["name"],
                "permission_minutes_deducted": deduct_mins,
            },
            update_modified=False,
        )
        att_doc.permission_allocation_ref = alloc["name"]
        att_doc.permission_minutes_deducted = deduct_mins

    return att_doc.as_dict()


@frappe.whitelist()
def recalculate_attendance(from_date, to_date, employee=None, status=None):
    """Recalculate working hours, status, and overtime for existing Attendance records."""
    frappe.has_permission("Attendance", "write", throw=True)

    if not from_date or not to_date:
        frappe.throw("From Date and To Date are required.")

    from_d = frappe.utils.getdate(from_date)
    to_d = frappe.utils.getdate(to_date)
    if from_d > to_d:
        frappe.throw("To Date must be on or after From Date.")

    filters = {
        "attendance_date": ["between", [str(from_d), str(to_d)]],
        "docstatus": ["<", 2],
    }
    if employee and str(employee).strip():
        filters["employee"] = str(employee).strip()
    if status and str(status).strip() and str(status).strip() != "All":
        filters["status"] = str(status).strip()

    names = frappe.get_all("Attendance", filters=filters, pluck="name")
    updated = 0

    for name in names:
        doc = frappe.get_doc("Attendance", name)
        before = (
            doc.status,
            str(doc.in_time or ""),
            doc.working_hours_display,
            doc.official_overtime,
            doc.unofficial_overtime,
        )
        doc.save(ignore_permissions=True)
        after = (
            doc.status,
            str(doc.in_time or ""),
            doc.working_hours_display,
            doc.official_overtime,
            doc.unofficial_overtime,
        )
        if after != before:
            updated += 1

    frappe.db.commit()
    return {"total": len(names), "updated": updated}
