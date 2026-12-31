# Copyright (c) 2026, Frappe Technologies and contributors
# For license information, please see license.txt

import json
import calendar
from datetime import datetime, date, timedelta
import frappe
from frappe import _
from frappe.utils import getdate, now_datetime, cint, flt


def _parse_multi_filter(val) -> list[str]:
	if not val or val == "all":
		return []
	if isinstance(val, str):
		s = val.strip()
		if not s or s == "all":
			return []
		if s.startswith("["):
			try:
				parsed = json.loads(s)
				if isinstance(parsed, list):
					return [str(x).strip() for x in parsed if x and str(x).strip() != "all"]
			except Exception:
				pass
		if "," in s:
			return [x.strip() for x in s.split(",") if x.strip() and x.strip() != "all"]
		return [s]
	if isinstance(val, (list, tuple)):
		return [str(x).strip() for x in val if x and str(x).strip() != "all"]
	return [str(val)]


def execute(filters: dict | None = None):
	"""Return columns and data for the Shift Report."""
	columns = get_columns()
	data = get_data(filters)
	return columns, data


def get_columns() -> list[dict]:
	"""Return columns for the Shift Report."""
	return [
		{"label": _("Date"), "fieldname": "shift_date", "fieldtype": "Date", "width": 120},
		{"label": _("Employee"), "fieldname": "employee", "fieldtype": "Link", "options": "Employee", "width": 150},
		{"label": _("Employee Name"), "fieldname": "employee_name", "fieldtype": "Data", "width": 200},
		{"label": _("Department"), "fieldname": "department", "fieldtype": "Link", "options": "Department", "width": 150},
		{"label": _("Designation"), "fieldname": "designation", "fieldtype": "Link", "options": "Designation", "width": 150},
		{"label": _("Shift"), "fieldname": "shift", "fieldtype": "Link", "options": "Shift", "width": 160},
		{"label": _("Shift Name"), "fieldname": "shift_name", "fieldtype": "Data", "width": 160},
		{"label": _("Start Time"), "fieldname": "start_time", "fieldtype": "Time", "width": 100},
		{"label": _("End Time"), "fieldname": "end_time", "fieldtype": "Time", "width": 100},
		{"label": _("Timing"), "fieldname": "shift_timing", "fieldtype": "Data", "width": 180},
		{"label": _("Assignment Type"), "fieldname": "assignment_type", "fieldtype": "Data", "width": 130},
		{"label": _("Source"), "fieldname": "source", "fieldtype": "Data", "width": 110},
		{"label": _("Status"), "fieldname": "status", "fieldtype": "Select", "width": 100},
		{"label": _("Reason"), "fieldname": "reason", "fieldtype": "Small Text", "width": 180},
		{"label": _("Name"), "fieldname": "name", "fieldtype": "Data", "width": 120},
	]


