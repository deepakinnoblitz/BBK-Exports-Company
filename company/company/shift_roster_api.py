# -*- coding: utf-8 -*-
# Copyright (c) 2026, Frappe Technologies and contributors
# For license information, please see license.txt

import json
import calendar
from datetime import datetime, date, timedelta
import frappe
from frappe.utils import getdate, now_datetime, cint, flt

# ----------------------------------------------------------------------
# WEEKLY OFF & SECURITY SHIFT HELPERS
# ----------------------------------------------------------------------

WEEKDAY_NAME_TO_INT = {
	"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
	"friday": 4, "saturday": 5, "sunday": 6
}

def is_security_employee(employee_doc_or_id):
	"""Returns True if the employee belongs to Security (type, department, designation, or shift)."""
	if not employee_doc_or_id:
		return False
	if isinstance(employee_doc_or_id, str):
		emp = frappe.db.get_value("Employee", employee_doc_or_id, ["employee_type", "department", "designation", "shift"], as_dict=True)
	elif hasattr(employee_doc_or_id, "get"):
		emp = employee_doc_or_id
	else:
		emp = getattr(employee_doc_or_id, "__dict__", {})

	if not emp:
		return False

	emp_type = (emp.get("employee_type") or "").strip().lower()
	dept = (emp.get("department") or "").strip().lower()
	desig = (emp.get("designation") or "").strip().lower()
	shift = (emp.get("shift") or "").strip().lower()

	return "security" in emp_type or "security" in dept or "security" in desig or "security" in shift

def get_employee_weekly_off_weekday(employee_id_or_doc, shift_id=None):
	"""
	Returns integer weekday (0=Monday, 6=Sunday).
	For Security employees:
	  1. Check Employee.weekly_off
	  2. Default to Sunday (6)
	For non-Security employees:
	  Defaults strictly to Sunday (6)
	"""
	if not employee_id_or_doc:
		return 6

	if isinstance(employee_id_or_doc, str):
		emp = frappe.db.get_value("Employee", employee_id_or_doc, ["name", "weekly_off", "employee_type", "department", "designation"], as_dict=True)
	elif hasattr(employee_id_or_doc, "get"):
		emp = employee_id_or_doc
	else:
		emp = getattr(employee_id_or_doc, "__dict__", {})

	if not emp:
		return 6

	# Check if Security employee
	if not is_security_employee(emp):
		return 6

	# 1. Employee-level weekly off
	emp_wo = (emp.get("weekly_off") or "").strip().lower()
	if emp_wo in WEEKDAY_NAME_TO_INT:
		return WEEKDAY_NAME_TO_INT[emp_wo]

	# 2. Default to Sunday (6)
	return 6

def is_employee_weekly_off(employee_id_or_doc, target_date, shift_id=None):
	"""Returns True if target_date is this employee's weekly-off day."""
	if not target_date:
		return False
	target_d = getdate(target_date)
	wo_weekday = get_employee_weekly_off_weekday(employee_id_or_doc, shift_id)
	return target_d.weekday() == wo_weekday


def get_holiday_context_for_range(start_date, end_date):
	"""
	Fetch assigned Holiday Lists for the months overlapping [start_date, end_date].
	Returns:
	  - assigned_months: set of (year, month_int) tuples that have a Holiday List
	  - holiday_map: dict {date_obj: description} for Holidays (is_holiday=1)
	  - hl_week_off_dates: set of date_obj marked as Week Off (is_working_day=0, is_holiday=0)
	"""
	start_d = getdate(start_date)
	end_d = getdate(end_date)
	years = list(range(start_d.year, end_d.year + 1))

	holiday_lists = frappe.get_all(
		"Holiday List",
		fields=["name", "year", "month_year"],
		filters={"year": ["in", years]},
	)
	assigned_months = set()
	hl_names = []
	for hl in holiday_lists:
		if hl.year and hl.month_year:
			assigned_months.add((cint(hl.year), cint(hl.month_year)))
			hl_names.append(hl.name)

	holiday_map = {}
	hl_week_off_dates = set()
	if hl_names:
		rows = frappe.get_all(
			"Holidays",
			fields=["holiday_date", "description", "is_holiday", "is_working_day"],
			filters={
				"parent": ["in", hl_names],
				"holiday_date": ["between", [start_d.strftime("%Y-%m-%d"), end_d.strftime("%Y-%m-%d")]],
			},
		)
		for h in rows:
			hd = getdate(h.holiday_date)
			if (hd.year, hd.month) not in assigned_months:
				continue
			if cint(h.is_holiday) == 1:
				holiday_map[hd] = (h.description or "").strip() or "Holiday"
			elif cint(h.is_working_day) == 0:
				desc = (h.description or "").strip()
				if desc.lower() not in ("sunday", "weekly off", "week off", ""):
					holiday_map[hd] = desc
				else:
					hl_week_off_dates.add(hd)

	return assigned_months, holiday_map, hl_week_off_dates


def is_date_weekly_off_for_emp(emp, d_obj, assigned_months, hl_week_off_dates):
	"""
	Determine if d_obj is a Week Off for emp:
	- If no Holiday List is assigned to (d_obj.year, d_obj.month), return False.
	- If Employee.weekly_off is configured to a custom weekday (non-Sunday), use that weekday.
	- Otherwise use dates marked as Week Off in the assigned Holiday List (or Sunday if weekly_off == 'Sunday').
	"""
	if (d_obj.year, d_obj.month) not in assigned_months:
		return False

	emp_wo = (emp.get("weekly_off") or "").strip().lower() if hasattr(emp, "get") else (getattr(emp, "weekly_off", "") or "").strip().lower()
	if emp_wo in WEEKDAY_NAME_TO_INT:
		if emp_wo != "sunday":
			return d_obj.weekday() == WEEKDAY_NAME_TO_INT[emp_wo]
		return d_obj in hl_week_off_dates or d_obj.weekday() == 6

	return d_obj in hl_week_off_dates


# ----------------------------------------------------------------------
# 1. CENTRAL SHIFT RESOLVER
# ----------------------------------------------------------------------