def format_time_str(val):
	"""Format time timedelta or string to 12-hour AM/PM string."""
	if not val:
		return ""
	if isinstance(val, timedelta):
		total_seconds = int(val.total_seconds())
		hours = (total_seconds // 3600) % 24
		minutes = (total_seconds % 3600) // 60
		t = datetime.strptime(f"{hours:02d}:{minutes:02d}", "%H:%M")
		return t.strftime("%I:%M %p")
	val_str = str(val)
	if "AM" in val_str or "PM" in val_str:
		return val_str
	try:
		t = datetime.strptime(val_str[:5], "%H:%M")
		return t.strftime("%I:%M %p")
	except Exception:
		return val_str


def get_data(filters: dict | None) -> list[dict]:
	"""Return resolved Shift assignments for each employee across date range."""
	try:
		if isinstance(filters, str):
			filters = json.loads(filters)
		filters = filters or {}

		today = getdate()
		from_date = filters.get("from_date")
		to_date = filters.get("to_date")

		if not from_date:
			from_date = frappe.utils.get_first_day(today)
		else:
			from_date = getdate(from_date)

		if not to_date:
			to_date = frappe.utils.get_last_day(today)
		else:
			to_date = getdate(to_date)

		if to_date < from_date:
			return []

		selected_employee = filters.get("employee")
		if isinstance(selected_employee, str) and (selected_employee.startswith("[") or selected_employee.startswith("{")):
			try:
				selected_employee = json.loads(selected_employee)
			except Exception:
				pass

		if not selected_employee or selected_employee == "all" or selected_employee == "":
			selected_employee = None
		elif isinstance(selected_employee, str) and "," in selected_employee:
			selected_employee = [x.strip() for x in selected_employee.split(",") if x.strip()]

		shift_filter = filters.get("shift")
		if shift_filter in ["all", "", None]:
			shift_filter = None

		status_filter = filters.get("status")
		if status_filter in ["all", "", None]:
			status_filter = None

		# 1. Fetch Master Shifts
		shifts_raw = frappe.get_all(
			"Shift",
			fields=[
				"name", "shift_name", "start_time", "end_time", "status",
				"lunch_hours", "break_hours", "allow_overtime", "overtime_hours", "description"
			]
		)
		shift_meta_map = {}
		for s in shifts_raw:
			st_fmt = format_time_str(s.start_time)
			et_fmt = format_time_str(s.end_time)
			timing = f"{st_fmt} - {et_fmt}" if st_fmt and et_fmt else (s.shift_name or s.name)
			shift_meta_map[s.name] = {
				"shift": s.name,
				"shift_name": s.shift_name or s.name,
				"start_time": s.start_time,
				"end_time": s.end_time,
				"start_time_fmt": st_fmt,
				"end_time_fmt": et_fmt,
				"shift_timing": timing,
				"lunch_hours": str(s.lunch_hours or ""),
				"break_hours": str(s.break_hours or ""),
				"allow_overtime": s.allow_overtime or 0,
				"overtime_hours": s.overtime_hours or 0,
				"description": s.description or "",
			}

		# 2. Fetch Active Employees
		emp_filters = {"status": "Active"}
		if selected_employee:
			if isinstance(selected_employee, list):
				if len(selected_employee) == 1:
					emp_filters["name"] = selected_employee[0]
				elif len(selected_employee) > 1:
					emp_filters["name"] = ["in", selected_employee]
			else:
				emp_filters["name"] = selected_employee

		for filter_key, emp_field in (
			("department", "department"),
			("designation", "designation"),
			("line", "line_order"),
			("employee_type", "employee_type"),
		):
			vals = _parse_multi_filter(filters.get(filter_key))
			if vals:
				emp_filters[emp_field] = ["in", vals]

		employees = frappe.get_all(
			"Employee",
			fields=["name", "employee_name", "department", "designation", "date_of_joining", "status", "shift", "weekly_off"],
			filters=emp_filters,
			order_by="name asc"
		)

		if not employees:
			return []

		emp_list = [e.name for e in employees]

		# 3. Pre-fetch Date-specific Employee Shift Roster records
		roster_records = frappe.db.sql("""
			SELECT name, employee, employee_name, department, designation, shift, shift_name,
			       effective_from, effective_to, assignment_type, status, reason
			FROM `tabEmployee Shift Roster`
			WHERE employee IN %(emp_list)s
			  AND status = 'Active'
			  AND effective_from <= %(to_date)s
			  AND (effective_to IS NULL OR effective_to >= %(from_date)s)
			ORDER BY modified DESC
		""", {
			"emp_list": tuple(emp_list),
			"from_date": str(from_date),
			"to_date": str(to_date)
		}, as_dict=True)

		# Group roster records by employee
		emp_rosters = {}
		for r in roster_records:
			emp_rosters.setdefault(r.employee, []).append(r)

		# 4. Pre-fetch Active Shift Rotations
		rotations = frappe.db.sql("""
			SELECT r.name, r.rotation_name, r.frequency, r.start_date, r.end_date,
			       r.exclude_holidays, r.exclude_weekly_offs, r.department, a.employee
			FROM `tabShift Rotation` r
			INNER JOIN `tabShift Rotation Assignee` a ON a.parent = r.name
			WHERE a.employee IN %(emp_list)s
			  AND r.status = 'Active'
			  AND r.start_date <= %(to_date)s
			  AND r.end_date >= %(from_date)s
			ORDER BY r.modified DESC
		""", {
			"emp_list": tuple(emp_list),
			"from_date": str(from_date),
			"to_date": str(to_date)
		}, as_dict=True)

		emp_rotations = {}
		rotation_names = set()
		for rot in rotations:
			emp_rotations.setdefault(rot.employee, []).append(rot)
			rotation_names.add(rot.name)

		# Fetch Rotation Sequences
		seq_map = {}
		if rotation_names:
			seq_records = frappe.db.sql("""
				SELECT parent, step_number, shift, shift_name
				FROM `tabShift Rotation Sequence`
				WHERE parent IN %(rot_names)s
				ORDER BY step_number ASC
			""", {"rot_names": tuple(rotation_names)}, as_dict=True)
			for s in seq_records:
				seq_map.setdefault(s.parent, []).append(s)

		# 5. Pre-fetch Holiday Lists & Holidays
		from company.company.shift_roster_api import (
			get_holiday_context_for_range,
			is_date_weekly_off_for_emp,
		)
		assigned_months, holiday_map, hl_week_off_dates = get_holiday_context_for_range(from_date, to_date)

		# 6. Generate Daily Resolved Records across Date Range
		final_data = []
		curr_date_ptr = to_date

		while curr_date_ptr >= from_date:
			date_str = str(curr_date_ptr)
			is_holiday = curr_date_ptr in holiday_map
			holiday_desc = holiday_map.get(curr_date_ptr, "")

			for emp in employees:
				if emp.date_of_joining and curr_date_ptr < getdate(emp.date_of_joining):
					continue

				resolved_shift = None
				source = "DEFAULT"
				assignment_type = "Default"
				reason = ""
				roster_name = ""

				# Check Roster Override
				if emp.name in emp_rosters:
					for r in emp_rosters[emp.name]:
						r_from = getdate(r.effective_from)
						r_to = getdate(r.effective_to) if r.effective_to else None
						if r_from <= curr_date_ptr and (r_to is None or r_to >= curr_date_ptr):
							resolved_shift = r.shift
							assignment_type = r.assignment_type or "Manual"
							source = "ROTATION" if assignment_type.lower() == "rotation" else "ROSTER"
							reason = r.reason or ""
							roster_name = r.name
							break

				# Check Rotation if not in Roster
				if not resolved_shift and emp.name in emp_rotations:
					emp_wo_rot = is_date_weekly_off_for_emp(emp, curr_date_ptr, assigned_months, hl_week_off_dates)
					for rot in emp_rotations[emp.name]:
						if rot.exclude_weekly_offs and emp_wo_rot:
							continue
						if rot.exclude_holidays and is_holiday:
							continue
						sequences = seq_map.get(rot.name, [])
						if not sequences:
							continue
						rot_start = getdate(rot.start_date)
						rot_end = getdate(rot.end_date) if rot.end_date else None
						if rot_end and curr_date_ptr > rot_end:
							continue
						days_diff = (curr_date_ptr - rot_start).days
						if days_diff < 0:
							continue
						freq = (rot.frequency or "Weekly").lower()
						seq_count = len(sequences)
						if freq == "daily":
							step_idx = days_diff % seq_count
						elif freq == "bi-weekly":
							step_idx = (days_diff // 14) % seq_count
						elif freq == "monthly":
							months_diff = (curr_date_ptr.year - rot_start.year) * 12 + (curr_date_ptr.month - rot_start.month)
							step_idx = months_diff % seq_count
						else:
							step_idx = (days_diff // 7) % seq_count
						selected_seq = sequences[step_idx]
						resolved_shift = selected_seq.shift
						source = "ROTATION"
						assignment_type = "Rotation"
						reason = f"Rotation: {rot.rotation_name}"
						break

				# Check Default Shift
				if not resolved_shift:
					resolved_shift = emp.shift
					source = "DEFAULT"
					assignment_type = "Default"

				# Determine Status
				is_emp_wo = is_date_weekly_off_for_emp(emp, curr_date_ptr, assigned_months, hl_week_off_dates)
				status = "Active"
				if is_holiday:
					status = "Holiday"
				elif is_emp_wo:
					status = "Weekly Off"

				meta = shift_meta_map.get(resolved_shift, {})
				shift_name_display = meta.get("shift_name") or resolved_shift or "General Shift"
				shift_timing_display = meta.get("shift_timing") or ""

				row = {
					"shift_date": date_str,
					"employee": emp.name,
					"employee_name": emp.employee_name or emp.name,
					"department": emp.department or "",
					"designation": emp.designation or "",
					"shift": resolved_shift or "",
					"shift_name": shift_name_display,
					"start_time": meta.get("start_time"),
					"end_time": meta.get("end_time"),
					"start_time_fmt": meta.get("start_time_fmt", ""),
					"end_time_fmt": meta.get("end_time_fmt", ""),
					"shift_timing": shift_timing_display,
					"lunch_hours": meta.get("lunch_hours", ""),
					"break_hours": meta.get("break_hours", ""),
					"allow_overtime": meta.get("allow_overtime", 0),
					"overtime_hours": meta.get("overtime_hours", 0),
					"assignment_type": assignment_type,
					"source": source,
					"status": status,
					"reason": reason or holiday_desc,
					"name": roster_name or f"SHIFT-{emp.name}-{date_str}",
				}

				# Apply filters
				if shift_filter and row["shift"] != shift_filter and row["shift_name"] != shift_filter:
					continue
				if status_filter and status_filter != "all" and row["status"] != status_filter:
					continue

				final_data.append(row)

			curr_date_ptr = frappe.utils.add_days(curr_date_ptr, -1)
			if isinstance(curr_date_ptr, str):
				curr_date_ptr = getdate(curr_date_ptr)

		return final_data
	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Shift Report Error")
		return []