@frappe.whitelist()
def get_applicable_shift(employee, attendance_date):
	"""
	Central resolver to determine an employee's applicable shift for a given date.
	Resolution Order:
	  1. Date-specific Employee Shift Roster assignment (Active)
	  2. Shift Rotation schedule assignment (Active)
	  3. Employee's Default Shift from Employee record
	"""
	if not employee or not attendance_date:
		return None

	target_date = getdate(attendance_date)
	date_str = target_date.strftime("%Y-%m-%d")

	# 1. Check Date-specific Employee Shift Roster
	roster = frappe.db.sql("""
		SELECT name, shift, shift_name, assignment_type, effective_from, effective_to
		FROM `tabEmployee Shift Roster`
		WHERE employee = %(employee)s
		  AND status = 'Active'
		  AND effective_from <= %(date_str)s
		  AND (effective_to IS NULL OR effective_to >= %(date_str)s)
		ORDER BY modified DESC
		LIMIT 1
	""", {"employee": employee, "date_str": date_str}, as_dict=1)

	if roster and roster[0].shift:
		r = roster[0]
		shift_details = get_shift_metadata(r.shift)
		return {
			"shift": r.shift,
			"shift_name": r.shift_name or (shift_details.get("shift_name") if shift_details else r.shift),
			"source": "ROSTER",
			"roster_id": r.name,
			"assignment_type": r.assignment_type,
			"details": shift_details
		}

	# 2. Check Active Shift Rotation
	rotations = frappe.db.sql("""
		SELECT r.name, r.rotation_name, r.frequency, r.start_date, r.end_date,
		       r.exclude_holidays, r.exclude_weekly_offs, r.department
		FROM `tabShift Rotation` r
		INNER JOIN `tabShift Rotation Assignee` a ON a.parent = r.name
		WHERE a.employee = %(employee)s
		  AND r.status = 'Active'
		  AND r.start_date <= %(date_str)s
		  AND r.end_date >= %(date_str)s
		ORDER BY r.modified DESC
	""", {"employee": employee, "date_str": date_str}, as_dict=1)

	if not rotations:
		# Also check department level rotation
		emp_dept = frappe.db.get_value("Employee", employee, "department")
		if emp_dept:
			rotations = frappe.db.sql("""
				SELECT name, rotation_name, frequency, start_date, end_date,
				       exclude_holidays, exclude_weekly_offs, department
				FROM `tabShift Rotation`
				WHERE department = %(department)s
				  AND status = 'Active'
				  AND start_date <= %(date_str)s
				  AND end_date >= %(date_str)s
				ORDER BY modified DESC
			""", {"department": emp_dept, "date_str": date_str}, as_dict=1)

	for rot in rotations:
		# Check if today is a weekly-off or holiday and rotation excludes it
		is_weekly_off = is_employee_weekly_off(employee, target_date)
		if rot.exclude_weekly_offs and is_weekly_off:
			continue

		if rot.exclude_holidays and is_holiday_for_date(target_date):
			continue

		# Calculate sequence index
		sequences = frappe.db.sql("""
			SELECT step_number, shift, shift_name
			FROM `tabShift Rotation Sequence`
			WHERE parent = %(parent)s
			ORDER BY step_number ASC
		""", {"parent": rot.name}, as_dict=1)

		if not sequences:
			continue

		seq_count = len(sequences)
		start = getdate(rot.start_date)
		days_diff = (target_date - start).days

		if days_diff < 0:
			continue

		freq = (rot.frequency or "Weekly").lower()
		if freq == "daily":
			step_idx = days_diff % seq_count
		elif freq == "bi-weekly":
			step_idx = (days_diff // 14) % seq_count
		elif freq == "monthly":
			months_diff = (target_date.year - start.year) * 12 + (target_date.month - start.month)
			step_idx = months_diff % seq_count
		else:  # Weekly default
			step_idx = (days_diff // 7) % seq_count

		selected_seq = sequences[step_idx]
		shift_details = get_shift_metadata(selected_seq.shift)
		return {
			"shift": selected_seq.shift,
			"shift_name": selected_seq.shift_name or (shift_details.get("shift_name") if shift_details else selected_seq.shift),
			"source": "ROTATION",
			"rotation_name": rot.rotation_name,
			"step_number": selected_seq.step_number,
			"details": shift_details
		}

	# 3. Fallback: Employee Default Shift, preserving pre-change default for historical dates
	default_shift = frappe.db.get_value("Employee", employee, "shift")
	history_map = get_default_shift_change_history_map([employee])
	default_shift = resolve_default_shift_for_date(default_shift, target_date, history_map.get(employee))
	if default_shift:
		shift_details = get_shift_metadata(default_shift)
		return {
			"shift": default_shift,
			"shift_name": shift_details.get("shift_name") if shift_details else default_shift,
			"source": "DEFAULT",
			"details": shift_details
		}

	return None


def get_default_shift_change_history_map(emp_ids):
	"""Batch-fetches active/superseded DEFAULT_SHIFT_CHANGE history rows ordered chronologically."""
	if not emp_ids:
		return {}
	rows = frappe.db.sql(
		"""
		SELECT h.employee, h.effective_from, h.previous_shift, h.new_shift, h.creation
		FROM `tabEmployee Shift Roster History` h
		LEFT JOIN `tabEmployee Shift Roster` r ON r.name = h.roster_id
		WHERE h.employee IN %(emp_ids)s
		  AND h.source IN ('DEFAULT_SHIFT_CHANGE', 'SHIFT_CHANGE', 'Default Shift Change', 'DEFAULT SHIFT CHANGE', 'Shift Change')
		  AND h.new_shift IS NOT NULL AND h.new_shift != ''
		  AND r.name IS NOT NULL
		  AND (r.status = 'Active' OR r.reason LIKE '%%Overridden by%%')
		ORDER BY h.effective_from ASC, h.creation ASC
		""",
		{"emp_ids": tuple(emp_ids)},
		as_dict=True
	)
	history_map = {}
	for row in rows:
		history_map.setdefault(row.employee, []).append(row)
	return history_map


def resolve_default_shift_for_date(current_default_shift, target_date, history_rows=None):
	"""
	Resolves the effective default shift for target_date.
	If a Default Shift Change took effect after target_date, returns the previous_shift
	that was active prior to the earliest subsequent shift change.
	"""
	if history_rows:
		target_d = getdate(target_date)
		for row in history_rows:
			if row.effective_from and getdate(row.effective_from) > target_d:
				return row.previous_shift or None
	return current_default_shift


def get_shift_metadata(shift_id):
	"""Fetches Shift doc fields for timing and break hours."""
	if not shift_id:
		return {}
	data = frappe.db.get_value(
		"Shift",
		shift_id,
		[
			"shift_name",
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
			"half_day_cutoff_time",
			"include_lunch_for_half_day",
			"include_break_for_half_day",
		],
		as_dict=1
	)
	return data or {}


def is_holiday_for_date(target_date):
	"""Check if the given date is listed as a non-working declared public holiday in any company Holiday List."""
	date_str = target_date.strftime("%Y-%m-%d") if isinstance(target_date, (date, datetime)) else str(target_date)
	res = frappe.db.sql("""
		SELECT name FROM `tabHolidays`
		WHERE holiday_date = %s
		  AND (is_holiday = 1 OR (is_working_day = 0 AND LOWER(COALESCE(description, '')) NOT IN ('sunday', 'weekly off', '')))
		LIMIT 1
	""", (date_str,))
	return bool(res)


def record_roster_history(roster_id, employee, employee_name, effective_from, effective_to, previous_shift, new_shift, changed_by, reason, source):
	"""Creates an audit log entry in Employee Shift Roster History."""
	try:
		hist = frappe.new_doc("Employee Shift Roster History")
		hist.roster_id = roster_id or ""
		hist.employee = employee
		hist.employee_name = employee_name or frappe.db.get_value("Employee", employee, "employee_name")
		hist.effective_from = effective_from
		hist.effective_to = effective_to or effective_from
		hist.previous_shift = previous_shift
		hist.new_shift = new_shift
		hist.changed_by = changed_by or frappe.session.user
		hist.changed_at = now_datetime()
		hist.reason = reason or "Shift assignment updated"

		s_str = (source or "MANUAL").strip()
		if s_str.lower() in ("shift change", "default shift change", "shift_change", "default_shift_change"):
			hist.source = "DEFAULT_SHIFT_CHANGE"
		else:
			hist.source = s_str.upper()

		hist.insert(ignore_permissions=True)
		frappe.db.commit()
	except Exception as e:
		frappe.log_error(f"Failed to record shift roster history: {str(e)}", "Shift Roster History")


# ----------------------------------------------------------------------
# 2. CONFLICT CHECKING & CRUD APIS
# ----------------------------------------------------------------------

@frappe.whitelist()
def check_roster_conflict(employee, effective_from, effective_to=None, exclude_name=None):
	"""Returns any active overlapping roster assignments for the employee."""
	if not employee or not effective_from:
		return []

	eff_from = effective_from
	eff_to = effective_to or '9999-12-31' if not effective_to else effective_to

	query = """
		SELECT name, shift, shift_name, effective_from, effective_to, assignment_type
		FROM `tabEmployee Shift Roster`
		WHERE employee = %(employee)s
		  AND status = 'Active'
		  AND (%(exclude_name)s IS NULL OR name != %(exclude_name)s)
		  AND (
			(effective_to IS NOT NULL AND effective_from <= %(eff_to)s AND effective_to >= %(eff_from)s)
			OR
			(effective_to IS NULL AND effective_from <= %(eff_to)s)
		  )
	"""
	return frappe.db.sql(query, {
		"employee": employee,
		"eff_from": eff_from,
		"eff_to": eff_to,
		"exclude_name": exclude_name or None
	}, as_dict=1)


@frappe.whitelist()
def create_roster_assignment(data):
	"""Creates a new Employee Shift Roster assignment."""
	if isinstance(data, str):
		data = json.loads(data)

	employee = data.get("employee")
	shift = data.get("shift")
	effective_from = data.get("effective_from")
	effective_to = data.get("effective_to")
	if not effective_to and data.get("assignment_type") != "Shift Change":
		effective_to = effective_from
	assignment_type = data.get("assignment_type", "Manual")
	reason = data.get("reason", "")
	status = data.get("status", "Active")

	if not employee or not shift or not effective_from:
		frappe.throw("Employee, Shift, and Effective From are required.")

	# If assignment type is Override or Shift Change, cancel conflicting active records first
	if assignment_type in ("Override", "Shift Change"):
		conflicts = check_roster_conflict(employee, effective_from, effective_to)
		for c in conflicts:
			frappe.db.set_value("Employee Shift Roster", c.name, {
				"status": "Cancelled",
				"reason": f"Overridden by new assignment for {shift} ({effective_from} to {effective_to or 'ongoing'})"
			})
			record_roster_history(
				roster_id=c.name,
				employee=employee,
				employee_name=None,
				effective_from=c.effective_from,
				effective_to=c.effective_to,
				previous_shift=c.shift,
				new_shift=None,
				changed_by=frappe.session.user,
				reason=f"Overridden by {assignment_type}",
				source="OVERRIDE" if assignment_type == "Override" else "DEFAULT_SHIFT_CHANGE"
			)

	doc = frappe.new_doc("Employee Shift Roster")
	doc.employee = employee
	doc.shift = shift
	doc.effective_from = effective_from
	doc.effective_to = effective_to
	doc.assignment_type = assignment_type
	doc.reason = reason
	doc.status = status
	doc.insert()
	frappe.db.commit()

	return doc.as_dict()


@frappe.whitelist()
def update_roster_assignment(name, data):
	"""Updates an existing Employee Shift Roster assignment."""
	if isinstance(data, str):
		data = json.loads(data)

	if not frappe.db.exists("Employee Shift Roster", name):
		frappe.throw(f"Employee Shift Roster record {name} not found.")

	doc = frappe.get_doc("Employee Shift Roster", name)
	prev_shift = doc.shift

	if "employee" in data:
		doc.employee = data["employee"]
	if "shift" in data:
		doc.shift = data["shift"]
	if "effective_from" in data:
		doc.effective_from = data["effective_from"]
	if "effective_to" in data:
		doc.effective_to = data["effective_to"]
	if "assignment_type" in data:
		doc.assignment_type = data["assignment_type"]
	if "reason" in data:
		doc.reason = data["reason"]
	if "status" in data:
		doc.status = data["status"]

	doc.save()
	frappe.db.commit()

	return doc.as_dict()


@frappe.whitelist()
def delete_or_cancel_roster_assignment(name, reason=None, delete_permanently=False):
	"""Cancels or permanently deletes a shift roster assignment."""
	if not frappe.db.exists("Employee Shift Roster", name):
		frappe.throw(f"Employee Shift Roster {name} not found.")

	is_delete = cint(delete_permanently) == 1 or str(delete_permanently).lower() in ("true", "1")
	doc = frappe.get_doc("Employee Shift Roster", name)

	if is_delete:
		source_type = "DEFAULT_SHIFT_CHANGE" if doc.assignment_type == "Shift Change" else "MANUAL"
		record_roster_history(
			roster_id=doc.name,
			employee=doc.employee,
			employee_name=doc.employee_name,
			effective_from=doc.effective_from,
			effective_to=doc.effective_to,
			previous_shift=doc.shift,
			new_shift=None,
			changed_by=frappe.session.user,
			reason=reason or "Deleted permanently",
			source=source_type
		)
		doc.delete()
	else:
		if doc.status != "Cancelled":
			doc.status = "Cancelled"
			doc.reason = reason or "Cancelled by user"
			doc.save()

	frappe.db.commit()
	return {"success": True, "name": name}


# ----------------------------------------------------------------------
# 3. BULK ASSIGNMENT & PREVIEW
# ----------------------------------------------------------------------

@frappe.whitelist()
def preview_bulk_assign_shifts(employees, shift, effective_from, effective_to, exclude_weekly_offs=True, exclude_holidays=True):
	"""
	Simulates a bulk shift assignment and returns preview details and conflict warnings.
	"""
	if isinstance(employees, str):
		employees = json.loads(employees)

	exclude_weekly_offs = cint(exclude_weekly_offs)
	exclude_holidays = cint(exclude_holidays)

	start_dt = getdate(effective_from)
	end_dt = getdate(effective_to) if effective_to else start_dt

	if end_dt < start_dt:
		frappe.throw("Effective To cannot be earlier than Effective From.")

	# Generate dates list
	dates_to_assign = []
	curr = start_dt
	while curr <= end_dt:
		is_wo = curr.weekday() == 6
		is_h = is_holiday_for_date(curr)

		if exclude_weekly_offs and is_wo:
			curr += timedelta(days=1)
			continue
		if exclude_holidays and is_h:
			curr += timedelta(days=1)
			continue

		dates_to_assign.append(curr.strftime("%Y-%m-%d"))
		curr += timedelta(days=1)

	preview_items = []
	conflict_count = 0

	for emp_id in employees:
		emp = frappe.db.get_value("Employee", emp_id, ["name", "employee_name", "department", "designation", "shift"], as_dict=1)
		if not emp:
			continue

		conflicts = check_roster_conflict(emp_id, effective_from, effective_to)
		has_conflict = len(conflicts) > 0
		if has_conflict:
			conflict_count += 1

		preview_items.append({
			"employee": emp.name,
			"employee_name": emp.employee_name,
			"department": emp.department,
			"designation": emp.designation,
			"current_default_shift": emp.shift,
			"new_shift": shift,
			"effective_from": effective_from,
			"effective_to": effective_to,
			"assigned_days_count": len(dates_to_assign),
			"has_conflict": has_conflict,
			"conflicts": conflicts
		})

	return {
		"total_employees": len(employees),
		"applicable_dates_count": len(dates_to_assign),
		"conflict_employees_count": conflict_count,
		"preview": preview_items
	}


@frappe.whitelist()
def bulk_assign_shifts(employees, shift, effective_from, effective_to, assignment_type="Bulk", reason="", exclude_weekly_offs=True, exclude_holidays=True, override_conflicts=False):
	"""
	Performs atomic bulk assignment of shifts to multiple employees.
	"""
	if isinstance(employees, str):
		employees = json.loads(employees)

	exclude_weekly_offs = cint(exclude_weekly_offs)
	exclude_holidays = cint(exclude_holidays)
	override_conflicts = cint(override_conflicts)

	start_dt = getdate(effective_from)
	end_dt = getdate(effective_to) if effective_to else start_dt

	if not employees or not shift or not effective_from:
		frappe.throw("Employees list, Shift, and Effective From date are required.")

	created_count = 0
	skipped_count = 0
	errors = []

	for emp_id in employees:
		try:
			conflicts = check_roster_conflict(emp_id, effective_from, effective_to)
			if conflicts:
				if override_conflicts:
					for c in conflicts:
						frappe.db.set_value("Employee Shift Roster", c.name, {
							"status": "Cancelled",
							"reason": f"Overridden by bulk assignment for {shift} ({effective_from} to {effective_to})"
						})
						record_roster_history(
							roster_id=c.name,
							employee=emp_id,
							employee_name=None,
							effective_from=c.effective_from,
							effective_to=c.effective_to,
							previous_shift=c.shift,
							new_shift=None,
							changed_by=frappe.session.user,
							reason="Overridden by bulk assignment",
							source="OVERRIDE"
						)
				else:
					skipped_count += 1
					errors.append(f"Employee {emp_id} skipped due to conflict.")
					continue

			doc = frappe.new_doc("Employee Shift Roster")
			doc.employee = emp_id
			doc.shift = shift
			doc.effective_from = effective_from
			doc.effective_to = effective_to
			doc.assignment_type = assignment_type or "Bulk"
			doc.reason = reason or "Bulk shift assignment"
			doc.status = "Active"
			doc.insert()
			created_count += 1

		except Exception as e:
			skipped_count += 1
			errors.append(f"Error for {emp_id}: {str(e)}")

	frappe.db.commit()

	return {
		"created_count": created_count,
		"skipped_count": skipped_count,
		"errors": errors
	}


# ----------------------------------------------------------------------
# 4. MONTHLY ROSTER MATRIX & CALENDAR FEED
# ----------------------------------------------------------------------

@frappe.whitelist()
def get_monthly_roster(month=None, year=None, department=None, employee=None, search=None, start=0, limit=50, from_date=None, to_date=None):
	"""
	Returns workforce shift roster matrix: all employees as rows, date range days as columns.
	Supports pagination (start, limit) and search for high-performance instant rendering.
	"""
	m = cint(month)
	y = cint(year)
	if not m or not y:
		today = date.today()
		m = today.month
		y = today.year

	start = cint(start) if start is not None else 0
	limit = cint(limit) if limit is not None else 50
	if limit <= 0:
		limit = 50

	if from_date and to_date:
		start_date = getdate(from_date)
		end_date = getdate(to_date)
		if end_date < start_date:
			end_date = start_date
	else:
		num_days = calendar.monthrange(y, m)[1]
		start_date = date(y, m, 1)
		end_date = date(y, m, num_days)

	start_str = start_date.strftime("%Y-%m-%d")
	end_str = end_date.strftime("%Y-%m-%d")

	# 1. Pre-fetch Holiday Lists & Holidays for the date range
	assigned_months, holiday_map, hl_week_off_dates = get_holiday_context_for_range(start_date, end_date)

	# 2. Generate Days list for the date range
	days_list = []
	d = start_date
	while d <= end_date:
		d_str = d.strftime("%Y-%m-%d")
		is_wo = ((d.year, d.month) in assigned_months) and (d in hl_week_off_dates)
		is_h = d in holiday_map
		h_name = holiday_map.get(d, "")

		days_list.append({
			"date": d_str,
			"day": d.day,
			"day_name": d.strftime("%a"),
			"is_weekend": is_wo,
			"is_holiday": is_h,
			"holiday_name": h_name
		})
		d += timedelta(days=1)

	# 3. Build Employee Filters
	emp_filters = {"status": "Active"}
	if department and department != "all":
		emp_filters["department"] = department
	if employee and employee != "all":
		if isinstance(employee, list):
			emp_filters["name"] = ["in", employee]
		elif isinstance(employee, str) and (employee.startswith("[") or "," in employee):
			try:
				import json
				parsed = json.loads(employee)
				if isinstance(parsed, list):
					emp_filters["name"] = ["in", parsed]
				else:
					emp_filters["name"] = employee
			except Exception:
				emp_filters["name"] = ["in", [x.strip() for x in employee.split(",") if x.strip()]]
		else:
			emp_filters["name"] = employee

	# Calculate Total Count for pagination
	total_count = frappe.db.count("Employee", filters=emp_filters)

	# Fetch Page of Employees
	employees_data = frappe.db.get_all(
		"Employee",
		filters=emp_filters,
		fields=["name", "employee_name", "department", "designation", "shift", "weekly_off", "employee_type"],
		order_by="employee_name asc",
		start=start,
		page_length=limit
	)

	# 4. Pre-fetch all active Shift Master records for quick code lookup
	all_shifts = frappe.db.get_all(
		"Shift",
		filters={"status": "Active"},
		fields=["name", "shift_name", "start_time", "end_time"]
	)
	shift_lookup = {s.name: s for s in all_shifts}

	# 5. Fetch all active roster assignments for THIS page of employees
	emp_ids = [e.name for e in employees_data]
	emp_rosters = {}
	default_shift_history_map = get_default_shift_change_history_map(emp_ids) if emp_ids else {}
	if emp_ids:
		roster_records = frappe.db.sql(
			"""
			SELECT 
				name, employee, shift, shift_name, effective_from, effective_to, assignment_type, modified
			FROM `tabEmployee Shift Roster`
			WHERE status = 'Active'
			  AND employee IN %(emp_ids)s
			  AND (effective_from <= %(end_str)s AND (effective_to >= %(start_str)s OR effective_to IS NULL OR effective_to = ''))
			ORDER BY modified ASC
			""",
			{"emp_ids": tuple(emp_ids), "start_str": start_str, "end_str": end_str},
			as_dict=True
		)
		for r in roster_records:
			emp_rosters.setdefault(r.employee, []).append(r)

	# 6. Pre-fetch active Shift Rotations (if any)
	rotations_emp = {}
	rotations_dept = {}
	rotation_seqs = {}
	active_rotations = frappe.db.sql(
		"""
		SELECT r.name, r.rotation_name, r.frequency, r.start_date, r.end_date,
		       r.exclude_holidays, r.exclude_weekly_offs, r.department,
		       a.employee
		FROM `tabShift Rotation` r
		LEFT JOIN `tabShift Rotation Assignee` a ON a.parent = r.name
		WHERE r.status = 'Active'
		  AND r.start_date <= %(end_str)s
		  AND r.end_date >= %(start_str)s
		ORDER BY r.modified DESC
		""",
		{"start_str": start_str, "end_str": end_str},
		as_dict=True
	)
	if active_rotations:
		rot_names = list({r.name for r in active_rotations})
		seq_records = frappe.db.sql(
			"""
			SELECT parent, step_number, shift, shift_name
			FROM `tabShift Rotation Sequence`
			WHERE parent IN %(rot_names)s
			ORDER BY step_number ASC
			""",
			{"rot_names": tuple(rot_names)},
			as_dict=True
		)
		for s in seq_records:
			rotation_seqs.setdefault(s.parent, []).append(s)

		for r in active_rotations:
			if r.employee:
				rotations_emp.setdefault(r.employee, []).append(r)
			elif r.department:
				rotations_dept.setdefault(r.department, []).append(r)

	# Helper to resolve rotation in-memory without ANY SQL queries
	def resolve_rotation_in_memory(emp_id, emp_dept, target_d, d_str):
		rots = (rotations_emp.get(emp_id) or (rotations_dept.get(emp_dept) if emp_dept else None) or [])
		is_wo = is_employee_weekly_off(emp_id, target_d)
		is_h = target_d in holiday_map

		for rot in rots:
			if getdate(rot.start_date) <= target_d <= getdate(rot.end_date):
				if rot.exclude_weekly_offs and is_wo:
					continue
				if rot.exclude_holidays and is_h:
					continue
				seqs = rotation_seqs.get(rot.name, [])
				if not seqs:
					continue
				diff_days = (target_d - getdate(rot.start_date)).days
				freq = (rot.frequency or "Daily").lower()
				if "week" in freq:
					step_idx = (diff_days // 7) % len(seqs)
				elif "month" in freq:
					step_idx = ((target_d.year - rot.start_date.year) * 12 + target_d.month - rot.start_date.month) % len(seqs)
				else:
					step_idx = diff_days % len(seqs)
				matched = seqs[step_idx]
				s_meta = shift_lookup.get(matched.shift, {})
				return {
					"shift": matched.shift,
					"shift_name": matched.shift_name or matched.shift,
					"source": "ROTATION",
					"roster_id": rot.name,
					"start_time": str(s_meta.get("start_time") or ""),
					"end_time": str(s_meta.get("end_time") or "")
				}
		return None

	# 7. Build Employee Matrix
	matrix = []
	for emp in employees_data:
		e_id = emp.name
		r_list = emp_rosters.get(e_id, [])

		emp_shifts = {}
		for day_info in days_list:
			d_str = day_info["date"]
			d_obj = getdate(d_str)

			# A. Check Date-specific Roster
			assigned_roster = None
			for r in r_list:
				r_from = getdate(r.effective_from)
				r_to = getdate(r.effective_to) if r.effective_to else None
				if (r_to is None and d_obj >= r_from) or (r_to is not None and r_from <= d_obj <= r_to):
					assigned_roster = r

			is_emp_wo = is_date_weekly_off_for_emp(emp, d_obj, assigned_months, hl_week_off_dates)

			if assigned_roster:
				s_name = assigned_roster.shift
				s_meta = shift_lookup.get(s_name, {})
				emp_shifts[d_str] = {
					"shift": s_name,
					"shift_name": assigned_roster.shift_name or s_meta.get("shift_name", s_name),
					"source": "ROSTER",
					"roster_id": assigned_roster.name,
					"assignment_type": assigned_roster.assignment_type,
					"start_time": str(s_meta.get("start_time") or ""),
					"end_time": str(s_meta.get("end_time") or ""),
					"is_weekly_off": is_emp_wo,
					"is_holiday": day_info["is_holiday"]
				}
			else:
				# Resolve rotation or default shift in-memory (0 database queries!)
				rot_match = resolve_rotation_in_memory(e_id, emp.department, d_obj, d_str)
				if rot_match:
					emp_shifts[d_str] = {
						"shift": rot_match["shift"],
						"shift_name": rot_match.get("shift_name") or rot_match["shift"],
						"source": "ROTATION",
						"roster_id": rot_match.get("roster_id"),
						"start_time": rot_match.get("start_time", ""),
						"end_time": rot_match.get("end_time", ""),
						"is_weekly_off": is_emp_wo,
						"is_holiday": day_info["is_holiday"]
					}
				else:
					resolved_default_shift = resolve_default_shift_for_date(
						emp.shift, d_obj, default_shift_history_map.get(e_id)
					)
					if resolved_default_shift:
						s_name = resolved_default_shift
						s_meta = shift_lookup.get(s_name, {})
						emp_shifts[d_str] = {
							"shift": s_name,
							"shift_name": s_meta.get("shift_name", s_name),
							"source": "DEFAULT",
							"roster_id": None,
							"start_time": str(s_meta.get("start_time") or ""),
							"end_time": str(s_meta.get("end_time") or ""),
							"is_weekly_off": is_emp_wo,
							"is_holiday": day_info["is_holiday"]
						}
					else:
						emp_shifts[d_str] = {
							"shift": None,
							"shift_name": "Unassigned",
							"source": "NONE",
							"is_weekly_off": is_emp_wo,
							"is_holiday": day_info["is_holiday"]
						}

		matrix.append({
			"employee": emp.name,
			"employee_name": emp.employee_name,
			"department": emp.department or "-",
			"designation": emp.designation or "-",
			"default_shift": emp.shift or "-",
			"shifts": emp_shifts
		})

	return {
		"month": m,
		"year": y,
		"month_name": calendar.month_name[m],
		"days": days_list,
		"employees": matrix,
		"total_count": total_count,
		"has_more": (start + len(matrix)) < total_count,
		"shifts": all_shifts
	}


@frappe.whitelist()
def get_calendar_roster(start_date, end_date, employee=None, department=None):
	"""
	Returns calendar events for FullCalendar view.
	"""
	if not start_date or not end_date:
		today = date.today()
		start_date = today.strftime("%Y-%m-01")
		end_date = (today + timedelta(days=31)).strftime("%Y-%m-%d")

	emp_filters = {"status": "Active"}
	if department and department != "all":
		emp_filters["department"] = department
	if employee and employee != "all":
		if isinstance(employee, list):
			emp_filters["name"] = ["in", employee]
		elif isinstance(employee, str) and (employee.startswith("[") or "," in employee):
			try:
				import json
				parsed = json.loads(employee)
				if isinstance(parsed, list):
					emp_filters["name"] = ["in", parsed]
				else:
					emp_filters["name"] = employee
			except Exception:
				emp_filters["name"] = ["in", [x.strip() for x in employee.split(",") if x.strip()]]
		else:
			emp_filters["name"] = employee

	employees_data = frappe.db.get_all(
		"Employee",
		filters=emp_filters,
		fields=["name", "employee_name", "shift", "weekly_off", "date_of_joining"],
	)
	start_dt = getdate(start_date)
	end_dt = getdate(end_date)

	assigned_months, holiday_map, hl_week_off_dates = get_holiday_context_for_range(start_dt, end_dt)

	events = []
	curr = start_dt
	while curr <= end_dt:
		d_str = curr.strftime("%Y-%m-%d")
		if curr in holiday_map:
			events.append({
				"id": f"holiday_{d_str}",
				"title": holiday_map[curr],
				"is_holiday": True,
				"start": d_str,
				"end": d_str,
				"allDay": True,
			})
			curr += timedelta(days=1)
			continue

		wo_emitted = False
		for emp in employees_data:
			if emp.date_of_joining and curr < getdate(emp.date_of_joining):
				continue
			shift_info = get_applicable_shift(emp.name, d_str)
			shift_id = shift_info.get("shift") if shift_info else None
			if is_date_weekly_off_for_emp(emp, curr, assigned_months, hl_week_off_dates):
				if not wo_emitted:
					events.append({
						"id": f"wo_{d_str}",
						"title": "Weekly Off",
						"is_weekly_off": True,
						"start": d_str,
						"end": d_str,
						"allDay": True,
					})
					wo_emitted = True
				continue

			if shift_info and shift_id:
				timing_str = ""
				meta = shift_info.get("details") or {}
				st = meta.get("start_time")
				et = meta.get("end_time")
				if st and et:
					st_fmt = ":".join(str(st).split(":")[:2])
					et_fmt = ":".join(str(et).split(":")[:2])
					timing_str = f" ({st_fmt} - {et_fmt})"

				events.append({
					"id": f"{emp.name}_{d_str}",
					"title": f"{emp.employee_name} - {shift_info['shift_name']}{timing_str}",
					"employee": emp.name,
					"employee_name": emp.employee_name,
					"shift": shift_id,
					"shift_name": shift_info["shift_name"],
					"source": shift_info.get("source"),
					"start": d_str,
					"end": d_str,
					"allDay": True,
					"roster_id": shift_info.get("roster_id")
				})
		curr += timedelta(days=1)

	return events


# ----------------------------------------------------------------------
# 5. SHIFT ROTATION GENERATION & AUDIT HISTORY
# ----------------------------------------------------------------------

@frappe.whitelist()
def generate_rotation_assignments(rotation_name=None, employees=None, start_date=None, end_date=None, exclude_weekly_offs=1, exclude_holidays=1, override_conflicts=0, data=None):
	"""
	Generates concrete Employee Shift Roster entries from a Shift Rotation template,
	for the selected employees and specified date range.
	"""
	if data:
		if isinstance(data, str):
			data = json.loads(data)
		rotation_name = data.get("rotation_name", rotation_name)
		employees = data.get("employees", employees)
		start_date = data.get("start_date", start_date)
		end_date = data.get("end_date", end_date)
		exclude_weekly_offs = data.get("exclude_weekly_offs", exclude_weekly_offs)
		exclude_holidays = data.get("exclude_holidays", exclude_holidays)
		override_conflicts = data.get("override_conflicts", override_conflicts)

	if isinstance(employees, str):
		try:
			employees = json.loads(employees)
		except Exception:
			employees = [e.strip() for e in employees.split(",") if e.strip()]

	if not rotation_name:
		frappe.throw("Shift Rotation is required.")

	if not frappe.db.exists("Shift Rotation", rotation_name):
		frappe.throw(f"Shift Rotation '{rotation_name}' not found.")

	rot = frappe.get_doc("Shift Rotation", rotation_name)
	if (rot.status or "Active") != "Active":
		frappe.throw(f"Shift Rotation '{rot.rotation_name or rotation_name}' is Inactive. Only Active rotations can generate rosters.")

	if not rot.sequences:
		frappe.throw("Shift Rotation has no shift sequences configured.")

	seq_shifts = list({seq.shift for seq in rot.sequences if getattr(seq, "shift", None)})
	if seq_shifts:
		inactive_shifts = frappe.db.get_all(
			"Shift",
			filters={"name": ["in", seq_shifts], "status": "Inactive"},
			pluck="name",
		)
		if inactive_shifts:
			frappe.throw(
				f"Cannot generate roster: Shift Rotation contains Inactive shift(s): {', '.join(inactive_shifts)}."
			)

	# Assignees determination
	target_employees = employees or []
	if not target_employees and getattr(rot, "assignees", None):
		target_employees = [a.employee for a in rot.assignees if a.employee]
	if not target_employees and getattr(rot, "department", None):
		target_employees = frappe.db.get_all("Employee", filters={"department": rot.department, "status": "Active"}, pluck="name")

	if not target_employees:
		frappe.throw("Please select at least one employee to generate rosters for.")

	# Date range determination
	eff_start = getdate(start_date or getattr(rot, "start_date", None) or frappe.utils.nowdate())
	eff_end = getdate(end_date or getattr(rot, "end_date", None) or eff_start)
	if eff_end < eff_start:
		frappe.throw("End Date cannot be earlier than Start Date.")

	seq_count = len(rot.sequences)
	freq = (rot.frequency or "Weekly").lower()
	exclude_wo = cint(exclude_weekly_offs)
	exclude_h = cint(exclude_holidays)
	override = cint(override_conflicts)

	created = 0
	skipped = 0
	overridden = 0

	curr = eff_start
	while curr <= eff_end:
		d_str = curr.strftime("%Y-%m-%d")
		is_wo = curr.weekday() == 6
		is_h = is_holiday_for_date(curr)

		if exclude_wo and is_wo:
			curr += timedelta(days=1)
			continue
		if exclude_h and is_h:
			curr += timedelta(days=1)
			continue

		days_diff = (curr - eff_start).days
		if freq == "daily":
			step_idx = days_diff % seq_count
		elif freq == "bi-weekly":
			step_idx = (days_diff // 14) % seq_count
		elif freq == "monthly":
			months_diff = (curr.year - eff_start.year) * 12 + (curr.month - eff_start.month)
			step_idx = months_diff % seq_count
		else:
			step_idx = (days_diff // 7) % seq_count

		selected_shift = rot.sequences[step_idx].shift

		for emp_id in target_employees:
			conflicts = check_roster_conflict(emp_id, d_str, d_str)
			if conflicts:
				if override:
					for c in conflicts:
						frappe.db.set_value("Employee Shift Roster", c.name, {
							"status": "Cancelled",
							"reason": f"Overridden by Rotation '{rot.rotation_name}' generation for {selected_shift}"
						})
						record_roster_history(
							roster_id=c.name,
							employee=emp_id,
							employee_name=None,
							effective_from=c.effective_from,
							effective_to=c.effective_to,
							previous_shift=c.shift,
							new_shift=selected_shift,
							changed_by=frappe.session.user,
							reason=f"Overridden by Rotation: {rot.rotation_name}",
							source="ROTATION"
						)
						overridden += 1
					doc = frappe.new_doc("Employee Shift Roster")
					doc.employee = emp_id
					doc.shift = selected_shift
					doc.effective_from = d_str
					doc.effective_to = d_str
					doc.assignment_type = "Rotation"
					doc.reason = f"Generated from Rotation: {rot.rotation_name}"
					doc.status = "Active"
					doc.insert(ignore_permissions=True)
					created += 1
				else:
					skipped += 1
			else:
				doc = frappe.new_doc("Employee Shift Roster")
				doc.employee = emp_id
				doc.shift = selected_shift
				doc.effective_from = d_str
				doc.effective_to = d_str
				doc.assignment_type = "Rotation"
				doc.reason = f"Generated from Rotation: {rot.rotation_name}"
				doc.status = "Active"
				doc.insert(ignore_permissions=True)
				created += 1

		curr += timedelta(days=1)

	frappe.db.commit()
	msg = f"Generated {created} shift roster entries for {len(target_employees)} employees."
	if skipped > 0:
		msg += f" {skipped} dates skipped due to existing active assignments."
	if overridden > 0:
		msg += f" {overridden} conflicting assignments overridden."

	return {
		"success": True,
		"created_records": created,
		"skipped_records": skipped,
		"overridden_records": overridden,
		"rotation_name": rotation_name,
		"message": msg
	}


@frappe.whitelist()
def get_roster_history(roster_id=None, employee=None):
	"""Returns audit history records for shift roster assignments."""
	if roster_id and employee:
		return frappe.db.sql("""
			SELECT name, roster_id, employee, employee_name, effective_from, effective_to,
			       previous_shift, new_shift, source, changed_by, changed_at, reason, creation
			FROM `tabEmployee Shift Roster History`
			WHERE roster_id = %(roster_id)s OR employee = %(employee)s
			ORDER BY changed_at desc, creation desc
			LIMIT 100
		""", {"roster_id": roster_id, "employee": employee}, as_dict=True)

	filters = {}
	if roster_id:
		filters["roster_id"] = roster_id
	if employee:
		filters["employee"] = employee

	return frappe.db.get_all(
		"Employee Shift Roster History",
		filters=filters,
		fields=["name", "roster_id", "employee", "employee_name", "effective_from", "effective_to", "previous_shift", "new_shift", "source", "changed_by", "changed_at", "reason", "creation"],
		order_by="changed_at desc, creation desc",
		limit=100
	)


# ----------------------------------------------------------------------
# 6. SHIFT ROTATION CRUD APIS
# ----------------------------------------------------------------------

@frappe.whitelist()
def get_shift_rotation_doc(name):
	"""Returns complete Shift Rotation doc with sequences and assignees."""
	if not frappe.db.exists("Shift Rotation", name):
		frappe.throw(f"Shift Rotation '{name}' not found.")
	doc = frappe.get_doc("Shift Rotation", name)
	return doc.as_dict()


@frappe.whitelist()
def create_shift_rotation_doc(doc):
	"""Creates a new Shift Rotation with sequences and assignees child tables."""
	if isinstance(doc, str):
		doc = json.loads(doc)

	rot_name = (doc.get("rotation_name") or "").strip()
	if not rot_name:
		frappe.throw("Rotation Name is required.")

	if frappe.db.exists("Shift Rotation", rot_name):
		frappe.throw(f"Shift Rotation '{rot_name}' already exists.")

	rotation = frappe.new_doc("Shift Rotation")
	rotation.rotation_name = rot_name
	rotation.frequency = doc.get("frequency", "Weekly")
	rotation.status = doc.get("status", "Active")
	rotation.department = doc.get("department") or None
	rotation.start_date = doc.get("start_date")
	rotation.end_date = doc.get("end_date")
	rotation.exclude_holidays = 1 if doc.get("exclude_holidays") else 0
	rotation.exclude_weekly_offs = 1 if doc.get("exclude_weekly_offs") else 0
	rotation.description = doc.get("description") or ""

	for idx, s in enumerate(doc.get("sequences", [])):
		rotation.append("sequences", {
			"step_number": s.get("step_number") or (idx + 1),
			"shift": s.get("shift"),
			"shift_name": s.get("shift_name") or s.get("shift"),
		})

	for a in doc.get("assignees", []):
		rotation.append("assignees", {
			"employee": a.get("employee"),
			"employee_name": a.get("employee_name"),
			"department": a.get("department"),
			"designation": a.get("designation"),
		})

	rotation.insert(ignore_permissions=True)
	frappe.db.commit()
	return rotation.as_dict()


@frappe.whitelist()
def update_shift_rotation_doc(name, doc):
	"""Updates existing Shift Rotation and replaces child tables cleanly."""
	if isinstance(doc, str):
		doc = json.loads(doc)

	if not frappe.db.exists("Shift Rotation", name):
		frappe.throw(f"Shift Rotation '{name}' not found.")

	target_name = name
	new_rot_name = (doc.get("rotation_name") or "").strip()

	# Handle rename if name changed
	if new_rot_name and new_rot_name != name:
		if frappe.db.exists("Shift Rotation", new_rot_name):
			frappe.throw(f"Shift Rotation '{new_rot_name}' already exists.")
		frappe.rename_doc("Shift Rotation", name, new_rot_name, ignore_permissions=True)
		target_name = new_rot_name

	rotation = frappe.get_doc("Shift Rotation", target_name)
	rotation.rotation_name = new_rot_name or rotation.rotation_name
	rotation.frequency = doc.get("frequency", rotation.frequency)
	rotation.status = doc.get("status", rotation.status)
	rotation.department = doc.get("department") or None
	rotation.start_date = doc.get("start_date", rotation.start_date)
	rotation.end_date = doc.get("end_date", rotation.end_date)
	rotation.exclude_holidays = 1 if doc.get("exclude_holidays") else 0
	rotation.exclude_weekly_offs = 1 if doc.get("exclude_weekly_offs") else 0
	rotation.description = doc.get("description") or ""

	# Replace sequences child table
	rotation.set("sequences", [])
	for idx, s in enumerate(doc.get("sequences", [])):
		rotation.append("sequences", {
			"step_number": s.get("step_number") or (idx + 1),
			"shift": s.get("shift"),
			"shift_name": s.get("shift_name") or s.get("shift"),
		})

	# Replace assignees child table
	rotation.set("assignees", [])
	for a in doc.get("assignees", []):
		rotation.append("assignees", {
			"employee": a.get("employee"),
			"employee_name": a.get("employee_name"),
			"department": a.get("department"),
			"designation": a.get("designation"),
		})

	rotation.save(ignore_permissions=True)
	frappe.db.commit()
	return rotation.as_dict()


@frappe.whitelist()
def delete_shift_rotation_doc(name):
	"""Deletes Shift Rotation doc."""
	if not frappe.db.exists("Shift Rotation", name):
		frappe.throw(f"Shift Rotation '{name}' not found.")
	frappe.delete_doc("Shift Rotation", name, ignore_permissions=True)
	frappe.db.commit()
	return {"success": True}


# ----------------------------------------------------------------------
# 8. HIGH-VOLUME EMPLOYEE SELECTOR
# ----------------------------------------------------------------------

@frappe.whitelist()
def get_filtered_employees(department=None, shift=None, line_order=None, search=None, page=1, page_size=25, status="Active"):
	"""
	Optimized paginated employee query supporting multi-dimensional filters
	for Department, Shift, and Line Order in high-volume enterprise HRMS.
	"""
	page = cint(page) or 1
	page_size = cint(page_size) or 25
	start = (page - 1) * page_size

	conditions = []
	values = {}

	if status and status != "all":
		conditions.append("status = %(status)s")
		values["status"] = status
	else:
		conditions.append("status NOT IN ('Left', 'Inactive')")

	if department and department != "all":
		conditions.append("department = %(department)s")
		values["department"] = department

	if shift and shift != "all":
		conditions.append("shift = %(shift)s")
		values["shift"] = shift

	if line_order and line_order != "all":
		conditions.append("line_order = %(line_order)s")
		values["line_order"] = line_order

	if search:
		conditions.append("(name LIKE %(search)s OR employee_name LIKE %(search)s OR designation LIKE %(search)s)")
		values["search"] = f"%{search}%"

	where_clause = " WHERE " + " AND ".join(conditions) if conditions else ""

	# Total count
	total_res = frappe.db.sql(f"SELECT COUNT(name) as total FROM `tabEmployee` {where_clause}", values, as_dict=1)
	total = total_res[0].total if total_res else 0

	# Paginated data
	values["limit"] = page_size
	values["offset"] = start
	employees = frappe.db.sql(f"""
		SELECT name, employee_name, department, shift, line_order, designation, status
		FROM `tabEmployee`
		{where_clause}
		ORDER BY employee_name ASC, name ASC
		LIMIT %(limit)s OFFSET %(offset)s
	""", values, as_dict=1)

	return {
		"employees": employees,
		"total": total,
		"page": page,
		"page_size": page_size
	}


@frappe.whitelist()
def get_filtered_employee_ids(department=None, shift=None, line_order=None, search=None, status="Active"):
	"""
	Returns a lightweight list of employee IDs matching the active filter criteria.
	Powers instantaneous 'Select All Filtered' for hundreds or thousands of workers.
	"""
	conditions = []
	values = {}

	if status and status != "all":
		conditions.append("status = %(status)s")
		values["status"] = status
	else:
		conditions.append("status NOT IN ('Left', 'Inactive')")

	if department and department != "all":
		conditions.append("department = %(department)s")
		values["department"] = department

	if shift and shift != "all":
		conditions.append("shift = %(shift)s")
		values["shift"] = shift

	if line_order and line_order != "all":
		conditions.append("line_order = %(line_order)s")
		values["line_order"] = line_order

	if search:
		conditions.append("(name LIKE %(search)s OR employee_name LIKE %(search)s OR designation LIKE %(search)s)")
		values["search"] = f"%{search}%"

	where_clause = " WHERE " + " AND ".join(conditions) if conditions else ""

	ids = frappe.db.sql(f"SELECT name FROM `tabEmployee` {where_clause} ORDER BY employee_name ASC", values, pluck="name")
	return ids


@frappe.whitelist()
def get_shift_report(from_date=None, to_date=None, employee=None, shift=None, status=None, department=None, designation=None, line=None, employee_type=None):
	"""
	Returns the Shift Report columns and dataset.
	"""
	from company.company.report.shift_report.shift_report import execute
	if isinstance(employee, str) and (employee.startswith("[") or employee.startswith("{")):
		try:
			employee = json.loads(employee)
		except Exception:
			pass
	filters = {
		"from_date": from_date,
		"to_date": to_date,
		"employee": employee,
		"shift": shift,
		"status": status,
		"department": department,
		"designation": designation,
		"line": line,
		"employee_type": employee_type,
	}
	columns, data = execute(filters)
	return {
		"columns": columns,
		"result": data
	}



